import unittest

from database import SQLiteCatalog
from documentation_status import (
    DOCUMENTATION_STATUSES,
    documentation_status,
    documentation_status_sql,
)


class DocumentationStatusTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)
        records = [
            self.record("authored", description="Manual description"),
            self.record(
                "suggested-description",
                description="Folders / filename",
                metadata={"description_origin": "folder_filename_suggestion"},
            ),
            self.record("partial", metadata={"display_name": "Named texture"}),
            self.record("undocumented"),
            self.record("category"),
            self.record("association"),
            self.record("name-only", metadata={"display_name": "Named only"}),
        ]
        self.catalog.import_records(records)
        category = "test-category"
        self.catalog.connection.execute(
            "INSERT INTO categories(id,name) VALUES(?,?)",
            (category, "Characters"),
        )
        self.catalog.connection.execute(
            """INSERT INTO texture_categories(texture_id,category_id,confirmation_status)
               VALUES('category',?,'confirmed')""",
            (category,),
        )
        entity = self.catalog.create_entity("Hero", "Character")
        self.catalog.associate_texture(
            "association", entity, role="Body",
            confirmation_status="confirmed",
        )
        self.catalog.associate_texture(
            "partial", entity, role="Body",
            confirmation_status="suggested",
        )

    @staticmethod
    def record(texture_id, *, description="", metadata=None):
        return {
            "id": texture_id,
            "game": "Status Test",
            "game_serial": "SLUS-87654",
            "executable_crc": "ABCDEF12",
            "region": "NTSC-U",
            "revision": "1.00",
            "file_name": f"{texture_id}.png",
            "pcsx2_identifier": texture_id,
            "pcsx2_identifier_explicit": True,
            "description": description,
            "metadata": metadata or {},
            "tags": [],
            "related": [],
        }

    def test_shared_python_and_sql_statuses_agree(self):
        page, total = self.catalog.query_page(limit=20)
        self.assertEqual(total, 7)
        actual = {row["id"]: row["documentation_status"] for row in page}
        self.assertEqual(actual, {
            "authored": "Confirmed",
            "suggested-description": "Suggested",
            "partial": "Suggested",
            "undocumented": "Undocumented",
            "category": "Confirmed",
            "association": "Confirmed",
            "name-only": "Partially documented",
        })
        extra_flags = {
            "category": {"confirmed_category": True},
            "association": {"confirmed_association": True},
            "partial": {"suggested_association": True},
        }
        for row in page:
            self.assertEqual(
                documentation_status(row, **extra_flags.get(row["id"], {})),
                row["documentation_status"],
            )
        self.assertEqual(DOCUMENTATION_STATUSES, (
            "Confirmed", "Suggested", "Partially documented", "Undocumented",
        ))

    def test_game_library_status_counts_and_filters_match_texture_status(self):
        games, total = self.catalog.game_library_page()
        self.assertEqual(total, 1)
        row = games[0]
        self.assertEqual(
            (
                row["confirmed_count"], row["suggested_count"],
                row["partial_count"], row["undocumented_count"],
            ),
            (3, 2, 1, 1),
        )
        self.assertEqual(row["documented_count"], 4)
        release_id = row["id"]
        for filter_name, included in (
            ("Needs documentation", True),
            ("No documentation", False),
            ("Fully documented", False),
            ("Confirmed", True),
            ("Suggested", True),
            ("Partially documented", True),
            ("Undocumented", True),
        ):
            _rows, count = self.catalog.game_library_page(
                release_id=release_id, documentation_filter=filter_name,
            )
            self.assertEqual(count > 0, included, filter_name)
        _rows, count = self.catalog.game_library_page(
            documentation_filter="No documentation",
        )
        self.assertEqual(count, 0)

    def test_entity_root_counts_use_texture_status_and_release_scope(self):
        release_id = self.catalog.game_library_page()[0][0]["id"]
        entity = self.catalog.create_entity("Root", "Character")
        other = self.catalog.create_entity("Other", "Character")
        with self.catalog.transaction() as connection:
            connection.execute(
                "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                (entity, release_id),
            )
        for texture_id in ("authored", "category", "partial", "undocumented"):
            self.catalog.associate_texture(
                texture_id, entity, confirmation_status="suggested",
            )
        self.catalog.associate_texture(
            "authored", entity, role="Face", confirmation_status="suggested",
        )
        self.catalog.associate_texture(
            "partial", other, confirmation_status="confirmed",
        )
        other_release = self.record("other-release", description="Other release")
        other_release["region"] = "PAL"
        self.catalog.import_records([other_release])
        other_release_id = self.catalog.connection.execute(
            "SELECT id FROM games WHERE region='PAL'"
        ).fetchone()["id"]
        with self.catalog.transaction() as connection:
            connection.execute(
                "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                (entity, other_release_id),
            )
        self.catalog.associate_texture(
            "other-release", entity, confirmation_status="confirmed",
        )

        rows, total = self.catalog.encyclopedia_entity_roots_page(
            release_id, limit=1,
        )
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["id"], entity)
        self.assertEqual(rows[0]["texture_count"], 4)
        self.assertEqual(rows[0]["documented_count"], 3)
        self.assertEqual(
            self.catalog.encyclopedia_entity_roots_page(release_id, limit=1, offset=1),
            ([], 1),
        )
        category = self.catalog.add_category("Root category")
        self.catalog.assign_entity_category(entity, category)
        rows, total = self.catalog.encyclopedia_entity_roots_page(
            release_id, category_id=category,
        )
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["documented_count"], 3)

    def test_sql_alias_is_validated(self):
        with self.assertRaises(ValueError):
            documentation_status_sql("t; DROP TABLE textures")

