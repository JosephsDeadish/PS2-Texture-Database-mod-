#!/usr/bin/env python3
"""Small synthetic SQLite foundation benchmark; results are not production claims."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
import tracemalloc
from pathlib import Path

from database import SQLiteCatalog


def synthetic_records(count: int):
    for index in range(count):
        serial = f"SLUS-{index % 100000:05d}"
        yield {
            "id": f"benchmark-{index:08d}",
            "game": f"Benchmark Game {index % 1000}",
            "game_serial": serial,
            "file_name": f"texture_{index:08d}.png",
            "pcsx2_identifier": f"identifier_{index:08d}",
            "file_sha256": f"{index:064x}",
            "description": f"Synthetic scenery object {index % 500}",
            "tags": ["benchmark", "scenery"],
            "width": 256,
            "height": 256,
        }


def run(count: int = 10_000) -> dict[str, int | float]:
    if count < 1:
        raise ValueError("count must be positive")
    with tempfile.TemporaryDirectory() as temporary:
        database_path = Path(temporary) / "benchmark.sqlite"
        with SQLiteCatalog(database_path) as catalog:
            tracemalloc.start()
            started = time.perf_counter()
            imported = catalog.import_records(synthetic_records(count))
            import_seconds = time.perf_counter() - started
            current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            started = time.perf_counter()
            results = catalog.search("scenery object", limit=50)
            search_ms = (time.perf_counter() - started) * 1000
            page_bytes = catalog.connection.execute("PRAGMA page_count").fetchone()[0] * \
                catalog.connection.execute("PRAGMA page_size").fetchone()[0]
            return {
                "records": imported,
                "import_seconds": round(import_seconds, 3),
                "search_ms_for_first_50": round(search_ms, 3),
                "search_results_returned": len(results),
                "python_tracemalloc_current_bytes": current,
                "python_tracemalloc_peak_bytes": peak,
                "sqlite_page_bytes": page_bytes,
            }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=int, default=10_000)
    print(json.dumps(run(parser.parse_args().records), indent=2))
