#!/usr/bin/env python3
"""Small synthetic SQLite foundation benchmark; results are not production claims."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import queue
import threading
import tempfile
import time
import tracemalloc
from pathlib import Path

from database import SQLiteCatalog
from PIL import Image

try:
    import resource
except ImportError:
    resource = None


def process_peak_rss_bytes() -> int | None:
    if resource is None:
        return None
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss * (1024 if rss < 10**9 else 1))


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
            tracemalloc.start()
            started = time.perf_counter()
            result = catalog.generate_missing_fingerprints()
            generation_seconds = time.perf_counter() - started
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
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
                "python_tracemalloc_peak_bytes": peak,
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
            tracemalloc.start()
            started = time.perf_counter()
            result = catalog.search_similar_textures(
                [{"algorithm": "phash64", "version": 1, "digest": query_digest}],
                max_hamming=14,
                candidate_limit=5000,
            )
            search_ms = (time.perf_counter() - started) * 1000
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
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
                "python_tracemalloc_search_peak_bytes": peak,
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=int, default=10_000)
    parser.add_argument("--recognition-records", type=int, default=0)
    parser.add_argument("--scan-files", type=int, default=0)
    parser.add_argument("--gui-records", type=int, default=0)
    parser.add_argument("--fingerprint-records", type=int, default=0)
    parser.add_argument("--fingerprint-generation-sample", type=int, default=0)
    arguments = parser.parse_args()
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
    print(json.dumps(result, indent=2))
