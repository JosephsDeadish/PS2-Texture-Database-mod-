"""Bounded local image inspection windows for the desktop catalog."""

from __future__ import annotations

import queue
import math
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageTk
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

from image_decoding import (
    MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, decode_local_image, inspection_mode_image,
)
from documentation_status import documentation_status
from game_identity import classify_folder_location, local_file_name, local_file_parent

INSPECTION_MODES = ("RGBA", "RGB", "Alpha", "Red", "Green", "Blue")


def _folder_location_evidence(path: str | Path, source_kind: str | None = None) -> str:
    location = classify_folder_location(
        local_file_parent(path), source_kind=source_kind,
    )
    return " · ".join(
        value for value in (
            location["dump_organization"]
            if location["dump_organization"] != "unspecified" else "",
            location["replacement_location"]
            if location["replacement_location"] != "unspecified" else "",
        ) if value
    ) or "unspecified"


def _label(version: dict[str, Any]) -> str:
    role = (version.get("classification") or "unknown").capitalize()
    dimensions = f"{version.get('width') or '?'}×{version.get('height') or '?'}"
    workflow = _recorded_workflow(version)
    status = str(version.get("classification_status") or "unverified")
    preferred = " · Preferred preview" if version.get("is_preferred") else ""
    return (
        f"{local_file_name(version['local_path'])} · {role} · {workflow} · "
        f"{dimensions} · Classification {status}{preferred}"
    )


def _recorded_workflow(version: dict[str, Any]) -> str:
    role = version.get("classification")
    field = (
        "dump_organization" if role == "original" else
        "replacement_location" if role == "replacement" else ""
    )
    value = str(version.get(field) or "unknown") if field else "unknown"
    if value == "unknown":
        return "Workflow unspecified"
    status = str(version.get("workflow_status") or "unverified")
    return f"{value.capitalize()} ({status})"


def _texture_documentation(texture: dict[str, Any] | None) -> str:
    texture = texture or {}
    metadata = texture.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    categories = texture.get("categories") or ()
    category_names = ", ".join(
        str(item.get("name", ""))
        for item in categories if isinstance(item, dict) and item.get("name")
    ) or ", ".join(str(item) for item in categories if not isinstance(item, dict))
    associations = texture.get("entity_associations") or texture.get("entities") or ()
    entity_names = ", ".join(
        " · ".join(str(value) for value in (
            item.get("name"), item.get("role"), item.get("usage_context"),
        ) if value)
        for item in associations if isinstance(item, dict) and item.get("name")
    )
    status = texture.get("documentation_status") or documentation_status(texture)
    fields = (
        ("Documentation status", status),
        ("Name", texture.get("display_name") or metadata.get("display_name") or texture.get("name")),
        ("PCSX2 filename", texture.get("file_name")),
        (
            "Description (folder / filename suggestion)"
            if metadata.get("description_origin") == "folder_filename_suggestion"
            else "Description",
            texture.get("description"),
        ),
        ("Alpha behavior", texture.get("alpha_behavior")),
        ("Alpha notes", texture.get("alpha_notes")),
        ("Folder", texture.get("folder")),
        ("Tags", ", ".join(str(tag) for tag in texture.get("tags") or [])),
        ("Categories", category_names),
        ("Entity associations", entity_names),
    )
    return "\n".join(f"{label}: {value}" for label, value in fields if value)


def _show_documentation(parent: tk.Misc, texture: dict[str, Any] | None) -> None:
    documentation = _texture_documentation(texture)
    if not documentation:
        return
    panel = ttk.LabelFrame(parent, text="Texture documentation", padding=3)
    panel.pack(fill="x", padx=8, pady=3)
    text = tk.Text(panel, height=3, wrap="word")
    scrollbar = ttk.Scrollbar(panel, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side="right", fill="y")
    text.pack(fill="both", expand=True)
    text.insert("1.0", documentation)
    text.configure(state="disabled")


class CollapsibleSection(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, title: str, *, expanded: bool = False,
    ) -> None:
        super().__init__(parent)
        self.title = title
        self.expanded = expanded
        ttk.Style(self).configure("InspectorSection.TButton", anchor="w", padding=(4, 0))
        self.toggle_button = ttk.Button(
            self, style="InspectorSection.TButton", command=self.toggle,
        )
        self.toggle_button.pack(fill="x")
        self.content = ttk.Frame(self, padding=(6, 3))
        self.set_expanded(expanded)

    def toggle(self) -> None:
        self.set_expanded(not self.expanded)

    def set_expanded(self, expanded: bool) -> None:
        self.expanded = expanded
        self.toggle_button.configure(
            text=f"{'▾' if expanded else '▸'}  {self.title}",
            state="normal",
        )
        if expanded:
            self.content.pack(fill="x")
        else:
            self.content.pack_forget()


class TextureInspectorWindow:
    """Interactive zoomable inspector with local-only image and pixel inspection."""

    def __init__(
        self,
        parent: tk.Misc,
        versions: list[dict[str, Any]],
        *,
        database: Any = None,
        texture_id: str | None = None,
        page_size: int = 100,
        on_annotate: Any = None,
        texture: dict[str, Any] | None = None,
        on_document: Any = None,
        on_refresh_documentation: Any = None,
        on_review_lod: Any = None,
        on_review_versions: Any = None,
    ) -> None:
        self.parent = parent
        self.database = database
        self.texture_id = texture_id
        self.page_size = max(1, int(page_size))
        self._version_offset = 0
        self._version_total = len(versions)
        self.versions = (
            [] if database is not None and texture_id is not None
            else [item for item in versions if item.get("available")]
        )
        self._pinned_version: dict[str, Any] | None = None
        self.on_annotate = on_annotate
        self.texture = texture or {}
        self.on_document = on_document
        self.on_refresh_documentation = on_refresh_documentation
        self.on_review_lod = on_review_lod
        self.on_review_versions = on_review_versions
        self.window = tk.Toplevel(parent)
        self.window.title("Texture inspector")
        self.window.geometry("1000x784")
        self.window.minsize(680, 480)
        self._closed = False
        self.image: Image.Image | None = None
        self.metadata: dict[str, Any] = {}
        self.photo: ImageTk.PhotoImage | None = None
        self.scale = 1.0
        self.pan_x = 0.0
        self.pan_y = 0.0
        self.background_color = (255, 255, 255)
        self.image_box = (0.0, 0.0, 0.0, 0.0)
        self._load_results: queue.Queue[tuple[int, Any]] = queue.Queue(maxsize=1)
        self._load_generation = 0
        self._load_poll_after_id: str | None = None
        self.status = tk.StringVar(value="Select an available local image version.")
        self.image_info = tk.StringVar(value="")
        self.file_hash = tk.StringVar(value="")
        self.pixel_hash = tk.StringVar(value="")
        self.mode = tk.StringVar(value="RGBA")
        self.background = tk.StringVar(value="Checkerboard")
        self.version = tk.StringVar()
        self.compare_version = tk.StringVar()
        self.pin_hint = tk.StringVar(value="Choose a version to compare on this page.")
        self._advanced_values: dict[str, tk.StringVar] = {}
        self._compare_indices: list[int] = []
        self.fit = True
        self._build()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Destroy>", self._on_destroy, add="+")
        if self.database is not None and self.texture_id is not None:
            preferred_position = getattr(
                self.database, "preferred_file_version_position", None,
            )
            preferred = preferred_position(self.texture_id) if preferred_position else None
            if preferred:
                preferred_offset = (preferred[0] // self.page_size) * self.page_size
                self._load_version_page(preferred_offset, preferred[1])
            else:
                self._load_version_page(0)
        else:
            self.version_page_label.set(
                f"Page 1 of 1 · {len(self.versions):,} local versions"
            )
            self.previous_version_page_button.configure(state="disabled")
            self.next_version_page_button.configure(state="disabled")
        if self.versions and self.version_picker.current() < 0:
            self.version_picker.current(0)
        self._version_changed()

    def _build(self) -> None:
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(3, weight=1)
        versions = ttk.LabelFrame(self.window, text="Local versions", padding=6)
        versions.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
        versions.columnconfigure(1, weight=1)
        ttk.Style(self.window).configure("InspectorCompact.TButton", padding=(4, 0))
        ttk.Label(versions, text="Inspect").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.version_picker = ttk.Combobox(
            versions, textvariable=self.version, state="readonly",
            values=[self._version_label(i) for i in range(len(self.versions))],
        )
        self.version_picker.grid(row=0, column=1, sticky="ew")
        self.version_picker.bind("<<ComboboxSelected>>", self._version_changed)
        page_controls = ttk.Frame(versions)
        page_controls.grid(row=2, column=1, columnspan=2, sticky="w", pady=(4, 0))
        self.previous_version_page_button = ttk.Button(
            page_controls, text="◀", width=3, style="InspectorCompact.TButton",
            command=lambda: self._navigate_version_page(-1),
        )
        self.previous_version_page_button.pack(side="left")
        self.version_page_label = tk.StringVar(value="Page 1 of 1")
        ttk.Label(page_controls, textvariable=self.version_page_label).pack(side="left", padx=4)
        self.next_version_page_button = ttk.Button(
            page_controls, text="▶", width=3, style="InspectorCompact.TButton",
            command=lambda: self._navigate_version_page(1),
        )
        self.next_version_page_button.pack(side="left")
        self.pin_version_button = ttk.Button(
            versions, text="Pin for comparison", width=18,
            style="InspectorCompact.TButton",
            command=self._toggle_pinned_version,
        )
        self.pin_version_button.grid(row=0, column=2, sticky="e", padx=(8, 0))
        ttk.Label(versions, text="Compare with").grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=(4, 0),
        )
        self.compare_picker = ttk.Combobox(
            versions, textvariable=self.compare_version, state="readonly",
        )
        self.compare_picker.grid(row=1, column=1, sticky="ew", pady=(4, 0))
        self.compare_button = ttk.Button(
            versions, text="Compare versions", style="InspectorCompact.TButton",
            command=self.compare,
        )
        self.compare_button.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=(4, 0))
        self.pin_hint_label = ttk.Label(page_controls, textvariable=self.pin_hint)

        controls = ttk.Frame(self.window, padding=(8, 4))
        controls.grid(row=1, column=0, sticky="ew")
        view_label = ttk.Label(controls, text="View")
        self.mode_picker = ttk.Combobox(
            controls, textvariable=self.mode, state="readonly", width=7,
            values=INSPECTION_MODES,
        )
        self.mode_picker.bind("<<ComboboxSelected>>", lambda _event: self._draw())
        background_label = ttk.Label(controls, text="Background")
        self.background_picker = ttk.Combobox(
            controls, textvariable=self.background, state="readonly", width=12,
            values=("Checkerboard", "Black", "White", "Custom…"),
        )
        self.background_picker.bind("<<ComboboxSelected>>", self._background_changed)
        fit_button = ttk.Button(
            controls, text="Fit", width=5, style="InspectorCompact.TButton",
            command=self.fit_to_view,
        )
        actual_button = ttk.Button(
            controls, text="100%", width=5, style="InspectorCompact.TButton",
            command=self.actual_size,
        )
        self._control_widgets = [
            view_label, self.mode_picker, background_label, self.background_picker,
            fit_button, actual_button,
        ]
        if self.on_annotate:
            self._control_widgets.append(
                ttk.Button(
                    controls, text="Atlas regions", width=12,
                    style="InspectorCompact.TButton", command=self._annotate,
                )
            )
        self._controls_wrapped = None
        controls.bind("<Configure>", self._layout_controls)
        self._layout_controls()
        self.evidence_section = ttk.LabelFrame(
            self.window, text="Source and image evidence", padding=(6, 3),
        )
        self.evidence_section.grid(row=2, column=0, sticky="ew", padx=8, pady=(0, 2))
        self.evidence_section.columnconfigure(0, weight=1)
        self.evidence_label = ttk.Label(
            self.evidence_section, textvariable=self.image_info, anchor="w",
            justify="left", wraplength=640,
        )
        self.evidence_label.grid(row=0, column=0, sticky="ew")
        self.evidence_section.bind(
            "<Configure>",
            lambda event: self.evidence_label.configure(
                wraplength=max(120, event.width - 18),
            ),
        )
        self.canvas = tk.Canvas(
            self.window, background="#777777", highlightthickness=1, borderwidth=0,
            takefocus=1,
        )
        self.canvas.grid(row=3, column=0, sticky="nsew", padx=8, pady=4)
        self.canvas.bind("<Configure>", self._canvas_resized)
        self.canvas.bind("<Button-1>", self._focus_pixel)
        self.canvas.bind("<ButtonPress-2>", self._pan_start)
        self.canvas.bind("<B2-Motion>", self._pan_move)
        self.canvas.bind("<MouseWheel>", self._wheel_zoom)
        self.canvas.bind("<Button-4>", lambda event: self._zoom_at(event.x, event.y, 1.2))
        self.canvas.bind("<Button-5>", lambda event: self._zoom_at(event.x, event.y, 1 / 1.2))
        for key, factor in (("plus", 1.2), ("equal", 1.2), ("minus", 1 / 1.2)):
            self.canvas.bind(
                f"<KeyPress-{key}>",
                lambda _event, factor=factor: self._keyboard_zoom(factor),
            )
        self.canvas.bind("<KeyPress-0>", lambda _event: self.actual_size())
        self.canvas.bind("<KeyPress-f>", lambda _event: self.fit_to_view())
        for key, dx, dy in (
            ("Left", -32, 0), ("Right", 32, 0), ("Up", 0, -32), ("Down", 0, 32),
        ):
            self.canvas.bind(
                f"<KeyPress-{key}>",
                lambda _event, dx=dx, dy=dy: self._keyboard_pan(dx, dy),
            )
        self.documentation_section = CollapsibleSection(
            self.window, "Documentation, usage and classification", expanded=False,
        )
        self.review_actions = ttk.LabelFrame(
            self.window, text="Documentation and review actions", padding=(4, 2),
        )
        self.review_actions.grid(row=4, column=0, sticky="ew", padx=8, pady=(2, 0))
        actions = (
            ("Edit documentation…", self.on_document),
            ("Refresh", self._refresh_documentation if self.on_refresh_documentation else None),
            ("Review LOD family…", self.on_review_lod),
            ("Review local versions…", self.on_review_versions),
        )
        self.review_action_buttons = []
        for index, (text, command) in enumerate(
            (action for action in actions if action[1])
        ):
            button = ttk.Button(
                self.review_actions, text=text, command=command,
                style="InspectorCompact.TButton",
            )
            button.grid(
                row=index // 2, column=index % 2, sticky="ew", padx=2, pady=2,
            )
            self.review_action_buttons.append(button)
        self._review_actions_columns = 0
        self.review_actions.bind("<Configure>", self._layout_review_actions)
        self._layout_review_actions()
        self.documentation_section.grid(
            row=5, column=0, sticky="ew", padx=8, pady=(2, 0),
        )
        self.documentation_panel = self.documentation_section.content
        documentation_text_frame = ttk.Frame(self.documentation_panel)
        self.documentation_text = tk.Text(
            documentation_text_frame, height=3, wrap="word", state="disabled",
        )
        self.documentation_scrollbar = ttk.Scrollbar(
            documentation_text_frame, orient="vertical",
            command=self.documentation_text.yview,
        )
        self.documentation_text.configure(
            yscrollcommand=self.documentation_scrollbar.set,
        )
        self.documentation_text.bind("<<ThemeChanged>>", self._theme_documentation)
        self._theme_documentation()
        self.documentation_scrollbar.pack(side="right", fill="y")
        self.documentation_text.pack(side="left", fill="both", expand=True)
        documentation_text_frame.pack(side="left", fill="both", expand=True)
        self._refresh_documentation(fetch=False)

        status = ttk.Frame(self.window)
        status.grid(row=6, column=0, sticky="ew")
        ttk.Label(status, textvariable=self.status, anchor="w", padding=(8, 2)).pack(fill="x")
        self.advanced_section = CollapsibleSection(
            status, "Advanced identifiers and image fingerprints (wheel / ↑↓ / PgUp/PgDn)",
        )
        self.advanced_section.pack(fill="x", padx=8, pady=(0, 6))
        advanced_view = tk.Canvas(
            self.advanced_section.content, height=60, highlightthickness=1,
            borderwidth=0, takefocus=1,
        )
        advanced_scrollbar = ttk.Scrollbar(
            self.advanced_section.content, orient="vertical", command=advanced_view.yview,
        )
        advanced_view.configure(yscrollcommand=advanced_scrollbar.set)
        advanced_scrollbar.pack(side="right", fill="y")
        advanced_view.pack(side="left", fill="both", expand=True)
        self.advanced_panel = ttk.Frame(advanced_view)
        advanced_item = advanced_view.create_window(
            0, 0, anchor="nw", window=self.advanced_panel,
        )
        self.advanced_panel.bind(
            "<Configure>",
            lambda _event: advanced_view.configure(scrollregion=advanced_view.bbox("all")),
        )
        advanced_view.bind(
            "<Configure>",
            lambda event: advanced_view.itemconfigure(advanced_item, width=event.width),
        )
        for key, command in (
            ("Up", ("scroll", -1, "units")), ("Down", ("scroll", 1, "units")),
            ("Prior", ("scroll", -1, "pages")), ("Next", ("scroll", 1, "pages")),
            ("Home", ("moveto", 0)), ("End", ("moveto", 1)),
        ):
            def scroll_with_key(_event: Any, command: tuple = command) -> str:
                advanced_view.yview(*command)
                return "break"

            advanced_view.bind(
                f"<KeyPress-{key}>", scroll_with_key,
            )

        def bind_scroll(widget: tk.Widget) -> None:
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(
                    sequence,
                    lambda event: self._scroll_advanced(advanced_view, event),
                )

        bind_scroll(advanced_view)
        bind_scroll(self.advanced_panel)
        for row, label in enumerate((
            "Texture ID", "Game / release identity", "Replacement target", "Local version ID",
            "File SHA-256", "Decoded RGBA fingerprint", "RGB hash",
            "Alpha hash", "Perceptual hash", "PCSX2 filename",
        )):
            value = tk.StringVar(value="unavailable")
            self._advanced_values[label] = value
            name_label = ttk.Label(self.advanced_panel, text=label)
            name_label.grid(
                row=row, column=0, sticky="w", padx=(0, 6), pady=1,
            )
            entry = ttk.Entry(
                self.advanced_panel, textvariable=value, state="readonly",
            )
            entry.grid(row=row, column=1, sticky="ew", pady=1)
            button = ttk.Button(
                self.advanced_panel, text="Copy",
                command=lambda variable=value: self._copy_identifier(variable.get()),
            )
            button.grid(row=row, column=2, padx=(6, 0), pady=1)
            for widget in (name_label, entry, button):
                bind_scroll(widget)
            for widget in (entry, button):
                widget.bind(
                    "<FocusIn>",
                    lambda event, view=advanced_view: self._reveal_advanced(view, event.widget),
                )
        self.advanced_panel.columnconfigure(1, weight=1)

    def _scroll_advanced(self, view: tk.Canvas, event: Any) -> str:
        if event.num == 4:
            units = -1
        elif event.num == 5:
            units = 1
        else:
            delta = event.delta
            units = -max(1, abs(delta) // 120) if delta > 0 else max(1, abs(delta) // 120)
            if not delta:
                return "break"
        view.yview_scroll(units, "units")
        return "break"

    def _layout_controls(self, event: Any = None) -> None:
        controls = self._control_widgets[0].master
        width = event.width if event is not None else controls.winfo_width()
        needed = sum(widget.winfo_reqwidth() + 6 for widget in self._control_widgets) + 16
        wrapped = width < needed
        if wrapped == self._controls_wrapped:
            return
        self._controls_wrapped = wrapped
        for index, widget in enumerate(self._control_widgets):
            row = 1 if wrapped and index >= 4 else 0
            column = index - 4 if row else index
            widget.grid(row=row, column=column, sticky="w", padx=3, pady=(0, 2))

    def _layout_review_actions(self, event: Any = None) -> None:
        width = event.width if event is not None else self.review_actions.winfo_width()
        buttons = self.review_action_buttons
        if width < 2 or not buttons:
            return
        needed = sum(button.winfo_reqwidth() + 4 for button in buttons) + 16
        columns = len(buttons) if width >= needed else 2
        if columns == self._review_actions_columns:
            return
        for button in buttons:
            button.grid_forget()
        for column in range(max(len(buttons), self._review_actions_columns)):
            self.review_actions.columnconfigure(column, weight=0)
        for column in range(columns):
            self.review_actions.columnconfigure(column, weight=1)
        for index, button in enumerate(buttons):
            button.grid(
                row=index // columns, column=index % columns,
                sticky="ew", padx=2, pady=2,
            )
        self._review_actions_columns = columns

    def _theme_documentation(self, _event: Any = None) -> None:
        style = ttk.Style(self.window)
        colors = {
            "background": style.lookup("TEntry", "fieldbackground"),
            "foreground": style.lookup("TEntry", "foreground"),
        }
        self.documentation_text.configure(**{
            key: value for key, value in colors.items() if value
        })

    def _reveal_advanced(self, view: tk.Canvas, widget: tk.Widget) -> None:
        view.update_idletasks()
        height = self.advanced_panel.winfo_height()
        top = view.canvasy(0)
        inset = int(view.cget("highlightthickness")) + int(view.cget("borderwidth"))
        bottom = top + view.winfo_height() - 2 * inset
        if widget.winfo_y() < top:
            view.yview_moveto(widget.winfo_y() / height)
        elif widget.winfo_y() + widget.winfo_height() > bottom:
            view.yview_moveto(
                (widget.winfo_y() + widget.winfo_height()
                 - view.winfo_height() + 2 * inset) / height
            )

    def _version_label(self, index: int) -> str:
        version = self.versions[index]
        role = str(version.get("classification") or "unknown").capitalize()
        status = str(version.get("classification_status") or "unverified")
        availability = "Unavailable · " if not version.get("available") else ""
        dimensions = f"{version.get('width') or '?'}×{version.get('height') or '?'}"
        preferred = " · Preferred preview" if version.get("is_preferred") else ""
        return (
            f"{availability}{role} · Classification {status}{preferred} · "
            f"{local_file_name(version['local_path'])} · {_recorded_workflow(version)} · "
            f"{dimensions} · #{index + 1}"
        )

    def _load_version_page(self, offset: int, selected_id: str | None = None) -> None:
        try:
            versions, count = self.database.file_versions_page(
                self.texture_id,
                limit=self.page_size,
                offset=offset,
            )
            page_count = max(1, (count + self.page_size - 1) // self.page_size)
            clamped_offset = min(offset, (page_count - 1) * self.page_size)
            if clamped_offset != offset:
                offset = clamped_offset
                versions, count = self.database.file_versions_page(
                    self.texture_id,
                    limit=self.page_size,
                    offset=offset,
                )
        except (sqlite3.Error, OSError, ValueError) as error:
            self.versions = []
            self._version_total = 0
            self.status.set(f"Could not load local versions: {error}")
            return
        self._version_total = count
        self._version_offset = offset
        self.versions = list(versions)
        self.version_picker.configure(
            values=[self._version_label(index) for index in range(len(self.versions))]
        )
        index = next(
            (i for i, item in enumerate(self.versions) if item.get("id") == selected_id),
            0 if self.versions else -1,
        )
        if index >= 0:
            self.version_picker.current(index)
        else:
            self.version_picker.set("")
        page_count = max(1, (count + self.page_size - 1) // self.page_size)
        current_page = offset // self.page_size + 1
        self.version_page_label.set(
            f"Page {current_page} of {page_count} · {count:,} local versions"
        )
        self.previous_version_page_button.configure(
            state="normal" if offset else "disabled",
        )
        self.next_version_page_button.configure(
            state="normal" if current_page < page_count else "disabled",
        )

    def _navigate_version_page(self, direction: int) -> None:
        page_count = max(
            1, (self._version_total + self.page_size - 1) // self.page_size,
        )
        page = self._version_offset // self.page_size + 1
        target = min(page_count, max(1, page + direction))
        if target == page:
            return
        selected = self.version_picker.current()
        selected_id = self.versions[selected]["id"] if 0 <= selected < len(self.versions) else None
        self._load_version_page((target - 1) * self.page_size, selected_id)
        self._version_changed()

    def _toggle_pinned_version(self) -> None:
        selected = self.version_picker.current()
        if selected < 0 or selected >= len(self.versions):
            self.status.set("Select a local version before pinning it.")
            return
        version = self.versions[selected]
        if self._pinned_version:
            self._pinned_version = None
            self.pin_version_button.configure(text="Pin for comparison")
        else:
            self._pinned_version = dict(version)
            self.pin_version_button.configure(text="Clear pin")
        self._update_comparison_controls()

    def _update_comparison_controls(self) -> None:
        selected = self.version_picker.current()
        current = self.versions[selected] if 0 <= selected < len(self.versions) else None
        if self._pinned_version is not None:
            name = local_file_name(self._pinned_version.get("local_path") or "")
            self.pin_hint.set("Select another version.")
            self.pin_hint_label.pack(side="left", padx=(8, 0))
            self.compare_version.set(f"Pinned: {name}")
            self.compare_picker.configure(state="disabled")
            self.compare_button.configure(
                state="normal" if current and current.get("id") != self._pinned_version.get("id")
                else "disabled",
            )
        else:
            self.pin_hint.set("Choose a version on this page, or pin one to compare across pages.")
            self.pin_hint_label.pack_forget()
            self.compare_picker.configure(state="readonly" if self._compare_indices else "disabled")
            if self._compare_indices and self.compare_picker.current() < 0:
                self.compare_picker.current(0)
            self.compare_button.configure(state="normal" if self._compare_indices else "disabled")

    def _refresh_documentation(self, *, fetch: bool = True) -> None:
        if fetch and self.on_refresh_documentation:
            try:
                refreshed = self.on_refresh_documentation()
                if refreshed is not None:
                    self.texture = refreshed
            except (OSError, ValueError, sqlite3.Error) as error:
                self.status.set(f"Could not refresh documentation: {error}")
                return
        self.documentation_text.configure(state="normal")
        self.documentation_text.delete("1.0", "end")
        self.documentation_text.insert(
            "1.0", _texture_documentation(self.texture) or "No documentation recorded yet."
        )
        self.documentation_text.configure(state="disabled")

    def _copy_identifier(self, value: str) -> None:
        self.window.clipboard_clear()
        self.window.clipboard_append(value)
        self.status.set("Identifier copied to clipboard.")

    def _version_changed(self, _event: Any = None) -> None:
        selected = self.version_picker.current()
        previous = self.compare_picker.current()
        previous_index = self._compare_indices[previous] if previous >= 0 else None
        self._compare_indices = [i for i in range(len(self.versions)) if i != selected]
        self.compare_picker.configure(values=[self._version_label(i) for i in self._compare_indices])
        if self._compare_indices:
            if previous_index not in self._compare_indices:
                role = self.versions[selected].get("classification")
                opposite = {"original": "replacement", "replacement": "original"}.get(role)
                previous_index = next(
                    (i for i in self._compare_indices
                     if opposite and self.versions[i].get("classification") == opposite),
                    self._compare_indices[0],
                )
            self.compare_picker.current(self._compare_indices.index(previous_index))
        else:
            self.compare_version.set("")
        self._update_comparison_controls()
        self._load_version()

    def _set_advanced_values(self, version: dict[str, Any]) -> None:
        values = {
            "Texture ID": self.texture.get("id") or version.get("texture_id"),
            "Game / release identity": " · ".join(
                str(value) for value in (
                    self.texture.get("game"),
                    self.texture.get("game_id"),
                    self.texture.get("game_serial"),
                    self.texture.get("executable_crc"),
                    self.texture.get("region"),
                    self.texture.get("revision"),
                ) if value
            ),
            "Replacement target": (
                self.texture.get("pcsx2_identifier")
                or self.texture.get("pcsx2_filename")
                or version.get("pcsx2_identifier")
            ),
            "Local version ID": version.get("id"),
            "File SHA-256": version.get("file_sha256"),
            "Decoded RGBA fingerprint": version.get("decoded_pixel_hash"),
            "RGB hash": version.get("rgb_hash"),
            "Alpha hash": version.get("alpha_hash"),
            "Perceptual hash": version.get("perceptual_hash"),
            "PCSX2 filename": self.texture.get("file_name"),
        }
        for label, value in values.items():
            self._advanced_values[label].set(str(value or "unavailable"))
        self.file_hash.set(str(version.get("file_sha256") or "unavailable"))
        self.pixel_hash.set(str(version.get("decoded_pixel_hash") or "unavailable"))

    def _annotate(self) -> None:
        if self.versions and self.on_annotate:
            self.on_annotate(self.versions[self.version_picker.current()])

    def _on_destroy(self, event: Any) -> None:
        if event.widget is self.window:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._load_generation += 1
        if self._load_poll_after_id is not None:
            try:
                self.window.after_cancel(self._load_poll_after_id)
            except tk.TclError:
                pass
            self._load_poll_after_id = None
        worker = getattr(self, "_load_thread", None)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)
        while True:
            try:
                _generation, result = self._load_results.get_nowait()
            except queue.Empty:
                break
            if result[0] is not None:
                result[0][0].close()
        if self.image is not None:
            self.image.close()
            self.image = None
        self.photo = None
        if self.window.winfo_exists():
            self.window.destroy()

    def _load_version(self) -> None:
        selected = self.version_picker.current()
        if selected < 0:
            return
        version = self.versions[selected]
        self._set_advanced_values(version)
        self._load_generation += 1
        generation = self._load_generation
        if self.image is not None:
            self.image.close()
            self.image = None
        self.photo = None
        self.metadata = {}
        self.image_box = (0.0, 0.0, 0.0, 0.0)
        self.image_info.set("")
        self.canvas.delete("image")
        if not version.get("available"):
            self.status.set(
                f"Local file unavailable: {local_file_name(version['local_path'])}"
            )
            return
        self.status.set(f"Loading {local_file_name(version['local_path'])}…")

        def load() -> None:
            try:
                result: tuple[Any, ...] = (decode_local_image(version["local_path"]), "")
            except Exception as error:
                result = (None, str(error))
            if self._closed or generation != self._load_generation:
                if result[0] is not None:
                    result[0][0].close()
                return
            while not self._closed:
                try:
                    self._load_results.put((generation, result), timeout=0.1)
                    break
                except queue.Full:
                    continue
        self._load_thread = threading.Thread(
            target=load, name="texture-inspector-decode", daemon=True,
        )
        self._load_thread.start()
        self._schedule_load_poll()

    def _schedule_load_poll(self) -> None:
        if not self._closed and self._load_poll_after_id is None:
            self._load_poll_after_id = self.window.after(40, self._poll_load)

    def _poll_load(self) -> None:
        self._load_poll_after_id = None
        if self._closed:
            return
        try:
            generation, result = self._load_results.get_nowait()
        except queue.Empty:
            self._schedule_load_poll()
            return
        if generation != self._load_generation:
            result[0][0].close() if result[0] else None
            self._schedule_load_poll()
            return
        if result[0] is None:
            if self.image is not None:
                self.image.close()
                self.image = None
            self.photo = None
            self.metadata = {}
            self.image_box = (0.0, 0.0, 0.0, 0.0)
            self.image_info.set("")
            self.status.set(f"Preview unavailable: {result[1]}")
            self.canvas.delete("image")
            return
        if self.image is not None:
            self.image.close()
        self.image, self.metadata = result[0]
        version = self.versions[self.version_picker.current()]
        transparency = (
            f" · {self.metadata['transparent_pixels']:,} transparent px"
            if self.metadata["has_alpha"] else " · no alpha"
        )
        self.image_info.set(
            f"{version.get('classification', 'unknown').capitalize()} · "
            f"{_recorded_workflow(version)} · Folder: "
            f"{_folder_location_evidence(version['local_path'], version.get('source_kind'))} "
            "· "
            f"{self.metadata['width']} × {self.metadata['height']} · "
            f"{self.metadata['format']}{transparency}"
        )
        self.status.set(
            f"Source: {version.get('source_kind') or 'unknown'} · "
            "Wheel/+/-: zoom · middle-drag/arrows: pan · F: fit · 0: 100% · click: pixel."
        )
        self.fit_to_view()

    def _background_changed(self, _event: Any = None) -> None:
        if self.background.get() == "Custom…":
            selected = colorchooser.askcolor(parent=self.window, title="Preview background")
            if selected[0]:
                self.background_color = tuple(round(value) for value in selected[0])
        elif self.background.get() == "Black":
            self.background_color = (0, 0, 0)
        else:
            self.background_color = (255, 255, 255)
        self._draw()

    def _draw_background(self, width: int, height: int) -> None:
        self.canvas.delete("background")
        if self.background.get() != "Checkerboard":
            color = "#000000" if self.background.get() == "Black" else (
                "#ffffff" if self.background.get() == "White" else
                "#%02x%02x%02x" % self.background_color
            )
            self.canvas.configure(background=color)
            return
        self.canvas.configure(background="#d0d0d0")
        size = 16
        for y in range(0, height, size):
            for x in range(0, width, size):
                if (x // size + y // size) % 2:
                    self.canvas.create_rectangle(
                        x, y, x + size, y + size, fill="#eeeeee", outline="",
                        tags=("background",),
                    )

    def _draw(self) -> None:
        if self._closed:
            return
        width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        self._draw_background(width, height)
        self.canvas.delete("image")
        if self.image is None:
            return
        image_width, image_height = self.image.size
        scale = min(
            self.scale,
            (MAX_IMAGE_PIXELS / (image_width * image_height)) ** 0.5,
            4096 / image_width,
            4096 / image_height,
        )
        rendered_width = max(1, round(image_width * scale))
        rendered_height = max(1, round(image_height * scale))
        self.scale = scale
        view = inspection_mode_image(self.image, self.mode.get(), self.background_color)
        try:
            resampling = Image.Resampling.NEAREST if scale >= 1 else Image.Resampling.LANCZOS
            resized = view.resize((rendered_width, rendered_height), resampling)
            try:
                self.photo = ImageTk.PhotoImage(resized, master=self.window)
            finally:
                resized.close()
        finally:
            view.close()
        left = (width - rendered_width) / 2 + self.pan_x
        top = (height - rendered_height) / 2 + self.pan_y
        self.image_box = (left, top, rendered_width, rendered_height)
        self.display_scale = scale
        self.canvas.create_image(left, top, image=self.photo, anchor="nw", tags=("image",))
        self.canvas.tag_raise("image")

    def _canvas_resized(self, _event: Any = None) -> None:
        if self.fit and self.image is not None:
            self.fit_to_view()
        else:
            self._draw()

    def fit_to_view(self) -> None:
        self.fit = True
        if self.image is not None:
            width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
            self.scale = min(
                max(1, width - 24) / self.image.width,
                max(1, height - 24) / self.image.height,
            )
        self.pan_x = self.pan_y = 0
        self._draw()

    def actual_size(self) -> None:
        self.fit = False
        self.scale = 1.0
        self.pan_x = self.pan_y = 0
        self._draw()

    def _zoom_at(self, x: int, y: int, factor: float) -> None:
        if self.image is None:
            return
        left, top, _width, _height = self.image_box
        source_x = (x - left) / self.display_scale
        source_y = (y - top) / self.display_scale
        self.scale = min(16.0, max(0.02, self.scale * factor))
        self.scale = min(
            self.scale,
            (MAX_IMAGE_PIXELS / (self.image.width * self.image.height)) ** 0.5,
            4096 / self.image.width,
            4096 / self.image.height,
        )
        rendered_width = max(1, round(self.image.width * self.scale))
        rendered_height = max(1, round(self.image.height * self.scale))
        self.pan_x = (
            x - source_x * self.scale
            - (self.canvas.winfo_width() - rendered_width) / 2
        )
        self.pan_y = (
            y - source_y * self.scale
            - (self.canvas.winfo_height() - rendered_height) / 2
        )
        self.fit = False
        self._draw()

    def _wheel_zoom(self, event: Any) -> None:
        self._zoom_at(event.x, event.y, 1.2 if event.delta > 0 else 1 / 1.2)

    def _keyboard_zoom(self, factor: float) -> None:
        self._zoom_at(self.canvas.winfo_width() // 2, self.canvas.winfo_height() // 2, factor)

    def _keyboard_pan(self, dx: int, dy: int) -> None:
        if self.image is None:
            return
        self.fit = False
        self.pan_x += dx
        self.pan_y += dy
        self._draw()

    def _focus_pixel(self, event: Any) -> None:
        self.canvas.focus_set()
        self._pixel_at(event)

    def _pan_start(self, event: Any) -> None:
        self._pan_origin = (event.x, event.y, self.pan_x, self.pan_y)

    def _pan_move(self, event: Any) -> None:
        origin = getattr(self, "_pan_origin", None)
        if origin is not None:
            self.fit = False
            self.pan_x = origin[2] + event.x - origin[0]
            self.pan_y = origin[3] + event.y - origin[1]
            self._draw()

    def _pixel_at(self, event: Any) -> None:
        if self.image is None:
            return
        left, top, width, height = self.image_box
        x = math.floor((event.x - left) / self.display_scale)
        y = math.floor((event.y - top) / self.display_scale)
        if 0 <= x < self.image.width and 0 <= y < self.image.height:
            rgba = self.image.getpixel((x, y))
            self.status.set(
                f"Pixel ({x}, {y}) · RGBA ({rgba[0]}, {rgba[1]}, {rgba[2]}, {rgba[3]})"
            )

    def compare(self) -> None:
        selected = self.version_picker.current()
        if self._pinned_version is not None and (
            selected < 0 or selected >= len(self.versions)
            or self.versions[selected].get("id") == self._pinned_version.get("id")
        ):
            self.status.set("Select a different local version to compare with the pinned version.")
            return
        if 0 <= selected < len(self.versions):
            current = self.versions[selected]
            pinned = self._pinned_version
            if pinned is not None and pinned.get("id") != current.get("id"):
                selected_version = current
                loader = getattr(self.database, "file_versions_by_ids", None)
                if loader is not None:
                    records = loader(
                        self.texture_id, [pinned.get("id"), current.get("id")],
                    )
                    by_id = {str(item["id"]): item for item in records}
                    pinned = by_id.get(str(pinned.get("id")))
                    selected_version = by_id.get(str(current.get("id")))
                    if pinned is None or selected_version is None:
                        messagebox.showinfo(
                            "Comparison unavailable",
                            "A pinned or inspected version is no longer in the catalog.",
                            parent=self.window,
                        )
                        return
                    self._pinned_version = pinned
                if not selected_version.get("available") or not pinned.get("available"):
                    messagebox.showinfo(
                        "Comparison unavailable",
                        "Both the pinned and inspected local versions must be available.",
                        parent=self.window,
                    )
                    return
                TextureComparisonWindow(
                    self.window, pinned, selected_version, texture=self.texture,
                )
                return
        other = self.compare_picker.current()
        if selected < 0 or other < 0 or other >= len(self._compare_indices):
            messagebox.showinfo(
                "Comparison unavailable",
                "Comparison needs two available local versions.",
                parent=self.window,
            )
            return
        comparison_versions = (
            self.versions[selected], self.versions[self._compare_indices[other]],
        )
        if not all(version.get("available") for version in comparison_versions):
            messagebox.showinfo(
                "Comparison unavailable",
                "Both selected local versions must be available.",
                parent=self.window,
            )
            return
        TextureComparisonWindow(
            self.window, *comparison_versions,
            **({"texture": self.texture} if self.texture else {}),
        )


class TextureComparisonWindow:
    """Compare two local versions with synchronized view controls."""

    def __init__(
        self, parent: tk.Misc, original: dict[str, Any], replacement: dict[str, Any],
        *, texture: dict[str, Any] | None = None,
    ) -> None:
        self.window = tk.Toplevel(parent)
        self.window.title("Local version comparison")
        self.window.geometry("1100x720")
        self.window.minsize(680, 480)
        self.versions = (original, replacement)
        self.images: list[Image.Image | None] = [None, None]
        self.photos: list[ImageTk.PhotoImage | None] = [None, None]
        self.mode = tk.StringVar(value="Side by side")
        self.background = tk.StringVar(value="Checkerboard")
        self.opacity = tk.DoubleVar(value=50)
        self.opacity_text = tk.StringVar(value="Right: 50%")
        self.zoom_text = tk.StringVar(value="Zoom: —")
        self.scale = 1.0
        self.fit = True
        self._preserve_fit_on_layout_change = False
        self._fit_window_size: tuple[int, int] | None = None
        self.offset = [0.0, 0.0]
        self._closed = False
        self._load_generation = 0
        self._load_results: queue.Queue[tuple[int, Any]] = queue.Queue(maxsize=1)
        self._load_stop = threading.Event()
        self._load_lock = threading.Lock()
        self._load_poll_after_id: str | None = None
        self.window.bind("<Destroy>", self._on_destroy, add="+")
        toolbar = ttk.Frame(self.window, padding=8)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="Layout").grid(row=0, column=0, sticky="w")
        self.layout_picker = ttk.Combobox(
            toolbar, textvariable=self.mode, state="readonly", width=15,
            values=("Side by side", "Overlay"),
        )
        self.layout_picker.grid(row=0, column=1, padx=(5, 16), sticky="w")
        ttk.Label(toolbar, text="Background").grid(row=0, column=2, sticky="w")
        self.background_picker = ttk.Combobox(
            toolbar, textvariable=self.background, state="readonly", width=13,
            values=("Checkerboard", "Black", "White"),
        )
        self.background_picker.grid(row=0, column=3, padx=5, sticky="w")
        view_controls = ttk.Frame(toolbar)
        view_controls.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        for text, command in (
            ("Fit", self.fit_to_view), ("100%", self.actual_size),
            ("Zoom −", lambda: self._zoom(1 / 1.2)),
            ("Zoom +", lambda: self._zoom(1.2)),
        ):
            ttk.Button(view_controls, text=text, command=command).pack(side="left", padx=(0, 4))
        ttk.Label(view_controls, textvariable=self.zoom_text).pack(side="left", padx=(4, 0))
        blend_controls = ttk.Frame(toolbar)
        blend_controls.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        ttk.Label(blend_controls, textvariable=self.opacity_text).pack(side="left")
        self.opacity_scale = ttk.Scale(
            blend_controls, from_=0, to=100, variable=self.opacity,
            orient="horizontal", length=180,
        )
        self.opacity_scale.pack(side="left", padx=6)
        ttk.Label(blend_controls, text="Overlay blend (0% left, 100% right)").pack(side="left")
        _show_documentation(self.window, texture)
        evidence = ttk.LabelFrame(self.window, text="Compared local versions", padding=4)
        evidence.pack(fill="x", padx=8)
        self.evidence_frame = evidence
        evidence.columnconfigure(1, weight=3)
        evidence.columnconfigure(3, weight=2)
        self._evidence_vars = []
        self._evidence_rows = []
        self._evidence_compact = None
        for row, (side, version) in enumerate(zip(("Left", "Right"), self.versions)):
            name = tk.StringVar(master=self.window, value=_label(version))
            digest = tk.StringVar(master=self.window, value=version.get("file_sha256") or "unavailable")
            self._evidence_vars.extend((name, digest))
            classification = str(version.get("classification") or "version").capitalize()
            workflow = _recorded_workflow(version)
            side_label = f"{classification} · {side}"
            if workflow != "Workflow unspecified":
                side_label += f" · {workflow}"
            side_label_widget = ttk.Label(evidence, text=side_label)
            side_label_widget.grid(
                row=row, column=0, sticky="w", padx=(0, 5),
            )
            name_entry = ttk.Entry(evidence, state="readonly", textvariable=name)
            name_entry.grid(row=row, column=1, sticky="ew")
            digest_label = ttk.Label(evidence, text="SHA-256")
            digest_label.grid(row=row, column=2, padx=5)
            digest_entry = ttk.Entry(
                evidence, state="readonly", textvariable=digest,
            )
            digest_entry.grid(row=row, column=3, sticky="ew")
            self._evidence_rows.append(
                (side_label_widget, name_entry, digest_label, digest_entry),
            )
        evidence.bind("<Configure>", self._layout_evidence, add="+")
        self._traces = (
            (self.mode, self.mode.trace_add("write", lambda *_args: self._layout_changed())),
            (self.background, self.background.trace_add("write", lambda *_args: self._draw())),
            (self.opacity, self.opacity.trace_add("write", lambda *_args: self._opacity_changed())),
        )
        self.status = tk.StringVar(value="Loading local images…")
        self.canvases = []
        self.panel = ttk.Frame(self.window)
        self.labels = []
        for index, version in enumerate(self.versions):
            pane = ttk.Frame(self.panel)
            pane.pack(side="left", fill="both", expand=True)
            ttk.Label(
                pane,
                text="Left" if index == 0 else "Right",
            ).pack(fill="x")
            canvas = tk.Canvas(pane, background="#777777", highlightthickness=0, takefocus=1)
            canvas.pack(fill="both", expand=True)
            self._bind_canvas(canvas)
            self.canvases.append(canvas)
            self.labels.append(pane)
        self.status_label = ttk.Label(
            self.window, textvariable=self.status, anchor="w", padding=8,
        )
        self.status_label.pack(side="bottom", fill="x")
        self.help_label = ttk.Label(
            self.window, text="Canvas: +/− zoom · arrows pan · F fit · 0 100% · middle-drag pan",
            anchor="w", padding=(8, 0, 8, 4),
        )
        self.help_label.pack(side="bottom", fill="x")
        self.panel.pack(fill="both", expand=True)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self._load_thread = threading.Thread(
            target=TextureComparisonWindow._load,
            args=(self.versions, self._load_generation, self._load_results,
                  self._load_stop, self._load_lock),
            name="texture-comparison-decode", daemon=True,
        )
        self._load_thread.start()
        self._schedule_load_poll()

    def _layout_evidence(self, event: Any = None) -> None:
        width = event.width if event is not None else self.evidence_frame.winfo_width()
        compact = width < 900
        if compact == self._evidence_compact:
            return
        self._evidence_compact = compact
        for column in range(4):
            self.evidence_frame.columnconfigure(
                column, weight=0, minsize=0,
            )
        if compact:
            self.evidence_frame.columnconfigure(1, weight=1)
            for index, (side_label, name_entry, digest_label, digest_entry) in enumerate(
                self._evidence_rows,
            ):
                name_row = index * 2
                digest_row = name_row + 1
                side_label.grid(row=name_row, column=0)
                name_entry.grid(
                    row=name_row, column=1, columnspan=3, sticky="ew",
                )
                digest_label.grid(row=digest_row, column=0, sticky="w")
                digest_entry.grid(
                    row=digest_row, column=1, columnspan=3, sticky="ew",
                )
        else:
            self.evidence_frame.columnconfigure(1, weight=3)
            self.evidence_frame.columnconfigure(3, weight=2)
            for row, (side_label, name_entry, digest_label, digest_entry) in enumerate(
                self._evidence_rows,
            ):
                side_label.grid(row=row, column=0, columnspan=1)
                name_entry.grid(
                    row=row, column=1, columnspan=1, sticky="ew",
                )
                digest_label.grid(row=row, column=2, columnspan=1)
                digest_entry.grid(
                    row=row, column=3, columnspan=1, sticky="ew",
                )

    @staticmethod
    def _load(
        versions: tuple[dict[str, Any], dict[str, Any]], generation: int,
        results: queue.Queue, stop: threading.Event, lock: Any,
    ) -> None:
        decoded = []
        try:
            for item in versions:
                if stop.is_set():
                    break
                decoded.append(decode_local_image(item["local_path"]))
            result: tuple[Any, str] = (decoded, "")
        except Exception as caught:
            for image, _metadata in decoded:
                image.close()
            result = ([], str(caught))
        with lock:
            if not stop.is_set():
                results.put_nowait((generation, result))
                return
        for image, _metadata in result[0]:
            image.close()

    def _schedule_load_poll(self) -> None:
        if not self._closed and self._load_poll_after_id is None:
            self._load_poll_after_id = self.window.after(40, self._poll_load)

    def _poll_load(self) -> None:
        self._load_poll_after_id = None
        if self._closed:
            return
        try:
            generation, result = self._load_results.get_nowait()
        except queue.Empty:
            self._schedule_load_poll()
            return
        if generation != self._load_generation:
            for image, _metadata in result[0]:
                image.close()
            self._schedule_load_poll()
            return
        self._loaded(result[0], result[1])

    def _loaded(self, decoded: list[Any], error: str) -> None:
        if self._closed:
            return
        if error:
            for image, _metadata in decoded:
                image.close()
            self.status.set(f"Comparison unavailable: {error}")
            return
        self.images = [image for image, _metadata in decoded]
        self.status.set(
            f"Left: {self.images[0].width}×{self.images[0].height} · "
            f"Right: {self.images[1].width}×{self.images[1].height} · "
            f"RGBA fingerprints: {self.versions[0].get('decoded_pixel_hash') or 'unavailable'} / "
            f"{self.versions[1].get('decoded_pixel_hash') or 'unavailable'}"
        )
        self.fit_to_view()

    def _bind_canvas(self, canvas: tk.Canvas) -> None:
        canvas.bind("<Configure>", self._canvas_resized)
        canvas.bind("<Button-1>", lambda event: event.widget.focus_set())
        canvas.bind("<ButtonPress-2>", self._pan_start)
        canvas.bind("<B2-Motion>", self._pan_move)
        canvas.bind("<MouseWheel>", self._wheel_zoom)
        canvas.bind("<Button-4>", lambda _event: self._zoom(1.2))
        canvas.bind("<Button-5>", lambda _event: self._zoom(1 / 1.2))
        for key, factor in (("plus", 1.2), ("equal", 1.2), ("minus", 1 / 1.2)):
            canvas.bind(f"<KeyPress-{key}>", lambda _event, factor=factor: self._zoom(factor))
        canvas.bind("<KeyPress-f>", lambda _event: self.fit_to_view())
        canvas.bind("<KeyPress-0>", lambda _event: self.actual_size())
        for key, dx, dy in (("Left", -32, 0), ("Right", 32, 0), ("Up", 0, -32), ("Down", 0, 32)):
            canvas.bind(
                f"<KeyPress-{key}>",
                lambda _event, dx=dx, dy=dy: self._keyboard_pan(dx, dy),
            )

    def _layout_changed(self) -> None:
        self._preserve_fit_on_layout_change = True
        self._draw()
        if self.fit:
            self.window.after_idle(self._canvas_resized)

    def _opacity_changed(self) -> None:
        self.opacity_text.set(f"Right: {self.opacity.get():.0f}%")
        if self.mode.get() == "Overlay":
            self._draw()

    def _canvas_resized(self, _event: Any = None) -> None:
        if self._closed or any(image is None for image in self.images):
            return
        if self.fit:
            canvas = (getattr(self, "_overlay_canvas", None)
                      if self.mode.get() == "Overlay" else self.canvases[0])
            if canvas is None or canvas.winfo_width() <= 1 or canvas.winfo_height() <= 1:
                return
            window_size = (self.window.winfo_width(), self.window.winfo_height())
            window_resized = (
                self._fit_window_size is not None
                and window_size != self._fit_window_size
            )
            if self._fit_window_size is None or window_resized:
                self._fit_window_size = window_size
                self._preserve_fit_on_layout_change = False
            if not self._preserve_fit_on_layout_change:
                width = max(image.width for image in self.images)
                height = max(image.height for image in self.images)
                self.scale = min(max(1, canvas.winfo_width() - 24) / width,
                                 max(1, canvas.winfo_height() - 24) / height)
        self._draw()

    def fit_to_view(self) -> None:
        self.fit = True
        self._preserve_fit_on_layout_change = False
        self._fit_window_size = None
        self.offset = [0.0, 0.0]
        self._canvas_resized()

    def actual_size(self) -> None:
        self.fit = False
        self.scale = 1.0
        self.offset = [0.0, 0.0]
        self._draw()

    def _zoom(self, factor: float) -> None:
        if any(image is None for image in self.images):
            return
        self.fit = False
        self.scale = min(8.0, max(0.02, self.scale * factor))
        self._draw()

    def _keyboard_pan(self, dx: int, dy: int) -> None:
        if any(image is None for image in self.images):
            return
        self.fit = False
        self.offset[0] += dx
        self.offset[1] += dy
        self._draw()

    def _draw(self) -> None:
        if self._closed or any(image is None for image in self.images):
            return
        width = max(image.width for image in self.images)
        height = max(image.height for image in self.images)
        self.scale = min(self.scale, 4096 / width, 4096 / height,
                         (MAX_IMAGE_PIXELS / (width * height)) ** 0.5)
        self.zoom_text.set(f"Zoom: {self.scale * 100:.0f}%")
        overlay = self.mode.get() == "Overlay"
        for canvas in self.canvases:
            canvas.delete("all")
        if overlay:
            for pane in self.labels:
                pane.pack_forget()
            self.panel.pack_forget()
            holder = getattr(self, "_overlay_canvas", None)
            if holder is None:
                self._overlay_canvas = tk.Canvas(
                    self.window, background="#777777", highlightthickness=0, takefocus=1,
                )
                self._bind_canvas(self._overlay_canvas)
            self._overlay_canvas.pack(fill="both", expand=True)
            self._draw_overlay()
            return
        overlay_canvas = getattr(self, "_overlay_canvas", None)
        if overlay_canvas is not None:
            overlay_canvas.pack_forget()
        self.panel.pack(fill="both", expand=True)
        for pane in self.labels:
            pane.pack(side="left", fill="both", expand=True)
        for index, (canvas, source) in enumerate(zip(self.canvases, self.images)):
            self._draw_background(canvas)
            self._draw_on_canvas(canvas, source, index)

    def _draw_background(self, canvas: tk.Canvas) -> None:
        background = self.background.get()
        canvas.configure(background={
            "Black": "#000000", "White": "#ffffff", "Checkerboard": "#d0d0d0",
        }.get(background, "#d0d0d0"))
        if background != "Checkerboard":
            return
        width, height = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        size = max(16, (width + 99) // 100, (height + 99) // 100)
        for y in range(0, height, size):
            for x in range(0, width, size):
                if (x // size + y // size) % 2:
                    canvas.create_rectangle(
                        x, y, x + size, y + size, fill="#eeeeee", outline="",
                        tags=("background",),
                    )

    def _draw_on_canvas(self, canvas: tk.Canvas, source: Image.Image, slot: int) -> None:
        factor = self.scale
        width, height = max(1, round(source.width * factor)), max(1, round(source.height * factor))
        display = source.resize((width, height), Image.Resampling.LANCZOS)
        self.photos[slot] = ImageTk.PhotoImage(display, master=self.window)
        display.close()
        x = (canvas.winfo_width() - width) / 2 + self.offset[0]
        y = (canvas.winfo_height() - height) / 2 + self.offset[1]
        canvas.create_image(x, y, anchor="nw", image=self.photos[slot])

    def _draw_overlay(self) -> None:
        canvas = self._overlay_canvas
        left, right = self.images
        canvas_width, canvas_height = canvas.winfo_width(), canvas.winfo_height()
        if canvas_width <= 1 or canvas_height <= 1:
            return
        scale = self.scale
        if self.fit:
            width = max(left.width, right.width)
            height = max(left.height, right.height)
            scale = min(
                scale, max(1, canvas_width - 24) / width,
                max(1, canvas_height - 24) / height,
            )
        size = (
            max(1, round(max(left.width, right.width) * scale)),
            max(1, round(max(left.height, right.height) * scale)),
        )
        # Center both images in one common transparent frame; differing atlas layouts remain visible.
        layer1 = Image.new("RGBA", size, (0, 0, 0, 0))
        layer2 = Image.new("RGBA", size, (0, 0, 0, 0))
        for source, layer in ((left, layer1), (right, layer2)):
            resized = source.resize(
                (max(1, round(source.width * scale)),
                 max(1, round(source.height * scale))),
                Image.Resampling.LANCZOS,
            )
            layer.alpha_composite(
                resized, ((size[0] - resized.width) // 2, (size[1] - resized.height) // 2),
            )
            resized.close()
        blended = Image.blend(layer1, layer2, self.opacity.get() / 100)
        layer1.close()
        layer2.close()
        self.photos[0] = ImageTk.PhotoImage(blended, master=self.window)
        blended.close()
        canvas.delete("all")
        self._draw_background(canvas)
        canvas.create_image(
            (canvas_width - size[0]) / 2 + self.offset[0],
            (canvas_height - size[1]) / 2 + self.offset[1],
            anchor="nw", image=self.photos[0],
        )

    def _pan_start(self, event: Any) -> None:
        self._pan = (event.x, event.y, self.offset[0], self.offset[1])

    def _pan_move(self, event: Any) -> None:
        if hasattr(self, "_pan"):
            self.fit = False
            self.offset = [
                self._pan[2] + event.x - self._pan[0],
                self._pan[3] + event.y - self._pan[1],
            ]
            self._draw()

    def _wheel_zoom(self, event: Any) -> None:
        if event.delta:
            self._zoom(1.2 if event.delta > 0 else 1 / 1.2)

    def _on_destroy(self, event: Any) -> None:
        if event.widget is self.window:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for variable, trace in self._traces:
            variable.trace_remove("write", trace)
        self._traces = ()
        if self._load_poll_after_id is not None:
            try:
                self.window.after_cancel(self._load_poll_after_id)
            except tk.TclError:
                pass
            self._load_poll_after_id = None
        with self._load_lock:
            self._load_stop.set()
            while True:
                try:
                    _generation, (decoded, _error) = self._load_results.get_nowait()
                except queue.Empty:
                    break
                for image, _metadata in decoded:
                    image.close()
        worker = getattr(self, "_load_thread", None)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)
        for index, image in enumerate(self.images):
            if image is not None:
                image.close()
                self.images[index] = None
            self.photos[index] = None
        if self.window.winfo_exists():
            self.window.destroy()


class FileVersionReviewWindow:
    """Review and classify local versions without changing source files.

    Construct with ``(parent, database, texture_id)`` where database provides
    ``get_texture`` and paged local-version access as SQLiteCatalog does. The window
    remains usable with missing versions; comparison requires two available,
    distinct version records. Refresh reloads catalog evidence.
    """

    def __init__(
        self, parent: tk.Misc, database: Any, texture_id: str, *,
        classification_callback: Callable[..., None] | None = None,
        bulk_classification_callback: Callable[..., int] | None = None,
        suggestion_decision_callback: Callable[..., int] | None = None,
        suggestion_decision_async_callback: Callable[..., None] | None = None,
        bulk_review_async_callback: Callable[..., None] | None = None,
        page_size: int = 100,
    ) -> None:
        self.database = database
        self.texture_id = texture_id
        self.classification_callback = classification_callback
        self.bulk_classification_callback = bulk_classification_callback
        self.suggestion_decision_callback = suggestion_decision_callback
        self.suggestion_decision_async_callback = suggestion_decision_async_callback
        self.bulk_review_async_callback = bulk_review_async_callback
        self._all_selection: Any | None = None
        self.page_size = max(1, int(page_size))
        self._page_offset = 0
        self._page_total = 0
        self.window = tk.Toplevel(parent)
        self.window.title("Review local versions")
        self.window.geometry("1100x700")
        self.versions: dict[str, dict[str, Any]] = {}
        self._selected_version_ids: list[str] = []
        self._selected_versions: dict[str, dict[str, Any]] = {}
        self._updating_page = False
        self.status = tk.StringVar()
        self.identity = tk.StringVar()
        self._closed = False
        self._classification_pending = False
        self._classification_cancel_event: threading.Event | None = None
        self._classification_after_id: str | None = None
        self._classification_result_selection: tuple[str, ...] = ()
        self._classification_result_message: str | None = None
        self.comparisons: list[TextureComparisonWindow] = []

        container = ttk.Frame(self.window, padding=8)
        container.pack(fill="both", expand=True)
        documentation_section = CollapsibleSection(container, "Texture documentation")
        self.documentation_frame = documentation_section.content
        ttk.Label(container, textvariable=self.identity, wraplength=1050).pack(
            fill="x", pady=(0, 5),
        )
        ttk.Label(
            container,
            text="Select versions to review; select exactly two available versions to compare. "
                 "Selections stay across pages.",
            wraplength=1050,
        ).pack(fill="x")
        help_section = CollapsibleSection(container, "About evidence and bulk review")
        help_section.pack(fill="x")
        ttk.Label(
            help_section.content,
            text="Hashes, scan source and folder names are evidence, not proof. Files may "
                 "have changed since scanning. Reject suggestions clears suggested role and "
                 "workflow together, not confirmed metadata; reconsider restores unchanged "
                 "suggestions. Filtered or large Select all freezes evidence on disk; changing "
                 "filters or the selection clears it. Review files contain private paths, "
                 "require a writable catalog directory and are removed on completion, cancel "
                 "or close. Abandoned files with a recognized lease are cleaned on catalog "
                 "open; older files without a lease need manual removal when no review runs.",
            wraplength=1050,
        ).pack(fill="x")
        documentation_section.pack(fill="x")
        page_controls = ttk.Frame(container)
        page_controls.pack(fill="x", pady=(5, 0))
        navigation = ttk.Frame(page_controls)
        navigation.pack(fill="x")
        filters = ttk.Frame(page_controls)
        filters.pack(fill="x", pady=(4, 0))
        self.previous_page_button = ttk.Button(
            navigation, text="Previous", command=lambda: self._navigate_page(-1),
        )
        self.previous_page_button.pack(side="left")
        self.page_label = tk.StringVar(value="Page 1 of 1")
        ttk.Label(navigation, textvariable=self.page_label).pack(side="left", padx=8)
        self.next_page_button = ttk.Button(
            navigation, text="Next", command=lambda: self._navigate_page(1),
        )
        self.next_page_button.pack(side="left")
        self.select_all_button = ttk.Button(
            navigation, text="Select all versions", command=self.select_all_versions,
        )
        self.select_all_button.pack(side="right")
        self.role_filter = tk.StringVar()
        self.status_filter = tk.StringVar()
        self.filter_pickers = []
        for label, variable, choices in (
            ("Role filter", self.role_filter, ("", "unknown", "original", "replacement")),
            ("Review filter", self.status_filter, ("", "unverified", "suggested", "confirmed")),
        ):
            ttk.Label(filters, text=label).pack(side="left", padx=4)
            picker = ttk.Combobox(filters, textvariable=variable, values=choices,
                                  state="readonly", width=12)
            picker.pack(side="left")
            picker.bind("<<ComboboxSelected>>", self._filter_changed)
            self.filter_pickers.append(picker)
        self.clear_selection_button = ttk.Button(
            navigation, text="Clear selection", command=self.clear_selection,
        )
        self.clear_selection_button.pack(side="right", padx=4)
        self.selection_summary = tk.StringVar(value="No versions selected")
        ttk.Label(container, textvariable=self.selection_summary).pack(anchor="w", pady=(4, 0))
        table_frame = ttk.Frame(container)
        table_frame.pack(fill="both", expand=True, pady=6)
        self.table = ttk.Treeview(
            table_frame, columns=("role", "location", "workflow", "status", "preferred", "path"),
            show="headings", selectmode="extended", height=3,
        )
        for column, title, width in (
            ("role", "Role", 120), ("status", "Availability", 100),
            ("location", "Folder evidence", 150), ("preferred", "Preview", 85),
            ("workflow", "Recorded workflow", 170),
            ("path", "Local path", 600),
        ):
            self.table.heading(column, text=title)
            self.table.column(column, width=width, stretch=column == "path")
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        scrollbar.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", self._selection_changed)

        details_frame = ttk.Frame(container)
        details_frame.pack(fill="both", expand=True)
        self.details: list[tk.Text] = []
        for label in ("Left evidence", "Right evidence"):
            pane = ttk.LabelFrame(details_frame, text=label, padding=4)
            pane.pack(side="left", fill="both", expand=True, padx=3)
            text = tk.Text(pane, height=3, wrap="word", state="disabled")
            scrollbar = ttk.Scrollbar(pane, orient="vertical", command=text.yview)
            text.configure(yscrollcommand=scrollbar.set)
            scrollbar.pack(side="right", fill="y")
            text.pack(fill="both", expand=True)
            self.details.append(text)
        review = ttk.LabelFrame(container, text="Confirm classification for selected version(s)")
        review.pack(fill="x", pady=(5, 0))
        self.review_role = tk.StringVar(value="unknown")
        self.review_organization = tk.StringVar(value="unknown")
        self.review_location = tk.StringVar(value="unknown")
        self.review_confidence = tk.StringVar()
        self.review_provenance_source = tk.StringVar()
        self._review_role_trace = self.review_role.trace_add("write", self._review_role_changed)
        self.role_pickers = {}
        for label, variable, choices in (
            ("Role", self.review_role, ("unknown", "original", "replacement")),
            ("Dump organization", self.review_organization,
             ("unknown", "organized", "unorganized")),
            ("Replacement state", self.review_location,
             ("unknown", "active", "inactive", "backup", "work in progress")),
        ):
            ttk.Label(review, text=label).pack(side="left", padx=(5, 2))
            picker = ttk.Combobox(review, textvariable=variable, values=choices,
                                  state="readonly", width=16)
            picker.pack(side="left")
            self.role_pickers[label] = picker
        documentation = ttk.LabelFrame(container, text="Version documentation", padding=5)
        documentation.pack(fill="x", pady=(5, 0))
        ttk.Label(documentation, text="Evidence source").grid(
            row=0, column=0, sticky="w", padx=(0, 5),
        )
        self.provenance_entry = ttk.Entry(documentation, textvariable=self.review_provenance_source)
        self.provenance_entry.grid(
            row=0, column=1, sticky="ew",
        )
        ttk.Label(documentation, text="Confidence (%)").grid(
            row=0, column=2, sticky="w", padx=(8, 5),
        )
        self.confidence_entry = ttk.Entry(documentation, textvariable=self.review_confidence, width=8)
        self.confidence_entry.grid(
            row=0, column=3, sticky="w",
        )
        ttk.Label(documentation, text="Version notes").grid(
            row=1, column=0, sticky="nw", padx=(0, 5), pady=(4, 0),
        )
        self.review_notes = tk.Text(documentation, height=2, wrap="word")
        self.review_notes.grid(row=1, column=1, columnspan=3, sticky="ew", pady=(4, 0))
        notes_scroll = ttk.Scrollbar(documentation, orient="vertical", command=self.review_notes.yview)
        notes_scroll.grid(row=1, column=4, sticky="ns", pady=(4, 0))
        self.review_notes.configure(yscrollcommand=notes_scroll.set)
        documentation.columnconfigure(1, weight=1)
        actions = ttk.Frame(container)
        actions.pack(fill="x", pady=(6, 0), before=table_frame)
        ttk.Button(actions, text="Refresh", command=self.refresh).pack(side="left")
        self.confirm_button = ttk.Button(
            actions, text="Confirm classification", command=self.confirm_classification,
        )
        self.confirm_button.pack(side="left", padx=4)
        self.reject_button = ttk.Button(
            actions, text="Reject suggestions", command=lambda: self.decide_suggestions("reject"),
        )
        self.reject_button.pack(side="left", padx=4)
        self.reconsider_button = ttk.Button(
            actions, text="Reconsider rejections", command=lambda: self.decide_suggestions("reconsider"),
        )
        self.reconsider_button.pack(side="left")
        self.cancel_classification_button = ttk.Button(
            actions, text="Cancel review", command=self.cancel_classification,
            state="disabled",
        )
        self.cancel_classification_button.pack(side="left", padx=4)
        self.compare_button = ttk.Button(actions, text="Compare selected", command=self.compare)
        self.compare_button.pack(side="right")
        ttk.Label(container, textvariable=self.status, wraplength=1050).pack(
            fill="x", before=table_frame,
        )
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh()

    def refresh(self) -> None:
        try:
            texture = self.database.get_texture(self.texture_id)
            selected = self._selected_ids()
            if texture:
                requested_offset = self._page_offset
                versions, count = self._page(
                    self._page_offset, self.page_size,
                )
                page_count = max(1, (count + self.page_size - 1) // self.page_size)
                self._page_offset = min(
                    requested_offset, (page_count - 1) * self.page_size,
                )
                if self._page_offset != requested_offset:
                    versions, count = self._page(self._page_offset, self.page_size)
                selected_loader = getattr(self.database, "file_versions_by_ids", None)
                if selected and selected_loader is not None:
                    selected_versions = selected_loader(self.texture_id, selected)
                    selected_ids = {str(item["id"]) for item in selected_versions}
                    self._selected_versions.update(
                        {str(item["id"]): item for item in selected_versions}
                    )
                    for item_id in set(selected) - selected_ids:
                        self._selected_versions.pop(item_id, None)
                    self._selected_version_ids = [
                        item_id for item_id in self._selected_version_ids
                        if item_id in selected_ids
                    ]
                    selected = list(self._selected_version_ids)
            else:
                versions, count = [], 0
        except (sqlite3.Error, OSError, ValueError) as error:
            self.status.set(f"Could not load catalog evidence: {error}")
            return
        self._page_total = count
        self._update_page_controls()
        self.identity.set(
            f"Texture ID: {self.texture_id} · Game: {(texture or {}).get('game') or 'unknown'} · "
            f"Serial: {(texture or {}).get('game_serial') or 'unknown'} · "
            f"CRC: {(texture or {}).get('executable_crc') or 'unknown'} · "
            f"Region: {(texture or {}).get('region') or 'unknown'} · "
            f"Revision: {(texture or {}).get('revision') or 'unknown'} · "
            f"PCSX2 target: {(texture or {}).get('pcsx2_identifier') or 'unknown'} · "
            f"Filename: {(texture or {}).get('file_name') or 'unknown'}"
        )
        for child in self.documentation_frame.winfo_children():
            child.destroy()
        _show_documentation(self.documentation_frame, texture)
        self._updating_page = True
        self.table.delete(*self.table.get_children())
        self.versions = {str(item["id"]): item for item in versions}
        for item_id, item in self.versions.items():
            if item_id in self._selected_versions:
                self._selected_versions[item_id] = item
            self.table.insert("", "end", iid=item_id, values=(
                item.get("classification") or "unknown",
                _folder_location_evidence(item["local_path"], item.get("source_kind")),
                _recorded_workflow(item) + (
                    " · Rejected suggestion" if item.get("rejections") else ""
                ),
                "Available" if item.get("available") else "Unavailable",
                "Preferred" if item.get("is_preferred") else "",
                item.get("local_path") or "",
            ))
        retained = (
            self._all_selection.visible_ids(self.versions)
            if self._all_selection is not None else
            [item_id for item_id in selected if item_id in self.versions]
        )
        if retained:
            self.table.selection_set(*retained)
        self._updating_page = False
        self._selection_changed()
        if not texture:
            self.status.set("Texture not found in the catalog.")
        elif not count:
            self.status.set("No local versions are linked to this texture.")
        elif not selected:
            self.status.set("Select versions to review; comparison requires exactly two records.")

    def _page(self, offset: int, limit: int) -> tuple[list[dict[str, Any]], int]:
        page_loader = getattr(self.database, "file_versions_page", None)
        if page_loader is not None:
            return page_loader(
                self.texture_id, limit=limit, offset=offset,
                classification=self.role_filter.get(), review_status=self.status_filter.get(),
            )
        versions = self.database.file_versions(self.texture_id)
        return versions[offset:offset + limit], len(versions)

    def _update_page_controls(self) -> None:
        page_count = max(1, (self._page_total + self.page_size - 1) // self.page_size)
        current_page = self._page_offset // self.page_size + 1
        self.page_label.set(
            f"Page {current_page} of {page_count} · {self._page_total:,} versions"
        )
        self.previous_page_button.configure(
            state="normal" if self._page_offset > 0 and not self._classification_pending else "disabled",
        )
        self.next_page_button.configure(
            state="normal" if current_page < page_count and not self._classification_pending else "disabled",
        )
        self.select_all_button.configure(
            text=f"Select all {self._page_total:,} versions",
            state="disabled" if self._classification_pending else "normal",
        )

    def _navigate_page(self, direction: int) -> None:
        if self._classification_pending:
            return
        page_count = max(1, (self._page_total + self.page_size - 1) // self.page_size)
        page = self._page_offset // self.page_size + 1
        target = min(page_count, max(1, page + direction))
        if target == page:
            return
        self._page_offset = (target - 1) * self.page_size
        self.refresh()

    def select_all_versions(self) -> None:
        if self._classification_pending:
            self.status.set("Wait for the current local-version review.")
            return
        if self._page_total > 10_000 or self.role_filter.get() or self.status_filter.get():
            self._capture_all_selection()
            return
        try:
            for offset in range(0, self._page_total, self.page_size):
                page, _count = self._page(offset, self.page_size)
                for version in page:
                    item_id = str(version["id"])
                    if item_id not in self._selected_version_ids:
                        self._selected_version_ids.append(item_id)
                    self._selected_versions[item_id] = version
        except (sqlite3.Error, OSError, ValueError) as error:
            self.status.set(f"Could not select all local versions: {error}")
            return
        self._updating_page = True
        visible_selection = [
            item_id for item_id in self.table.get_children()
            if item_id in self._selected_version_ids
        ]
        self.table.selection_set(*visible_selection)
        self._updating_page = False
        self._selection_changed()
        self.status.set(
            f"All {len(self._selected_version_ids):,} local version(s) selected explicitly."
        )

    def _filter_changed(self, _event: Any = None) -> None:
        if self._classification_pending:
            self.cancel_classification()
            return
        self.clear_selection()
        self._page_offset = 0
        self.refresh()

    def clear_selection(self) -> None:
        if self._classification_pending:
            self.status.set("Cancel the current review before clearing its selection.")
            return
        if self._all_selection is not None:
            self._all_selection.close()
            self._all_selection = None
        self._selected_version_ids.clear()
        self._selected_versions.clear()
        self.table.selection_remove(*self.table.selection())
        self._selection_changed()

    def _capture_all_selection(self) -> None:
        from database import SQLiteCatalog
        if self.database.filename == ":memory:":
            self.status.set("Large Select all requires a file-backed catalog.")
            return
        self.clear_selection()
        cancel = threading.Event()
        results: queue.Queue = queue.Queue(maxsize=1)
        filename, texture_id = self.database.filename, self.texture_id
        filters = dict(classification=self.role_filter.get(), review_status=self.status_filter.get())
        self._classification_pending = True
        self._classification_cancel_event = cancel
        self.cancel_classification_button.configure(state="normal")
        self._sync_review_controls()
        self.status.set(f"Freezing evidence for {self._page_total:,} filtered versions…")
        self._update_page_controls()

        def capture() -> None:
            selection = None
            try:
                with SQLiteCatalog(filename) as reader:
                    selection = reader.capture_file_version_selection(
                        texture_id, cancel_event=cancel, **filters,
                    )
                if cancel.is_set():
                    selection.close()
                    selection = None
                    raise ValueError("Local-version selection was cancelled.")
                results.put((selection, None))
            except Exception as error:
                if selection is not None:
                    selection.close()
                results.put((None, str(error)))

        def finish() -> None:
            self._classification_after_id = None
            try:
                selection, error = results.get_nowait()
            except queue.Empty:
                if not self._closed:
                    self._classification_after_id = self.window.after(35, finish)
                return
            self._classification_pending = False
            self._classification_cancel_event = None
            if self._closed or cancel.is_set():
                if selection is not None:
                    selection.close()
                if not self._closed:
                    self.cancel_classification_button.configure(state="disabled")
                    self._update_page_controls()
                    self._sync_review_controls()
                    self.status.set("Local-version selection was cancelled.")
                return
            self.cancel_classification_button.configure(state="disabled")
            self._update_page_controls()
            self._sync_review_controls()
            if error:
                self.status.set(f"Could not select local versions: {error}")
                return
            self._all_selection = selection
            self._updating_page = True
            self.table.selection_set(*self.table.get_children())
            self._updating_page = False
            self._selection_changed()

        worker = threading.Thread(target=capture, name="local-version-selection", daemon=True)
        self._selection_capture_results = results
        self._selection_capture_thread = worker
        worker.start()
        self._classification_after_id = self.window.after(35, finish)

    def _selected_ids(self) -> list[str]:
        if self._all_selection is not None:
            return []
        if not self._updating_page:
            visible = set(self.table.get_children())
            selected = set(self.table.selection())
            self._selected_version_ids = [
                item_id for item_id in self._selected_version_ids if item_id not in visible
            ]
            for item_id in self.table.get_children():
                if item_id in selected:
                    if item_id not in self._selected_version_ids:
                        self._selected_version_ids.append(item_id)
                    if item_id in self.versions:
                        self._selected_versions[item_id] = self.versions[item_id]
                else:
                    self._selected_versions.pop(item_id, None)
        return list(self._selected_version_ids)

    def _review_role_changed(self, *_args: Any) -> None:
        if self.review_role.get() != "original":
            self.review_organization.set("unknown")
        if self.review_role.get() != "replacement":
            self.review_location.set("unknown")
        if hasattr(self, "confirm_button"):
            self._sync_review_controls()

    def _sync_review_controls(self) -> None:
        count = (self._all_selection.count if self._all_selection is not None
                 else len(self._selected_version_ids))
        busy = self._classification_pending
        self.selection_summary.set(
            f"{count:,} version{'s' if count != 1 else ''} selected"
            + (" · frozen filtered selection" if self._all_selection is not None else "")
            + (" · individual notes and evidence are retained" if count > 1 else "")
        )
        for button in (self.confirm_button, self.reject_button, self.reconsider_button,
                       self.clear_selection_button):
            button.configure(state="normal" if count and not busy else "disabled")
        self.compare_button.configure(
            state="normal" if count == 2 and self._all_selection is None and not busy
            and all(self._selected_versions[item].get("available")
                    for item in self._selected_version_ids) else "disabled",
        )
        self.table.state(["disabled"] if busy else ["!disabled"])
        for picker in self.filter_pickers:
            picker.configure(state="disabled" if busy else "readonly")
        for name, picker in self.role_pickers.items():
            relevant = (name == "Role" or
                        name == "Dump organization" and self.review_role.get() == "original" or
                        name == "Replacement state" and self.review_role.get() == "replacement")
            picker.configure(state="readonly" if count and not busy and relevant else "disabled")
        state = "normal" if count == 1 and self._all_selection is None and not busy else "disabled"
        self.provenance_entry.configure(state=state)
        self.confidence_entry.configure(state=state)
        self.review_notes.configure(state=state)

    def _selection_changed(self, _event: Any = None) -> None:
        if self._all_selection is not None:
            if _event is not None and not self._updating_page and set(self.table.selection()) != set(
                self._all_selection.visible_ids(self.table.get_children())
            ):
                if self._classification_pending:
                    return
                self._all_selection.close()
                self._all_selection = None
            else:
                self._sync_review_controls()
                self.review_provenance_source.set("")
                self.review_confidence.set("")
                self.review_notes.configure(state="normal")
                self.review_notes.delete("1.0", "end")
                self.review_notes.configure(state="disabled")
                for widget in self.details:
                    widget.configure(state="normal")
                    widget.delete("1.0", "end")
                    widget.configure(state="disabled")
                self.status.set(
                    f"All {self._all_selection.count:,} filtered versions selected (frozen evidence). "
                    "Bulk review retains individual notes; clear selection to compare."
                )
                return
        selected = self._selected_ids()
        self._sync_review_controls()
        preserve_status = (
            tuple(selected) == self._classification_result_selection
            and self._classification_result_message is not None
        )
        if not preserve_status:
            self._classification_result_message = None
        if selected:
            version = self._selected_versions[selected[0]]
            self.review_role.set(version.get("classification") or "unknown")
            self.review_organization.set(version.get("dump_organization") or "unknown")
            self.review_location.set(version.get("replacement_location") or "unknown")
            confidence = version.get("confidence") if len(selected) == 1 else None
            self.review_confidence.set(
                "" if confidence is None else f"{confidence * 100:g}"
            )
            self.review_provenance_source.set(
                str(version.get("provenance", {}).get("source", "")) if len(selected) == 1 else ""
            )
            self.review_notes.configure(state="normal")
            self.review_notes.delete("1.0", "end")
            if len(selected) == 1:
                self.review_notes.insert("1.0", version.get("notes", ""))
            self._sync_review_controls()
        else:
            self.review_confidence.set("")
            self.review_provenance_source.set("")
            self.review_notes.configure(state="normal")
            self.review_notes.delete("1.0", "end")
            self.review_notes.configure(state="disabled")
        for index, widget in enumerate(self.details):
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            if index < len(selected):
                widget.insert("1.0", self._evidence(self._selected_versions[selected[index]]))
            widget.configure(state="disabled")
        if preserve_status:
            self.status.set(self._classification_result_message)
        elif len(selected) > 500:
            self.status.set(
                f"{len(selected):,} versions selected. Confirmation uses bounded, "
                "transactional batches; comparison requires exactly two."
            )
        elif len(selected) > 2:
            self.status.set("Comparison requires exactly two records.")
        elif len(selected) == 1:
            self.status.set(
                "One version selected. Review its classification or select multiple "
                "versions for a shared role/workflow decision."
            )
        elif selected:
            self.status.set(
                f"{len(selected):,} versions selected. Shared role/workflow fields "
                "apply to all; comparison requires exactly two."
            )
        else:
            self.status.set(
                "Select versions to review; comparison requires exactly two records."
            )

    @staticmethod
    def _evidence(version: dict[str, Any]) -> str:
        def value(key: str) -> Any:
            result = version.get(key)
            return result if result is not None and result != "" else "unknown"

        alpha = version.get("alpha")
        alpha_text = "unknown" if alpha is None else ("yes" if alpha else "no")
        return "\n".join((
            f"Version ID: {value('id')}",
            f"Role: {value('classification')} · Scan source evidence: {value('source_kind')}",
            f"Role review: {value('classification_status')} · "
            f"Workflow review: {value('workflow_status')} · "
            f"Dump organization: {value('dump_organization')} · "
            f"Replacement state: {value('replacement_location')}",
            f"Rejected suggestions: {version.get('rejections') or 'none'}",
            "Folder evidence: "
            + _folder_location_evidence(
                str(version.get("local_path") or ""), version.get("source_kind"),
            ),
            f"Availability: {'available' if version.get('available') else 'unavailable'}"
            f" · Preferred preview: {'yes' if version.get('is_preferred') else 'no'}",
            f"Local path: {value('local_path')}",
            f"Format: {value('image_format')} · Dimensions: {value('width')} × {value('height')}",
            f"Alpha: {alpha_text} · Transparency: {value('transparency_json')}",
            f"File SHA-256: {value('file_sha256')}",
            f"RGBA fingerprint: {value('decoded_pixel_hash')}",
            f"RGB hash: {value('rgb_hash')}",
            f"Alpha hash: {value('alpha_hash')}",
            f"Perceptual hash: {value('perceptual_hash')}",
            f"Confidence: {value('confidence')} · Provenance: "
            f"{value('provenance')}",
            f"Version notes: {value('notes')}",
        ))

    def confirm_classification(self) -> None:
        if self._classification_pending:
            self.status.set("A classification review is already in progress.")
            return
        if self._all_selection is not None:
            self._apply_all_selection("confirm", {
                "classification": self.review_role.get(),
                "dump_organization": self.review_organization.get(),
                "replacement_location": self.review_location.get(),
            })
            return
        selected = self._selected_ids()
        if not selected:
            self.status.set("Select one or more versions to confirm their classification.")
            return
        values: dict[str, Any] = {
            "classification": self.review_role.get(),
            "dump_organization": self.review_organization.get(),
            "replacement_location": self.review_location.get(),
        }
        if len(selected) == 1:
            version_id = selected[0]
            expected = self._selected_versions[version_id]
            notes = self.review_notes.get("1.0", "end-1c")
            if len(notes) > 5000:
                self.status.set("Version notes must be at most 5000 characters.")
                return
            confidence_text = self.review_confidence.get().strip()
            try:
                confidence = None if not confidence_text else float(confidence_text) / 100
            except ValueError:
                self.status.set("Confidence must be a number from 0 to 100.")
                return
            if confidence is not None and (
                not math.isfinite(confidence) or not 0 <= confidence <= 1
            ):
                self.status.set("Confidence must be a number from 0 to 100.")
                return
            provenance = dict(expected.get("provenance") or {})
            source = self.review_provenance_source.get().strip()
            if source:
                provenance["source"] = source
            else:
                provenance.pop("source", None)
            values.update(notes=notes, confidence=confidence, provenance=provenance)
        items = [
            {
                "version_id": version_id,
                "expected": dict(self._selected_versions[version_id]),
                **values,
            }
            for version_id in selected
        ]
        self._verify_and_apply_classification(selected, items, values, None)

    def decide_suggestions(self, decision: str) -> None:
        if self._classification_pending:
            self.status.set("A classification review is already in progress.")
            return
        if self._all_selection is not None:
            self._apply_all_selection(decision, {})
            return
        selected = self._selected_ids()
        if not selected:
            self.status.set("Select one or more local versions.")
            return
        items = [
            {
                "version_id": version_id,
                "expected": dict(self._selected_versions[version_id]),
            }
            for version_id in selected
        ]
        self._verify_and_apply_classification(selected, items, {}, decision)

    def _apply_all_selection(self, decision: str, values: dict[str, Any]) -> None:
        if self.bulk_review_async_callback is None:
            self.status.set("Large filtered review requires the application's transactional worker.")
            return
        selection = self._all_selection
        selection.values = values
        cancel = threading.Event()
        self._classification_pending = True
        self._classification_cancel_event = cancel
        self.cancel_classification_button.configure(state="normal")
        self._sync_review_controls()
        self._update_page_controls()
        self.status.set(f"Verifying and applying {decision} to {selection.count:,} versions…")

        def complete(error: Exception | None = None) -> None:
            self._classification_pending = False
            self._classification_cancel_event = None
            selection.close()
            self._all_selection = None
            if self._closed:
                return
            self.cancel_classification_button.configure(state="disabled")
            self._sync_review_controls()
            self.refresh()
            self._classification_result_selection = tuple(self._selected_ids())
            self._classification_result_message = (
                f"Could not {decision}: {error}" if error else
                f"Completed {decision} for {selection.count:,} local versions."
            )
            self._selection_changed()

        try:
            self.bulk_review_async_callback(
                self.texture_id, selection, decision, cancel_event=cancel, on_done=complete,
            )
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as error:
            complete(error)

    def _verify_and_apply_classification(
        self, selected: list[str], items: list[dict[str, Any]],
        values: dict[str, Any], decision: str | None,
    ) -> None:
        results: queue.Queue = queue.Queue(maxsize=1)
        verify_version = self.database.verify_file_version_for_classification
        cancel_event = threading.Event()
        self._classification_pending = True
        self._classification_result_message = None
        self._classification_cancel_event = cancel_event
        self.cancel_classification_button.configure(state="normal")
        self._sync_review_controls()
        self._update_page_controls()
        self.status.set(
            f"Checking local evidence for {len(items):,} version(s) before review…"
        )
        action_name = {
            "reject": "reject suggestions",
            "reconsider": "reconsider rejections",
        }.get(decision, "confirm classification")

        def verify() -> None:
            try:
                for item in items:
                    if cancel_event.is_set():
                        raise ValueError("Local-version review was cancelled.")
                    item["verified_signature"] = verify_version(item["expected"])
                results.put((items, None))
            except (OSError, ValueError) as error:
                results.put((None, str(error)))

        def complete(error: Exception | str | None = None) -> None:
            if self._closed:
                return
            self._classification_pending = False
            self._classification_cancel_event = None
            self.cancel_classification_button.configure(state="disabled")
            self._sync_review_controls()
            self._update_page_controls()
            if error is not None:
                text = str(error)
                self.status.set(
                    text if "cancelled" in text.casefold()
                    else f"Could not {action_name}: {text}"
                )
                return
            self.refresh()
            self._classification_result_selection = tuple(selected)
            action = {"reject": "Suggestions rejected", "reconsider": "Rejections reconsidered"}.get(
                decision, "Classification confirmed",
            )
            self._classification_result_message = f"{action} for {len(selected):,} local version(s)."
            self._selection_changed()

        def finish() -> None:
            self._classification_after_id = None
            if self._closed:
                return
            try:
                signature, error = results.get_nowait()
            except queue.Empty:
                self._classification_after_id = self.window.after(50, finish)
                return
            if cancel_event.is_set() and error is None:
                complete("Local-version review was cancelled.")
                return
            if error is not None:
                complete(error)
                return
            try:
                if decision is not None and self.suggestion_decision_async_callback:
                    self.status.set(f"Applying decision to {len(items):,} version(s)…")
                    self.suggestion_decision_async_callback(
                        self.texture_id, items, decision,
                        cancel_event=cancel_event, on_done=complete,
                    )
                    return
                if decision is not None:
                    apply = (self.suggestion_decision_callback
                             or self.database.decide_file_version_suggestions)
                    apply(self.texture_id, items, decision, cancel_event=cancel_event)
                elif len(selected) == 1:
                    item = items[0]
                    apply = (
                        self.classification_callback
                        or self.database.set_file_version_classification
                    )
                    apply(
                        self.texture_id, item["version_id"],
                        expected=item["expected"],
                        verified_signature=item["verified_signature"], **values,
                    )
                else:
                    apply = (
                        self.bulk_classification_callback
                        or self.database.set_file_version_classifications
                    )
                    apply(self.texture_id, items)
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as error:
                complete(error)
                return
            complete()

        threading.Thread(target=verify, daemon=True).start()
        self._classification_after_id = self.window.after(50, finish)

    def cancel_classification(self) -> None:
        if self._classification_cancel_event is not None:
            self._classification_cancel_event.set()
            self.status.set("Cancelling local-version verification…")

    def compare(self) -> None:
        selected = self._selected_ids()
        if len(selected) != 2:
            self.status.set("Select exactly two records.")
            return
        try:
            texture = self.database.get_texture(self.texture_id)
            current = {
                str(item["id"]): item
                for item in self.database.file_versions_by_ids(self.texture_id, selected)
            }
        except (sqlite3.Error, OSError, ValueError) as error:
            self.status.set(f"Could not reload catalog evidence: {error}")
            return
        if not texture or any(item_id not in current for item_id in selected):
            self.status.set("Comparison unavailable: a selected version was removed.")
            return
        if any(not current[item_id].get("available") for item_id in selected):
            self.status.set("Comparison unavailable: a selected version is missing or unavailable.")
            return
        self.comparisons = [item for item in self.comparisons if not item._closed]
        self.comparisons.append(
            TextureComparisonWindow(
                self.window, current[selected[0]], current[selected[1]], texture=texture,
            )
        )

    def _on_destroy(self, event: Any) -> None:
        if event.widget is not self.window:
            return
        self._closed = True
        self._release_all_selection()
        if self._classification_cancel_event is not None:
            self._classification_cancel_event.set()
        if self._classification_after_id is not None:
            try:
                self.window.after_cancel(self._classification_after_id)
            except tk.TclError:
                pass
            self._classification_after_id = None
        try:
            self.review_role.trace_remove("write", self._review_role_trace)
        except tk.TclError:
            pass

    def close(self) -> None:
        self._closed = True
        if self._classification_cancel_event is not None:
            self._classification_cancel_event.set()
        for comparison in self.comparisons:
            if not comparison._closed:
                comparison.close()
        self.comparisons.clear()
        self.window.destroy()

    def _release_all_selection(self) -> None:
        if self._all_selection is not None and not self._classification_pending:
            self._all_selection.close()
            self._all_selection = None
        worker = getattr(self, "_selection_capture_thread", None)
        results = getattr(self, "_selection_capture_results", None)
        if worker is not None and results is not None:
            def cleanup() -> None:
                worker.join()
                try:
                    selection, _error = results.get_nowait()
                except queue.Empty:
                    return
                if selection is not None:
                    selection.close()
            threading.Thread(target=cleanup, name="local-version-selection-cleanup", daemon=True).start()


class AtlasAnnotationWindow:
    """Rectangular, version-aware atlas documentation workspace."""

    def __init__(
        self,
        parent: tk.Misc,
        database: Any,
        texture_id: str,
        version: dict[str, Any],
        *,
        on_change: Any = None,
        highlight_region_id: str | None = None,
        on_navigate_region: Any = None,
    ) -> None:
        self.parent = parent
        self.database = database
        self.texture_id = texture_id
        self.version = version
        self.on_change = on_change
        self.highlight_region_id = highlight_region_id
        self.on_navigate_region = on_navigate_region
        self.window = tk.Toplevel(parent)
        self.window.title("Atlas regions")
        self.window.geometry(
            f"{min(1120, max(800, self.window.winfo_screenwidth() - 80))}x"
            f"{min(760, max(560, self.window.winfo_screenheight() - 100))}"
        )
        self.window.minsize(800, 560)
        self.image: Image.Image | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self.scale = 1.0
        self.origin_x = 0.0
        self.origin_y = 0.0
        self.regions: dict[str, dict[str, Any]] = {}
        self._closed = False
        self._load_results: queue.Queue[tuple[Any, str]] = queue.Queue(maxsize=1)
        self._drawing = False
        self._drag: tuple[float, float] | None = None
        self._drag_region: str | None = None
        self._drag_kind = ""
        self._selected_region: str | None = None
        self.status = tk.StringVar(value="Loading local reference image…")
        self.name = tk.StringVar()
        self.usage = tk.StringVar()
        self.tags = tk.StringVar()
        self.confirmation = tk.StringVar(value="unverified")
        self.visible = tk.BooleanVar(value=True)
        self.category_ids: dict[str, str] = {}
        self.entity_ids: dict[str, str] = {}
        self._build()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self._load_thread = threading.Thread(
            target=self._load_reference, name="atlas-reference-decode", daemon=True,
        )
        self._load_thread.start()
        self.window.after(40, self._poll_reference)

    def _build(self) -> None:
        toolbar = ttk.Frame(self.window, padding=8)
        toolbar.pack(fill="x")
        action_rows = ttk.Frame(toolbar)
        action_rows.pack(fill="x")
        actions = (
            ("Draw region", self.start_drawing),
            ("Delete region", self.delete_selected),
            ("Confirm selected layout", self.confirm_layout),
            ("Fingerprint selected", self.fingerprint_selected),
            ("Search image area", self.search_image_area),
        )
        for index, (text, command) in enumerate(actions):
            ttk.Button(action_rows, text=text, command=command).grid(
                row=index // 3, column=index % 3, sticky="w",
                padx=(0, 5), pady=(0, 4),
            )
        action_rows.columnconfigure(2, weight=1)
        reference_label = ttk.Label(
            action_rows,
            text=f"{self.version.get('classification', 'unknown').capitalize()} reference · "
                 f"{self.version.get('width') or '?'}×{self.version.get('height') or '?'}",
        )
        reference_label.grid(row=1, column=2, sticky="e")
        body = ttk.Panedwindow(self.window, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        canvas_frame = ttk.Frame(body)
        self.canvas = tk.Canvas(canvas_frame, background="#262626", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _event: self._draw())
        self.canvas.bind("<ButtonPress-1>", self._mouse_down)
        self.canvas.bind("<B1-Motion>", self._mouse_move)
        self.canvas.bind("<ButtonRelease-1>", self._mouse_up)
        body.add(canvas_frame, weight=3)
        panel_frame = ttk.Frame(body)
        panel_frame.columnconfigure(0, weight=1)
        panel_frame.rowconfigure(0, weight=1)
        body.add(panel_frame, weight=1)
        self.panel_canvas = tk.Canvas(
            panel_frame, highlightthickness=0, takefocus=True, borderwidth=0,
        )
        self.panel_canvas.grid(row=0, column=0, sticky="nsew")
        panel_scroll = ttk.Scrollbar(
            panel_frame, orient="vertical", command=self.panel_canvas.yview,
        )
        panel_scroll.grid(row=0, column=1, sticky="ns")
        self.panel_canvas.configure(yscrollcommand=panel_scroll.set)
        panel = ttk.Frame(self.panel_canvas, padding=(10, 0, 2, 0))
        panel_window = self.panel_canvas.create_window(
            (0, 0), window=panel, anchor="nw",
        )

        def update_panel_scrollregion(_event: Any = None) -> None:
            self.panel_canvas.configure(scrollregion=self.panel_canvas.bbox("all"))

        def resize_panel(event: Any) -> None:
            self.panel_canvas.itemconfigure(panel_window, width=event.width)

        def scroll_panel(event: Any) -> str:
            if not (
                self.panel_canvas.winfo_rootx() <= event.x_root
                < self.panel_canvas.winfo_rootx() + self.panel_canvas.winfo_width()
                and self.panel_canvas.winfo_rooty() <= event.y_root
                < self.panel_canvas.winfo_rooty() + self.panel_canvas.winfo_height()
            ):
                return "break"
            if getattr(event, "num", None) == 4:
                amount = -1
            elif getattr(event, "num", None) == 5:
                amount = 1
            else:
                amount = -1 if event.delta > 0 else 1
            self.panel_canvas.yview_scroll(amount, "units")
            return "break"

        panel.bind("<Configure>", update_panel_scrollregion, add="+")
        self.panel_canvas.bind("<Configure>", resize_panel, add="+")
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.window.bind(sequence, scroll_panel, add="+")
        for sequence, amount in (("<Up>", -1), ("<Down>", 1),
                                 ("<Prior>", -5), ("<Next>", 5)):
            self.panel_canvas.bind(
                sequence,
                lambda _event, delta=amount: (
                    self.panel_canvas.yview_scroll(delta, "units"), "break",
                )[1],
            )
        ttk.Label(panel, text="Regions", font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
        region_frame = ttk.Frame(panel)
        region_frame.pack(fill="x", pady=(4, 8))
        region_frame.columnconfigure(0, weight=1)
        self.region_list = tk.Listbox(region_frame, height=6, exportselection=False)
        self.region_list.grid(row=0, column=0, sticky="ew")
        region_scroll = ttk.Scrollbar(
            region_frame, orient="vertical", command=self.region_list.yview,
        )
        region_scroll.grid(row=0, column=1, sticky="ns")
        self.region_list.configure(yscrollcommand=region_scroll.set)
        self.region_list.bind("<<ListboxSelect>>", self._region_selected)
        ttk.Label(panel, text="Name").pack(anchor="w")
        ttk.Entry(panel, textvariable=self.name).pack(fill="x")
        ttk.Label(panel, text="Description").pack(anchor="w", pady=(6, 0))
        self.description = tk.Text(panel, height=4, wrap="word")
        self.description.pack(fill="x")
        ttk.Label(panel, text="Usage context").pack(anchor="w", pady=(6, 0))
        ttk.Entry(panel, textvariable=self.usage).pack(fill="x")
        ttk.Label(panel, text="Tags (comma-separated)").pack(anchor="w", pady=(6, 0))
        ttk.Entry(panel, textvariable=self.tags).pack(fill="x")
        ttk.Label(panel, text="Confirmation").pack(anchor="w", pady=(6, 0))
        ttk.Combobox(
            panel, textvariable=self.confirmation, state="readonly",
            values=("unverified", "suggested", "confirmed"),
        ).pack(fill="x")
        ttk.Checkbutton(panel, text="Region visible", variable=self.visible).pack(
            anchor="w", pady=(5, 0),
        )
        ttk.Label(panel, text="Categories").pack(anchor="w", pady=(6, 0))
        category_frame = ttk.Frame(panel)
        category_frame.pack(fill="x")
        category_frame.columnconfigure(0, weight=1)
        self.category_list = tk.Listbox(
            category_frame, height=4, selectmode="extended", exportselection=False,
        )
        self.category_list.grid(row=0, column=0, sticky="ew")
        category_scroll = ttk.Scrollbar(
            category_frame, orient="vertical", command=self.category_list.yview,
        )
        category_scroll.grid(row=0, column=1, sticky="ns")
        self.category_list.configure(yscrollcommand=category_scroll.set)
        for row in self.database.connection.execute(
            "SELECT id,name FROM categories ORDER BY name COLLATE NOCASE"
        ):
            self.category_ids[row["name"]] = row["id"]
            self.category_list.insert("end", row["name"])
        ttk.Label(panel, text="Associated entity").pack(anchor="w", pady=(6, 0))
        self.entity_ids = {}
        entity_frame = ttk.Frame(panel)
        entity_frame.pack(fill="x")
        entity_frame.columnconfigure(0, weight=1)
        self.entity_list = tk.Listbox(
            entity_frame, height=4, selectmode="extended", exportselection=False,
        )
        self.entity_list.grid(row=0, column=0, sticky="ew")
        entity_scroll = ttk.Scrollbar(
            entity_frame, orient="vertical", command=self.entity_list.yview,
        )
        entity_scroll.grid(row=0, column=1, sticky="ns")
        self.entity_list.configure(yscrollcommand=entity_scroll.set)
        for row in self.database.connection.execute(
            """SELECT e.id,e.name,et.name AS entity_type FROM entities e
               JOIN entity_types et ON et.id=e.entity_type_id ORDER BY e.name COLLATE NOCASE"""
        ):
            label = f"{row['name']} ({row['entity_type']})"
            self.entity_ids[label] = row["id"]
            self.entity_list.insert("end", label)
        ttk.Label(panel, text="Region role").pack(anchor="w", pady=(6, 0))
        self.role = tk.StringVar(value="Unspecified")
        role_picker = ttk.Combobox(
            panel, textvariable=self.role, values=[
                row["name"] for row in self.database.connection.execute(
                    "SELECT name FROM texture_roles ORDER BY name COLLATE NOCASE"
                )
            ],
        )
        role_picker.pack(fill="x")
        ttk.Button(panel, text="Save region details", command=self.save_metadata).pack(
            fill="x", pady=(10, 0),
        )
        self.layout_warning = ttk.Label(panel, text="", wraplength=250, foreground="#a85d00")
        self.layout_warning.pack(fill="x", pady=(8, 0))
        ttk.Label(
            self.window, textvariable=self.status, anchor="w", padding=(8, 5),
        ).pack(fill="x")

    def _load_reference(self) -> None:
        try:
            result = (decode_local_image(self.version["local_path"]), "")
        except (OSError, ValueError, EOFError, SyntaxError, NotImplementedError,
                Image.DecompressionBombError) as error:
            result = (None, str(error))
        if self._closed:
            if result[0] is not None:
                result[0][0].close()
            return
        while not self._closed:
            try:
                self._load_results.put(result, timeout=0.1)
                return
            except queue.Full:
                continue

    def _poll_reference(self) -> None:
        if self._closed:
            return
        try:
            result = self._load_results.get_nowait()
        except queue.Empty:
            self.window.after(40, self._poll_reference)
            return
        self._loaded(result)

    def _loaded(self, result: tuple[Any, str]) -> None:
        if self._closed:
            return
        if result[0] is None:
            self.status.set(f"Reference image unavailable: {result[1]}")
            return
        self.image = result[0][0]
        self.refresh_regions()
        self._draw()

    def refresh_regions(self) -> None:
        self.regions = {
            item["id"]: item for item in self.database.atlas_regions(
                self.texture_id,
                file_version_id=self.version.get("id"),
            )
        }
        selected_region = (
            self._selected_region if self._selected_region in self.regions
            else self.highlight_region_id
        )
        self.region_list.delete(0, "end")
        for index, region in enumerate(self.regions.values()):
            warning = " · review layout" if region["layout_review_required"] else ""
            self.region_list.insert(
                "end", f"{region['name']} [{region['pixel_width']}×{region['pixel_height']}]{warning}",
            )
            if region["id"] == selected_region:
                self.region_list.selection_set(index)
                self.region_list.see(index)
        if selected_region in self.regions:
            self._select_region(selected_region)
        self._draw()

    def _draw(self) -> None:
        if self._closed or self.image is None or not self.canvas.winfo_exists():
            return
        canvas_width = max(1, self.canvas.winfo_width())
        canvas_height = max(1, self.canvas.winfo_height())
        image_width, image_height = self.image.size
        self.scale = min(
            (canvas_width - 20) / image_width,
            (canvas_height - 20) / image_height,
            (MAX_IMAGE_PIXELS / (image_width * image_height)) ** 0.5,
            4096 / image_width,
            4096 / image_height,
        )
        width = max(1, round(image_width * self.scale))
        height = max(1, round(image_height * self.scale))
        resized = self.image.resize((width, height), Image.Resampling.LANCZOS)
        try:
            self.photo = ImageTk.PhotoImage(resized, master=self.window)
        finally:
            resized.close()
        self.origin_x = (canvas_width - width) / 2
        self.origin_y = (canvas_height - height) / 2
        self.canvas.delete("all")
        self.canvas.create_image(self.origin_x, self.origin_y, image=self.photo, anchor="nw")
        for identifier, region in self.regions.items():
            bounds = region["display_bounds"]
            if not region["visible"] or bounds is None:
                continue
            x, y, region_width, region_height = bounds
            coordinates = (
                self.origin_x + x * self.scale, self.origin_y + y * self.scale,
                self.origin_x + (x + region_width) * self.scale,
                self.origin_y + (y + region_height) * self.scale,
            )
            selected = identifier == self._selected_region
            color = "#ffda50" if selected else "#52e0a0"
            if region["layout_review_required"]:
                color = "#f29652"
            self.canvas.create_rectangle(
                *coordinates, outline=color, width=3 if selected else 2,
                dash=(5, 3) if region["layout_review_required"] else (),
                tags=("region", identifier),
            )
            self.canvas.create_text(
                coordinates[0] + 4, coordinates[1] + 3,
                text=region["name"], fill=color, anchor="nw", tags=("region", identifier),
            )
        self.status.set(
            f"{image_width} × {image_height} · {len(self.regions)} documented regions · "
            "drag to draw; drag a border to move or resize."
        )
        current = self.regions.get(self._selected_region or "")
        if current and current["layout_review_required"]:
            self.layout_warning.configure(
                text="This version has a different layout. Its bounds are not drawn until you "
                     "explicitly confirm compatibility."
            )
        else:
            self.layout_warning.configure(text="")

    def _canvas_pixel(self, x: float, y: float) -> tuple[int, int]:
        assert self.image is not None
        return (
            round((x - self.origin_x) / self.scale),
            round((y - self.origin_y) / self.scale),
        )

    def start_drawing(self) -> None:
        if self.image is None:
            return
        self._drawing = True
        self.status.set("Drag across the atlas to draw a new rectangular region.")

    def _mouse_down(self, event: Any) -> None:
        if self.image is None:
            return
        if self._drawing:
            self._drag = (event.x, event.y)
            self.canvas.delete("draft")
            return
        hit = self.canvas.find_overlapping(event.x - 3, event.y - 3, event.x + 3, event.y + 3)
        region_id = next(
            (tag for item in reversed(hit) for tag in self.canvas.gettags(item)
             if tag in self.regions),
            None,
        )
        if region_id is None:
            return
        self._select_region(region_id)
        region = self.regions[region_id]
        if region["layout_review_required"] or region["display_bounds"] is None:
            self.status.set("Review and confirm this version's layout before editing its bounds.")
            return
        x, y, width, height = region["display_bounds"]
        handle_x = self.origin_x + (x + width) * self.scale
        handle_y = self.origin_y + (y + height) * self.scale
        self._drag_kind = (
            "resize" if abs(event.x - handle_x) <= 10 and abs(event.y - handle_y) <= 10
            else "move"
        )
        self._drag_region = region_id
        self._drag = (event.x, event.y)
        self._drag_start_bounds = (x, y, width, height)

    def _mouse_move(self, event: Any) -> None:
        if self._drag is None:
            return
        if self._drawing:
            self.canvas.delete("draft")
            self.canvas.create_rectangle(
                self._drag[0], self._drag[1], event.x, event.y,
                outline="#fff45c", width=2, tags=("draft",),
            )
            return
        region_id = self._drag_region
        if region_id is None:
            return
        x, y, width, height = self._drag_start_bounds
        dx = round((event.x - self._drag[0]) / self.scale)
        dy = round((event.y - self._drag[1]) / self.scale)
        if self._drag_kind == "move":
            x, y = x + dx, y + dy
        else:
            width, height = max(1, width + dx), max(1, height + dy)
        x = max(0, min(x, self.image.width - 1))
        y = max(0, min(y, self.image.height - 1))
        width = max(1, min(width, self.image.width - x))
        height = max(1, min(height, self.image.height - y))
        self.canvas.delete(f"preview-{region_id}")
        self.canvas.create_rectangle(
            self.origin_x + x * self.scale, self.origin_y + y * self.scale,
            self.origin_x + (x + width) * self.scale,
            self.origin_y + (y + height) * self.scale,
            outline="#fff45c", width=3, tags=(f"preview-{region_id}",),
        )

    def _mouse_up(self, event: Any) -> None:
        if self._drag is None or self.image is None:
            return
        start = self._drag
        self._drag = None
        if self._drawing:
            self._drawing = False
            x1, y1 = self._canvas_pixel(*start)
            x2, y2 = self._canvas_pixel(event.x, event.y)
            x, y = max(0, min(x1, x2)), max(0, min(y1, y2))
            right, bottom = min(self.image.width, max(x1, x2)), min(
                self.image.height, max(y1, y2),
            )
            width, height = right - x, bottom - y
            if width < 1 or height < 1:
                self.status.set("Region was too small; draw a wider rectangle.")
                return
            name = simpledialog.askstring("New atlas region", "Region display name:", parent=self.window)
            if not name or not name.strip():
                return
            before = None
            try:
                region_id = self.database.create_atlas_region(
                    self.texture_id,
                    name=name,
                    reference_width=self.image.width,
                    reference_height=self.image.height,
                    x=x, y=y, width=width, height=height,
                    file_version_id=self.version.get("id"),
                    image_role={
                        "original": "original", "replacement": "replacement",
                    }.get(self.version.get("classification"), "unknown"),
                    layout_sha256=self.version.get("file_sha256") or "",
                )
                self._notify_change(region_id, before)
            except (OSError, ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not save region", str(error), parent=self.window)
                return
            self.highlight_region_id = region_id
            self._selected_region = region_id
            self.refresh_regions()
            return
        region_id = self._drag_region
        self._drag_region = None
        if region_id is None:
            return
        x, y, width, height = self._drag_start_bounds
        dx = round((event.x - start[0]) / self.scale)
        dy = round((event.y - start[1]) / self.scale)
        if self._drag_kind == "move":
            x, y = x + dx, y + dy
        else:
            width, height = max(1, width + dx), max(1, height + dy)
        x = max(0, min(x, self.image.width - 1))
        y = max(0, min(y, self.image.height - 1))
        width = max(1, min(width, self.image.width - x))
        height = max(1, min(height, self.image.height - y))
        region = self.regions[region_id]
        x, y, width, height = self._reference_bounds(region, x, y, width, height)
        self._change_region(
            region_id,
            lambda: self.database.update_atlas_region(
                region_id, x=x, y=y, width=width, height=height,
            ),
        )

    def _reference_bounds(
        self, region: dict[str, Any], x: int, y: int, width: int, height: int,
    ) -> tuple[int, int, int, int]:
        assert self.image is not None
        current_width, current_height = self.image.size
        ref_width, ref_height = region["reference_width"], region["reference_height"]
        left = round(x * ref_width / current_width)
        top = round(y * ref_height / current_height)
        right = round((x + width) * ref_width / current_width)
        bottom = round((y + height) * ref_height / current_height)
        left = max(0, min(left, ref_width - 1))
        top = max(0, min(top, ref_height - 1))
        right = max(left + 1, min(right, ref_width))
        bottom = max(top + 1, min(bottom, ref_height))
        return left, top, right - left, bottom - top

    def _region_selected(self, _event: Any = None) -> None:
        selected = self.region_list.curselection()
        if selected:
            identifier = list(self.regions)[selected[0]]
            self._select_region(identifier)

    def _select_region(self, identifier: str) -> None:
        self._selected_region = identifier
        region = self.regions[identifier]
        self.name.set(region["name"])
        self.description.delete("1.0", "end")
        self.description.insert("1.0", region["description"])
        self.usage.set(region["usage_context"])
        self.tags.set(", ".join(region["tags"]))
        self.confirmation.set(region["confirmation_status"])
        self.visible.set(bool(region["visible"]))
        self.category_list.selection_clear(0, "end")
        category_names = {item["name"] for item in region["categories"]}
        for index, category_name in enumerate(self.category_ids):
            if category_name in category_names:
                self.category_list.selection_set(index)
        self.entity_list.selection_clear(0, "end")
        if region["entities"]:
            associated_ids = {item["entity_id"] for item in region["entities"]}
            for index, label in enumerate(self.entity_ids):
                if self.entity_ids[label] in associated_ids:
                    self.entity_list.selection_set(index)
            self.role.set(region["entities"][0]["role"])
            self.usage.set(region["entities"][0]["usage_context"])
        self._draw()

    def _change_region(self, identifier: str, action: Any) -> None:
        before = self.database.atlas_region_state(identifier)
        try:
            action()
            self._notify_change(identifier, before)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not update region", str(error), parent=self.window)
        self.refresh_regions()

    def _notify_change(self, identifier: str, before: dict[str, Any] | None) -> None:
        if self.on_change:
            self.on_change(identifier, before, self.database.atlas_region_state(identifier))

    def save_metadata(self) -> None:
        identifier = self._selected_region
        if identifier is None:
            return
        category_ids = [
            self.category_ids[self.category_list.get(index)]
            for index in self.category_list.curselection()
        ]
        associations = []
        associations = []
        for index in self.entity_list.curselection():
            label = self.entity_list.get(index)
            associations.append({
                "entity_id": self.entity_ids[label],
                "role": self.role.get() or "Unspecified",
                "usage_context": self.usage.get(),
                "confirmation_status": self.confirmation.get(),
            })
        tags = [item.strip() for item in self.tags.get().split(",") if item.strip()]
        self._change_region(
            identifier,
            lambda: self.database.update_atlas_region(
                identifier,
                name=self.name.get(),
                description=self.description.get("1.0", "end-1c"),
                usage_context=self.usage.get(),
                confirmation_status=self.confirmation.get(),
                tags=tags,
                visible=self.visible.get(),
                category_ids=category_ids,
                entity_associations=associations,
            ),
        )

    def delete_selected(self) -> None:
        identifier = self._selected_region
        if identifier is None:
            return
        self._change_region(identifier, lambda: self.database.delete_atlas_region(identifier))
        self._selected_region = None

    def confirm_layout(self) -> None:
        identifier = self._selected_region
        version_id = self.version.get("id")
        if identifier is None or not version_id:
            return
        self._change_region(
            identifier,
            lambda: self.database.confirm_atlas_region_layout(identifier, version_id),
        )

    def fingerprint_selected(self) -> None:
        identifier = self._selected_region
        if identifier is None:
            self.status.set("Select a documented region before fingerprinting.")
            return
        try:
            result = self.database.generate_atlas_region_fingerprints((identifier,))
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not fingerprint region", str(error), parent=self.window)
            return
        if result["fingerprinted"] or result["unchanged"]:
            self.status.set(
                f"Region fingerprint ready · {result['fingerprinted']} generated, "
                f"{result['unchanged']} unchanged."
            )
        elif result["errors"]:
            self.status.set(f"Fingerprint unavailable: {result['errors'][0]['error']}")
        elif result["cancelled"]:
            self.status.set("Region fingerprint generation cancelled.")

    def search_image_area(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self.window,
            title="Select a local reference image",
            filetypes=(("Image files", "*.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff"),
                       ("All files", "*")),
        )
        if not filename:
            return
        AtlasRegionSearchWindow(
            self.window, self.database, filename,
            on_navigate=self.on_navigate_region,
        )

    def close(self) -> None:
        self._closed = True
        worker = getattr(self, "_load_thread", None)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)
        if self.image is not None:
            self.image.close()
            self.image = None
        self.window.destroy()


class AtlasRegionSearchWindow:
    """Search documented regions using one user-selected area of a local image."""

    def __init__(
        self,
        parent: tk.Misc,
        database: Any,
        filename: str,
        *,
        on_navigate: Any = None,
    ) -> None:
        self.database = database
        self.filename = filename
        self.on_navigate = on_navigate
        self.window = tk.Toplevel(parent)
        self.window.title("Search atlas regions")
        self.window.geometry("1120x760")
        self.window.minsize(760, 520)
        self.image: Image.Image | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self.scale = 1.0
        self.origin_x = 0.0
        self.origin_y = 0.0
        self.drag_start: tuple[int, int] | None = None
        self.selection: tuple[int, int, int, int] | None = None
        self.results: list[dict[str, Any]] = []
        self.offset = 0
        self.total = 0
        self._closed = False
        self._search_cancel = threading.Event()
        self._search_generation = 0
        self._search_poll_after_id: str | None = None
        self._search_thread: threading.Thread | None = None
        self._search_results: queue.Queue[Any] = queue.Queue(maxsize=1)
        self._search_progress: queue.Queue[Any] = queue.Queue(maxsize=1)
        self._search_cache_directory = tempfile.TemporaryDirectory(
            prefix="ps2tdb-region-search-"
        )
        self.status = tk.StringVar(value="Select a rectangular area, then search.")
        self._build()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Destroy>", self._cancel_search_on_destroy, add="+")
        try:
            self.image, self.metadata = decode_local_image(filename)
        except (OSError, ValueError, EOFError, SyntaxError, NotImplementedError,
                Image.DecompressionBombError) as error:
            self.status.set(f"Reference image unavailable: {error}")
            self.search_button.configure(state="disabled")
            return
        self.window.title(
            f"Search atlas regions · {self.image.width}×{self.image.height} "
            f"{self.metadata.get('format', 'image')}"
        )
        self._draw()

    def _build(self) -> None:
        body = ttk.Panedwindow(self.window, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8, pady=8)
        canvas_frame = ttk.Frame(body)
        self.canvas = tk.Canvas(canvas_frame, background="#262626", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _event: self._draw())
        self.canvas.bind("<ButtonPress-1>", self._area_start)
        self.canvas.bind("<B1-Motion>", self._area_move)
        self.canvas.bind("<ButtonRelease-1>", self._area_end)
        body.add(canvas_frame, weight=3)

        panel = ttk.Frame(body, padding=(8, 0, 0, 0))
        body.add(panel, weight=2)
        ttk.Label(panel, text="Matching documented regions").pack(anchor="w")
        self.result_list = tk.Listbox(panel, exportselection=False)
        self.result_list.pack(fill="both", expand=True, pady=(4, 6))
        self.result_list.bind("<<ListboxSelect>>", self._show_result)
        self.result_list.bind("<Double-Button-1>", self._navigate_selected)
        self.evidence = tk.Text(panel, height=7, wrap="word", state="disabled")
        self.evidence.pack(fill="x")
        pagination = ttk.Frame(panel)
        pagination.pack(fill="x", pady=(6, 0))
        self.previous_button = ttk.Button(
            pagination, text="Previous", command=lambda: self._search(self.offset - 25),
            state="disabled",
        )
        self.previous_button.pack(side="left")
        self.page_label = ttk.Label(pagination, text="No results")
        self.page_label.pack(side="left", expand=True)
        self.next_button = ttk.Button(
            pagination, text="Next", command=lambda: self._search(self.offset + 25),
            state="disabled",
        )
        self.next_button.pack(side="right")
        controls = ttk.Frame(self.window)
        controls.pack(fill="x", padx=8)
        ttk.Label(
            controls, text="Drag on the image to choose a query area.", anchor="w",
        ).pack(side="left", expand=True, fill="x")
        self.search_button = ttk.Button(
            controls, text="Search documented regions", command=lambda: self._search(0),
        )
        self.search_button.pack(side="right")
        ttk.Button(
            controls, text="Cancel search", command=lambda: self._search_cancel.set(),
        ).pack(side="right")
        ttk.Label(
            self.window, textvariable=self.status, anchor="w", padding=(8, 5),
        ).pack(fill="x")

    def _draw(self) -> None:
        if self._closed or self.image is None or not self.canvas.winfo_exists():
            return
        width = max(1, self.canvas.winfo_width())
        height = max(1, self.canvas.winfo_height())
        self.scale = min(
            (width - 20) / self.image.width,
            (height - 20) / self.image.height,
            1.0,
        )
        display_width = max(1, round(self.image.width * self.scale))
        display_height = max(1, round(self.image.height * self.scale))
        resized = self.image.resize(
            (display_width, display_height), Image.Resampling.LANCZOS,
        )
        try:
            self.photo = ImageTk.PhotoImage(resized, master=self.window)
        finally:
            resized.close()
        self.origin_x = (width - display_width) / 2
        self.origin_y = (height - display_height) / 2
        self.canvas.delete("all")
        self.canvas.create_image(
            self.origin_x, self.origin_y, image=self.photo, anchor="nw",
        )
        if self.selection is not None:
            left, top, right, bottom = self.selection
            self.canvas.create_rectangle(
                self.origin_x + left * self.scale, self.origin_y + top * self.scale,
                self.origin_x + right * self.scale, self.origin_y + bottom * self.scale,
                outline="#fff45c", width=2,
            )

    def _image_pixel(self, x: int, y: int) -> tuple[int, int]:
        assert self.image is not None
        return (
            max(0, min(self.image.width, round((x - self.origin_x) / self.scale))),
            max(0, min(self.image.height, round((y - self.origin_y) / self.scale))),
        )

    def _area_start(self, event: Any) -> None:
        if self.image is None:
            return
        self.drag_start = (event.x, event.y)
        self.selection = None

    def _area_move(self, event: Any) -> None:
        if self.drag_start is None:
            return
        x1, y1 = self.drag_start
        self.canvas.delete("query-area")
        self.canvas.create_rectangle(
            x1, y1, event.x, event.y,
            outline="#fff45c", width=2, tags=("query-area",),
        )

    def _area_end(self, event: Any) -> None:
        if self.drag_start is None:
            return
        start = self.drag_start
        self.drag_start = None
        x1, y1 = self._image_pixel(*start)
        x2, y2 = self._image_pixel(event.x, event.y)
        left, right = sorted((x1, x2))
        top, bottom = sorted((y1, y2))
        if right <= left or bottom <= top:
            self.status.set("Choose a larger rectangular area.")
            return
        self.selection = (left, top, right, bottom)
        self.status.set(
            f"Selected {right - left}×{bottom - top} pixels · search is local and metadata-only."
        )
        self._draw()

    def _search(self, offset: int) -> None:
        if self._search_thread is not None and self._search_thread.is_alive():
            self._search_cancel.set()
            self.status.set("Cancelling previous search; retry when it stops.")
            return
        if self.image is None or self.selection is None:
            self.status.set("Select a rectangular query area first.")
            return
        from image_fingerprints import fingerprint_region_image

        selection = self.selection
        left, top, right, bottom = selection
        crop = self.image.crop((left, top, right, bottom))
        try:
            query = fingerprint_region_image(crop)
        finally:
            crop.close()
        self._search_cancel.set()
        for results in (self._search_results, self._search_progress):
            try:
                results.get_nowait()
            except queue.Empty:
                pass
        self._search_generation += 1
        generation = self._search_generation
        cancel = threading.Event()
        self._search_cancel = cancel
        marker = (
            self.database.connection.total_changes,
            self.database.connection.execute("PRAGMA data_version").fetchone()[0],
        )
        filename = self.database.filename
        self.status.set("Searching documented regions…")
        self.search_button.configure(state="disabled")
        self.previous_button.configure(state="disabled")
        self.next_button.configure(state="disabled")

        def progress(done: int, total: int) -> None:
            try:
                self._search_progress.put_nowait((generation, done, total))
            except queue.Full:
                pass

        def worker() -> None:
            from database import SQLiteCatalog
            try:
                with SQLiteCatalog.open_reader(filename) as reader:
                    reader.connection.execute("BEGIN")
                    result = reader.search_similar_atlas_regions(
                        query, limit=25, offset=max(0, offset),
                        cancel_event=cancel, progress_callback=progress,
                        result_cache_path=(
                            Path(self._search_cache_directory.name) / "results.sqlite"
                        ),
                        result_cache_token=repr((filename, marker)),
                    )
                outcome = (generation, result, None)
            except Exception as error:
                outcome = (generation, None, error)
            finally:
                if self._closed:
                    self._search_cache_directory.cleanup()
            if not cancel.is_set():
                try:
                    self._search_results.put_nowait(outcome)
                except queue.Full:
                    pass

        def poll() -> None:
            self._search_poll_after_id = None
            if self._closed or generation != self._search_generation:
                return
            if cancel.is_set():
                self.search_button.configure(state="normal")
                self.status.set("Search cancelled.")
                return
            try:
                reported_generation, done, total = self._search_progress.get_nowait()
                if reported_generation == generation:
                    self.status.set(f"Searching regions: {done:,} of {total:,}")
            except queue.Empty:
                pass
            try:
                completed_generation, result, error = self._search_results.get_nowait()
            except queue.Empty:
                self._schedule_search_poll(poll)
                return
            if completed_generation != generation:
                self._schedule_search_poll(poll)
                return
            self.search_button.configure(state="normal")
            try:
                current = (
                    self.database.connection.total_changes,
                    self.database.connection.execute("PRAGMA data_version").fetchone()[0],
                )
            except sqlite3.Error:
                self.status.set("Catalog closed; search results discarded.")
                return
            if current != marker or self.database.filename != filename:
                self.status.set("Catalog changed; search again for current results.")
                return
            if self.selection != selection:
                self.status.set("Query area changed; obsolete results discarded.")
                return
            if error is not None:
                messagebox.showerror("Region search failed", str(error), parent=self.window)
                return
            self._apply_search_result(result)

        self._search_thread = threading.Thread(
            target=worker, name="atlas-region-search", daemon=True,
        )
        self._search_thread.start()
        self._schedule_search_poll(poll)

    def _schedule_search_poll(self, callback: Any) -> None:
        if not self._closed and self._search_poll_after_id is None:
            self._search_poll_after_id = self.window.after(50, callback)

    def _cancel_search_on_destroy(self, event: Any) -> None:
        if event.widget is self.window:
            self._closed = True
            self._search_cancel.set()
            if self._search_poll_after_id is not None:
                try:
                    self.window.after_cancel(self._search_poll_after_id)
                except tk.TclError:
                    pass
                self._search_poll_after_id = None
            if self._search_thread is None or not self._search_thread.is_alive():
                self._search_cache_directory.cleanup()

    def _apply_search_result(self, result: dict[str, Any]) -> None:
        self.results = result["results"]
        self.offset = result["offset"]
        self.total = result["total"]
        self.result_list.delete(0, "end")
        for item in self.results:
            self.result_list.insert(
                "end",
                f"{item['game']} ({item['game_serial']}) · {item['name']} · "
                f"{item['similarity']:.1f}%",
            )
        self.page_label.configure(
            text=f"{self.offset + 1 if self.total else 0}–"
                 f"{min(self.offset + len(self.results), self.total)} of {self.total}",
        )
        self.previous_button.configure(state="normal" if self.offset else "disabled")
        self.next_button.configure(
            state="normal" if self.offset + len(self.results) < self.total else "disabled",
        )
        self.status.set(
            f"{self.total} matching regions · similarity is evidence, not identity."
        )
        if self.results:
            self.result_list.selection_set(0)
            self._show_result()
        else:
            self._set_evidence("")

    def _selected_result(self) -> dict[str, Any] | None:
        selected = self.result_list.curselection()
        if not selected or selected[0] >= len(self.results):
            return None
        return self.results[selected[0]]

    def _show_result(self, _event: Any = None) -> None:
        result = self._selected_result()
        if result is None:
            return
        evidence = (
            f"{result['game']} · {result['game_serial']} · {result['game_revision']}\n"
            f"{result['image_role'].capitalize()} · {result['name']}\n"
            f"Replacement target: {result['pcsx2_identifier']}\n"
            f"Region bounds: {result['bounds']}\n"
            f"Match evidence: {', '.join(result['evidence'])}"
        )
        self._set_evidence(evidence)

    def _set_evidence(self, value: str) -> None:
        self.evidence.configure(state="normal")
        self.evidence.delete("1.0", "end")
        self.evidence.insert("1.0", value)
        self.evidence.configure(state="disabled")

    def _navigate_selected(self, _event: Any = None) -> None:
        result = self._selected_result()
        if result is not None and self.on_navigate:
            self.on_navigate(result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._search_cancel.set()
        if self._search_thread is None or not self._search_thread.is_alive():
            self._search_cache_directory.cleanup()
        if self.image is not None:
            self.image.close()
            self.image = None
        self.photo = None
        self.window.destroy()
