import tempfile
import unittest
from pathlib import Path

import benchmark_sqlite
from database import SQLiteCatalog


class WorkflowBenchmarkTests(unittest.TestCase):
    def test_prepared_catalog_is_reusable_and_not_modified_by_measurement(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "benchmark.ps2tdb"
            created = benchmark_sqlite.prepare_workflow_catalog(path, 3)
            self.assertEqual(created["records"], 3)
            with SQLiteCatalog(path) as database:
                self.assertEqual(database.table_count("textures"), 3)
                self.assertEqual(database.search_entities("Benchmark")[1], 1)
            original = path.read_bytes()
            measured = benchmark_sqlite.run_workflow_benchmark(path)
            self.assertEqual(measured["records"], 3)
            self.assertIn("bulk_select_and_edit_100", measured["operations_seconds"])
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(FileExistsError):
                benchmark_sqlite.prepare_workflow_catalog(path, 3)
            self.assertEqual(path.read_bytes(), original)
