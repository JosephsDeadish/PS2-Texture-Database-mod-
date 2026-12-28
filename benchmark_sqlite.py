#!/usr/bin/env python3
"""Small synthetic SQLite foundation benchmark; results are not production claims."""

from __future__ import annotations

import argparse
from collections import deque
import hashlib
import io
import json
import queue
import math
import os
import shutil
import sqlite3
import statistics
import threading
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from database import SQLiteCatalog
from PIL import Image

try:
    import resource
except ImportError:
    resource = None


def process_peak_rss_bytes() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    if resource is None:
        return None
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss * (1024 if rss < 10**9 else 1))


def _current_rss_bytes() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _directory_bytes(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


class _ResourceSampler:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory
        self.peak_rss = _current_rss_bytes() or 0
        self.peak_directory_bytes = (
            _directory_bytes(directory) if directory is not None else 0
        )
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)

    def _sample(self) -> None:
        while not self._stop.wait(0.01):
            self.peak_rss = max(self.peak_rss, _current_rss_bytes() or 0)
            if self.directory is not None:
                self.peak_directory_bytes = max(
                    self.peak_directory_bytes, _directory_bytes(self.directory)
                )

    def __enter__(self) -> "_ResourceSampler":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join()
        self.peak_rss = max(self.peak_rss, _current_rss_bytes() or 0)
        if self.directory is not None:
            self.peak_directory_bytes = max(
                self.peak_directory_bytes, _directory_bytes(self.directory)
            )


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


def prepare_workflow_catalog(filename: Path, count: int) -> dict[str, object]:
    """Create a reusable synthetic catalog; never replace an existing file."""
    if count < 1:
        raise ValueError("record count must be positive")
    if filename.exists():
        raise FileExistsError(filename)
    filename.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=filename.parent, prefix=".benchmark-") as directory:
        staged = Path(directory) / "catalog.ps2tdb"

        def records():
            for index, record in enumerate(synthetic_records(count)):
                game = index % 1000
                record["game_serial"] = f"SLUS-{game:05d}"
                record["folder"] = f"Collection {index % 20}"
                yield record

        started = time.perf_counter()
        with SQLiteCatalog(staged) as catalog:
            imported = catalog.import_records(records())
            entity = catalog.create_entity("Benchmark entity", "Object")
            for index in range(min(count, 100)):
                catalog.associate_texture(f"benchmark-{index:08d}", entity)
        # Hard-link publication refuses to overwrite a file created concurrently.
        os.link(staged, filename)
        return {
            "measurement": "synthetic catalog creation",
            "records": imported,
            "seconds": round(time.perf_counter() - started, 3),
            "catalog_bytes": filename.stat().st_size,
        }


def run_workflow_benchmark(filename: Path, *, gui: bool = False) -> dict[str, object]:
    """Measure operations on a private working copy of a prebuilt catalog."""
    import app

    source = filename.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    result: dict[str, object] = {
        "measurement": "synthetic Tk workflow" if gui else "synthetic database-only workflow",
        "source_catalog_bytes": source.stat().st_size,
        "operations_seconds": {},
    }
    times = result["operations_seconds"]
    assert isinstance(times, dict)

    def measure(name, operation):
        started = time.perf_counter()
        value = operation()
        times[name] = round(time.perf_counter() - started, 6)
        return value

    rss_before = _current_rss_bytes()
    with tempfile.TemporaryDirectory(prefix="ps2tdb-workflow-benchmark-") as directory:
        path = Path(directory) / "working.ps2tdb"
        with _ResourceSampler() as sampler:
            if gui:
                root = app.tk.Tk()
                root.withdraw()
                window = app.TextureDatabaseApp(root)
                try:
                    def open_catalog():
                        window._install_working_database(source)
                        window.database_path = source
                        window.refresh()
                        root.update()

                    measure("open_and_first_page", open_catalog)
                    database = window.sqlite_catalog
                    result["records"] = database.table_count("textures")
                    window.view_mode = "gallery"
                    measure("gallery_first_page", lambda: (window.refresh(), root.update()))
                    window.current_page = 2
                    measure("gallery_next_page", lambda: (window.refresh(), root.update()))
                    window.view_mode = "table"
                    window.current_page = max(1, result["records"] // window.page_size)
                    measure("deep_page", lambda: (window.refresh(), root.update()))
                    measure("universal_search", lambda: database.universal_search(
                        "scenery", limit=50, offset=0
                    ))
                    entity = database.search_entities("Benchmark", limit=1)[0][0]["id"]
                    measure("entity_textures", lambda: database.query_entity_textures(entity))
                    measure("virtual_folder", lambda: database.query_page(
                        virtual_collection=("folder", "Collection 0")
                    ))
                    measure("individual_edit", lambda: database.update_texture_fields(
                        "benchmark-00000000", {"description": "Edited benchmark"}
                    ))
                    window._selected_texture_ids = {
                        f"benchmark-{index:08d}" for index in range(min(100, result["records"]))
                    }

                    def bulk_edit():
                        token = window._capture_bulk_selection(("description",))
                        database.update_textures_fields(
                            database.undo_capture_texture_ids(token),
                            {"description": "Bulk edited benchmark"},
                        )
                        window._push_sqlite_delta("Benchmark", token)

                    measure("bulk_select_and_edit_100", bulk_edit)
                    # Measure a queued callback delayed by a synchronous refresh.
                    delays = []
                    start = time.perf_counter()
                    root.after(1, lambda: delays.append(time.perf_counter() - start))
                    window.refresh()
                    root.update()
                    result["refresh_callback_delay_seconds"] = round(delays[0], 6) if delays else None
                    measure("save", lambda: window._save_working_database(path))
                    measure("switch_and_reopen", open_catalog)
                finally:
                    root.destroy()
            else:
                def open_catalog():
                    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
                        with sqlite3.connect(path) as destination:
                            original.backup(destination)
                    return SQLiteCatalog(path)

                database = measure("open_working_copy", open_catalog)
                try:
                    result["records"] = database.table_count("textures")
                    measure("first_page", lambda: database.query_page(limit=100))
                    measure("deep_page", lambda: database.query_page(
                        limit=100, offset=max(0, result["records"] - 100)
                    ))
                    measure("universal_search", lambda: database.universal_search(
                        "scenery", limit=50, offset=0
                    ))
                    entity = database.search_entities("Benchmark", limit=1)[0][0]["id"]
                    measure("entity_textures", lambda: database.query_entity_textures(entity))
                    measure("virtual_folder", lambda: database.query_page(
                        virtual_collection=("folder", "Collection 0")
                    ))
                    measure("individual_edit", lambda: database.update_texture_fields(
                        "benchmark-00000000", {"description": "Edited benchmark"}
                    ))
                    def bulk_edit():
                        token = database.create_undo_capture(
                            ("description",), texture_ids=(
                                f"benchmark-{index:08d}"
                                for index in range(min(100, result["records"]))
                            )
                        )
                        database.update_textures_fields(
                            database.undo_capture_texture_ids(token),
                            {"description": "Bulk edited benchmark"},
                        )
                        database.discard_undo_capture(token)

                    measure("bulk_select_and_edit_100", bulk_edit)
                    measure("save_copy", lambda: database.backup_to(
                        Path(directory) / "saved.ps2tdb"
                    ))
                finally:
                    database.close()
        result["rss_before_bytes"] = rss_before
        result["peak_rss_bytes"] = sampler.peak_rss
        result["incremental_peak_rss_bytes"] = (
            max(0, sampler.peak_rss - rss_before) if rss_before is not None else None
        )
    return result


def _manifest_benchmark_records(count: int):
    for index, record in enumerate(synthetic_records(count)):
        record["metadata"] = {"benchmark_group": index % 100}
        record["related"] = (
            [{"id": f"benchmark-{index - 1:08d}", "relation": "paired"}]
            if index > 0 and index % 100 == 0 else []
        )
        yield record


def run_manifest_export_benchmark(
    count: int, *, selected_count: int = 1000
) -> dict[str, object]:
    """Benchmark full/scoped streaming export and reimport resource use."""
    if count < 1 or selected_count < 1:
        raise ValueError("record counts must be positive")

    original_tempdir = tempfile.tempdir
    with tempfile.TemporaryDirectory(prefix="ps2tdb-manifest-benchmark-") as temporary:
        root = Path(temporary)
        scratch = root / "scratch"
        scratch.mkdir()
        tempfile.tempdir = str(scratch)
        database_path = root / "source.ps2tdb"
        result: dict[str, object] = {"records": count, "measurements": "synthetic"}
        try:
            with SQLiteCatalog(database_path) as catalog:
                started = time.perf_counter()
                imported = catalog.import_records(_manifest_benchmark_records(count))
                result["catalog_import_seconds"] = round(time.perf_counter() - started, 3)
                result["records_imported"] = imported

                contributor = "benchmark-contributor"
                catalog.register_contributor(contributor, "Benchmark contributor")
                parent = catalog.create_entity(
                    "Benchmark parent", "Location", contributor_id=contributor
                )
                entity = catalog.create_entity(
                    "Benchmark entity", "Object", contributor_id=contributor
                )
                catalog.add_entity_relationship(entity, parent, "part of")
                role = catalog.add_category("Benchmark category")
                for index in range(min(count, 100)):
                    texture_id = f"benchmark-{index:08d}"
                    catalog.associate_texture(
                        texture_id, entity, role="Benchmark role",
                        usage_context="interior", confirmation_status="confirmed",
                        contributor_id=contributor,
                    )
                    catalog.set_texture_category(
                        texture_id, role, contributor_id=contributor
                    )
                catalog.record_revision(
                    "benchmark-00000000", {"description": "benchmark revision"},
                    contributor,
                )
                with catalog.transaction() as connection:
                    for index in range(0, count, 100):
                        catalog._insert_image_fingerprint(
                            connection,
                            f"benchmark-{index:08d}",
                            {
                                "algorithm": "phash64", "version": 1,
                                "digest": hashlib.sha256(
                                    f"export-fingerprint-{index}".encode("ascii")
                                ).hexdigest()[:16],
                                "image_role": "replacement", "width": 256, "height": 256,
                            },
                        )

                source_database_bytes = sum(
                    path.stat().st_size for path in root.glob("source.ps2tdb*")
                    if path.is_file()
                )
                selected_ids = tuple(
                    f"benchmark-{index:08d}"
                    for index in range(min(count, selected_count))
                )
                tempfile.tempdir = str(scratch)
                for label, filters in (
                    ("full", {}),
                    ("scoped", {"texture_ids": selected_ids}),
                ):
                    export_path = root / f"{label}.ps2tdb.json"
                    baseline = _directory_bytes(root)
                    started = time.perf_counter()
                    with _ResourceSampler(root) as sampler:
                        exported = catalog.export_manifest(export_path, **filters)
                    elapsed = time.perf_counter() - started
                    manifest_bytes = export_path.stat().st_size
                    result[f"{label}_export"] = {
                        "records": exported,
                        "seconds": round(elapsed, 3),
                        "output_bytes": manifest_bytes,
                        "sampled_peak_process_rss_bytes": sampler.peak_rss,
                        "sampled_peak_extra_disk_bytes": max(
                            0, sampler.peak_directory_bytes - baseline
                        ),
                        "source_catalog_bytes": source_database_bytes,
                    }

                    restore_path = root / f"{label}-restore.ps2tdb"
                    restore_temp = root / f"{label}-import-temp"
                    restore_temp.mkdir()
                    tempfile.tempdir = str(restore_temp)
                    restore_baseline = _directory_bytes(restore_temp)
                    started = time.perf_counter()
                    with SQLiteCatalog(restore_path) as restored:
                        with _ResourceSampler(restore_temp) as sampler:
                            restored_count = restored.import_manifest(export_path)
                        import_seconds = time.perf_counter() - started
                        if restored_count != exported or restored.table_count("textures") != exported:
                            raise AssertionError("Manifest reimport changed the texture count.")
                        samples = (
                            ("benchmark-00000000",)
                            if label == "scoped" else (
                                "benchmark-00000000",
                                f"benchmark-{min(count - 1, 100):08d}",
                                f"benchmark-{count - 1:08d}",
                            )
                        )
                        for texture_id in samples:
                            original = catalog.get_texture(texture_id)
                            copy = restored.get_texture(texture_id)
                            if original is None or copy is None:
                                raise AssertionError("Manifest reimport lost a sampled texture.")
                            for key in (
                                "game_serial", "pcsx2_identifier", "file_sha256",
                                "decoded_pixel_hash", "tags", "metadata", "related",
                            ):
                                if original[key] != copy[key]:
                                    raise AssertionError(
                                        f"Manifest reimport changed {key} for {texture_id}."
                                    )
                        expected_relationships = (
                            count if label == "full" else min(count, selected_count)
                        )
                        expected_relationships = max(
                            0, (expected_relationships - 1) // 100
                        )
                        actual_relationships = restored.connection.execute(
                            "SELECT COUNT(*) FROM texture_relationships"
                        ).fetchone()[0]
                        if actual_relationships != expected_relationships:
                            raise AssertionError("Manifest reimport changed relationships.")
                        scope_count = (
                            count if label == "full" else min(count, selected_count)
                        )
                        expected_metadata_counts = {
                            "texture_entity_associations": min(scope_count, 100),
                            "texture_categories": min(scope_count, 100),
                            "image_fingerprints": (
                                scope_count + (scope_count + 99) // 100
                            ),
                            "record_revisions": 1,
                            "entity_relationships": 1,
                        }
                        actual_metadata_counts = {
                            table: restored.connection.execute(
                                f"SELECT COUNT(*) FROM {table}"
                            ).fetchone()[0]
                            for table in expected_metadata_counts
                        }
                        if actual_metadata_counts != expected_metadata_counts:
                            raise AssertionError(
                                "Manifest reimport changed attributed metadata: "
                                f"{actual_metadata_counts} != {expected_metadata_counts}"
                            )
                        result[f"{label}_reimport"] = {
                            "seconds": round(import_seconds, 3),
                            "records": restored_count,
                            "sampled_peak_process_rss_bytes": sampler.peak_rss,
                            "staging_spool_peak_bytes": max(
                                0, sampler.peak_directory_bytes - restore_baseline
                            ),
                            "restored_catalog_bytes": sum(
                                path.stat().st_size
                                for path in root.glob(f"{label}-restore.ps2tdb*")
                                if path.is_file()
                            ),
                            "metadata_rows": actual_metadata_counts,
                        }
                    export_path.unlink()
                    for path in root.glob(f"{label}-restore.ps2tdb*"):
                        path.unlink(missing_ok=True)
                    restore_path.unlink(missing_ok=True)
                    for path in restore_temp.iterdir():
                        if path.is_dir():
                            shutil.rmtree(path)
                        else:
                            path.unlink(missing_ok=True)
                    restore_temp.rmdir()
                    tempfile.tempdir = str(scratch)

                full_bytes = int(result["full_export"]["output_bytes"])
                spool_bytes = int(result["full_reimport"]["staging_spool_peak_bytes"])
                restored_bytes = int(result["full_reimport"]["restored_catalog_bytes"])
                result["fresh_import_free_space_recommendation_bytes"] = math.ceil(
                    (full_bytes + spool_bytes + restored_bytes) * 1.2
                )
        finally:
            tempfile.tempdir = original_tempdir
    return result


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


def _recognition_record(index: int, *, scanned: bool = False) -> dict[str, object]:
    return {
        "id": f"{'scan' if scanned else 'benchmark'}-{index:08d}",
        "game": f"Benchmark Game {index:08d}",
        "game_serial": f"SLUS-{index:05d}",
        "executable_crc": "AB12CD34",
        "region": "NTSC-U",
        "revision": "1.00",
        "file_name": f"texture_{index:08d}.png",
        "pcsx2_identifier": f"target_{index:08d}",
        "pcsx2_identifier_explicit": True,
        "file_sha256": f"{index:064x}",
        "path": "",
        "width": 1,
        "height": 1,
        "image_format": "png",
    }


def run_recognition(count: int) -> dict[str, int | float | str]:
    """Measure DB-only target recognition against an equivalent synthetic catalog."""
    if count < 1:
        raise ValueError("count must be positive")
    with tempfile.TemporaryDirectory() as temporary:
        with SQLiteCatalog(Path(temporary) / "recognition.sqlite") as catalog:
            tracemalloc.start()
            started = time.perf_counter()
            imported = catalog.import_records(
                (_recognition_record(index) for index in range(count))
            )
            import_seconds = time.perf_counter() - started
            started = time.perf_counter()
            result = catalog.integrate_scanned_records(
                (_recognition_record(index, scanned=True) for index in range(count))
            )
            integration_seconds = time.perf_counter() - started
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            return {
                "measurement": "database-only synthetic recognition",
                "catalog_records": imported,
                "scan_records": count,
                "catalog_import_seconds": round(import_seconds, 3),
                "recognition_integration_seconds": round(integration_seconds, 3),
                "candidate_matching_seconds": round(
                    result.candidate_matching_seconds, 3
                ),
                "database_transaction_seconds": round(
                    result.database_transaction_seconds, 3
                ),
                "matched_records": result.recognized,
                "records_per_second": round(count / max(integration_seconds, 1e-9), 2),
                "python_tracemalloc_peak_bytes": peak,
            }


def run_file_scan(count: int) -> dict[str, int | float | str]:
    """Measure actual local image discovery, metadata extraction, and SHA-256 hashing."""
    if count < 1:
        raise ValueError("count must be positive")
    from app import TextureCatalog

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        image_buffer = io.BytesIO()
        Image.new("RGBA", (1, 1), (255, 0, 0, 255)).save(image_buffer, format="PNG")
        image_bytes = image_buffer.getvalue()
        for index in range(count):
            (root / f"texture_{index:08d}.png").write_bytes(image_bytes)
        tracemalloc.start()
        started = time.perf_counter()
        scanned = sum(
            1 for _ in TextureCatalog.scan_entries(root, "SLUS-12345")
        )
        scan_seconds = time.perf_counter() - started
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return {
            "measurement": "actual local files (discovery, image metadata, SHA-256)",
            "files": scanned,
            "scan_and_hash_seconds": round(scan_seconds, 3),
            "files_per_second": round(scanned / max(scan_seconds, 1e-9), 2),
            "python_tracemalloc_peak_bytes": peak,
        }


def run_fingerprint_generation(count: int = 100) -> dict[str, int | float | str]:
    """Measure actual local image decoding and fingerprint persistence."""
    if count < 1:
        raise ValueError("count must be positive")
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        images = root / "images"
        images.mkdir()
        image_buffer = io.BytesIO()
        Image.new("RGBA", (16, 16), (90, 40, 170, 192)).save(image_buffer, format="PNG")
        image_bytes = image_buffer.getvalue()
        records = []
        for index in range(count):
            image_path = images / f"texture-{index:08d}.png"
            image_path.write_bytes(image_bytes)
            records.append({
                "id": f"fingerprint-{index:08d}",
                "game": "Fingerprint benchmark",
                "game_serial": "SLUS-12345",
                "file_name": image_path.name,
                "pcsx2_identifier": f"target-{index:08d}",
                "path": str(image_path),
                "file_sha256": hashlib.sha256(image_bytes).hexdigest(),
                "file_size": len(image_bytes),
            })
        with SQLiteCatalog(root / "generation.ps2tdb") as catalog:
            catalog.import_records(records)
            page_size = catalog.connection.execute("PRAGMA page_size").fetchone()[0]
            base_database_bytes = (
                catalog.connection.execute("PRAGMA page_count").fetchone()[0] * page_size
            )
            started = time.perf_counter()
            result = catalog.generate_missing_fingerprints()
            generation_seconds = time.perf_counter() - started
            database_bytes = sum(
                path.stat().st_size for path in root.glob("generation.ps2tdb*")
            )
            fingerprint_database_bytes = (
                catalog.connection.execute("PRAGMA page_count").fetchone()[0] * page_size
            )
            return {
                "measurement": "actual local decoded image fingerprint generation",
                "image_records": result["processed"],
                "fingerprinted": result["fingerprinted"],
                "generation_seconds": round(generation_seconds, 3),
                "images_per_second": round(
                    result["fingerprinted"] / max(generation_seconds, 1e-9), 2
                ),
                "unchanged": result["unchanged"],
                "skipped": result["skipped"],
                "process_peak_rss_bytes": process_peak_rss_bytes(),
                "sqlite_catalog_bytes": database_bytes,
                "fingerprint_storage_overhead_bytes": (
                    fingerprint_database_bytes - base_database_bytes
                ),
            }


def run_fingerprint_search(count: int) -> dict[str, int | float | str | bool | None]:
    """Measure indexed perceptual search against synthetic fingerprint records."""
    if count < 1:
        raise ValueError("count must be positive")
    with tempfile.TemporaryDirectory() as temporary:
        database_path = Path(temporary) / "fingerprints.ps2tdb"
        with SQLiteCatalog(database_path) as catalog:
            started = time.perf_counter()
            imported = catalog.import_records(
                _recognition_record(index) for index in range(count)
            )
            import_seconds = time.perf_counter() - started
            page_size = catalog.connection.execute("PRAGMA page_size").fetchone()[0]
            base_database_bytes = (
                catalog.connection.execute("PRAGMA page_count").fetchone()[0] * page_size
            )
            started = time.perf_counter()
            with catalog.transaction() as connection:
                for index in range(count):
                    digest = hashlib.sha256(
                        f"benchmark-image-{index}".encode("ascii")
                    ).hexdigest()[:16]
                    catalog._insert_image_fingerprint(
                        connection,
                        f"benchmark-{index:08d}",
                        {
                            "algorithm": "phash64",
                            "version": 1,
                            "digest": digest,
                            "image_role": "replacement",
                            "width": 32,
                            "height": 32,
                        },
                    )
            index_seconds = time.perf_counter() - started
            query_digest = hashlib.sha256(b"benchmark-image-0").hexdigest()[:16]
            started = time.perf_counter()
            result = catalog.search_similar_textures(
                [{"algorithm": "phash64", "version": 1, "digest": query_digest}],
                max_hamming=14,
                candidate_limit=5000,
            )
            search_ms = (time.perf_counter() - started) * 1000
            rss_bytes = process_peak_rss_bytes()
            catalog_bytes = sum(
                path.stat().st_size for path in Path(temporary).glob("fingerprints.ps2tdb*")
            )
            fingerprint_database_bytes = (
                catalog.connection.execute("PRAGMA page_count").fetchone()[0] * page_size
            )
            return {
                "measurement": "indexed synthetic perceptual fingerprint search",
                "records": imported,
                "fingerprint_index_build_seconds": round(index_seconds, 3),
                "search_ms": round(search_ms, 3),
                "candidate_count": result["candidate_count"],
                "candidates_truncated": result["candidates_truncated"],
                "results_returned": len(result["results"]),
                "process_peak_rss_bytes": rss_bytes,
                "sqlite_catalog_bytes": catalog_bytes,
                "fingerprint_storage_overhead_bytes": (
                    fingerprint_database_bytes - base_database_bytes
                ),
                "catalog_import_seconds": round(import_seconds, 3),
            }


def run_gui_responsiveness(count: int) -> dict[str, int | float | str]:
    """Measure Tk timer responsiveness while SQLite integration runs in its worker."""
    import app
    from unittest.mock import patch

    if count < 1:
        raise ValueError("count must be positive")
    if app.tk is None:
        raise RuntimeError("Tkinter is unavailable.")
    root = app.tk.Tk()
    root.withdraw()
    window = app.TextureDatabaseApp(root)
    window._scan_results = queue.Queue()
    spool = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
    for index in range(count):
        serial = f"SLUS-{index % 100000:05d}"
        spool.write(json.dumps({
            "id": f"gui-{index:08d}",
            "game": f"GUI benchmark {index % 1000}",
            "game_serial": serial,
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.00",
            "file_name": f"texture_{index:08d}.png",
            "pcsx2_identifier": f"gui-target-{index:08d}",
            "pcsx2_identifier_explicit": True,
            "path": "",
            "related": [],
        }) + "\n")
    spool.seek(0)
    window._scan_results.put((spool, 0, None))
    window._scan_active = True
    window._scan_phase = "scanning"
    window._scan_cancel_event = threading.Event()
    timer_ticks = 0
    maximum_gap = 0.0
    last_tick: float | None = None

    def tick() -> None:
        nonlocal timer_ticks, maximum_gap, last_tick
        now = time.perf_counter()
        if last_tick is not None:
            maximum_gap = max(maximum_gap, now - last_tick)
        last_tick = now
        timer_ticks += 1
        if window._scan_active:
            root.after(5, tick)

    root.after(5, tick)
    original_review = window._show_scan_review_dialog
    window._show_scan_review_dialog = (
        lambda filename: window._remove_scan_review_database(filename)
    )
    started = time.perf_counter()
    tracemalloc.start()
    try:
        with patch.object(app.messagebox, "showinfo"):
            window._poll_scan_result()
            deadline = started + max(60, count / 500)
            while window._scan_active and time.perf_counter() < deadline:
                root.update()
                time.sleep(0.002)
        if window._scan_active:
            window.cancel_scan()
            raise TimeoutError("GUI integration benchmark timed out.")
        duration = time.perf_counter() - started
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return {
            "measurement": "Tk/Xvfb responsiveness during background SQLite integration",
            "scan_records": count,
            "integration_seconds": round(duration, 3),
            "timer_callbacks": timer_ticks,
            "maximum_timer_gap_ms": round(maximum_gap * 1000, 3),
            "python_tracemalloc_peak_bytes": peak,
            "textures_in_working_catalog": window.sqlite_catalog.table_count("textures"),
        }
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        window._show_scan_review_dialog = original_review
        window._remove_scan_review_database(window._scan_review_filename or "")
        window._stop_thumbnail_workers()
        window.sqlite_catalog.close()
        root.destroy()
        window._sqlite_working_directory.cleanup()


def run_ui_query_responsiveness(
    database_path: str | Path,
    *,
    broad_query: str = "scenery",
    selective_query: str = "scenery object 17",
) -> dict[str, object]:
    """Measure Tk heartbeat delays while browsing/searching an existing SQLite catalog."""
    import tkinter as tk

    import app

    source = Path(database_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)

    root = tk.Tk()
    root.withdraw()
    window = app.TextureDatabaseApp(root)
    original_database = window.sqlite_catalog
    original_directory = window._sqlite_working_directory
    query_timings: list[dict[str, object]] = []
    apply_timings: list[float] = []
    refresh_timings: list[dict[str, object]] = []
    callback_timings: deque[dict[str, object]] = deque(maxlen=4096)
    active_case_rss: list[int] | None = None
    original_query_page = SQLiteCatalog.query_page
    original_apply = window._apply_sqlite_refresh_result
    original_after = tk.Misc.after

    def profiled_after(widget: Any, delay: Any, function: Any = None, *args: Any):
        if function is None:
            return original_after(widget, delay)

        def timed_callback(*callback_args: Any) -> Any:
            started = time.perf_counter()
            try:
                return function(*callback_args)
            finally:
                callback_timings.append({
                    "callback": getattr(function, "__name__", type(function).__name__),
                    "seconds": time.perf_counter() - started,
                })

        return original_after(widget, delay, timed_callback, *args)

    tk.Misc.after = profiled_after

    def wait_for_refresh(timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            root.update()
            if (
                window._sqlite_query_task is None
                and window._sqlite_query_pending is None
                and window._sqlite_search_debounce_after is None
                and not window.page_status.get().startswith("Loading")
            ):
                return
            time.sleep(0.001)
        raise TimeoutError("Timed out waiting for the SQLite page query.")

    try:
        wait_for_refresh()
        measurement_start_rss = _current_rss_bytes()
        original_database.close()
        original_directory.cleanup()
        window.sqlite_catalog = SQLiteCatalog(source)
        window.database_path = source
        window._sqlite_dirty = False

        def timed_query(catalog: SQLiteCatalog, **options: object):
            started = time.perf_counter()
            try:
                return original_query_page(catalog, **options)
            finally:
                query_timings.append({
                    "query": str(options.get("query", "")),
                    "offset": int(options.get("offset", 0)),
                    "seconds": time.perf_counter() - started,
                })

        SQLiteCatalog.query_page = timed_query

        def timed_apply(*args: object, **kwargs: object) -> None:
            request = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            started = time.perf_counter()
            try:
                original_apply(*args, **kwargs)
            finally:
                duration = time.perf_counter() - started
                apply_timings.append(duration)
                refresh_timings.append({
                    "requested_debounce_seconds": request.get("debounce_ms", 0) / 1000,
                    "debounce_callback_delay_seconds": (
                        request.get("debounce_fired_at", 0)
                        - request["requested_at"]
                        - request.get("debounce_ms", 0) / 1000
                        if request.get("debounce_fired_at") and request.get("requested_at")
                        else None
                    ),
                    "request_to_worker_start_seconds": (
                        request.get("worker_started_at", 0) - request["requested_at"]
                        if request.get("worker_started_at") else None
                    ),
                    "thread_start_to_worker_seconds": (
                        request.get("worker_started_at", 0)
                        - request["thread_started_at"]
                        if request.get("worker_started_at")
                        and request.get("thread_started_at") else None
                    ),
                    "debounce_callback_to_worker_start_seconds": (
                        request.get("worker_started_at", 0)
                        - request["debounce_fired_at"]
                        if request.get("worker_started_at")
                        and request.get("debounce_fired_at") else None
                    ),
                    "worker_stages_seconds": dict(request.get("worker_stages", {})),
                    "worker_result_to_tk_poll_seconds": (
                        request.get("result_polled_at", 0) - request["result_ready_at"]
                        if request.get("result_polled_at")
                        and request.get("result_ready_at") else None
                    ),
                    "tk_poll_to_apply_seconds": (
                        request.get("apply_started_at", 0) - request["result_polled_at"]
                        if request.get("apply_started_at")
                        and request.get("result_polled_at") else None
                    ),
                    "result_application_seconds": duration,
                    "request_to_apply_complete_seconds": (
                        started + duration - request["requested_at"]
                        if request.get("requested_at") else None
                    ),
                })

        window._apply_sqlite_refresh_result = timed_apply
        window.refresh()
        wait_for_refresh()

        period = 0.005
        heartbeat_delays: list[float] = []
        peak_rss = [_current_rss_bytes() or 0]
        next_due = [time.perf_counter() + period]

        def heartbeat() -> None:
            nonlocal active_case_rss
            now = time.perf_counter()
            heartbeat_delays.append(max(0.0, now - next_due[0]) * 1000)
            next_due[0] += period
            current_rss = _current_rss_bytes() or 0
            peak_rss[0] = max(peak_rss[0], current_rss)
            if active_case_rss is not None:
                active_case_rss[0] = max(active_case_rss[0], current_rss)
            delay_ms = max(1, round((next_due[0] - time.perf_counter()) * 1000))
            root.after(delay_ms, heartbeat)

        root.after(5, heartbeat)

        def measure(name: str, prepare: Any) -> dict[str, object]:
            nonlocal active_case_rss
            query_timings.clear()
            apply_timings.clear()
            refresh_timings.clear()
            first_heartbeat = len(heartbeat_delays)
            rss_before = _current_rss_bytes() or 0
            active_case_rss = [rss_before]
            callbacks_before = len(callback_timings)
            started = time.perf_counter()
            prepare()
            wait_for_refresh(timeout=120.0)
            idle_started = time.perf_counter()
            root.update_idletasks()
            idle_seconds = time.perf_counter() - idle_started
            root.update()
            delays = heartbeat_delays[first_heartbeat:]
            rss_end = _current_rss_bytes() or 0
            active_case_rss[0] = max(active_case_rss[0], rss_end)
            ordered = sorted(delays)
            p95 = ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)] if ordered else 0
            return {
                "completion_seconds_including_debounce": time.perf_counter() - started,
                "query_page_seconds": [item["seconds"] for item in query_timings],
                "query_calls": len(query_timings),
                "ui_result_application_seconds": apply_timings[:],
                "refresh_phase_timings": refresh_timings[:],
                "post_application_idle_seconds": idle_seconds,
                "slowest_tk_callbacks": sorted(
                    list(callback_timings)[callbacks_before:],
                    key=lambda item: item["seconds"],
                    reverse=True,
                )[:10],
                "visible_records": len(
                    window._gallery_visible_ids
                    if window.view_mode == "gallery"
                    else window.table.get_children()
                ),
                "page_status": window.page_status.get(),
                "heartbeat_delay_ms": {
                    "median": statistics.median(delays) if delays else 0,
                    "p95": p95,
                    "max": max(delays, default=0),
                    "samples": len(delays),
                },
                "run_sampled_rss_peak_bytes": peak_rss[0],
                "case_sampled_rss_end_bytes": rss_end,
                "case_sampled_rss_end_delta_bytes": rss_end - rss_before,
                "case_sampled_rss_peak_bytes": active_case_rss[0],
                "case_sampled_rss_peak_delta_bytes": max(
                    0, active_case_rss[0] - rss_before,
                ),
                "sqlite_result_queue_depth": window._sqlite_query_results.qsize(),
                "thumbnail_task_queue_depth": window._thumbnail_tasks.qsize(),
                "thumbnail_result_queue_depth": window._thumbnail_results.qsize(),
                "thumbnail_cache_items": len(window._thumbnail_cache),
                "pending_main_thumbnail_ids": len(
                    window._thumbnail_pending.get("main", ())
                ),
            }

        cases: dict[str, object] = {}
        cases["broad_search"] = measure(
            "broad_search", lambda: window.search_var.set(broad_query),
        )
        cases["selective_search"] = measure(
            "selective_search", lambda: window.search_var.set(selective_query),
        )

        def select_deep_page() -> None:
            window._suppress_search_refresh = True
            window.search_var.set("")
            window._suppress_search_refresh = False
            total = window.sqlite_catalog.table_count("textures")
            page_count = max(1, (total + window.page_size - 1) // window.page_size)
            window.current_page = max(1, page_count - 1)
            window.refresh()

        cases["deep_pagination"] = measure("deep_pagination", select_deep_page)

        def rapid_search_changes() -> None:
            variants = (
                broad_query, selective_query, f"{broad_query} 1",
                f"{broad_query} 10", f"{broad_query} 17",
            )
            for index in range(25):
                window.search_var.set(variants[index % len(variants)])
            window.search_var.set(selective_query)

        cases["rapid_search_changes"] = measure(
            "rapid_search_changes", rapid_search_changes,
        )

        def repeated_searches() -> None:
            for query in (
                broad_query, selective_query, f"{broad_query} 1",
                f"{broad_query} 10", selective_query,
            ):
                window.search_var.set(query)
                wait_for_refresh(timeout=120.0)

        cases["repeated_searches"] = measure(
            "repeated_searches", repeated_searches,
        )
        database_bytes = sum(
            item.stat().st_size
            for item in source.parent.glob(source.name + "*")
            if item.is_file()
        )
        return {
            "measurement": "Tk/Xvfb with an existing SQLite catalog",
            "database": str(source),
            "database_bytes_including_sidecars": database_bytes,
            "texture_records": window.sqlite_catalog.table_count("textures"),
            "process_rss_at_measurement_start_bytes": measurement_start_rss,
            "process_peak_rss_bytes": process_peak_rss_bytes(),
            "sampled_process_rss_peak_bytes": peak_rss[0],
            "cases": cases,
        }
    finally:
        SQLiteCatalog.query_page = original_query_page
        tk.Misc.after = original_after
        window._stop_thumbnail_workers()
        window.sqlite_catalog.close()
        root.destroy()
        original_directory.cleanup()


def run_complete_fingerprint_search(count: int) -> dict[str, object]:
    """Reproducible metadata-only exhaustive texture/region search and Tk benchmark."""
    import tkinter as tk
    from image_fingerprints import hamming_distance

    if count < 1:
        raise ValueError("record count must be positive")
    reference = "0" * 16
    query = [{"algorithm": "phash64", "version": 1, "digest": reference}]
    expected = 0
    with tempfile.TemporaryDirectory(prefix="ps2tdb-fingerprint-benchmark-") as directory:
        path = Path(directory) / "catalog.ps2tdb"
        with SQLiteCatalog(path) as catalog:
            started = time.perf_counter()
            catalog.import_records(synthetic_records(count))
            page_size = catalog.connection.execute("PRAGMA page_size").fetchone()[0]
            base_bytes = catalog.connection.execute("PRAGMA page_count").fetchone()[0] * page_size
            for index in range(count):
                texture_id = f"benchmark-{index:08d}"
                digest = reference if index % 10 == 0 else hashlib.sha256(
                    str(index).encode("ascii")
                ).hexdigest()[:16]
                expected += hamming_distance(reference, digest) <= 14
                region_id = catalog.create_atlas_region(
                    texture_id, name=f"Region {index:08d}", region_id=f"region-{index:08d}",
                    reference_width=16, reference_height=16, x=0, y=0, width=8, height=8,
                )
                catalog._insert_image_fingerprint(catalog.connection, texture_id, {
                    "algorithm": "phash64", "version": 1, "digest": digest,
                })
                catalog._insert_atlas_region_fingerprint(
                    catalog.connection, region_id, "a" * 64, {
                        "algorithm": "phash64", "version": 1, "digest": digest,
                        "width": 8, "height": 8,
                    },
                )
            catalog.connection.commit()
            database_bytes = catalog.connection.execute("PRAGMA page_count").fetchone()[0] * page_size
            creation_seconds = time.perf_counter() - started

        root = tk.Tk()
        root.withdraw()
        callback_errors = []
        root.report_callback_exception = lambda *error: callback_errors.append(str(error))
        cases = {}
        try:
            for kind in ("textures", "atlas_regions"):
                output: queue.Queue[Any] = queue.Queue(maxsize=1)
                temp_bytes = [0]
                delays = []
                due = [time.perf_counter() + 0.005]
                timer = [None]
                rss_before = _current_rss_bytes()

                def heartbeat():
                    now = time.perf_counter()
                    delays.append(max(0, now - due[0]) * 1000)
                    due[0] += 0.005
                    timer[0] = root.after(
                        max(1, round((due[0] - time.perf_counter()) * 1000)), heartbeat,
                    )

                def worker():
                    try:
                        with SQLiteCatalog.open_reader(path) as reader:
                            reader.connection.execute("BEGIN")

                            def progress(_done, _total):
                                pages = reader.connection.execute(
                                    "PRAGMA temp.page_count"
                                ).fetchone()[0]
                                temp_bytes[0] = max(temp_bytes[0], pages * page_size)

                            operation = (
                                reader.search_similar_textures if kind == "textures"
                                else reader.search_similar_atlas_regions
                            )
                            started = time.perf_counter()
                            result = operation(
                                query, max_hamming=14, limit=25, progress_callback=progress,
                            )
                            duration = time.perf_counter() - started
                        output.put((result, duration, None))
                    except Exception as error:
                        output.put((None, None, error))

                timer[0] = root.after(5, heartbeat)
                thread = threading.Thread(target=worker, name="fingerprint-benchmark")
                started = time.perf_counter()
                with _ResourceSampler() as sampler:
                    thread.start()
                    while thread.is_alive():
                        root.update()
                        thread.join(0.001)
                    root.update()
                root.after_cancel(timer[0])
                result, duration, error = output.get()
                if error is not None:
                    raise error
                ordered = sorted(delays)
                cases[kind] = {
                    "query_seconds": duration,
                    "completion_seconds": time.perf_counter() - started,
                    "total_matches": result["total"], "expected_matches": expected,
                    "complete": result["total"] == expected,
                    "candidate_count": result["candidate_count"],
                    "returned_page": len(result["results"]),
                    "sampled_peak_rss_bytes": sampler.peak_rss,
                    "incremental_peak_rss_bytes": max(0, sampler.peak_rss - (rss_before or 0)),
                    "temporary_sqlite_allocated_bytes": temp_bytes[0],
                    "heartbeat_ms": {
                        "median": statistics.median(delays) if delays else 0,
                        "p95": ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)] if ordered else 0,
                        "max": max(delays, default=0),
                    },
                    "queue_capacity": output.maxsize,
                }
            return {
                "measurement": "synthetic metadata-only fingerprint searches with Tk/Xvfb",
                "records": count, "creation_seconds": creation_seconds,
                "database_bytes": database_bytes,
                "fingerprint_and_region_overhead_bytes": database_bytes - base_bytes,
                "process_peak_rss_bytes": process_peak_rss_bytes(),
                "tk_callback_errors": callback_errors, "cases": cases,
            }
        finally:
            root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=int, default=10_000)
    parser.add_argument("--recognition-records", type=int, default=0)
    parser.add_argument("--scan-files", type=int, default=0)
    parser.add_argument("--gui-records", type=int, default=0)
    parser.add_argument("--fingerprint-records", type=int, default=0)
    parser.add_argument("--complete-fingerprint-records", type=int, default=0)
    parser.add_argument("--fingerprint-generation-sample", type=int, default=0)
    parser.add_argument("--manifest-export-records", type=int, default=0)
    parser.add_argument("--ui-query-database", type=Path)
    parser.add_argument("--prepare-workflow-catalog", type=Path)
    parser.add_argument("--workflow-catalog", type=Path)
    parser.add_argument("--workflow-gui", action="store_true")
    arguments = parser.parse_args()
    if arguments.complete_fingerprint_records:
        print(json.dumps(run_complete_fingerprint_search(
            arguments.complete_fingerprint_records,
        ), indent=2))
        raise SystemExit
    if arguments.prepare_workflow_catalog and arguments.workflow_catalog:
        parser.error("Choose dataset preparation or workflow measurement, not both.")
    if arguments.prepare_workflow_catalog:
        print(json.dumps(prepare_workflow_catalog(
            arguments.prepare_workflow_catalog, arguments.records
        ), indent=2))
        raise SystemExit
    if arguments.workflow_catalog:
        print(json.dumps(run_workflow_benchmark(
            arguments.workflow_catalog, gui=arguments.workflow_gui
        ), indent=2))
        raise SystemExit
    result: dict[str, object] = {"import_and_search": run(arguments.records)}
    if arguments.recognition_records:
        result["recognition"] = run_recognition(arguments.recognition_records)
    if arguments.scan_files:
        result["file_scan"] = run_file_scan(arguments.scan_files)
    if arguments.gui_records:
        result["gui_responsiveness"] = run_gui_responsiveness(arguments.gui_records)
    if arguments.fingerprint_records:
        result["fingerprint_search"] = run_fingerprint_search(arguments.fingerprint_records)
    if arguments.fingerprint_generation_sample:
        result["fingerprint_generation"] = run_fingerprint_generation(
            arguments.fingerprint_generation_sample
        )
    if arguments.manifest_export_records:
        result["manifest_export"] = run_manifest_export_benchmark(
            arguments.manifest_export_records
        )
    if arguments.ui_query_database:
        result["ui_query_responsiveness"] = run_ui_query_responsiveness(
            arguments.ui_query_database
        )
    print(json.dumps(result, indent=2))
