"""Conservative PS2 serial and texture-folder identification helpers.

Serials are normalized as ``SLUS-20312``. A matching serial is a plausible
catalog number, not proof that a game exists or is a PS2 game: some prefixes
are also used by other PlayStation systems.
"""

import csv
import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any


# Known PlayStation product-code prefixes used on PS2 releases and discs.
_PREFIXES = (
    "SLUS", "SLES", "SLPS", "SLPM", "SLKA", "SLAJ",
    "SCUS", "SCES", "SCPS", "SCAJ", "SCKA", "SCCS",
    "SLED", "SLUD", "SCED", "PCPX", "PBPX", "PAPX",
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

# Serial/title pairs checked against the PCSX2 game index:
# https://github.com/PCSX2/pcsx2/blob/a0bee91d7894c2b18c9bd5dee5577edb0d2c2fbf/bin/resources/GameIndex.yaml
_KNOWN_TITLES = {
    "SCUS-97328": "Gran Turismo 4",
    "SCUS-97399": "God of War",
    "SCUS-97481": "God of War II",
    "SLES-50358": "Devil May Cry",
    "SLES-50385": "Metal Gear Solid 2: Sons of Liberty",
    "SLES-82032": "Metal Gear Solid 3: Snake Eater",
    "SLPS-25198": "Kingdom Hearts: Final Mix",
    "SLPS-25250": "Final Fantasy X-2",
    "SLUS-20062": "Grand Theft Auto III",
    "SLUS-20144": "Metal Gear Solid 2: Sons of Liberty",
    "SLUS-20312": "Final Fantasy X",
    "SLUS-20552": "Grand Theft Auto: Vice City",
    "SLUS-20669": "Resident Evil: Dead Aim",
    "SLUS-20777": "Obscure",
    "SLUS-20946": "Grand Theft Auto: San Andreas",
}

_DUMP_COMPONENTS = frozenset({
    "dump", "dumps", "dumped",
    "dump texture", "dump textures", "dumped texture", "dumped textures",
    "texture dump", "texture dumps", "texture dumped", "textures dumped",
    "organized", "organized texture", "organized textures",
    "organized dump", "organized dumps", "organized dumped textures",
    "organized texture dump", "organized texture dumps",
    "dump organized", "dumps organized", "dumped textures organized",
    "dump not organized", "dumps not organized",
    "unorganized dump", "unorganized dumps",
    "sorted dump", "sorted dumps",
    "texture dump organized", "texture dumps organized",
    "organised", "organised texture", "organised textures",
    "organised dump", "organised dumps", "organised dumped textures",
    "organised texture dump", "organised texture dumps",
    "dump organised", "dumps organised", "dumped textures organised",
    "dump not organised", "dumps not organised",
    "unorganised dump", "unorganised dumps",
    "sorted dump", "sorted dumps",
    "texture dump organised", "texture dumps organised",
})
_REPLACEMENT_COMPONENTS = frozenset({
    "replacement", "replacements", "replacement texture", "replacement textures",
    "texture replacement", "texture replacements",
    "organized replacement", "organized replacements",
    "organized replacement texture", "organized replacement textures",
    "replacement organized", "replacements organized",
    "organised replacement", "organised replacements",
    "organised replacement texture", "organised replacement textures",
    "replacement organised", "replacements organised",
})


def normalize_folder_component(value: str) -> str:
    """Normalize one directory label for exact folder-rule matching."""
    return " ".join(re.split(r"[\s_-]+", value.strip().casefold()))


_SEMANTIC_FOLDER_CATEGORIES = {
    "characters": "characters", "character": "characters",
    "npcs": "character.npc", "npc": "character.npc",
    "enemies": "character.enemies", "enemy": "character.enemies",
    "creatures": "character.creatures", "creature": "character.creatures",
    "playable character": "character.playable",
    "playable characters": "character.playable",
    "locations": "locations", "location": "locations",
    "regions": "location.regions", "region": "location.regions",
    "worlds": "location.worlds", "world": "location.worlds",
    "levels": "location.levels", "level": "location.levels",
    "towns": "location.towns", "town": "location.towns",
    "rooms": "location.rooms", "room": "location.rooms",
    "areas": "locations", "area": "locations",
    "dungeons": "location.levels", "dungeon": "location.levels",
    "stages": "location.levels", "stage": "location.levels",
    "buildings": "buildings", "building": "buildings",
    "houses": "building.houses", "house": "building.houses",
    "interiors": "building.interior", "interior": "building.interior",
    "exteriors": "building.exterior", "exterior": "building.exterior",
    "architecture": "architecture",
    "environment": "environment", "environments": "environment",
    "terrain": "environment.terrain",
    "vegetation": "environment.vegetation", "objects": "objects", "object": "objects",
    "props": "objects", "prop": "objects", "equipment": "equipment",
    "weapons": "equipment", "weapon": "equipment",
    "armor": "equipment", "armour": "equipment",
    "armors": "equipment", "armours": "equipment",
    "effects": "effects", "effect": "effects",
    "interface": "interface", "interfaces": "interface", "ui": "interface",
    "lighting": "lighting", "animation": "animation", "animations": "animation",
}

_SEMANTIC_ENTITY_FOLDERS = {
    "characters": "Character", "character": "Character",
    "npcs": "Character", "npc": "Character",
    "playable character": "Character", "playable characters": "Character",
    "enemies": "Creature", "enemy": "Creature",
    "creatures": "Creature", "creature": "Creature",
    "locations": "Location", "location": "Location",
    "regions": "Location", "region": "Location",
    "worlds": "Location", "world": "Location",
    "levels": "Location", "level": "Location",
    "towns": "Location", "town": "Location",
    "areas": "Location", "area": "Location",
    "dungeons": "Location", "dungeon": "Location",
    "stages": "Location", "stage": "Location",
    "buildings": "Building", "building": "Building",
    "houses": "Building", "house": "Building",
    "rooms": "Room", "room": "Room",
    "interiors": "Room", "interior": "Room",
    "equipment": "Equipment", "weapons": "Equipment", "weapon": "Equipment",
    "armor": "Equipment", "armour": "Equipment",
    "armors": "Equipment", "armours": "Equipment",
    "objects": "Object", "object": "Object", "props": "Object", "prop": "Object",
}

_SEMANTIC_USAGE_CONTEXTS = {
    "interiors": "interior", "interior": "interior", "inside": "interior",
    "exteriors": "exterior", "exterior": "exterior", "outside": "exterior",
    "portraits": "portrait", "portrait": "portrait",
    "heads": "head", "head": "head", "faces": "face", "face": "face",
    "eyes": "eyes", "eye": "eyes", "hair": "hair",
    "limbs": "limbs", "limb": "limbs", "wings": "wings", "wing": "wings",
    "tails": "tail", "tail": "tail", "clothing": "clothing", "outfit": "clothing",
    "icons": "icon", "icon": "icon",
    "inventory": "inventory", "menus": "menu", "menu": "menu",
    "cutscenes": "cutscene", "cutscene": "cutscene",
    "gameplay": "gameplay",
    "normal": "normal map", "normals": "normal map", "normal map": "normal map",
    "interior room": "interior", "interior rooms": "interior",
    "outdoor": "exterior", "outdoors": "exterior",
    "specular": "specular", "emissive": "emissive", "collision": "collision",
}

_SEMANTIC_MATERIALS = {
    "wood": "wood", "wooden": "wood", "stone": "stone",
    "brick": "brick", "bricks": "brick", "metal": "metal",
    "glass": "glass", "fabric": "fabric", "cloth": "fabric",
    "leather": "leather", "water": "water",
    "aluminum": "aluminum", "aluminium": "aluminum",
    "concrete": "concrete", "cement": "concrete",
    "sand": "sand", "soil": "soil", "dirt": "soil", "earth": "soil",
    "snow": "snow", "ice": "ice", "skin": "skin", "flesh": "skin",
    "ceramic": "ceramic", "plastic": "plastic", "rubber": "rubber",
}

_SEMANTIC_TEXTURE_ROLES = {
    "full body": "Full body atlas", "full body atlas": "Full body atlas",
    "head": "Head", "heads": "Head", "face": "Face", "faces": "Face",
    "eye": "Eyes", "eyes": "Eyes", "hair": "Hair", "limb": "Limbs",
    "limbs": "Limbs", "wing": "Wings", "wings": "Wings", "tail": "Tail",
    "tails": "Tail", "clothing": "Clothing", "outfit": "Clothing",
    "object atlas": "Object atlas", "environment atlas": "Environment atlas",
    "sprite atlas": "Sprite atlas", "roof": "Roof", "roofs": "Roof",
    "wall": "Wall", "walls": "Wall", "floor": "Floor", "floors": "Floor",
    "ceiling": "Ceiling", "ceilings": "Ceiling", "door": "Door", "doors": "Door",
    "window": "Window", "windows": "Window",
    "furniture": "Furniture", "ground": "Ground",
    "surface detail": "Surface detail", "alpha mask": "Alpha mask",
    "alpha masks": "Alpha mask", "transparency mask": "Transparency mask",
    "transparency masks": "Transparency mask", "lightmap": "Lightmap",
    "lightmaps": "Lightmap", "shadow": "Shadow", "shadows": "Shadow",
    "reflection": "Reflection", "reflections": "Reflection",
    "highlight": "Highlight", "highlights": "Highlight",
    "decal": "Decal", "decals": "Decal", "detail overlay": "Detail overlay",
    "detail overlays": "Detail overlay", "animation frame": "Animation frame",
    "animation frames": "Animation frame",
    "diffuse": "Diffuse", "diffuse map": "Diffuse",
    "albedo": "Diffuse", "albedo map": "Diffuse",
    "base color": "Diffuse", "base color map": "Diffuse",
    "normal map": "Normal map", "normalmap": "Normal map",
    "bump": "Bump", "bump map": "Bump", "bumpmap": "Bump",
    "roughness": "Roughness", "roughness map": "Roughness",
    "specular map": "Specular", "emissive map": "Emissive",
    "ambient occlusion": "Ambient occlusion", "ao": "Ambient occlusion",
    "height map": "Height", "opacity map": "Opacity",
    "torso": "Torso", "arms": "Arms", "arm": "Arms",
    "legs": "Legs", "leg": "Legs", "hands": "Hands", "hand": "Hands",
    "feet": "Feet", "foot": "Feet", "mouth": "Mouth", "teeth": "Teeth",
}

_NON_ENTITY_FOLDER_LABELS = {
    "texture", "textures", "image", "images", "files", "assets",
    "dump", "dumps", "replacement", "replacements", "material", "materials",
} | set(_SEMANTIC_TEXTURE_ROLES) | set(_SEMANTIC_MATERIALS) | _DUMP_COMPONENTS | _REPLACEMENT_COMPONENTS


def suggest_semantic_folder_categories(
    components: list[str],
    rules: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
    *,
    game_context: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Suggest reviewable categories and entity context from local folder evidence."""
    def path_matches(pattern: list[str], candidate: list[str]) -> bool:
        normalized_pattern = [
            part if part in ("*", "**") else normalize_folder_component(part)
            for part in pattern
        ]
        normalized_candidate = [normalize_folder_component(part) for part in candidate]
        memo: dict[tuple[int, int], bool] = {}

        def match(pattern_index: int, candidate_index: int) -> bool:
            key = (pattern_index, candidate_index)
            if key in memo:
                return memo[key]
            if pattern_index == len(normalized_pattern):
                result = candidate_index == len(normalized_candidate)
            elif normalized_pattern[pattern_index] == "**":
                result = match(pattern_index + 1, candidate_index) or (
                    candidate_index < len(normalized_candidate)
                    and match(pattern_index, candidate_index + 1)
                )
            else:
                result = (
                    candidate_index < len(normalized_candidate)
                    and normalized_pattern[pattern_index] in ("*", normalized_candidate[candidate_index])
                    and match(pattern_index + 1, candidate_index + 1)
                )
            memo[key] = result
            return result

        return match(0, 0)

    custom: list[tuple[dict[str, Any], set[str]]] = []
    for rule in rules:
        if (
            isinstance(rule, dict) and isinstance(rule.get("name"), str)
            and isinstance(rule.get("category_id"), str) and rule["category_id"]
        ):
            parent = rule.get("parent")
            ancestors = rule.get("ancestors", ())
            pattern = rule.get("path_pattern", ())
            game_serial = rule.get("game_serial")
            release_id = rule.get("release_id")
            if (
                ("parent" in rule and (
                    not isinstance(parent, str) or not parent.strip()
                ))
                or ("ancestors" in rule and (
                    not isinstance(ancestors, (list, tuple))
                    or any(not isinstance(item, str) or not item.strip()
                           for item in ancestors)
                ))
                or ("path_pattern" in rule and (
                    not isinstance(pattern, (list, tuple))
                    or len(pattern) > 32
                    or any(
                        not isinstance(part, str) or not part.strip()
                        or (part not in ("*", "**") and
                            any(char in part for char in "/\\\x00"))
                        for part in pattern
                    )
                ))
                or ("game_serial" in rule and (
                    not isinstance(game_serial, str)
                    or normalize_serial(game_serial) is None
                ))
                or ("release_id" in rule and (
                    not isinstance(release_id, str)
                    or not release_id.strip() or len(release_id) > 512
                    or "\x00" in release_id
                ))
            ):
                continue
            labels = [rule["name"]]
            aliases = rule.get("aliases", ())
            if isinstance(aliases, (list, tuple)):
                labels.extend(alias for alias in aliases if isinstance(alias, str))
            normalized_labels = {
                normalize_folder_component(label) for label in labels
                if normalize_folder_component(label)
            }
            if normalized_labels:
                custom.append((rule, normalized_labels))
    suggestions = []
    seen = set()
    context = game_context or {}
    for component_index, component in enumerate(components):
        normalized = normalize_folder_component(component)
        categories = []
        if normalized in _SEMANTIC_FOLDER_CATEGORIES:
            categories.append(("builtin:" + _SEMANTIC_FOLDER_CATEGORIES[normalized], "medium"))
        for rule, labels in custom:
            if normalized not in labels:
                continue
            required_serial = rule.get("game_serial")
            if required_serial and normalize_serial(
                str(context.get("game_serial") or "")
            ) != normalize_serial(required_serial):
                continue
            required_release = rule.get("release_id")
            if required_release and context.get(
                "release_id", context.get("game_id", "")
            ) != required_release:
                continue
            parent = rule.get("parent")
            if isinstance(parent, str) and (
                component_index == 0
                or normalize_folder_component(components[component_index - 1])
                != normalize_folder_component(parent)
            ):
                continue
            ancestors = rule.get("ancestors", ())
            if isinstance(ancestors, (list, tuple)) and any(
                not any(
                    normalize_folder_component(required) ==
                    normalize_folder_component(actual)
                    for actual in components[:component_index]
                )
                for required in ancestors if isinstance(required, str)
            ):
                continue
            pattern = rule.get("path_pattern")
            if isinstance(pattern, (list, tuple)) and pattern and not path_matches(
                list(pattern), components[:component_index + 1]
            ):
                continue
            categories.append((rule["category_id"], "high"))
        for category, confidence in categories:
            if category not in seen:
                seen.add(category)
                suggestion = {
                    "category_id": category,
                    "confidence": confidence,
                    "evidence": f"Exact folder label: {component}",
                    "folder_component": component,
                }
                entity_type = _SEMANTIC_ENTITY_FOLDERS.get(normalized)
                candidate_index = component_index + 1
                roles = list(dict.fromkeys(
                    _SEMANTIC_TEXTURE_ROLES[normalize_folder_component(part)]
                    for part in components[candidate_index:]
                    if normalize_folder_component(part) in _SEMANTIC_TEXTURE_ROLES
                ))
                if len(roles) == 1:
                    suggestion["role"] = roles[0]
                    suggestion["evidence"] += f"; exact descendant role: {roles[0]}"
                elif roles:
                    suggestion["evidence"] += (
                        "; conflicting exact descendant roles: " + ", ".join(roles)
                    )
                if entity_type and candidate_index < len(components):
                    candidate = components[candidate_index].strip()
                    candidate_normalized = normalize_folder_component(candidate)
                    if (
                        candidate and len(candidate) <= 120
                        and candidate_normalized not in _SEMANTIC_FOLDER_CATEGORIES
                        and candidate_normalized not in _NON_ENTITY_FOLDER_LABELS
                        and not any(char in "/\\\x00" for char in candidate)
                    ):
                        suggestion["entity_name"] = candidate
                        suggestion["entity_type"] = entity_type
                        descendants = [
                            normalize_folder_component(part)
                            for part in components[candidate_index + 1:]
                        ]
                        contexts = list(dict.fromkeys(
                            _SEMANTIC_USAGE_CONTEXTS[part] for part in descendants
                            if part in _SEMANTIC_USAGE_CONTEXTS
                        ))
                        materials = list(dict.fromkeys(
                            _SEMANTIC_MATERIALS[part] for part in descendants
                            if part in _SEMANTIC_MATERIALS
                        ))
                        if len(materials) == 1:
                            contexts.append(f"material: {materials[0]}")
                        if contexts:
                            suggestion["usage_context"] = "; ".join(contexts)
                suggestions.append(suggestion)
    return suggestions


def _format_serial(match: re.Match[str]) -> str:
    return f"{match['prefix'].upper()}-{match['first']}{match['last']}"


def normalize_serial(value: str) -> str | None:
    """Normalize a standalone plausible serial, or return None for invalid input."""
    match = _SERIAL.fullmatch(value.strip())
    return _format_serial(match) if match else None


def _read_serial_database_candidates(path: Path) -> dict[str, tuple[str, ...]]:
    """Read distinct titles for each supported serial from the supplied database."""
    titles: dict[str, dict[str, str]] = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";")
        if not reader.fieldnames or not {"GameID", "Name"}.issubset(reader.fieldnames):
            raise ValueError("Serial database must contain GameID and Name columns.")
        for row in reader:
            serial = normalize_serial(row.get("GameID") or "")
            title = (row.get("Name") or "").strip()
            if serial and title:
                titles.setdefault(serial, {}).setdefault(title.casefold(), title)
    return {serial: tuple(names.values()) for serial, names in titles.items()}


def _read_serial_database(path: Path) -> dict[str, str]:
    """Read unambiguous supported serial/title pairs from the supplied database."""
    return {serial: names[0] for serial, names in _read_serial_database_candidates(path).items()
            if len(names) == 1}


@lru_cache(maxsize=1)
def _database_titles() -> dict[str, str]:
    path = Path(__file__).resolve().parent / "assets" / "ps2-serials.csv"
    try:
        return _read_serial_database(path)
    except (OSError, UnicodeError, csv.Error, ValueError):
        return {}


@lru_cache(maxsize=1)
def _database_title_conflicts() -> dict[str, tuple[str, ...]]:
    path = Path(__file__).resolve().parent / "assets" / "ps2-serials.csv"
    try:
        return {serial: names for serial, names in _read_serial_database_candidates(path).items()
                if len(names) > 1}
    except (OSError, UnicodeError, csv.Error, ValueError):
        return {}


def conflicting_database_titles(serial: str) -> tuple[str, ...]:
    """Return unverified conflicting bundled titles for a standalone serial."""
    normalized = normalize_serial(serial)
    return _database_title_conflicts().get(normalized, ()) if normalized else ()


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


def title_from_serial_folder(path: str | os.PathLike[str]) -> str | None:
    """Return a user-provided title beside an unambiguous serial, or None.

    Pass a directory path; both Windows and POSIX separators are supported.
    The result is a folder label, not a verified or known catalog title.
    Conflicting labels in different components are treated as ambiguous.
    """
    if extract_serial(path) is None:
        return None

    generic_words = {
        "dump", "dumps", "dumped", "replacement", "replacements",
        "organized", "organised", "texture", "textures", "ps2", "game",
        "games", "folder", "folders", "usa", "us", "europe", "eu",
        "japan", "jp", "uk", "asia", "australia", "world", "pal", "ntsc",
    }
    titles = {}
    for component in re.split(r"[/\\]", os.fspath(path)):
        matches = list(_SERIAL_IN_COMPONENT.finditer(component))
        if not matches:
            continue
        label = component
        for match in reversed(matches):
            start, end = match.span()
            if start and end < len(label) and (label[start - 1], label[end]) in {
                ("[", "]"), ("(", ")"), ("{", "}"),
            }:
                start -= 1
                end += 1
            label = label[:start] + label[end:]
        label = label.strip(" \t\r\n-_.")
        without_revision = re.sub(
            r"\b(?:rev(?:ision)?|v(?:ersion)?|disc|disk)[\s_.-]*"
            r"(?:\d+(?:[._]\d+)*|[a-z])\b",
            "", label, flags=re.IGNORECASE,
        )
        without_region = re.sub(
            r"(?<![^\W_])(?:ntsc[\s_.-]+(?:u(?:[\s_.-]*c)?|[je])"
            r"|pal[\s_.-]+[uje])(?![^\W_])",
            "", without_revision, flags=re.IGNORECASE,
        )
        words = re.findall(r"[^\W_]+", without_region.casefold())
        if not words or all(word in generic_words for word in words):
            continue
        titles.setdefault(label.casefold(), label)
    return next(iter(titles.values())) if len(titles) == 1 else None


def known_title(serial: str) -> str | None:
    """Return a title suggestion for a standalone serial, or None when unknown."""
    normalized = normalize_serial(serial)
    return (_KNOWN_TITLES.get(normalized) or _database_titles().get(normalized)) if normalized else None


def serial_for_title(name: str) -> str | None:
    """Return a serial for an exact, case-insensitive, unambiguous known title."""
    title = name.strip().casefold()
    titles = {**_database_titles(), **_KNOWN_TITLES}
    matches = [
        serial for serial, known in titles.items()
        if known.casefold() == title
    ]
    return matches[0] if len(matches) == 1 else None


def classify_folder(
    path: str | os.PathLike[str],
    rules: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
) -> str | None:
    """Classify a directory path as 'dump', 'replacement', or None.

    Only complete, explicitly recognized directory names count. The deepest
    recognized component wins when layouts nest one category inside another.
    Pass a file's parent directory rather than the file itself.
    """
    custom = {
        normalize_folder_component(rule["name"]): rule["source_kind"]
        for rule in rules
        if isinstance(rule, dict)
        and isinstance(rule.get("name"), str)
        and rule.get("source_kind") in ("dump", "replacement")
    }
    for component in reversed(re.split(r"[/\\]", os.fspath(path))):
        name = normalize_folder_component(component)
        if name in custom:
            return custom[name]
        if name in _DUMP_COMPONENTS:
            return "dump"
        if name in _REPLACEMENT_COMPONENTS:
            return "replacement"
    return None


def classify_folder_location(
    path: str | os.PathLike[str],
    rules: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
    *,
    source_kind: str | None = None,
) -> dict[str, str]:
    """Describe exact folder-name evidence without treating it as confirmation."""
    components = [
        normalize_folder_component(part)
        for part in re.split(r"[/\\]", os.fspath(path))
        if normalize_folder_component(part)
    ]
    source_kind = (
        source_kind if source_kind in ("dump", "replacement")
        else classify_folder(path, rules) or "unknown"
    )
    dump_organized = {
        "organized", "organised", "organized dump", "organized dumps",
        "organised dump", "organised dumps", "sorted dump", "sorted dumps",
        "organized texture", "organized textures",
        "organised texture", "organised textures",
        "organized dumped textures", "organised dumped textures",
        "organized texture dump", "organised texture dump",
        "organized texture dumps", "organised texture dumps",
        "dumps organized", "dumps organised", "dump organized", "dump organised",
        "dumped textures organized", "dumped textures organised",
        "texture dump organized", "texture dump organised",
        "texture dumps organized", "texture dumps organised",
    }
    dump_unorganized = {
        "unorganized", "unorganised", "unorganized dump", "unorganized dumps",
        "unorganised dump", "unorganised dumps", "dump not organized",
        "dumps not organized", "dump not organised", "dumps not organised",
    }
    backup = {
        "backup", "backups", "backup replacement", "backup replacements",
        "replacement backup", "replacement backups",
    }
    work_in_progress = {
        "wip", "work in progress", "wip replacement", "wip replacements",
        "replacement wip", "replacement wips", "work in progress replacement",
        "work in progress replacements", "draft replacement", "draft replacements",
    }
    active = {
        "active", "active replacement", "active replacements",
        "current replacement", "current replacements",
    }
    inactive = {
        "inactive", "inactive replacement", "inactive replacements",
        "disabled", "disabled replacement", "disabled replacements",
        "archived", "archived replacement", "archived replacements",
    }
    organization_signals = set()
    location_signals = set()
    for component in components:
        if source_kind == "dump":
            if component in dump_organized:
                organization_signals.add("organized")
            if component in dump_unorganized:
                organization_signals.add("unorganized")
        elif source_kind == "replacement":
            if component in backup:
                location_signals.add("backup")
            if component in work_in_progress:
                location_signals.add("work in progress")
            if component in active:
                location_signals.add("active")
            if component in inactive:
                location_signals.add("inactive")

    organization = (
        next(iter(organization_signals))
        if len(organization_signals) == 1 else
        "conflicting evidence" if organization_signals else "unspecified"
    )
    location = (
        next(iter(location_signals))
        if len(location_signals) == 1 else
        "conflicting evidence" if location_signals else "unspecified"
    )
    return {
        "source_kind": source_kind,
        "dump_organization": organization,
        "replacement_location": location,
    }


def local_file_parent(path: str | os.PathLike[str]) -> str:
    """Return a file's parent using Windows syntax when the path is Windows-shaped."""
    value = os.fspath(path)
    windows_path = "\\" in value or bool(
        re.match(r"^[A-Za-z]:[/\\]", value)
    )
    return str(PureWindowsPath(value).parent if windows_path else PurePosixPath(value).parent)


def local_file_name(path: str | os.PathLike[str]) -> str:
    """Return a filename consistently for POSIX and Windows local-path strings."""
    value = os.fspath(path)
    windows_path = "\\" in value or bool(
        re.match(r"^[A-Za-z]:[/\\]", value)
    )
    return PureWindowsPath(value).name if windows_path else PurePosixPath(value).name


def suggest_folder_classifications(
    paths: list[str],
    rules: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
    *,
    known_folder_names: set[str] | None = None,
) -> list[dict[str, str | int]]:
    """Suggest exact-name source rules from unrecognized nested folder labels."""
    custom = known_folder_names if known_folder_names is not None else {
        normalize_folder_component(rule["name"])
        for rule in rules
        if isinstance(rule, dict) and isinstance(rule.get("name"), str)
    }
    counts: Counter[tuple[str, str]] = Counter()
    labels: dict[str, str] = {}
    for path in paths:
        components = re.split(r"[/\\]", path)
        for component in components:
            normalized = normalize_folder_component(component)
            if (
                not normalized or normalized in custom
                or normalized in _DUMP_COMPONENTS
                or normalized in _REPLACEMENT_COMPONENTS
            ):
                continue
            tokens = set(normalized.split())
            dump_signal = bool(tokens & {"dump", "dumps", "dumped"})
            replacement_signal = bool(tokens & {"replacement", "replacements"})
            if dump_signal == replacement_signal:
                continue
            source_kind = "dump" if dump_signal else "replacement"
            counts[(normalized, source_kind)] += 1
            labels.setdefault(normalized, component.strip())
    suggestions = [
        {
            "name": labels[name],
            "source_kind": source_kind,
            "count": count,
        }
        for (name, source_kind), count in counts.most_common(100)
    ]
    return suggestions
