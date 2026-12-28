"""Guided local PCSX2 setup and first-scan workflow."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Iterable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from pcsx2_covers import Pcsx2Installation, discover_installations


class GuidedSetupWizard:
    def __init__(
        self,
        parent: tk.Misc,
        installations: Iterable[Pcsx2Installation],
        cover_directory: Path | None,
        texture_directory: Path | None,
        *,
        selected_config: str | None = None,
        directory_shortcuts: Iterable[tuple[str, str]] = (),
        on_remember_location: Callable[[str], None] | None = None,
        on_save: Callable[[list[Pcsx2Installation], str, str, str], None],
        on_start_scan: Callable[[str, str, dict[str, bool]], None],
    ) -> None:
        self.parent = parent
        self.installations = list(installations)
        self.on_save = on_save
        self.on_start_scan = on_start_scan
        self.directory_shortcuts = list(directory_shortcuts)
        self.on_remember_location = on_remember_location
        self.selected_config = selected_config or (
            str(self.installations[0].config_path) if self.installations else ""
        )
        self.window = tk.Toplevel(parent)
        self.window.title("Guided PCSX2 setup")
        self.window.geometry("900x690")
        self.window.minsize(600, 460)
        self.window.transient(parent)
        self.window.grab_set()

        self.profile = tk.StringVar()
        self.covers = tk.StringVar(value=str(cover_directory or ""))
        self.textures = tk.StringVar(value=str(texture_directory or ""))
        self.scan_folder = tk.StringVar()
        self.game = tk.StringVar()
        self.include_replacements = tk.BooleanVar(value=False)
        self.dumps_only = tk.BooleanVar(value=False)
        self.force_rescan = tk.BooleanVar(value=False)
        self.diagnostics = tk.StringVar(value="")
        self.scan_plan = tk.StringVar()
        self._wrapping_labels: list[ttk.Label] = []
        self._action_rows: list[ttk.Frame] = []
        self._build()
        self._scan_plan_traces = [
            (variable, variable.trace_add("write", self._update_scan_plan))
            for variable in (self.include_replacements, self.dumps_only, self.force_rescan)
        ]
        self._update_scan_plan()
        self._refresh_profiles()
        self.window.protocol("WM_DELETE_WINDOW", self.window.destroy)
        self.window.bind("<Destroy>", self._cleanup_scan_plan_traces)
        self.window.bind("<Escape>", self._cancel)
        self.window.bind("<Control-Return>", self._start_scan_key)
        self.window.bind("<Control-s>", self._save_key)

    @staticmethod
    def _profile_label(item: Pcsx2Installation) -> str:
        return f"{item.name} · {item.config_path}"

    def _build(self) -> None:
        container = ttk.Frame(self.window)
        container.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(
            container, highlightthickness=0, borderwidth=0, takefocus=True,
            background=ttk.Style(self.window).lookup("TFrame", "background") or "#f0f0f0",
        )
        scrollbar = ttk.Scrollbar(
            container, orient="vertical", command=self.canvas.yview,
        )
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        footer = ttk.Frame(container, padding=(14, 8, 14, 12))
        footer.pack(side="bottom", fill="x")
        self.canvas.pack(side="left", fill="both", expand=True)
        body = ttk.Frame(self.canvas, padding=14)
        self._body_window = self.canvas.create_window(
            (0, 0), window=body, anchor="nw",
        )
        body.bind("<Configure>", self._update_scroll_region)
        self.canvas.bind("<Configure>", self._resize_content)
        self.canvas.bind("<Prior>", lambda _event: self._scroll_page(-1))
        self.canvas.bind("<Next>", lambda _event: self._scroll_page(1))

        self._help_label(
            body,
            text="Choose a local PCSX2 installation or enter custom directories, "
                 "then select a texture folder for your first scan. Discovery is "
                 "read-only; scans and fingerprints run only after you start them.",
            justify="left",
        ).pack(anchor="w", pady=(0, 10))

        profile_frame = ttk.LabelFrame(body, text="1 · PCSX2 installation profile", padding=8)
        profile_frame.pack(fill="x", pady=(0, 8))
        profile_row = ttk.Frame(profile_frame)
        profile_row.pack(fill="x")
        self.profile_picker = ttk.Combobox(
            profile_row, textvariable=self.profile, state="readonly",
        )
        self.profile_picker.pack(fill="x")
        self.profile_picker.bind("<<ComboboxSelected>>", self._select_profile)
        profile_actions = ttk.Frame(profile_frame)
        profile_actions.pack(fill="x", pady=(6, 0))
        ttk.Button(profile_actions, text="Re-detect", command=self._redetect).pack(
            side="left", padx=(6, 0),
        )
        ttk.Button(
            profile_actions, text="Add PCSX2.ini…",
            command=lambda: self._add_config(directory=False),
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            profile_actions, text="Add config folder…",
            command=lambda: self._add_config(directory=True),
        ).pack(side="left", padx=(6, 0))
        self._responsive_actions(profile_actions)
        self.profile_diagnostic = tk.StringVar()
        self.profile_diagnostic_label = self._help_label(
            profile_frame, textvariable=self.profile_diagnostic,
        )
        self.profile_diagnostic_label.pack(anchor="w", pady=(6, 0))

        path_frame = ttk.LabelFrame(
            body, text="2 · Effective PCSX2 directories (editable overrides)", padding=8,
        )
        path_frame.pack(fill="x", pady=(0, 8))
        self._directory_row(path_frame, "Covers", self.covers, "covers")
        self._directory_row(path_frame, "Textures", self.textures, "textures")
        self._help_label(
            path_frame,
            text="Use Browse for redirected Documents, portable installs, or external "
                 "drives. Unavailable directories are reported but may be saved as "
                 "manual overrides for drives that are not currently mounted.",
            justify="left",
        ).pack(anchor="w", pady=(5, 0))

        scan_frame = ttk.LabelFrame(body, text="3 · Guided first scan", padding=8)
        scan_frame.pack(fill="x", pady=(0, 8))
        self._help_label(
            scan_frame,
            text="Select a local folder containing dumped textures. For a folder tree "
                 "with multiple games, leave Game / serial blank for auto-detection.",
            justify="left",
        ).pack(anchor="w", pady=(0, 6))
        self._directory_row(scan_frame, "Texture folder", self.scan_folder, "scan")
        if self.directory_shortcuts:
            shortcut_row = ttk.Frame(scan_frame)
            shortcut_row.pack(fill="x", pady=(4, 0))
            ttk.Label(shortcut_row, text="Quick access", width=18, anchor="w").pack(
                side="left",
            )
            shortcut_labels = [
                f"{label} — {path}" for label, path in self.directory_shortcuts
            ]
            self._shortcut_paths = dict(zip(shortcut_labels, self.directory_shortcuts))
            self.shortcut_picker = ttk.Combobox(
                shortcut_row, state="readonly", values=shortcut_labels,
            )
            self.shortcut_picker.pack(side="left", fill="x", expand=True)
            self.shortcut_picker.bind(
                "<<ComboboxSelected>>", self._select_scan_shortcut,
            )
            self._help_label(
                scan_frame,
                text="Choose a configured PCSX2 or recent local directory to use "
                     "as the first-scan folder. Shortcuts are stored only in local "
                     "workspace preferences.",
            ).pack(anchor="w", pady=(2, 0))
        game_row = ttk.Frame(scan_frame)
        game_row.pack(fill="x", pady=(4, 0))
        ttk.Label(game_row, text="Game / serial", anchor="w").pack(anchor="w")
        ttk.Entry(game_row, textvariable=self.game).pack(fill="x", expand=True)
        options = ttk.Frame(scan_frame)
        options.pack(fill="x", pady=(8, 0))
        ttk.Checkbutton(
            options, text="Include replacement folders",
            variable=self.include_replacements,
        ).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(options, text="Dumps only", variable=self.dumps_only).pack(
            side="left", padx=(0, 12),
        )
        ttk.Checkbutton(options, text="Force rescan", variable=self.force_rescan).pack(
            side="left",
        )
        self._responsive_actions(options)
        self._help_label(
            scan_frame, textvariable=self.scan_plan, justify="left",
        ).pack(anchor="w", pady=(6, 0))
        self._help_label(
            scan_frame,
            text="For a first scan, leave these options off unless needed. "
                 "Scanning never modifies source images. Fingerprinting and "
                 "classification suggestions are separate reviewable actions.",
        ).pack(anchor="w", pady=(4, 0))

        diagnostic_frame = ttk.LabelFrame(body, text="Path validation", padding=8)
        diagnostic_frame.pack(fill="both", expand=True, pady=(0, 8))
        self.diagnostic_frame = diagnostic_frame
        diagnostic_row = ttk.Frame(diagnostic_frame)
        diagnostic_row.pack(fill="both", expand=True)
        text_style = ttk.Style(self.window)
        self.diagnostics_text = tk.Text(
            diagnostic_row, height=5, wrap="word", relief="flat",
            borderwidth=0, padx=3, pady=3, takefocus=True,
            background=text_style.lookup("TFrame", "background") or "#f0f0f0",
            foreground=text_style.lookup("TLabel", "foreground") or "#000000",
            selectbackground=text_style.lookup("TEntry", "selectbackground") or "#4a6984",
            selectforeground=text_style.lookup("TEntry", "selectforeground") or "#ffffff",
            insertbackground=text_style.lookup("TLabel", "foreground") or "#000000",
        )
        self.diagnostics_text.configure(state="disabled")
        self.diagnostics_text.pack(side="left", fill="both", expand=True)
        self.diagnostics_scrollbar = ttk.Scrollbar(
            diagnostic_row, orient="vertical", command=self.diagnostics_text.yview,
        )
        self.diagnostics_scrollbar.pack(side="right", fill="y")
        self.diagnostics_text.configure(yscrollcommand=self.diagnostics_scrollbar.set)
        self.diagnostics_text.bind("<Control-c>", self._copy_diagnostics)

        buttons = footer
        self.validate_button = ttk.Button(
            buttons, text="Validate paths", command=self._validate_paths,
        )
        self.validate_button.pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side="right")
        ttk.Button(buttons, text="Save setup", command=self._save).pack(
            side="right", padx=(0, 6),
        )
        ttk.Button(
            buttons, text="Save and start first scan",
            command=self._start_scan,
        ).pack(side="right", padx=(0, 6))
        self._responsive_actions(buttons)

    def _update_scan_plan(self, *_args: Any) -> None:
        if self.dumps_only.get():
            scope = "Only recognized dump folders will be scanned."
            if self.include_replacements.get():
                scope += " Dumps only takes precedence over Include replacement folders."
        elif self.include_replacements.get():
            scope = "Dump, replacement, and other eligible folders will be scanned."
        else:
            scope = "Eligible folders will be scanned; recognized replacement folders are excluded."
        cache = (
            "Cached scan results will be bypassed."
            if self.force_rescan.get() else "Unchanged files may use cached scan results."
        )
        self.scan_plan.set(f"Scan plan: {scope} {cache}")

    def _cleanup_scan_plan_traces(self, event: tk.Event) -> None:
        if event.widget is self.window:
            for variable, trace in self._scan_plan_traces:
                variable.trace_remove("write", trace)
            self._scan_plan_traces.clear()

    def _responsive_actions(self, frame: ttk.Frame) -> None:
        self._action_rows.append(frame)
        frame.bind("<Configure>", lambda event: self._reflow_actions(frame, event.width))

    @staticmethod
    def _reflow_actions(frame: ttk.Frame, width: int) -> None:
        children = frame.winfo_children()
        cell_width = max((child.winfo_reqwidth() + 12 for child in children), default=1)
        columns = max(1, min(len(children), width // cell_width))
        for column in range(len(children)):
            frame.columnconfigure(column, weight=1 if column < columns else 0)
        for child in children:
            if child.winfo_manager() == "pack":
                child.pack_forget()
        for index, child in enumerate(children):
            child.grid(row=index // columns, column=index % columns, sticky="ew", padx=3, pady=3)

    def _help_label(self, parent: ttk.Widget, **options: Any) -> ttk.Label:
        label = ttk.Label(parent, wraplength=820, **options)
        self._wrapping_labels.append(label)
        return label

    def _update_scroll_region(self, _event: Any = None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _resize_content(self, event: Any) -> None:
        width = max(1, event.width)
        self.canvas.itemconfigure(self._body_window, width=width)
        wraplength = max(1, width - 80)
        for label in self._wrapping_labels:
            label.configure(wraplength=wraplength)

    def _scroll_page(self, direction: int) -> str:
        self.canvas.yview_scroll(direction, "pages")
        return "break"

    def _copy_diagnostics(self, _event: Any = None) -> str:
        try:
            selected = self.diagnostics_text.get("sel.first", "sel.last")
        except tk.TclError:
            selected = self.diagnostics_text.get("1.0", "end-1c")
        self.window.clipboard_clear()
        self.window.clipboard_append(selected)
        return "break"

    def _cancel(self, _event: Any = None) -> str:
        self.window.destroy()
        return "break"

    def _save_key(self, _event: Any = None) -> str:
        self._save()
        return "break"

    def _start_scan_key(self, _event: Any = None) -> str:
        self._start_scan()
        return "break"

    def _directory_row(
        self, parent: ttk.Frame, label: str, variable: tk.StringVar, kind: str,
    ) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=label, anchor="w").pack(anchor="w")
        controls = ttk.Frame(row)
        controls.pack(fill="x")
        ttk.Entry(controls, textvariable=variable).pack(side="left", fill="x", expand=True)
        ttk.Button(
            controls, text="Browse…",
            command=lambda: self._browse_directory(variable, kind),
        ).pack(side="left", padx=(6, 0))

    def _browse_directory(self, variable: tk.StringVar, kind: str) -> None:
        initial_directory = variable.get().strip()
        try:
            if not initial_directory or not Path(initial_directory).expanduser().is_dir():
                initial_directory = str(Path.home())
        except (OSError, RuntimeError, ValueError):
            initial_directory = str(Path.home())
        selected = filedialog.askdirectory(
            parent=self.window,
            title={
                "covers": "Select PCSX2 covers directory",
                "textures": "Select PCSX2 texture replacements directory",
                "scan": "Select a local texture folder to scan",
            }[kind],
            initialdir=initial_directory,
            mustexist=(kind == "scan"),
        )
        if selected:
            variable.set(selected)
            if self.on_remember_location is not None:
                self.on_remember_location(selected)

    def _select_scan_shortcut(self, _event: Any = None) -> None:
        selected = self._shortcut_paths.get(self.shortcut_picker.get())
        if selected is not None:
            _label, path = selected
            self.scan_folder.set(path)

    def _refresh_profiles(self) -> None:
        labels = [self._profile_label(item) for item in self.installations]
        self.profile_picker.configure(values=labels)
        if not labels:
            self.profile.set("")
            self.profile_picker.configure(state="disabled")
            self.profile_diagnostic.set(
                "No PCSX2 configuration was found. Add a PCSX2.ini or enter "
                "custom directories; scanning does not require PCSX2."
            )
            return
        self.profile_picker.configure(state="readonly")
        if self.profile.get() not in labels:
            selected = next(
                (item for item in self.installations
                 if str(item.config_path) == self.selected_config),
                None,
            )
            self.profile.set(
                self._profile_label(selected) if selected is not None else labels[0]
            )
            self._select_profile(
                update_directories=False, record_selection=selected is not None,
            )

    def _select_profile(
        self, _event: Any = None, *, update_directories: bool = True,
        record_selection: bool = True,
    ) -> None:
        selected = next(
            (item for item in self.installations
             if self._profile_label(item) == self.profile.get()),
            None,
        )
        if selected is None:
            return
        if record_selection:
            self.selected_config = str(selected.config_path)
        if update_directories:
            self.covers.set(str(selected.covers_directory))
            self.textures.set(str(selected.textures_directory or ""))
            directory_note = "effective directories were read from the local configuration."
        else:
            directory_note = (
                "saved directory choices are retained; selecting this profile applies "
                "its effective directories."
            )
        self.profile_diagnostic.set(
            f"Configuration: {selected.config_path} · data root: {selected.data_root}"
            + (
                f" · diagnostic: {selected.config_error}"
                if selected.config_error else
                f" · {directory_note}"
            )
        )

    def _add_config(self, *, directory: bool) -> None:
        if directory:
            selected = filedialog.askdirectory(
                parent=self.window, title="Select a PCSX2 configuration folder",
                initialdir=str(Path.home()), mustexist=True,
            )
        else:
            selected = filedialog.askopenfilename(
                parent=self.window,
                title="Select a PCSX2.ini configuration",
                filetypes=(("PCSX2 configuration", "PCSX2.ini"), ("INI files", "*.ini"),
                           ("All files", "*")),
            )
        if not selected:
            return
        additions = discover_installations((selected,))
        if not additions:
            self.profile_diagnostic.set(
                "No readable PCSX2.ini was found at that file or configuration root."
            )
            return
        config_paths = {str(item.config_path) for item in additions}
        self.installations = [
            item for item in self.installations
            if str(item.config_path) not in config_paths
        ]
        self.installations[0:0] = additions
        self.profile.set(self._profile_label(additions[0]))
        self._refresh_profiles()
        self._select_profile()

    def _redetect(self) -> None:
        roots = [str(item.config_path) for item in self.installations]
        self.installations = discover_installations(roots)
        self._refresh_profiles()
        self.profile_diagnostic.set(
            f"Detected {len(self.installations)} PCSX2 configuration profile(s). "
            "Manual directory edits are retained until you select a profile."
        )

    @staticmethod
    def _check_directory(value: str, label: str, *, required: bool) -> tuple[str, bool]:
        value = value.strip()
        if not value:
            if required:
                return f"{label}: choose a directory.", False
            return f"{label}: not configured.", True
        if "\x00" in value:
            return f"{label}: path contains an invalid null character.", False
        try:
            path = Path(value).expanduser()
            if path.exists() and not path.is_dir():
                return f"{label}: selected path is a file, not a directory.", False
            if required:
                if not path.is_dir():
                    return f"{label}: directory does not exist.", False
                if not os.access(path, os.R_OK | os.X_OK):
                    return f"{label}: directory is not readable.", False
                try:
                    with os.scandir(path) as entries:
                        empty = next(entries, None) is None
                except OSError as error:
                    return f"{label}: cannot list directory ({error}).", False
                if empty:
                    return f"{label}: directory is empty; scan can continue.", True
                return f"{label}: readable directory.", True
            if not path.exists():
                return (
                    f"{label}: not currently available; saving is allowed for "
                    "external or redirected directories.",
                    True,
                )
            if not os.access(path, os.W_OK | os.X_OK):
                return (
                    f"{label}: available but not writable; local artwork "
                    "assignment/download may be unavailable.",
                    True,
                )
            return f"{label}: available directory.", True
        except (OSError, RuntimeError, ValueError) as error:
            return f"{label}: invalid path ({error}).", False

    def _diagnose(self, *, require_scan: bool) -> tuple[list[str], list[str]]:
        messages: list[str] = []
        errors: list[str] = []
        for name, value in (("PCSX2 covers", self.covers.get()),
                            ("PCSX2 textures", self.textures.get())):
            if not value.strip():
                messages.append(f"{name}: not configured.")
                continue
            text, valid = self._check_directory(value, name, required=False)
            safe_value = value.strip().replace("\x00", "�").replace("\n", "\\n").replace(
                "\r", "\\r",
            )
            detail = f"{text}\n  Path: {safe_value}"
            messages.append(detail)
            if not valid:
                errors.append(detail)
        if require_scan:
            text, valid = self._check_directory(
                self.scan_folder.get(), "First-scan folder", required=True,
            )
            scan_is_empty = text == (
                "First-scan folder: directory is empty; scan can continue."
            )
            scan_value = self.scan_folder.get().strip()
            if scan_value:
                safe_value = scan_value.replace("\x00", "�").replace("\n", "\\n").replace(
                    "\r", "\\r",
                )
                text = f"{text}\n  Path: {safe_value}"
            messages.append(text)
            if not valid:
                errors.append(text)
            elif scan_is_empty:
                messages.append(
                    "No entries were found; confirm this is the intended folder."
                )
            if not self.game.get().strip():
                messages.append(
                    "Game / serial: auto-detect from the selected folder tree."
                )
            else:
                messages.append(f"Game / serial: {self.game.get().strip()}")
        else:
            messages.append("First-scan folder: checked when you start the scan.")
        return messages, errors

    def _validate(self, *, require_scan: bool = False) -> bool:
        messages, errors = self._diagnose(require_scan=require_scan)
        text = "\n".join(
            [("Error: " if message in errors else "• ") + message
             for message in messages]
        )
        self.diagnostics.set(text)
        self.diagnostics_text.configure(state="normal")
        self.diagnostics_text.delete("1.0", "end")
        self.diagnostics_text.insert("1.0", text)
        self.diagnostics_text.configure(state="disabled")
        self.diagnostics_text.yview_moveto(0)
        return not errors

    def _validate_paths(self) -> None:
        self._validate(require_scan=bool(self.scan_folder.get().strip()))
        self.window.update_idletasks()
        region = self.canvas.bbox("all")
        if region and region[3] > region[1]:
            self.canvas.yview_moveto(
                (self.diagnostic_frame.winfo_y() - region[1]) / (region[3] - region[1])
            )
        self.diagnostics_text.focus_set()

    def _save(self) -> None:
        if not self._validate():
            return
        self.on_save(
            self.installations, self.covers.get().strip(),
            self.textures.get().strip(), self.selected_config,
        )
        self.window.destroy()

    def _start_scan(self) -> None:
        if not self._validate(require_scan=True):
            return
        messages, _errors = self._diagnose(require_scan=True)
        if any(
            "First-scan folder: directory is empty" in message
            for message in messages
        ) and not messagebox.askyesno(
            "Empty first-scan folder",
            "The selected folder is empty. Start the scan anyway?",
            parent=self.window,
        ):
            return
        if any("not currently available" in message for message in messages):
            if not messagebox.askyesno(
                "Save unavailable PCSX2 directories?",
                "One or more PCSX2 directories are not currently available. "
                "They may be on an unmounted external drive. Save them and continue?",
                parent=self.window,
            ):
                return
        self.on_save(
            self.installations, self.covers.get().strip(),
            self.textures.get().strip(), self.selected_config,
        )
        options = {
            "include_replacements": self.include_replacements.get(),
            "dumps_only": self.dumps_only.get(),
            "force_rescan": self.force_rescan.get(),
        }
        folder = self.scan_folder.get().strip()
        game = self.game.get().strip()
        if self.on_remember_location is not None:
            self.on_remember_location(folder)
        self.window.destroy()
        self.on_start_scan(folder, game, options)
