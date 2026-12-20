"""Conservative PS2 serial and texture-folder identification helpers.

Serials are normalized as ``SLUS-20312``. A matching serial is a plausible
catalog number, not proof that a game exists or is a PS2 game: some prefixes
are also used by other PlayStation systems.
"""

import os
import re


# Known PlayStation product-code prefixes used on PS2 releases and discs.
_PREFIXES = (
    "SLUS", "SLES", "SLPS", "SLPM", "SLKA", "SLAJ",
    "SCUS", "SCES", "SCPS", "SCAJ", "SCKA",
    "SLED", "SLUD", "SCED", "PCPX", "PBPX",
)
_SERIAL_BODY = (
    r"(?P<prefix>" + "|".join(_PREFIXES)
    + r")[ ._-]*(?P<first>[0-9]{3})[ ._-]*(?P<last>[0-9]{2})"
)
_SERIAL = re.compile(_SERIAL_BODY, re.IGNORECASE | re.ASCII)
_SERIAL_IN_COMPONENT = re.compile(
    r"(?<![A-Za-z0-9])" + _SERIAL_BODY + r"(?![A-Za-z0-9])",
    re.IGNORECASE | re.ASCII,
)

_KNOWN_TITLES = {
    "SCUS-97328": "God of War",
    "SCUS-97481": "God of War II",
    "SLUS-20312": "Grand Theft Auto III",
    "SLUS-20552": "Grand Theft Auto: Vice City",
    "SLUS-20946": "Grand Theft Auto: San Andreas",
}

_DUMP_COMPONENTS = frozenset({
    "dump", "dumps", "dumped", "dumped textures", "texture dump", "texture dumps",
    "organized", "organized textures", "organized dump", "organized dumps",
    "organised", "organised textures", "organised dump", "organised dumps",
})
_REPLACEMENT_COMPONENTS = frozenset({
    "replacement", "replacements", "replacement texture", "replacement textures",
})


def _format_serial(match: re.Match[str]) -> str:
    return f"{match['prefix'].upper()}-{match['first']}{match['last']}"


def normalize_serial(value: str) -> str | None:
    """Normalize a standalone plausible serial, or return None for invalid input."""
    match = _SERIAL.fullmatch(value.strip())
    return _format_serial(match) if match else None


def extract_serials(path: str | os.PathLike[str]) -> tuple[str, ...]:
    """Return distinct plausible serials in path order, including the basename.

    Both Windows and POSIX separators are recognized on every platform.
    """
    components = re.split(r"[/\\]", os.fspath(path))
    serials = dict.fromkeys(
        _format_serial(match)
        for component in components
        for match in _SERIAL_IN_COMPONENT.finditer(component)
    )
    return tuple(serials)


def extract_serial(path: str | os.PathLike[str]) -> str | None:
    """Return the serial only when the path contains one distinct candidate."""
    serials = extract_serials(path)
    return serials[0] if len(serials) == 1 else None


def known_title(serial: str) -> str | None:
    """Return a vetted title for a standalone serial, or None when unknown."""
    normalized = normalize_serial(serial)
    return _KNOWN_TITLES.get(normalized) if normalized else None


def serial_for_title(name: str) -> str | None:
    """Return a serial for an exact, case-insensitive, unambiguous known title."""
    title = name.strip().casefold()
    matches = [
        serial for serial, known in _KNOWN_TITLES.items()
        if known.casefold() == title
    ]
    return matches[0] if len(matches) == 1 else None


def classify_folder(path: str | os.PathLike[str]) -> str | None:
    """Classify a directory path as 'dump', 'replacement', or None.

    Only complete, explicitly recognized directory names count. The deepest
    recognized component wins when layouts nest one category inside another.
    Pass a file's parent directory rather than the file itself.
    """
    for component in reversed(re.split(r"[/\\]", os.fspath(path))):
        name = " ".join(re.split(r"[\s_-]+", component.strip().casefold()))
        if name in _DUMP_COMPONENTS:
            return "dump"
        if name in _REPLACEMENT_COMPONENTS:
            return "replacement"
    return None
