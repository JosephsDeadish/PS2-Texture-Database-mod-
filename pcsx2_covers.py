"""Local PCSX2 cover discovery and explicitly requested cover downloads."""

from __future__ import annotations

import configparser
import heapq
import io
import os
import re
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PIL import Image

from game_identity import normalize_serial


MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_COVER_PIXELS = 4_000_000
COVER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_COVER_DIRECTORY_CACHE: OrderedDict[
    str, tuple[tuple[int, int, int], dict[str, tuple[Path, ...]]]
] = OrderedDict()
_COVER_DIRECTORY_CACHE_LOCK = threading.Lock()
DEFAULT_2D_SOURCE = (
    "https://raw.githubusercontent.com/xlenore/ps2-covers/main/"
    "covers/default/${serial}.jpg"
)
DEFAULT_3D_SOURCE = (
    "https://raw.githubusercontent.com/xlenore/ps2-covers/main/"
    "covers/3d/${serial}.png"
)


@dataclass(frozen=True)
class Pcsx2Installation:
    """A discovered PCSX2 data root and effective local asset directories."""

    name: str
    config_path: Path
    data_root: Path
    covers_directory: Path
    textures_directory: Path | None = None
    config_error: str = ""


def _resolved(path: str | os.PathLike[str]) -> Path:
    return Path(path).expanduser().resolve()


def _data_root_for_config(config: Path) -> Path:
    return config.parent.parent if config.parent.name.casefold() == "inis" else config.parent


def _directories_for_config(config: Path) -> tuple[Path, Path, str]:
    data_root = _data_root_for_config(config)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with config.open(encoding="utf-8-sig") as stream:
            parser.read_file(stream)
        error = ""
    except (OSError, configparser.Error, UnicodeError) as exc:
        parser = configparser.ConfigParser(interpolation=None)
        error = f"Could not read PCSX2 configuration: {exc}"

    def directory(key: str, default: str) -> Path:
        configured = parser.get("Folders", key, fallback="").strip()
        if not configured:
            return data_root / default
        path = Path(os.path.expandvars(os.path.expanduser(configured)))
        return (path if path.is_absolute() else data_root / path).resolve()

    return directory("Covers", "covers"), directory("Textures", "textures"), error


def covers_directory_for_config(config_path: str | os.PathLike[str]) -> Path:
    """Read PCSX2's [Folders] Covers setting, honoring absolute/relative overrides."""
    return _directories_for_config(_resolved(config_path))[0]


def textures_directory_for_config(config_path: str | os.PathLike[str]) -> Path:
    """Read PCSX2's [Folders] Textures setting, without creating any folders."""
    return _directories_for_config(_resolved(config_path))[1]


def _windows_documents_registry_paths() -> tuple[str, ...]:
    """Read redirected Windows Documents locations without requiring winreg elsewhere."""
    try:
        import winreg
    except ImportError:
        return ()

    paths: list[str] = []
    for key_name in (
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_name) as key:
                value, _ = winreg.QueryValueEx(key, "Personal")
        except (OSError, FileNotFoundError):
            continue
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    return tuple(paths)


def _windows_documents_directories(home: Path) -> tuple[Path, ...]:
    """Return likely Documents locations, including redirected and OneDrive roots."""
    environment = os.environ
    environment_by_casefold = {
        name.casefold(): value for name, value in environment.items()
    }

    def expand_windows_variables(value: str) -> str:
        return re.sub(
            r"%([^%]+)%",
            lambda match: environment_by_casefold.get(
                match.group(1).casefold(), match.group(0),
            ),
            value,
        )

    directories: list[Path] = []
    for value in _windows_documents_registry_paths():
        directories.append(Path(expand_windows_variables(value)).expanduser())

    for variable in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        root_value = environment_by_casefold.get(variable.casefold())
        if root_value:
            root = Path(expand_windows_variables(root_value)).expanduser()
            directories.append(root if root.name.casefold() == "documents" else root / "Documents")

    profiles: list[Path] = []
    user_profile = environment_by_casefold.get("userprofile")
    if user_profile:
        profiles.append(Path(expand_windows_variables(user_profile)).expanduser())
    home_drive = environment_by_casefold.get("homedrive")
    home_path = environment_by_casefold.get("homepath")
    if home_drive and home_path:
        profiles.append(Path(expand_windows_variables(home_drive + home_path)).expanduser())
    profiles.append(home)
    directories.extend(profile / "Documents" for profile in profiles)

    unique: dict[str, Path] = {}
    for directory in directories:
        unique.setdefault(os.path.normcase(str(directory)), directory)
    return tuple(unique.values())


def _config_candidates() -> Iterable[Path]:
    import sys

    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "PCSX2" / "inis" / "PCSX2.ini")
        candidates.extend(
            documents / "PCSX2" / "inis" / "PCSX2.ini"
            for documents in _windows_documents_directories(home)
        )
    elif sys_platform() == "darwin":
        candidates.append(
            home / "Library" / "Application Support" / "PCSX2" / "inis" / "PCSX2.ini"
        )
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        candidates.append(
            (Path(xdg) if xdg else home / ".config") / "PCSX2" / "inis" / "PCSX2.ini"
        )
    # Portable installs commonly keep the data root beside the executable.
    app_root = Path(__file__).resolve().parent
    for root in (app_root, Path.cwd(), Path(sys.executable).resolve().parent):
        candidates.extend((
            root / "inis" / "PCSX2.ini",
            root / "PCSX2" / "inis" / "PCSX2.ini",
        ))
    return candidates


def sys_platform() -> str:
    """Return a stable platform label without importing platform at module load."""
    import sys

    return sys.platform


def discover_installations(
    extra_roots: Iterable[str | os.PathLike[str]] = (),
) -> list[Pcsx2Installation]:
    """Find supported installed/portable PCSX2 configs, preserving distinct roots."""
    configs = list(_config_candidates())
    for root_value in extra_roots:
        root = _resolved(root_value)
        if root.name.lower() == "pcsx2.ini":
            configs.append(root)
        else:
            configs.extend((root / "inis" / "PCSX2.ini", root / "PCSX2.ini"))
    found: dict[str, Pcsx2Installation] = {}
    for config in configs:
        try:
            resolved_config = _resolved(config)
            if not resolved_config.is_file():
                continue
            data_root = _data_root_for_config(resolved_config)
            covers, textures, error = _directories_for_config(resolved_config)
            key = os.path.normcase(str(resolved_config))
            found.setdefault(key, Pcsx2Installation(
                name=f"PCSX2 · {data_root}",
                config_path=resolved_config,
                data_root=data_root,
                covers_directory=covers,
                textures_directory=textures,
                config_error=error,
            ))
        except (OSError, ValueError):
            continue
    return list(found.values())


def _safe_title(title: str) -> str:
    """Apply the platform-specific character substitutions PCSX2 uses for covers."""
    if os.name == "nt":
        pattern = r'[<>:"/\\|?*\x00-\x1f]'
    elif sys_platform() == "darwin":
        pattern = r"[/\*:]"
    else:
        pattern = r'[/\*]'
    value = re.sub(pattern, "_", str(title))
    if os.name == "nt" and value.endswith("."):
        value = value[:-1] + "_"
    return value or ""


def _serial_stems(serial: str) -> tuple[str, ...]:
    normalized = normalize_serial(serial)
    if normalized is None:
        return ()
    prefix, digits = normalized.split("-", 1)
    first, last = digits[:3], digits[3:]
    variants = (
        normalized,
        f"{prefix}_{first}.{last}",
        f"{prefix}_{first}_{last}",
        f"{prefix}-{first}.{last}",
        f"{prefix}-{first}_{last}",
        f"{prefix}{digits}",
        f"{prefix}_{digits}",
    )
    return tuple(dict.fromkeys(variants))


def cover_candidates(
    title: str,
    serial: str,
    crc: str = "",
    *,
    english_title: str = "",
) -> tuple[Path, ...]:
    """Return candidate paths with release-specific names before serial-only names."""
    serial_stems = _serial_stems(serial)
    if not serial_stems and not title.strip():
        return ()
    crc = str(crc or "").strip()
    crc_match = re.fullmatch(r"(?:0[xX])?([0-9A-Fa-f]{8})", crc)
    if crc_match:
        crc = crc_match.group(1).upper()
    else:
        crc = ""
    stem_groups: list[tuple[str, ...]] = []
    if crc:
        stem_groups.append(tuple(f"{stem}_{crc}" for stem in serial_stems))
    stem_groups.append(serial_stems)
    clean_title = _safe_title(title)
    clean_english_title = _safe_title(english_title)
    title_stems = tuple(dict.fromkeys(
        stem for stem in (clean_title, clean_english_title) if stem
    ))
    stem_groups.append(title_stems)
    return tuple(
        Path(stem + extension)
        for stems in stem_groups
        for extension in COVER_EXTENSIONS
        for stem in stems
    )


def _cover_directory_entries(directory: Path) -> dict[str, tuple[Path, ...]]:
    """Index supported names once per directory generation for case-insensitive lookup."""
    stat = directory.stat()
    signature = (stat.st_mtime_ns, stat.st_ino, stat.st_dev)
    key = os.path.normcase(str(directory.absolute()))
    with _COVER_DIRECTORY_CACHE_LOCK:
        cached = _COVER_DIRECTORY_CACHE.get(key)
        if cached and cached[0] == signature:
            _COVER_DIRECTORY_CACHE.move_to_end(key)
            return cached[1]
    matches: dict[str, list[Path]] = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            if Path(entry.name).suffix.casefold() in COVER_EXTENSIONS:
                matches.setdefault(entry.name.casefold(), []).append(directory / entry.name)
    index = {
        name: tuple(sorted(paths, key=lambda path: path.name))
        for name, paths in matches.items()
    }
    with _COVER_DIRECTORY_CACHE_LOCK:
        _COVER_DIRECTORY_CACHE[key] = (signature, index)
        _COVER_DIRECTORY_CACHE.move_to_end(key)
        while len(_COVER_DIRECTORY_CACHE) > 4:
            _COVER_DIRECTORY_CACHE.popitem(last=False)
    return index


def clear_cover_directory_cache() -> None:
    """Force the next local lookup to re-read directory entries."""
    with _COVER_DIRECTORY_CACHE_LOCK:
        _COVER_DIRECTORY_CACHE.clear()


def find_cover(
    covers_directory: str | os.PathLike[str],
    title: str,
    serial: str,
    crc: str = "",
    *,
    english_title: str = "",
) -> Path | None:
    """Find the first valid local image PCSX2 can use for the supplied release."""
    directory = Path(covers_directory).expanduser()
    try:
        entries = _cover_directory_entries(directory)
    except (OSError, ValueError):
        return None
    for candidate in cover_candidates(title, serial, crc, english_title=english_title):
        for path in entries.get(candidate.name.casefold(), ()):
            try:
                if path.is_file() and validate_cover_file(path):
                    return path
            except (OSError, ValueError):
                continue
    return None


def cover_match_diagnostics(
    covers_directory: str | os.PathLike[str], title: str, serial: str, crc: str = "",
) -> str:
    """Explain one release's local lookup without modifying the cover directory."""
    directory = Path(covers_directory).expanduser()
    normalized = normalize_serial(serial)
    crc_match = re.fullmatch(r"(?:0[xX])?([0-9A-Fa-f]{8})", str(crc or "").strip())
    normalized_crc = crc_match.group(1).upper() if crc_match else ""
    try:
        entries = _cover_directory_entries(directory)
    except (OSError, ValueError) as error:
        return (
            f"Cover directory: {directory}\n"
            f"Directory unavailable or unreadable: {error}\n"
            "Choose the effective PCSX2 cover folder or re-detect a profile."
        )
    match = find_cover(directory, title, serial, crc)
    explanation = [
        f"Cover directory: {directory}",
        f"Release serial: {normalized or 'unavailable or invalid'}",
        f"Release CRC: {normalized_crc or 'unavailable or invalid'}",
    ]
    if match is not None:
        stem = match.stem.casefold()
        crc_stems = {
            f"{item}_{normalized_crc}".casefold()
            for item in _serial_stems(serial)
        } if normalized_crc else set()
        if stem in crc_stems:
            kind = "exact serial and CRC"
        elif stem in {item.casefold() for item in _serial_stems(serial)}:
            kind = "serial-only fallback"
        else:
            kind = "title fallback"
        explanation.append(f"Matched {kind}: {match.name}")
    else:
        explanation.append("No valid matching local artwork was found.")
    candidate_names = {candidate.name.casefold() for candidate in cover_candidates(title, serial, crc)}
    unmatched_count = sum(
        len(paths) for name, paths in entries.items() if name not in candidate_names
    )
    unmatched = heapq.nsmallest(
        5, (path.name for name, paths in entries.items() if name not in candidate_names
            for path in paths), key=str.casefold,
    )
    explanation.append(f"Other supported filenames: {unmatched_count:,}")
    if unmatched:
        explanation.append("Examples not matched to this release: " + ", ".join(unmatched))
    return "\n".join(explanation)


def validate_cover_bytes(data: bytes, *, filename: str = "cover") -> str:
    """Validate bounded image content and return its actual supported image format."""
    if not data or len(data) > MAX_COVER_BYTES:
        raise ValueError("Cover image is empty or exceeds the 8 MiB limit.")
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width < 1 or image.height < 1 or image.width * image.height > MAX_COVER_PIXELS:
                raise ValueError("Cover image exceeds the 4 million pixel limit.")
            image.verify()
            return (image.format or Path(filename).suffix.lstrip(".")).upper()
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError("Downloaded file is not a valid JPEG, PNG, or WebP cover.") from error


def validate_cover_file(path: str | os.PathLike[str]) -> bool:
    cover_path = Path(path)
    if cover_path.stat().st_size > MAX_COVER_BYTES:
        return False
    with cover_path.open("rb") as stream:
        data = stream.read(MAX_COVER_BYTES + 1)
    validate_cover_bytes(data, filename=cover_path.name)
    return True


def assign_cover(
    covers_directory: str | os.PathLike[str],
    serial: str,
    source_path: str | os.PathLike[str],
    *,
    crc: str = "",
) -> Path:
    """Copy a validated local image into PCSX2's cover directory without replacement."""
    normalized = normalize_serial(serial)
    if normalized is None:
        raise ValueError("A valid game serial is required to assign a cover.")
    crc_value = str(crc or "").strip()
    if crc_value:
        match = re.fullmatch(r"(?:0[xX])?([0-9A-Fa-f]{8})", crc_value)
        if match is None:
            raise ValueError("CRC must contain exactly eight hexadecimal digits.")
        crc_value = match.group(1).upper()
    try:
        source = Path(source_path).expanduser()
        extension = source.suffix.lower()
    except (TypeError, ValueError, OSError) as error:
        raise ValueError("A valid source image path is required.") from error
    if extension not in COVER_EXTENSIONS:
        raise ValueError("Unsupported PCSX2 cover extension.")
    try:
        with source.open("rb") as stream:
            data = stream.read(MAX_COVER_BYTES + 1)
        actual_format = validate_cover_bytes(data, filename=source.name)
    except ValueError:
        raise
    except (OSError, TypeError) as error:
        raise ValueError("The source cover is unavailable or unreadable.") from error
    expected_format = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[extension]
    if actual_format != expected_format:
        raise ValueError("Cover content does not match its file extension.")

    directory = Path(covers_directory).expanduser()
    stem = normalized + (f"_{crc_value}" if crc_value else "")
    destination = directory / f"{stem}{extension}"
    directory.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(destination)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=directory, prefix=".pcsx2-cover-", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            os.link(temporary_path, destination)
        except FileExistsError:
            raise FileExistsError(destination) from None
        return destination
    except OSError as error:
        if isinstance(error, FileExistsError):
            raise
        raise ValueError("The source cover could not be copied.") from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

def render_download_url(template: str, serial: str) -> str:
    normalized = normalize_serial(serial)
    if normalized is None:
        raise ValueError("A valid game serial is required to download a cover.")
    if "${serial}" not in template and "{serial}" not in template:
        raise ValueError("The cover source must contain a serial placeholder.")
    encoded_serial = urllib.parse.quote(normalized, safe="-")
    url = template.replace("${serial}", encoded_serial).replace("{serial}", encoded_serial)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError("Cover sources must use HTTPS.")
    return url


def download_cover(
    covers_directory: str | os.PathLike[str],
    serial: str,
    *,
    source_template: str = DEFAULT_2D_SOURCE,
    extension: str = ".jpg",
    cancel_event: threading.Event | None = None,
    timeout: float = 15,
) -> Path:
    """Fetch, validate, and atomically publish one cover without replacing a file."""
    extension = extension.lower()
    if extension not in COVER_EXTENSIONS:
        raise ValueError("Unsupported PCSX2 cover extension.")
    url = render_download_url(source_template, serial)
    destination_dir = Path(covers_directory).expanduser()
    destination = destination_dir / f"{normalize_serial(serial)}{extension}"
    if destination.exists():
        raise FileExistsError(destination)
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Cover download cancelled.")
    destination_dir.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url, headers={"User-Agent": "PS2-Texture-Database/cover-artwork"},
    )
    temporary_path: Path | None = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if urllib.parse.urlsplit(response.geturl()).scheme.lower() != "https":
                raise ValueError("Cover source redirected away from HTTPS.")
            data = bytearray()
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Cover download cancelled.")
                chunk = response.read(min(64 * 1024, MAX_COVER_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_COVER_BYTES:
                    raise ValueError("Cover image exceeds the 8 MiB download limit.")
        image_format = validate_cover_bytes(bytes(data), filename=destination.name)
        expected = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[extension]
        if image_format != expected:
            raise ValueError("Cover content does not match the selected PCSX2 file extension.")
        with tempfile.NamedTemporaryFile(
            dir=destination_dir, prefix=".pcsx2-cover-", suffix=".tmp", delete=False,
        ) as temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cover download cancelled.")
        try:
            os.link(temporary_path, destination)
        except FileExistsError:
            raise FileExistsError(destination) from None
        return destination
    except urllib.error.HTTPError:
        raise
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
