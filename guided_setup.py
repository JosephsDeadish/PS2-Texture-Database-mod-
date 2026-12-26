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
        on_save: Callable[[list[Pcsx2Installation], str, str, str], None],
        on_start_scan: Callable[[str, str, dict[str, bool]], None],
    ) -> None:
        self.parent = parent
        self.installations = list(installations)
        self.on_save = on_save
        self.on_start_scan = on_start_scan
        self.selected_config = selected_config or (
            str(self.installations[0].config_path) if self.installations else ""
        )
        self.window = tk.Toplevel(parent)
        self.window.title("Guided PCSX2 setup")
        self.window.geometry("900x690")
        self.window.minsize(680, 540)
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
        self._build()
        self._refresh_profiles()
        self.window.protocol("WM_DELETE_WINDOW", self.window.destroy)

    @staticmethod
    def _profile_label(item: Pcsx2Installation) -> str:
        return f"{item.name} · {item.config_path}"

    def _build(self) -> None:
        body = ttk.Frame(self.window, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="Choose a local PCSX2 installation or enter custom directories, "
                 "then select a texture folder for your first scan. Discovery is "
                 "read-only; scans and fingerprints run only after you start them.",
            wraplength=840, justify="left",
        ).pack(anchor="w", pady=(0, 10))

        profile_frame = ttk.LabelFrame(body, text="1 · PCSX2 installation profile", padding=8)
        profile_frame.pack(fill="x", pady=(0, 8))
        profile_row = ttk.Frame(profile_frame)
        profile_row.pack(fill="x")
        self.profile_picker = ttk.Combobox(
            profile_row, textvariable=self.profile, state="readonly",
        )
        self.profile_picker.pack(side="left", fill="x", expand=True)
        self.profile_picker.bind("<<ComboboxSelected>>", self._select_profile)
        ttk.Button(profile_row, text="Re-detect", command=self._redetect).pack(
            side="left", padx=(6, 0),
        )
        ttk.Button(
            profile_row, text="Add PCSX2.ini…",
            command=lambda: self._add_config(directory=False),
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            profile_row, text="Add config folder…",
            command=lambda: self._add_config(directory=True),
        ).pack(side="left", padx=(6, 0))
        self.profile_diagnostic = tk.StringVar()
        ttk.Label(
            profile_frame, textvariable=self.profile_diagnostic, wraplength=820,
        ).pack(anchor="w", pady=(6, 0))

        path_frame = ttk.LabelFrame(
            body, text="2 · Effective PCSX2 directories (editable overrides)", padding=8,
        )
        path_frame.pack(fill="x", pady=(0, 8))
        self._directory_row(path_frame, "Covers", self.covers, "covers")
        self._directory_row(path_frame, "Textures", self.textures, "textures")
        ttk.Label(
            path_frame,
            text="Use Browse for redirected Documents, portable installs, or external "
                 "drives. Unavailable directories are reported but may be saved as "
                 "manual overrides for drives that are not currently mounted.",
            wraplength=820, justify="left",
        ).pack(anchor="w", pady=(5, 0))

        scan_frame = ttk.LabelFrame(body, text="3 · Guided first scan", padding=8)
        scan_frame.pack(fill="x", pady=(0, 8))
        ttk.Label(
            scan_frame,
            text="Select a local folder containing dumped textures. For a folder tree "
                 "with multiple games, leave Game / serial blank for auto-detection.",
            wraplength=820, justify="left",
        ).pack(anchor="w", pady=(0, 6))
        self._directory_row(scan_frame, "Texture folder", self.scan_folder, "scan")
        game_row = ttk.Frame(scan_frame)
        game_row.pack(fill="x", pady=(4, 0))
        ttk.Label(game_row, text="Game / serial", width=18, anchor="w").pack(side="left")
        ttk.Entry(game_row, textvariable=self.game).pack(side="left", fill="x", expand=True)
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
        ttk.Label(
            scan_frame,
            text="Recommended first scan: leave these optional filters off. Scanning "
                 "does not modify source images; fingerprinting and classification "
                 "suggestions remain separate, reviewable actions.",
            wraplength=820, justify="left",
        ).pack(anchor="w", pady=(6, 0))

        diagnostic_frame = ttk.LabelFrame(body, text="Path validation", padding=8)
        diagnostic_frame.pack(fill="both", expand=True, pady=(0, 8))
        ttk.Label(
            diagnostic_frame, textvariable=self.diagnostics, wraplength=820,
            justify="left",
        ).pack(anchor="w", fill="x")
        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Validate paths", command=self._validate).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side="right")
        ttk.Button(buttons, text="Save setup", command=self._save).pack(
            side="right", padx=(0, 6),
        )
        ttk.Button(
            buttons, text="Save and start first scan",
            command=self._start_scan,
        ).pack(side="right", padx=(0, 6))

    def _directory_row(
        self, parent: ttk.Frame, label: str, variable: tk.StringVar, kind: str,
    ) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=label, width=18, anchor="w").pack(side="left")
        ttk.Entry(row, textvariable=variable).pack(side="left", fill="x", expand=True)
        ttk.Button(
            row, text="Browse…",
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
            messages.append(text)
            if not valid:
                errors.append(text)
        if require_scan:
            text, valid = self._check_directory(
                self.scan_folder.get(), "First-scan folder", required=True,
            )
            messages.append(text)
            if not valid:
                errors.append(text)
            elif "empty" in text:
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
        self.diagnostics.set("\n".join(
            [("Error: " if message in errors else "• ") + message
             for message in messages]
        ))
        return not errors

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
        self.window.destroy()
        self.on_start_scan(folder, game, options)
