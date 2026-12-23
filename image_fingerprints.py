"""Versioned, deterministic fingerprints for locally available texture images."""

from __future__ import annotations

import hashlib
import io
import math
import struct
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps


FINGERPRINT_VERSION = 1
MAX_FINGERPRINT_FILE_BYTES = 64 * 1024 * 1024
MAX_FINGERPRINT_PIXELS = 16_000_000
FINGERPRINT_ALGORITHMS = (
    "file_sha256",
    "rgba_sha256",
    "rgb_sha256",
    "alpha_sha256",
    "phash64",
    "alpha_phash64",
)
_DCT_COSINES = tuple(
    tuple(math.cos((2 * position + 1) * frequency * math.pi / 64) for position in range(32))
    for frequency in range(8)
)


def _pixel_digest(algorithm: str, width: int, height: int, pixels: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(f"ps2tdb:{algorithm}:v{FINGERPRINT_VERSION}\0".encode("ascii"))
    digest.update(struct.pack(">II", width, height))
    digest.update(pixels)
    return digest.hexdigest()


def _dct_hash(image: Image.Image) -> str:
    resized = image.resize((32, 32), Image.Resampling.LANCZOS)
    values = list(resized.get_flattened_data())
    coefficients: list[float] = []
    for vertical in range(8):
        cv = 1 / math.sqrt(2) if vertical == 0 else 1.0
        for horizontal in range(8):
            ch = 1 / math.sqrt(2) if horizontal == 0 else 1.0
            coefficient = 0.0
            horizontal_cosines = _DCT_COSINES[horizontal]
            vertical_cosines = _DCT_COSINES[vertical]
            for y in range(32):
                vertical_term = vertical_cosines[y]
                row_offset = y * 32
                for x in range(32):
                    coefficient += (
                        values[row_offset + x]
                        * horizontal_cosines[x]
                        * vertical_term
                    )
            coefficients.append(coefficient * cv * ch)
    median_values = sorted(coefficients[1:])
    median = median_values[len(median_values) // 2]
    bits = 0
    for coefficient in coefficients:
        bits = (bits << 1) | int(coefficient > median)
    return f"{bits:016x}"


def _hash_alpha_image(alpha: Image.Image) -> str:
    return _dct_hash(alpha)


def fingerprint_bytes(data: bytes) -> dict[str, Any]:
    if not data:
        raise ValueError("The image file is empty.")
    if len(data) > MAX_FINGERPRINT_FILE_BYTES:
        raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
    file_sha256 = hashlib.sha256(data).hexdigest()
    try:
        with Image.open(
            io.BytesIO(data),
            formats=("PNG", "GIF", "DDS", "JPEG", "BMP", "TGA", "WEBP", "TIFF"),
        ) as decoded:
            if not decoded.width or not decoded.height:
                raise ValueError("The image has invalid dimensions.")
            if decoded.width * decoded.height > MAX_FINGERPRINT_PIXELS:
                raise ValueError("The image exceeds the 16-million-pixel fingerprinting limit.")
            decoded.seek(0)
            oriented = ImageOps.exif_transpose(decoded)
            if oriented.width * oriented.height > MAX_FINGERPRINT_PIXELS:
                raise ValueError("The oriented image exceeds the pixel limit.")
            rgba = oriented.convert("RGBA")
            width, height = rgba.size
            rgba_bytes = rgba.tobytes()
            red, green, blue, alpha = rgba.split()
            rgb_bytes = Image.merge("RGB", (red, green, blue)).tobytes()
            alpha_bytes = alpha.tobytes()
            alpha_min, alpha_max = alpha.getextrema()
            alpha_histogram = alpha.histogram()
            transparent = alpha_histogram[0]
            partial = sum(alpha_histogram[1:255])
            opaque = alpha_histogram[255]
            black = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
            composited = Image.alpha_composite(black, rgba).convert("L")
            perceptual = _dct_hash(composited)
            alpha_perceptual = _hash_alpha_image(alpha)
            characteristics = {
                "alpha_min": int(alpha_min),
                "alpha_max": int(alpha_max),
                "transparent_pixels": transparent,
                "partial_alpha_pixels": partial,
                "opaque_pixels": opaque,
                "alpha_phash64": alpha_perceptual,
                "normalization": "exif-transpose;frame-0;RGBA;ignore-ICC",
            }
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        if isinstance(error, ValueError) and str(error).startswith(
            ("The image exceeds", "The oriented image exceeds")
        ):
            raise
        raise ValueError(f"Unsupported or corrupt image: {error}") from error
    return {
        "version": FINGERPRINT_VERSION,
        "source_file_sha256": file_sha256,
        "width": width,
        "height": height,
        "image_role": "unknown",
        "characteristics": characteristics,
        "fingerprints": [
            {"algorithm": "file_sha256", "version": FINGERPRINT_VERSION, "digest": file_sha256},
            {"algorithm": "rgba_sha256", "version": FINGERPRINT_VERSION,
             "digest": _pixel_digest("rgba_sha256", width, height, rgba_bytes)},
            {"algorithm": "rgb_sha256", "version": FINGERPRINT_VERSION,
             "digest": _pixel_digest("rgb_sha256", width, height, rgb_bytes)},
            {"algorithm": "alpha_sha256", "version": FINGERPRINT_VERSION,
             "digest": _pixel_digest("alpha_sha256", width, height, alpha_bytes)},
            {"algorithm": "phash64", "version": FINGERPRINT_VERSION, "digest": perceptual},
            {"algorithm": "alpha_phash64", "version": FINGERPRINT_VERSION,
             "digest": alpha_perceptual},
        ],
    }


def fingerprint_region_image(image: Image.Image) -> dict[str, Any]:
    """Fingerprint a selected crop using v1 image algorithms, without file identity."""
    if not image.width or not image.height:
        raise ValueError("A region fingerprint requires non-empty image dimensions.")
    if image.width * image.height > MAX_FINGERPRINT_PIXELS:
        raise ValueError("The region exceeds the 16-million-pixel fingerprinting limit.")
    rgba = image.convert("RGBA")
    try:
        encoded = io.BytesIO()
        rgba.save(encoded, format="PNG")
        if encoded.tell() > MAX_FINGERPRINT_FILE_BYTES:
            raise ValueError("The region exceeds the 64 MiB fingerprinting limit.")
        fingerprint = fingerprint_bytes(encoded.getvalue())
    finally:
        rgba.close()
    fingerprint["fingerprints"] = [
        item for item in fingerprint["fingerprints"]
        if item["algorithm"] != "file_sha256"
    ]
    return fingerprint


def fingerprint_file(path: str | Path) -> dict[str, Any]:
    image_path = Path(path)
    try:
        before = image_path.stat()
        if before.st_size > MAX_FINGERPRINT_FILE_BYTES:
            raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
        with image_path.open("rb") as stream:
            data = stream.read(MAX_FINGERPRINT_FILE_BYTES + 1)
        if len(data) > MAX_FINGERPRINT_FILE_BYTES:
            raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
        after = image_path.stat()
    except OSError as error:
        raise ValueError(f"The local image is unavailable: {error}") from error
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("The image changed while it was being fingerprinted.")
    result = fingerprint_bytes(data)
    result["file_size"] = len(data)
    result["mtime_ns"] = after.st_mtime_ns
    result["ctime_ns"] = after.st_ctime_ns
    result["inode"] = after.st_ino
    return result


def file_content_signature(path: str | Path) -> dict[str, int | str]:
    image_path = Path(path)
    try:
        before = image_path.stat()
        if before.st_size > MAX_FINGERPRINT_FILE_BYTES:
            raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
        digest = hashlib.sha256()
        size = 0
        with image_path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(block)
                if size > MAX_FINGERPRINT_FILE_BYTES:
                    raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
                digest.update(block)
        after = image_path.stat()
    except OSError as error:
        raise ValueError(f"The local image is unavailable: {error}") from error
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("The image changed while its file signature was being checked.")
    return {
        "file_sha256": digest.hexdigest(),
        "file_size": size,
        "mtime_ns": after.st_mtime_ns,
        "ctime_ns": after.st_ctime_ns,
        "inode": after.st_ino,
    }


def hamming_distance(left: str, right: str) -> int:
    if len(left) != len(right):
        return max(len(left), len(right)) * 4
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except ValueError:
        return max(len(left), len(right)) * 4


def fingerprint_bands(value: str, band_count: int = 8) -> tuple[str, ...]:
    if band_count < 1 or len(value) % band_count:
        raise ValueError("Fingerprint band count must evenly divide the digest.")
    width = len(value) // band_count
    return tuple(value[index:index + width] for index in range(0, len(value), width))
