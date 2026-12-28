"""Test-only synthetic Portable Manifest v1 fixture builder and regression suite.

The checked-in example is used as the unmodified seed. Every added texture, PCSX2
target, serial, CRC, game title, hash, entity, and classification is fictional
test data; fictional games use PS2-shaped SLUS/SLES serials and fictional titles.
"""

import hashlib
import json
import shutil
import tempfile
import unittest
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import database
from database import SQLiteCatalog


ROOT = Path(__file__).parent
SEED_MANIFEST = ROOT / "examples" / "portable-manifest-v1.json"
FIXTURE_MANIFEST = ROOT / "examples" / "portable-manifest-v1-synthetic.json"
FIXTURE_CATALOG_ID = "11111111-1111-4111-8111-111111111111"
FIXTURE_TIME = "2026-01-02 03:04:05"
SHARED_IMAGE_HASH = "a" * 64
AMBER_VALE_SERIAL = "SLUS-99999"
SILVER_COAST_SERIAL = "SLES-99998"


def _stable_uuid4():
    counter = 1
    while True:
        yield uuid.UUID(int=counter, version=4)
        counter += 1


def _record(
    identifier,
    *,
    game,
    serial,
    crc,
    region,
    revision,
    filename,
    target,
    folder,
    image_format="png",
    image_hash=None,
    path="",
    alpha=True,
    description=None,
    metadata=None,
):
    digest = image_hash or hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    if digest == SHARED_IMAGE_HASH:
        distinct = "b" * 64
        rgb_digest = "c" * 64
        alpha_digest = "d" * 64
        perceptual_digest = "0123456789abcdef"
    else:
        distinct = hashlib.sha256((digest + "-pixels").encode("utf-8")).hexdigest()
        rgb_digest = hashlib.sha256((digest + "-rgb").encode()).hexdigest()
        alpha_digest = hashlib.sha256((digest + "-alpha").encode()).hexdigest()
        perceptual_digest = hashlib.sha256((digest + "-perceptual").encode()).hexdigest()[:16]
    width = 256 if digest == SHARED_IMAGE_HASH else (
        1024 if identifier == "fixture-distant-terrain" else 512
    )
    height = 128 if digest == SHARED_IMAGE_HASH else (
        512 if identifier == "fixture-distant-terrain" else 256
    )
    return {
        "id": identifier,
        "game": game,
        "game_serial": serial,
        "executable_crc": crc,
        "region": region,
        "revision": revision,
        "path": path,
        "file_name": filename,
        "pcsx2_identifier": target,
        "pcsx2_identifier_explicit": True,
        "file_sha256": digest,
        "decoded_pixel_hash": distinct,
        "rgb_hash": rgb_digest,
        "alpha_hash": alpha_digest,
        "perceptual_hash": perceptual_digest,
        "width": width,
        "height": height,
        "image_format": image_format,
        "alpha": alpha,
        "transparency": {
            "mode": "rgba" if alpha else "rgb",
            "has_transparency": alpha,
        },
        "palette": {"entries": 256} if image_format == "png" else {},
        "mipmap_count": 5 if image_format == "dds" else (
            4 if digest == SHARED_IMAGE_HASH else 1
        ),
        "description": description or f"Synthetic metadata for {identifier}",
        "tags": ["synthetic", "terrain" if "terrain" in identifier else "texture"],
        "source_kind": "replacement",
        "folder": folder,
        "alpha_behavior": "cutout" if alpha else "",
        "alpha_notes": "Synthetic classification evidence.",
        "file_size": 4096,
        "related": [],
        "metadata": metadata or {"fixture": True, "classification": "documented"},
        "fingerprints": [{
            "algorithm": "phash64",
            "version": 1,
            "digest": hashlib.sha256((digest + "-phash").encode()).hexdigest()[:16],
            "image_role": "replacement",
            "width": width,
            "height": height,
            "characteristics": {"fixture": "synthetic"},
        }],
    }


def generate_fixture(destination):
    """Rebuild the checked-in fixture from the public v1 seed and production exporter."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    generated_ids = _stable_uuid4()
    evidence = {}
    scratch_root = Path(tempfile.mkdtemp(prefix="portable-manifest-v1-source-"))
    original_transaction = SQLiteCatalog.transaction
    random_uuid4 = uuid.uuid4

    @contextmanager
    def transaction_with_random_savepoint(catalog):
        # Transaction bookkeeping must not consume persistent fixture IDs.
        with ExitStack() as stack:
            with patch.object(database.uuid, "uuid4", side_effect=random_uuid4):
                connection = stack.enter_context(original_transaction(catalog))
            yield connection

    try:
        with (
            patch.object(database.uuid, "uuid4", side_effect=lambda: next(generated_ids)),
            patch.object(SQLiteCatalog, "transaction", transaction_with_random_savepoint),
        ):
            catalog_path = scratch_root / "fixture.sqlite"
            with SQLiteCatalog(catalog_path) as catalog:
                catalog.import_manifest(SEED_MANIFEST)
                catalog._set_catalog_identity(FIXTURE_CATALOG_ID)

                # The seed's two files are intentionally absent. A separate PNG and DDS
                # pair exercises portable version metadata without sharing file state.
                exterior = catalog.get_texture("example-exterior")
                local_versions = [
                    (
                        "example-exterior",
                        {
                            **exterior,
                            "path": "/private/fixture/source/exterior-local.png",
                            "image_format": "png",
                            "file_sha256": "1" * 64,
                        },
                    ),
                    (
                        "example-exterior",
                        {
                            **exterior,
                            "path": "/private/fixture/source/exterior-local.dds",
                            "image_format": "dds",
                            "file_sha256": "2" * 64,
                            "mipmap_count": 5,
                        },
                    ),
                ]
                catalog.attach_file_versions(local_versions)
                source_versions = catalog.file_versions("example-exterior")
                documented_version = source_versions[0]
                catalog.set_file_version_classification(
                    "example-exterior", documented_version["id"],
                    expected=documented_version,
                    classification="original", dump_organization="organized",
                    notes="Synthetic provenance and confidence fixture.",
                    confidence=0.875,
                    provenance={
                        "source": "synthetic fixture reviewer",
                        "evidence": "/private/fixture/review-note.txt",
                    },
                )
                alternate_version = next(
                    version for version in source_versions
                    if version["id"] != documented_version["id"]
                )
                catalog.set_file_version_classification(
                    "example-exterior", alternate_version["id"],
                    expected=alternate_version, classification="replacement",
                    replacement_location="backup",
                )
                evidence["source_local_version_formats"] = sorted(
                    version["image_format"]
                    for version in catalog.file_versions("example-exterior")
                )
                evidence["source_local_version_count"] = len(
                    catalog.file_versions("example-exterior")
                )
                evidence["source_versions_available"] = [
                    version["available"] for version in catalog.file_versions("example-exterior")
                ]

                records = []
                # Ten fictional-release members have explicit order; an eleventh has
                # unknown order. The original seed records are not folded into this group.
                for index in range(1, 12):
                    records.append(_record(
                        f"fixture-lod-{index:02d}",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename=f"lod-{index:02d}.png",
                        target="F00D0001" if index == 1 else f"LOD-TARGET-{index:02d}",
                        folder=f"Tor Farm/Tor House/LOD/{index:02d}",
                        image_hash=SHARED_IMAGE_HASH if index == 1 else None,
                        description=(
                            "Amber Vale farmhouse exterior wall"
                            if index == 1 else None
                        ),
                    ))
                records.extend([
                    _record(
                        "fixture-amber-vale-revision",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.01",
                        filename="amber-vale-revision.png",
                        target="F00D0001",
                        folder="Tor Farm/Versions",
                        image_hash=SHARED_IMAGE_HASH,
                    ),
                    _record(
                        "fixture-fable-vale-ground",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="amber-vale-ground.dds",
                        target="AMBER-VALE-GROUND-TARGET",
                        folder="Tor Farm/Terrain",
                        image_format="dds",
                        alpha=False,
                    ),
                    _record(
                        "fixture-circuit-coast",
                        game="Circuit of the Silver Coast",
                        serial=SILVER_COAST_SERIAL,
                        crc="F1C71002",
                        region="NTSC-U",
                        revision="1.00",
                        filename="wall-exterior.png",
                        target="F00D0001",
                        folder="Silver Coast/Track",
                        image_hash=SHARED_IMAGE_HASH,
                    ),
                    _record(
                        "fixture-fable-pal-release",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="PAL",
                        revision="1.00",
                        filename="amber-vale-pal-sky.png",
                        target="FABLE-PAL-SKY",
                        folder="Tor Farm/PAL/Exterior",
                    ),
                    *[
                        _record(
                            f"fixture-character-{part}",
                            game="Fable of the Amber Vale",
                            serial=AMBER_VALE_SERIAL,
                            crc="F1C71001",
                            region="NTSC-U",
                            revision="1.00",
                            filename=f"aurel-{part}.png",
                            target=f"AUREL-{part.upper()}",
                            folder=f"Characters/Aurel/{part}",
                            metadata=(
                                {"fixture": True, "display_name": "Aurel wing membrane",
                                 "description_origin": "manual"}
                                if part == "wing" else None
                            ),
                        )
                        for part in ("wing", "horn", "tail")
                    ],
                    _record(
                        "fixture-oak-leaves",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="oak-leaves.png",
                        target="OAK-LEAVES",
                        folder="Tor Farm/Vegetation/Oak",
                    ),
                    _record(
                        "fixture-chair",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="kitchen-chair.png",
                        target="KITCHEN-CHAIR",
                        folder="Tor House/Interior/Furniture",
                    ),
                    _record(
                        "fixture-lantern",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="lantern-prop.png",
                        target="LANTERN-PROP",
                        folder="Tor House/Interior/Objects",
                    ),
                    _record(
                        "fixture-sparkle-effect",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="sparkle-effect.png",
                        target="SPARKLE-EFFECT",
                        folder="Effects/Magic",
                    ),
                    _record(
                        "fixture-pause-icon",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="pause-icon.png",
                        target="PAUSE-ICON",
                        folder="UI/Pause",
                        description="pause icon",
                        metadata={
                            "fixture": True,
                            "description_origin": "folder_filename_suggestion",
                            "display_name": "Pause menu icon",
                        },
                    ),
                    _record(
                        "fixture-unordered-lod-a",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="amber-lod-a.dds",
                        target="AMBER-LOD-A",
                        folder="Tor Farm/Unordered LOD",
                        image_format="dds",
                        alpha=False,
                    ),
                    _record(
                        "fixture-unordered-lod-b",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="amber-lod-b.dds",
                        target="AMBER-LOD-B",
                        folder="Tor Farm/Unordered LOD",
                        image_format="dds",
                        alpha=False,
                    ),
                    _record(
                        "fixture-distant-terrain",
                        game="Fable of the Amber Vale",
                        serial=AMBER_VALE_SERIAL,
                        crc="F1C71001",
                        region="NTSC-U",
                        revision="1.00",
                        filename="distant-ground.png",
                        target="DISTANT-GROUND-TARGET",
                        folder="Tor Farm/Terrain/Distant",
                        path="/private/fixture/missing/distant-ground.png",
                        image_hash=SHARED_IMAGE_HASH,
                    ),
                ])
                catalog.import_records(records)
                evidence["missing_path_is_unavailable"] = not catalog._file_available(
                    "/private/fixture/missing/distant-ground.png"
                )

                catalog.register_contributor("fixture-curator", "Fixture Curator")
                catalog.record_revision(
                    "fixture-lod-01",
                    {
                        "correction": {
                            "field": "description",
                            "from": "Unclassified wall sample",
                            "to": "Amber Vale farmhouse exterior wall",
                        },
                        "evidence": "Synthetic exterior reference confirms the wall use.",
                    },
                    contributor_id="fixture-curator",
                    moderation_status="accepted",
                )

                architecture = catalog.add_category(
                    "Architecture", description="Built structures and their surfaces."
                )
                buildings = catalog.add_category(
                    "Buildings", parent_id=architecture,
                    description="Documented building entities.",
                )
                terrain_category = catalog.add_category(
                    "Terrain", description="Ground and landscape surfaces."
                )
                body_parts = catalog.add_category(
                    "Character body parts", description="Anatomical surface groups."
                )
                vegetation_category = catalog.add_category(
                    "Vegetation", description="Plants and foliage."
                )
                furniture_category = catalog.add_category(
                    "Furniture", description="Interior furnishings."
                )
                objects_category = catalog.add_category(
                    "Objects", description="Documented world objects and props."
                )
                effects_category = catalog.add_category(
                    "Effects", description="Visual effects and particles."
                )
                ui_category = catalog.add_category(
                    "User interface", description="In-game user interface artwork."
                )
                catalog.set_texture_category(
                    "fixture-lod-01", buildings, confirmation_status="confirmed",
                    contributor_id="fixture-curator",
                )
                catalog.set_texture_category(
                    "fixture-distant-terrain", terrain_category,
                    confirmation_status="suggested",
                    contributor_id="fixture-curator",
                )
                for texture_id, category_id in (
                    ("fixture-character-wing", body_parts),
                    ("fixture-character-horn", body_parts),
                    ("fixture-character-tail", body_parts),
                    ("fixture-oak-leaves", vegetation_category),
                    ("fixture-chair", furniture_category),
                    ("fixture-lantern", objects_category),
                    ("fixture-sparkle-effect", effects_category),
                    ("fixture-pause-icon", ui_category),
                ):
                    catalog.set_texture_category(
                        texture_id, category_id,
                        confirmation_status="confirmed",
                        contributor_id="fixture-curator",
                    )

                farm = catalog.create_entity(
                    "Tor Farm", "Location", aliases=("Tor homestead",),
                    confirmation_status="confirmed", contributor_id="fixture-curator",
                    metadata={"tags": ["farm", "nested location"]},
                )
                house = catalog.create_entity(
                    "Tor House", "Building", aliases=("Farmhouse",),
                    game_id=catalog.get_texture("fixture-lod-01")["game_id"],
                    confirmation_status="confirmed", contributor_id="fixture-curator",
                    metadata={"tags": ["architecture", "building"]},
                )
                exterior_entity = catalog.create_entity(
                    "Tor House exterior", "Location",
                    game_id=catalog.get_texture("fixture-lod-01")["game_id"],
                    confirmation_status="confirmed", contributor_id="fixture-curator",
                )
                interior_entity = catalog.create_entity(
                    "Tor House interior", "Room",
                    game_id=catalog.get_texture("fixture-lod-02")["game_id"],
                    confirmation_status="suggested", contributor_id="fixture-curator",
                )
                kitchen = catalog.create_entity(
                    "Kitchen", "Room",
                    game_id=catalog.get_texture("fixture-lod-02")["game_id"],
                    confirmation_status="unverified",
                )
                aurel = catalog.create_entity(
                    "Aurel the Emberwing", "Character", aliases=("Emberwing",),
                    game_id=catalog.get_texture("fixture-character-wing")["game_id"],
                    confirmation_status="confirmed", contributor_id="fixture-curator",
                    metadata={"fixture": True, "tags": ["character", "dragon"]},
                )
                wing = catalog.create_entity(
                    "Wing", "Body part",
                    game_id=catalog.get_texture("fixture-character-wing")["game_id"],
                    confirmation_status="suggested",
                )
                horn = catalog.create_entity(
                    "Horn", "Body part",
                    game_id=catalog.get_texture("fixture-character-horn")["game_id"],
                    confirmation_status="confirmed",
                )
                tail = catalog.create_entity(
                    "Tail", "Body part",
                    game_id=catalog.get_texture("fixture-character-tail")["game_id"],
                    confirmation_status="unverified",
                )
                terrain = catalog.create_entity(
                    "Tor Farm ground", "Terrain",
                    game_id=catalog.get_texture("fixture-distant-terrain")["game_id"],
                    confirmation_status="unverified",
                )
                amber_vale_game_id = catalog.get_texture("fixture-lod-01")["game_id"]
                unordered_family = catalog.create_entity(
                    "Amber Vale unordered LOD family", "LOD family",
                    game_id=amber_vale_game_id,
                    confirmation_status="suggested",
                    metadata={
                        "fixture": True,
                        "lod_release_game_id": amber_vale_game_id,
                        "tags": ["lod", "unknown order"],
                    },
                )
                vegetation = catalog.create_entity(
                    "Oak tree", "Vegetation",
                    game_id=amber_vale_game_id,
                    confirmation_status="confirmed",
                    metadata={"tags": ["tree", "foliage"]},
                )
                chair = catalog.create_entity(
                    "Kitchen chair", "Furniture",
                    game_id=amber_vale_game_id,
                    confirmation_status="suggested",
                )
                lantern = catalog.create_entity(
                    "Lantern", "Object",
                    game_id=amber_vale_game_id,
                    confirmation_status="confirmed",
                )
                sparkle = catalog.create_entity(
                    "Magic sparkle", "Effect",
                    game_id=amber_vale_game_id,
                    confirmation_status="suggested",
                )
                pause_icon = catalog.create_entity(
                    "Pause menu icon", "UI element",
                    game_id=amber_vale_game_id,
                    confirmation_status="confirmed",
                )
                for entity_id, category_id in (
                    (house, buildings), (exterior_entity, buildings),
                    (interior_entity, buildings), (aurel, body_parts),
                    (wing, body_parts), (horn, body_parts), (tail, body_parts),
                    (terrain, terrain_category), (vegetation, vegetation_category),
                    (chair, furniture_category), (lantern, objects_category),
                    (sparkle, effects_category), (pause_icon, ui_category),
                ):
                    catalog.assign_entity_category(entity_id, category_id)

                catalog.add_entity_relationship(
                    house, farm, "located within",
                    metadata={"evidence": "Nested location in synthetic example."},
                )
                catalog.add_entity_relationship(
                    exterior_entity, house, "part of",
                    metadata={"evidence": "Exterior is part of the building."},
                )
                catalog.add_entity_relationship(interior_entity, house, "part of")
                catalog.add_entity_relationship(kitchen, interior_entity, "part of")
                catalog.add_entity_relationship(
                    wing, aurel, "part of",
                    metadata={"evidence": "Character body-part classification."},
                )
                catalog.add_entity_relationship(horn, aurel, "part of")
                catalog.add_entity_relationship(tail, aurel, "part of")

                catalog.associate_texture(
                    "fixture-lod-01", exterior_entity, role="Exterior wall",
                    usage_context="building exterior", confirmation_status="confirmed",
                    contributor_id="fixture-curator",
                    metadata={"evidence": "Exterior wall surface."},
                )
                catalog.associate_texture(
                    "fixture-lod-02", kitchen, role="Interior wall",
                    usage_context="kitchen interior", confirmation_status="suggested",
                    contributor_id="fixture-curator",
                )
                catalog.associate_texture(
                    "fixture-distant-terrain", terrain, role="Ground",
                    usage_context="farm terrain", confirmation_status="unverified",
                )
                catalog.associate_texture(
                    "fixture-character-wing", wing, role="Wing membrane",
                    usage_context="character body part", confirmation_status="suggested",
                )
                for texture_id, entity_id, role, context, status in (
                    ("fixture-character-horn", horn, "Horn surface", "character body part",
                     "confirmed"),
                    ("fixture-character-tail", tail, "Tail surface", "character body part",
                     "unverified"),
                    ("fixture-oak-leaves", vegetation, "Leaves", "tree canopy", "confirmed"),
                    ("fixture-chair", chair, "Wood surface", "interior furniture", "suggested"),
                    ("fixture-lantern", lantern, "Prop surface", "interior object", "confirmed"),
                    ("fixture-sparkle-effect", sparkle, "Particle effect", "magic effect",
                     "suggested"),
                    ("fixture-pause-icon", pause_icon, "UI icon", "pause menu", "confirmed"),
                ):
                    catalog.associate_texture(
                        texture_id, entity_id, role=role, usage_context=context,
                        confirmation_status=status,
                        contributor_id="fixture-curator",
                    )

                ordered_lod = [
                    *(f"fixture-lod-{index:02d}" for index in range(1, 11)),
                ]
                family = catalog.save_lod_family(
                    ordered_lod,
                    "Tor House wall LOD family",
                    "Ten ordered members and one member with unknown order.",
                    category_ids=[buildings],
                    tags=["building", "wall", "lod"],
                    member_annotations={
                        "fixture-lod-01": {
                            "role": "High-detail exterior", "usage_context": "exterior",
                        },
                        "fixture-lod-02": {
                            "role": "High-detail interior", "usage_context": "interior",
                        },
                    },
                )
                catalog.associate_texture(
                    "fixture-lod-11", family, role="LOD family member",
                    confirmation_status="suggested",
                    metadata={"notes": "Member is known; ordering is not confirmed."},
                )
                for index, texture_id in enumerate(
                    ("fixture-unordered-lod-a", "fixture-unordered-lod-b")
                ):
                    catalog.associate_texture(
                        texture_id,
                        unordered_family,
                        role="LOD family member",
                        confirmation_status="suggested" if index else "unverified",
                        metadata={"notes": "No relative LOD order has been established."},
                    )

                atlas_category = catalog.add_category(
                    "Atlas evidence", parent_id=architecture,
                    description="Metadata-only annotated atlas regions.",
                )
                region_id = catalog.create_atlas_region(
                    "fixture-lod-01",
                    name="Window surround",
                    reference_width=512,
                    reference_height=256,
                    x=32,
                    y=16,
                    width=128,
                    height=64,
                    image_role="replacement",
                    layout_sha256="e" * 64,
                    description="Synthetic atlas evidence, not embedded pixels.",
                    usage_context="building exterior",
                    confirmation_status="suggested",
                    tags=["window", "exterior"],
                    category_ids=[atlas_category],
                    entity_associations=[{
                        "entity_id": exterior_entity,
                        "role": "Window surround",
                        "usage_context": "exterior",
                        "confirmation_status": "confirmed",
                    }],
                    contributor_id="fixture-curator",
                    metadata={"evidence": "Synthetic region annotation."},
                    region_id="fixture-atlas-window",
                )
                catalog._insert_atlas_region_fingerprint(
                    catalog.connection,
                    region_id,
                    "e" * 64,
                    {
                        "algorithm": "phash64",
                        "version": 1,
                        "digest": "0123456789abcdef",
                        "width": 128,
                        "height": 64,
                        "characteristics": {"synthetic": True},
                    },
                )

                # SQLite's CURRENT_TIMESTAMP is intentionally normalized so regeneration
                # produces byte-for-byte stable fixture data as well as stable IDs.
                with catalog.transaction() as connection:
                    connection.execute(
                        "UPDATE entities SET created_at=?", (FIXTURE_TIME,)
                    )
                    connection.execute(
                        "UPDATE entity_revisions SET created_at=?", (FIXTURE_TIME,)
                    )
                    connection.execute(
                        "UPDATE record_revisions SET created_at=?", (FIXTURE_TIME,)
                    )
                    connection.execute(
                        "UPDATE atlas_regions SET created_at=?,updated_at=?",
                        (FIXTURE_TIME, FIXTURE_TIME),
                    )
                    connection.execute(
                        "UPDATE atlas_region_revisions SET created_at=?", (FIXTURE_TIME,)
                    )
                    for revision in connection.execute(
                        "SELECT region_id,revision,payload_json FROM atlas_region_revisions"
                    ):
                        payload = json.loads(revision["payload_json"])
                        if isinstance(payload.get("region"), dict):
                            payload["region"]["created_at"] = FIXTURE_TIME
                            payload["region"]["updated_at"] = FIXTURE_TIME
                        connection.execute(
                            """UPDATE atlas_region_revisions SET payload_json=?
                               WHERE region_id=? AND revision=?""",
                            (
                                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                                revision["region_id"], revision["revision"],
                            ),
                        )
                texture_count = catalog.export_manifest(destination)
                evidence["texture_count"] = texture_count
                evidence["family_id"] = family
                evidence["ordered_member_count"] = len(ordered_lod)
                evidence["unordered_member_id"] = "fixture-lod-11"
                evidence["local_version_texture_id"] = "example-exterior"
    finally:
        shutil.rmtree(scratch_root, ignore_errors=True)
    return evidence


def _json_copy(value):
    return json.loads(json.dumps(value))


class PortableManifestV1FixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="portable-manifest-v1-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def read_fixture(self):
        return json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))

    def test_fixture_regenerates_from_checked_in_seed_using_production_exporter(self):
        generated = self.root / "regenerated.json"
        evidence = generate_fixture(generated)
        self.assertEqual(
            json.loads(generated.read_text(encoding="utf-8")),
            self.read_fixture(),
        )
        self.assertEqual(evidence["texture_count"], len(self.read_fixture()["textures"]))
        self.assertEqual(evidence["source_local_version_count"], 2)
        self.assertEqual(evidence["source_local_version_formats"], ["dds", "png"])
        self.assertEqual(evidence["source_versions_available"], [False, False])
        self.assertTrue(evidence["missing_path_is_unavailable"])

    def test_fixture_ids_ignore_additional_catalog_transactions(self):
        initialize = SQLiteCatalog._initialize

        def initialize_with_extra_transactions(catalog):
            initialize(catalog)
            with catalog.transaction():
                with catalog.transaction():
                    pass

        generated = self.root / "extra-transactions.json"
        with patch.object(SQLiteCatalog, "_initialize", initialize_with_extra_transactions):
            generate_fixture(generated)
        self.assertEqual(json.loads(generated.read_text(encoding="utf-8")), self.read_fixture())

    def test_fixture_covers_release_identity_classification_and_evidence(self):
        manifest = self.read_fixture()
        textures = manifest["textures"]
        releases = {
            (item["game"], item["game_serial"], item["executable_crc"],
             item["region"], item["revision"])
            for item in textures
        }
        self.assertGreaterEqual(len({release[0] for release in releases}), 2)
        self.assertGreaterEqual(len({release[1] for release in releases}), 3)
        self.assertGreaterEqual(len({release[2] for release in releases}), 3)
        self.assertGreaterEqual(len({release[4] for release in releases}), 2)
        self.assertGreaterEqual({release[3] for release in releases}, {"NTSC-U", "PAL"})
        pal_texture = next(
            item for item in textures if item["id"] == "fixture-fable-pal-release"
        )
        self.assertEqual((pal_texture["region"], pal_texture["pcsx2_identifier"]),
                         ("PAL", "FABLE-PAL-SKY"))
        synthetic_records = [item for item in textures if item["id"].startswith("fixture-")]
        self.assertTrue(all(
            item["game"] in ("Fable of the Amber Vale", "Circuit of the Silver Coast")
            and item["game_serial"].startswith(("SLUS-", "SLES-"))
            for item in synthetic_records
        ))
        seed_textures = {
            item["id"]: item for item in json.loads(
                SEED_MANIFEST.read_text(encoding="utf-8")
            )["textures"]
        }
        for seed_id, seed_record in seed_textures.items():
            exported_seed = next(item for item in textures if item["id"] == seed_id)
            for field, value in seed_record.items():
                self.assertEqual(exported_seed[field], value, (seed_id, field))
        self.assertIn("dds", {item["image_format"] for item in textures})
        self.assertTrue(any(item["alpha"] is False for item in textures))
        self.assertTrue(any(item["width"] != item["height"] for item in textures))
        self.assertTrue(any(item["fingerprints"] for item in textures))
        wing_record = next(
            item for item in textures if item["id"] == "fixture-character-wing"
        )
        suggested_description = next(
            item for item in textures if item["id"] == "fixture-pause-icon"
        )
        self.assertEqual(wing_record["metadata"]["display_name"], "Aurel wing membrane")
        self.assertEqual(wing_record["metadata"]["description_origin"], "manual")
        self.assertEqual(
            wing_record["description"], "Synthetic metadata for fixture-character-wing"
        )
        self.assertIn("synthetic", wing_record["tags"])
        self.assertEqual(
            suggested_description["metadata"]["description_origin"],
            "folder_filename_suggestion",
        )
        self.assertEqual(suggested_description["description"], "pause icon")
        # Manifest v1 has classification confidence fields for certain relationships,
        # but no uniform per-field confidence status for names, descriptions, or tags.
        for record in (wing_record, suggested_description):
            self.assertNotIn("display_name_confirmation_status", record)
            self.assertNotIn("description_confirmation_status", record)
            self.assertNotIn("tag_confirmation_status", record)

        shared_hash_targets = [
            (
                item["game_serial"], item["revision"], item["pcsx2_identifier"],
                item["decoded_pixel_hash"], item["rgb_hash"], item["alpha_hash"],
            )
            for item in textures if item["file_sha256"] == SHARED_IMAGE_HASH
        ]
        self.assertGreaterEqual(len({
            (serial, revision, target) for serial, revision, target, *_ in shared_hash_targets
        }), 3)
        self.assertGreaterEqual(
            len({item[2] for item in shared_hash_targets}), 2,
            "Equal image hashes must remain distinct across replacement targets.",
        )
        for hash_index in (3, 4, 5):
            self.assertEqual(len({item[hash_index] for item in shared_hash_targets}), 1)
        shared_records = [
            item for item in textures if item["file_sha256"] == SHARED_IMAGE_HASH
        ]
        self.assertEqual({(item["width"], item["height"], item["alpha"])
                          for item in shared_records}, {(256, 128, True)})
        repeated_target = [
            item for item in textures
            if item["pcsx2_identifier"] == "F00D0001"
        ]
        self.assertGreaterEqual(len({item["game_serial"] for item in repeated_target}), 2)
        self.assertGreaterEqual(
            len({
                (item["game"], item["game_serial"], item["executable_crc"],
                 item["region"], item["revision"])
                for item in repeated_target
            }),
            3,
        )
        self.assertEqual({item["file_sha256"] for item in repeated_target}, {SHARED_IMAGE_HASH})
        self.assertEqual({item["decoded_pixel_hash"] for item in repeated_target}, {"b" * 64})

        family = next(
            entity for entity in manifest["entities"]
            if entity["name"] == "Tor House wall LOD family"
        )
        family_links = [
            item for item in manifest["texture_entity_associations"]
            if item["entity_id"] == family["id"]
        ]
        self.assertEqual(len(family_links), 11)
        ordered = [
            item["metadata"]["lod_order"] for item in family_links
            if "lod_order" in item["metadata"]
        ]
        self.assertEqual(sorted(ordered), list(range(10)))
        unordered = next(
            item for item in family_links
            if item["texture_id"] == "fixture-lod-11"
        )
        self.assertNotIn("lod_order", unordered["metadata"])
        self.assertIn("notes", unordered["metadata"])
        fully_unordered = next(
            entity for entity in manifest["entities"]
            if entity["name"] == "Amber Vale unordered LOD family"
        )
        fully_unordered_links = [
            item for item in manifest["texture_entity_associations"]
            if item["entity_id"] == fully_unordered["id"]
        ]
        self.assertEqual(len(fully_unordered_links), 2)
        self.assertTrue(all("lod_order" not in item["metadata"] for item in fully_unordered_links))
        self.assertTrue(all("notes" in item["metadata"] for item in fully_unordered_links))

        entity_types = {item["entity_type"] for item in manifest["entities"]}
        self.assertTrue({
            "Character", "Body part", "Building", "Room", "Location", "Terrain",
            "Vegetation", "Furniture", "Object", "Effect", "UI element",
        } <= entity_types)
        body_part_entities = {
            item["name"] for item in manifest["entities"]
            if item["entity_type"] == "Body part"
        }
        self.assertTrue({"Wing", "Horn", "Tail"} <= body_part_entities)
        body_part_relationships = {
            item["source_entity_id"] for item in manifest["entity_relationships"]
            if item["target_entity_id"] == next(
                entity["id"] for entity in manifest["entities"]
                if entity["name"] == "Aurel the Emberwing"
            ) and item["relation_type"] == "part of"
        }
        self.assertEqual(len(body_part_relationships), 3)
        associations_by_texture = {}
        for association in manifest["texture_entity_associations"]:
            associations_by_texture.setdefault(association["texture_id"], []).append(
                association
            )
        for texture_id in (
            "fixture-character-wing", "fixture-character-horn", "fixture-character-tail",
            "fixture-oak-leaves", "fixture-chair", "fixture-lantern",
            "fixture-sparkle-effect", "fixture-pause-icon",
        ):
            self.assertTrue(associations_by_texture.get(texture_id), texture_id)
        self.assertTrue(manifest["entity_relationships"])
        self.assertTrue(any(item["parent_id"] for item in manifest["categories"]))
        self.assertTrue(manifest["texture_categories"])
        self.assertTrue(manifest["entity_categories"])
        self.assertTrue(manifest["roles"])
        self.assertTrue({"confirmed", "suggested", "unverified"} <= {
            item["confirmation_status"]
            for item in manifest["texture_entity_associations"]
        })
        self.assertTrue(manifest["atlas_regions"])
        self.assertTrue(manifest["atlas_region_fingerprints"])
        self.assertTrue(manifest["contributors"])
        self.assertTrue(manifest["revisions"])
        correction = next(
            item for item in manifest["revisions"]
            if item["texture_id"] == "fixture-lod-01"
        )["payload"]["correction"]
        self.assertEqual(correction["field"], "description")
        self.assertEqual(correction["from"], "Unclassified wall sample")
        self.assertEqual(correction["to"], "Amber Vale farmhouse exterior wall")
        self.assertTrue(manifest["entity_revisions"])

        # The seed records have no local images; local PNG/DDS file versions are also
        # deliberately absent from the portable texture records (see limitation test).
        for seed_id in ("example-exterior", "example-interior"):
            record = next(item for item in textures if item["id"] == seed_id)
            self.assertNotIn("path", record)
            self.assertNotIn("local_path", record)

    def test_import_round_trip_is_idempotent_identity_safe_and_path_free(self):
        manifest = self.read_fixture()
        text = FIXTURE_MANIFEST.read_text(encoding="utf-8")
        for forbidden in (
            "/private/fixture", "/home/", "C:\\", "\\\\server\\",
            '"local_path"', '"file_mtime_ns"', '"image_bytes"', '"thumbnail"',
        ):
            self.assertNotIn(forbidden, text)

        catalog_path = self.root / "recipient.sqlite"
        with SQLiteCatalog(catalog_path) as catalog:
            recipient_identity = catalog._catalog_identity()
            self.assertEqual(catalog.import_manifest(FIXTURE_MANIFEST), len(manifest["textures"]))
            self.assertEqual(catalog.import_manifest(FIXTURE_MANIFEST), 0)
            self.assertEqual(catalog._catalog_identity(), recipient_identity)

            imported = catalog.search(limit=len(manifest["textures"]) + 1)
            self.assertEqual(len(imported), len(manifest["textures"]))
            same_hash = [item for item in imported if item["file_sha256"] == SHARED_IMAGE_HASH]
            self.assertGreaterEqual(
                len({
                    (item["game_id"], item["pcsx2_identifier"])
                    for item in same_hash
                }),
                3,
            )
            self.assertTrue(all(item["path"] == "" for item in imported))
            imported_versions = catalog.file_versions("example-exterior")
            self.assertEqual(
                {version["image_format"] for version in imported_versions},
                {"png", "dds"},
            )
            self.assertTrue(all(
                not version["local_path"] and not version["available"]
                for version in imported_versions
            ))
            self.assertEqual(
                catalog.revision_history("fixture-lod-01")[0]["contributor_id"],
                "fixture-curator",
            )
            self.assertEqual(
                catalog.revision_history("fixture-lod-01")[0]["payload"]["correction"]["to"],
                "Amber Vale farmhouse exterior wall",
            )
            imported_wing = catalog.get_texture("fixture-character-wing")
            self.assertEqual(
                imported_wing["metadata"]["display_name"], "Aurel wing membrane"
            )
            self.assertEqual(
                imported_wing["metadata"]["description_origin"], "manual"
            )
            self.assertIn("synthetic", imported_wing["tags"])
            imported_suggestion = catalog.get_texture("fixture-pause-icon")
            self.assertEqual(imported_suggestion["description"], "pause icon")
            self.assertEqual(
                imported_suggestion["metadata"]["description_origin"],
                "folder_filename_suggestion",
            )
            terrain_versions = catalog.file_versions("fixture-distant-terrain")
            self.assertTrue(terrain_versions)
            self.assertTrue(all(
                not version["local_path"] and not version["available"]
                for version in terrain_versions
            ))

    def test_v1_shares_version_metadata_without_local_state_or_unknown_fields(self):
        evidence = generate_fixture(self.root / "source-versions.json")
        self.assertEqual(evidence["source_local_version_count"], 2)
        self.assertEqual(evidence["source_local_version_formats"], ["dds", "png"])

        manifest = json.loads(
            (self.root / "source-versions.json").read_text(encoding="utf-8")
        )
        versions = [
            item for item in manifest["texture_file_versions"]
            if item["texture_id"] == evidence["local_version_texture_id"]
        ]
        self.assertEqual({item["image_format"] for item in versions}, {"png", "dds"})
        self.assertTrue(all(
            item["target"]["pcsx2_identifier"] == "F00D0001"
            and item["target"]["game_serial"] == "SLUS-12345"
            for item in versions
        ))
        self.assertTrue(all(
            {"local_path", "local_path_key", "available"}.isdisjoint(item)
            for item in manifest["texture_file_versions"]
        ))
        self.assertEqual(
            {(item["classification"], item["dump_organization"],
              item["replacement_location"])
             for item in versions},
            {("original", "organized", "unknown"),
             ("replacement", "unknown", "backup")},
        )
        documented = next(
            item for item in versions
            if item["notes"] == "Synthetic provenance and confidence fixture."
        )
        self.assertEqual(documented["confidence"], 0.875)
        self.assertEqual(documented["provenance"]["source"], "synthetic fixture reviewer")
        self.assertEqual(
            documented["provenance"]["evidence"], "[local path omitted]"
        )
        self.assertNotIn("/private/fixture", json.dumps(manifest))

        # Unknown extension data is ignored and cannot restore local file state.
        extended = _json_copy(manifest)
        extended["texture_file_versions"][0].update({
            "local_path": "/private/fixture/source/exterior-local.dds",
            "available": True,
            "future_version_field": {"image_bytes": "not shared"},
        })
        extended["future_optional_array"] = [{"private_path": "/private/fixture"}]
        extension_path = self.root / "with-unknown-version-fields.json"
        extension_path.write_text(json.dumps(extended), encoding="utf-8")
        with SQLiteCatalog(self.root / "versions-recipient.sqlite") as catalog:
            self.assertEqual(catalog.import_manifest(extension_path), len(manifest["textures"]))
            imported = catalog.file_versions("example-exterior")
            self.assertEqual(len(imported), 2)
            self.assertTrue(all(not item["available"] and not item["local_path"] for item in imported))
            imported_documented = next(
                item for item in imported if item["notes"]
            )
            self.assertEqual(
                (imported_documented["classification"],
                 imported_documented["dump_organization"]),
                ("original", "organized"),
            )
            self.assertEqual(
                imported_documented["notes"],
                "Synthetic provenance and confidence fixture.",
            )
            self.assertEqual(imported_documented["confidence"], 0.875)
            self.assertEqual(
                imported_documented["provenance"]["source"],
                "synthetic fixture reviewer",
            )
            self.assertEqual(
                imported_documented["provenance"]["evidence"],
                "[local path omitted]",
            )

    def test_unsupported_version_and_malformed_manifest_are_rejected_atomically(self):
        unsupported = _json_copy(self.read_fixture())
        unsupported["manifest_version"] = 2
        unsupported_path = self.root / "unsupported.json"
        unsupported_path.write_text(json.dumps(unsupported), encoding="utf-8")
        malformed_path = self.root / "malformed.json"
        malformed_path.write_text('{"manifest_version":1,"textures":[}', encoding="utf-8")
        invalid_version_metadata = _json_copy(self.read_fixture())
        invalid_version_metadata["texture_file_versions"][0]["confidence"] = 1.1
        invalid_version_path = self.root / "invalid-version-metadata.json"
        invalid_version_path.write_text(
            json.dumps(invalid_version_metadata), encoding="utf-8",
        )
        with SQLiteCatalog(self.root / "reject-recipient.sqlite") as catalog:
            identity = catalog._catalog_identity()
            for path in (unsupported_path, malformed_path, invalid_version_path):
                with self.subTest(path=path.name), self.assertRaises(ValueError):
                    catalog.import_manifest(path)
                self.assertEqual(catalog.table_count("textures"), 0)
                self.assertEqual(catalog.folders(), [])
                self.assertEqual(catalog._catalog_identity(), identity)


if __name__ == "__main__":
    unittest.main()
