"""Versioned, deterministic fingerprints for locally available texture images."""

from __future__ import annotations

import hashlib
import io
import itertools
import math
import os
import re
import struct
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageFilter, ImageOps

from game_identity import normalize_folder_component, suggest_semantic_folder_categories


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
# Fixed IEEE-754 coefficients keep version-1 fingerprints identical across OS libm builds.
_DCT_COSINES = tuple(
    (
        struct.unpack(">31d", bytes.fromhex(row)) + (1.0,)
        if index == 0 else struct.unpack(">32d", bytes.fromhex(row))
    )
    for index, row in enumerate((
        "3ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff00000000000003ff0000000000000",
        "3feff621e3796d7e3fefa7557f08a5173fef0a7efb9230d73fee212104f686e53feced7af43cc7733feb728345196e3e3fe9b3e047f387413fe7b5df226aafaf3fe57d69348cec9f3fe30ff7fce170363fe073879922ffed3fdb5d1009e15cc23fd58f9a75ab1fdd3fcf19f97b215f1e3fc2c8106e8e613a3fa91f65f10dd824bfa91f65f10dd813bfc2c8106e8e6136bfcf19f97b215f1abfd58f9a75ab1fdbbfdb5d1009e15cbcbfe073879922ffedbfe30ff7fce17035bfe57d69348ceca0bfe7b5df226aafadbfe9b3e047f38740bfeb728345196e3dbfeced7af43cc773bfee212104f686e4bfef0a7efb9230d7bfefa7557f08a517bfeff621e3796d7e",
        "3fefd88da3d125263fee9f4156c62dda3fec38b2f180bdb13fe8bc806b1517413fe44cf325091dd63fde2b5d3806f63e3fd294062ed59f053fb917a6bc29b438bfb917a6bc29b42fbfd294062ed59f02bfde2b5d3806f63cbfe44cf325091dd5bfe8bc806b151741bfec38b2f180bdb0bfee9f4156c62ddabfefd88da3d12525bfefd88da3d12526bfee9f4156c62ddbbfec38b2f180bdb1bfe8bc806b151742bfe44cf325091ddabfde2b5d3806f63fbfd294062ed59f07bfb917a6bc29b4213fb917a6bc29b4073fd294062ed59f003fde2b5d3806f63a3fe44cf325091dd73fe8bc806b15173e3fec38b2f180bdaf3fee9f4156c62dda3fefd88da3d12526",
        "3fefa7557f08a5173feced7af43cc7733fe7b5df226aafaf3fe073879922ffed3fcf19f97b215f1ebfa91f65f10dd813bfd58f9a75ab1fdbbfe30ff7fce17035bfe9b3e047f38740bfee212104f686e4bfeff621e3796d7ebfef0a7efb9230d7bfeb728345196e3ebfe57d69348ceca2bfdb5d1009e15cc7bfc2c8106e8e614e3fc2c8106e8e61413fdb5d1009e15cc13fe57d69348cec9f3feb728345196e3d3fef0a7efb9230d73feff621e3796d7e3fee212104f686e63fe9b3e047f387443fe30ff7fce170343fd58f9a75ab1fdd3fa91f65f10dd828bfcf19f97b215ef3bfe073879922ffebbfe7b5df226aafb1bfeced7af43cc771bfefa7557f08a517",
        "3fef6297cff75cb03fea9b66290ea1a33fe1c73b39ae68c93fc8f8b83c69a60dbfc8f8b83c69a608bfe1c73b39ae68c6bfea9b66290ea1a4bfef6297cff75cb0bfef6297cff75cb0bfea9b66290ea1a5bfe1c73b39ae68c8bfc8f8b83c69a6193fc8f8b83c69a60c3fe1c73b39ae68c53fea9b66290ea1a33fef6297cff75caf3fef6297cff75cb03fea9b66290ea1a53fe1c73b39ae68c93fc8f8b83c69a61dbfc8f8b83c69a5e8bfe1c73b39ae68c4bfea9b66290ea1a2bfef6297cff75cb1bfef6297cff75cb2bfea9b66290ea1a6bfe1c73b39ae68cabfc8f8b83c69a6023fc8f8b83c69a5e43fe1c73b39ae68c33fea9b66290ea1a23fef6297cff75cb0",
        "3fef0a7efb9230d73fe7b5df226aafaf3fd58f9a75ab1fddbfc2c8106e8e6136bfe30ff7fce17035bfeced7af43cc773bfeff621e3796d7ebfeb728345196e3ebfe073879922ffeebfa91f65f10dd8163fdb5d1009e15cc13fe9b3e047f387423fefa7557f08a5163fee212104f686e63fe57d69348ceca33fcf19f97b215f27bfcf19f97b215ef3bfe57d69348cec99bfee212104f686e2bfefa7557f08a518bfe9b3e047f38745bfdb5d1009e15ccb3fa91f65f10dd7be3fe073879922ffea3feb728345196e3c3feff621e3796d7e3feced7af43cc7743fe30ff7fce170363fc2c8106e8e613cbfd58f9a75ab1fdebfe7b5df226aafb0bfef0a7efb9230d8",
        "3fee9f4156c62dda3fe44cf325091dd63fb917a6bc29b438bfde2b5d3806f63cbfec38b2f180bdb0bfefd88da3d12526bfe8bc806b151742bfd294062ed59f073fd294062ed59f003fe8bc806b15173e3fefd88da3d125263fec38b2f180bdb13fde2b5d3806f641bfb917a6bc29b3febfe44cf325091dd0bfee9f4156c62dd7bfee9f4156c62dd9bfe44cf325091dd5bfb917a6bc29b4323fde2b5d3806f6363fec38b2f180bdae3fefd88da3d125263fe8bc806b1517473fd294062ed59f1cbfd294062ed59f09bfe8bc806b151741bfefd88da3d12525bfec38b2f180bdbbbfde2b5d3806f6473fb917a6bc29b4633fe44cf325091dcd3fee9f4156c62ddb",
        "3fee212104f686e53fe073879922ffedbfc2c8106e8e6136bfe7b5df226aafadbfeff621e3796d7ebfe9b3e047f38741bfcf19f97b215f233fdb5d1009e15cc13feced7af43cc7713fef0a7efb9230d83fe30ff7fce17034bfa91f65f10dd7d0bfe57d69348cec99bfefa7557f08a517bfeb728345196e40bfd58f9a75ab1fee3fd58f9a75ab1fe03feb728345196e3c3fefa7557f08a5183fe57d69348cec9e3fa91f65f10dd84bbfe30ff7fce1702ebfef0a7efb9230d8bfeced7af43cc774bfdb5d1009e15cb23fcf19f97b215ee63fe9b3e047f3873f3feff621e3796d7e3fe7b5df226aafb83fc2c8106e8e6144bfe073879922fff5bfee212104f686e0",
    ))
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


def alpha_fingerprint_is_informative(fingerprint: dict[str, Any]) -> bool:
    """Return whether an alpha fingerprint can add useful evidence.

    Uniform planes are not useful as perceptual or exact-alpha evidence.  Exact
    sparse alpha channels and variable legacy alpha channels remain evidence;
    the old pixel-count sparse-alpha heuristic is intentionally not used,
    because it could discard legitimate one-pixel or partially sparse masks.
    """
    if fingerprint.get("algorithm") not in ("alpha_sha256", "alpha_phash64"):
        return True
    characteristics = fingerprint.get("characteristics")
    if isinstance(characteristics, dict):
        informative = characteristics.get("alpha_phash64_informative")
        alpha_min = characteristics.get("alpha_min")
        alpha_max = characteristics.get("alpha_max")
        if (
            isinstance(alpha_min, int) and not isinstance(alpha_min, bool)
            and isinstance(alpha_max, int) and not isinstance(alpha_max, bool)
            and 0 <= alpha_min <= alpha_max <= 255
        ):
            if alpha_min == alpha_max:
                return False
            if not isinstance(informative, bool):
                informative = True
        if not informative:
            return False
        return informative is True
    return False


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
            color_histogram = []
            pixel_count = width * height
            for channel in (red, green, blue):
                histogram = channel.histogram()
                color_histogram.extend(
                    round(sum(histogram[index:index + 16]) / pixel_count, 6)
                    for index in range(0, 256, 16)
                )
            black = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
            composited = Image.alpha_composite(black, rgba).convert("L")
            perceptual = _dct_hash(composited)
            normalized_rgb = Image.alpha_composite(black, rgba).convert("RGB")
            normalized_samples = normalized_rgb.resize(
                (16, 16), Image.Resampling.LANCZOS,
            ).tobytes().hex()
            alpha_perceptual = _hash_alpha_image(alpha)
            characteristics = {
                "alpha_min": int(alpha_min),
                "alpha_max": int(alpha_max),
                "transparent_pixels": transparent,
                "partial_alpha_pixels": partial,
                "opaque_pixels": opaque,
                "alpha_phash64": alpha_perceptual,
                "alpha_phash64_informative": alpha_min < alpha_max,
                "color_histogram_16": color_histogram,
                "normalized_rgb_16": normalized_samples,
                "normalization": "exif-transpose;frame-0;RGBA;ignore-ICC",
            }
            alpha_characteristics = {
                "alpha_min": int(alpha_min),
                "alpha_max": int(alpha_max),
                "alpha_phash64_informative": alpha_min < alpha_max,
                "transparent_pixels": transparent,
                "partial_alpha_pixels": partial,
                "opaque_pixels": opaque,
            }
            normalized_rgb.close()
            composited.close()
            black.close()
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
             "digest": _pixel_digest("alpha_sha256", width, height, alpha_bytes),
             "characteristics": alpha_characteristics},
            {"algorithm": "phash64", "version": FINGERPRINT_VERSION, "digest": perceptual},
            {"algorithm": "alpha_phash64", "version": FINGERPRINT_VERSION,
             "digest": alpha_perceptual, "characteristics": alpha_characteristics},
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


def _file_snapshot(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _read_stable_file(path: str | Path, *, include_data: bool) -> tuple[dict[str, Any], bytes]:
    image_path = Path(path)
    try:
        path_before = image_path.stat()
        with image_path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > MAX_FINGERPRINT_FILE_BYTES:
                raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
            digest = None if include_data else hashlib.sha256()
            blocks = []
            size = 0
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(block)
                if size > MAX_FINGERPRINT_FILE_BYTES:
                    raise ValueError("The image exceeds the 64 MiB fingerprinting limit.")
                if digest is not None:
                    digest.update(block)
                if include_data:
                    blocks.append(block)
            after = os.fstat(stream.fileno())
            path_after = image_path.stat()
    except OSError as error:
        raise ValueError(f"The local image is unavailable: {error}") from error
    snapshot = _file_snapshot(before)
    if (
        snapshot != _file_snapshot(path_before)
        or snapshot != _file_snapshot(after)
        or snapshot != _file_snapshot(path_after)
        or size != before.st_size
    ):
        raise ValueError("The image changed while it was being read for fingerprinting.")
    return {
        "file_sha256": digest.hexdigest() if digest is not None else "",
        "file_size": size,
        "mtime_ns": after.st_mtime_ns,
        "ctime_ns": after.st_ctime_ns,
        "inode": after.st_ino,
    }, b"".join(blocks)


def fingerprint_file(path: str | Path) -> dict[str, Any]:
    signature, data = _read_stable_file(path, include_data=True)
    result = fingerprint_bytes(data)
    result.update({key: value for key, value in signature.items() if key != "file_sha256"})
    return result


def file_content_signature(path: str | Path) -> dict[str, int | str]:
    return _read_stable_file(path, include_data=False)[0]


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


def _content_features(fingerprint: dict[str, Any]) -> dict[str, Any] | None:
    """Extract bounded evidence from current or previously stored fingerprints."""
    if (not isinstance(fingerprint, dict)
            or type(fingerprint.get("version")) is not int
            or fingerprint["version"] != FINGERPRINT_VERSION):
        return None
    width, height = fingerprint.get("width"), fingerprint.get("height")
    if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0
           for value in (width, height)):
        return None
    if width * height > MAX_FINGERPRINT_PIXELS:
        return None
    characteristics = fingerprint.get("characteristics")
    if not isinstance(characteristics, dict):
        return None
    samples = characteristics.get("normalized_rgb_16")
    pixels = None
    if isinstance(samples, str) and len(samples) == 1536:
        try:
            decoded_samples = bytes.fromhex(samples)
        except ValueError:
            decoded_samples = b""
        if len(decoded_samples) == 768:
            pixels = decoded_samples
    alpha_counts = [characteristics.get(key) for key in
                    ("transparent_pixels", "partial_alpha_pixels", "opaque_pixels")]
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0
           for value in alpha_counts) or sum(alpha_counts) != width * height:
        return None
    visible = 1 - alpha_counts[0] / (width * height)
    if visible < 0.02:
        return None
    colors = None
    edge_fraction = None
    if pixels is not None:
        colors = {
            tuple(pixels[index + channel] // 32 for channel in range(3))
            for index in range(0, len(pixels), 3)
        }
        edges = 0
        for y in range(16):
            for x in range(16):
                index = (y * 16 + x) * 3
                for other in ((index + 3,) if x < 15 else ()) + (
                    (index + 48,) if y < 15 else ()
                ):
                    if sum(abs(pixels[index + c] - pixels[other + c])
                           for c in range(3)) >= 120:
                        edges += 1
        edge_fraction = edges / 480
    fingerprints = {}
    items = fingerprint.get("fingerprints")
    if not isinstance(items, (list, tuple)):
        return None
    for item in itertools.islice(items, 16):
        if (not isinstance(item, dict) or type(item.get("version")) is not int
                or item["version"] != FINGERPRINT_VERSION):
            continue
        algorithm, digest = item.get("algorithm"), item.get("digest")
        if not isinstance(algorithm, str):
            continue
        expected = {"rgba_sha256": 64, "phash64": 16}.get(algorithm)
        if expected and isinstance(digest, str) and len(digest) == expected:
            if all(char in "0123456789abcdefABCDEF" for char in digest):
                fingerprints[algorithm] = digest.lower()
    color_histogram = characteristics.get("color_histogram_16")
    normalized_histogram = None
    if isinstance(color_histogram, (list, tuple)) and len(color_histogram) == 48:
        try:
            values = tuple(
                float(value)
                for value in color_histogram
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            )
        except (OverflowError, TypeError, ValueError):
            values = ()
        if (
            len(values) == 48
            and all(math.isfinite(value) and 0 <= value <= 1 for value in values)
        ):
            channels = tuple(
                values[index:index + 16]
                for index in range(0, 48, 16)
            )
            if all(0.99 <= sum(channel) <= 1.01 for channel in channels):
                normalized_histogram = tuple(value for channel in channels for value in channel)
    histogram_bins = (
        sum(value > 0 for value in normalized_histogram)
        if normalized_histogram is not None else 0
    )
    return {
        "width": width, "height": height, "pixels": pixels,
        "transparent": alpha_counts[0] / (width * height),
        "partial": alpha_counts[1] / (width * height),
        "colors": len(colors) if colors is not None else None,
        "edge_fraction": edge_fraction,
        "fingerprints": fingerprints,
        "color_histogram": normalized_histogram,
        "histogram_bins": histogram_bins,
    }


def _orientation_match(
    left_pixels: bytes, right_pixels: bytes,
) -> tuple[float, int, str] | None:
    """Compare small normalized samples under the eight square symmetries."""
    if len(left_pixels) != 16 * 16 * 3 or len(right_pixels) != 16 * 16 * 3:
        return None
    reference = Image.frombytes("RGB", (16, 16), left_pixels)
    candidate = Image.frombytes("RGB", (16, 16), right_pixels)
    orientations = (
        (Image.Transpose.ROTATE_90, "rotated 90°"),
        (Image.Transpose.ROTATE_180, "rotated 180°"),
        (Image.Transpose.ROTATE_270, "rotated 270°"),
        (Image.Transpose.FLIP_LEFT_RIGHT, "mirrored horizontally"),
        (Image.Transpose.FLIP_TOP_BOTTOM, "mirrored vertically"),
        (Image.Transpose.TRANSPOSE, "mirrored across the main diagonal"),
        (Image.Transpose.TRANSVERSE, "mirrored across the anti-diagonal"),
    )
    reference_gray = reference.convert("L")
    reference_gray_hash = _dct_hash(reference_gray)
    reference_gray.close()
    best = None
    try:
        for operation, description in orientations:
            aligned = candidate.transpose(operation)
            difference = sum(
                abs(a - b) for a, b in zip(left_pixels, aligned.tobytes())
            ) / (len(left_pixels) * 255)
            if difference > 0.10:
                aligned.close()
                continue
            gray = aligned.convert("L")
            perceptual_distance = hamming_distance(reference_gray_hash, _dct_hash(gray))
            gray.close()
            aligned.close()
            if perceptual_distance > 8:
                continue
            match = (difference, perceptual_distance, description)
            if best is None or match[:2] < best[:2]:
                best = match
    finally:
        reference.close()
        candidate.close()
    return best


def _repeated_region_match(
    left: dict[str, Any], right: dict[str, Any],
) -> tuple[float, int, str] | None:
    """Compare fixed quadrants only when one image contains a repeated pattern."""
    if any(
        item["pixels"] is None or item["transparent"] >= 0.1 or item["partial"] >= 0.05
        for item in (left, right)
    ):
        return None

    def quadrants(pixels: bytes) -> list[bytes]:
        return [
            b"".join(
                pixels[(y * 16 + x) * 3:(y * 16 + x + 8) * 3]
                for y in range(top, top + 8)
            )
            for top in (0, 8) for x in (0, 8)
        ]

    def informative(pixels: bytes) -> bool:
        colors = {tuple(pixels[i + c] // 32 for c in range(3))
                  for i in range(0, len(pixels), 3)}
        edges = sum(
            sum(abs(pixels[i + c] - pixels[j + c]) for c in range(3)) >= 120
            for y in range(8) for x in range(8)
            for i in ((y * 8 + x) * 3,)
            for j in ((i + 3,) if x < 7 else ()) + ((i + 24,) if y < 7 else ())
        )
        return len(colors) >= 4 and edges >= 6

    def difference(a: bytes, b: bytes) -> float:
        return sum(abs(x - y) for x, y in zip(a, b)) / (len(a) * 255)

    regions = [quadrants(left["pixels"]), quadrants(right["pixels"])]
    valid = [[informative(region) for region in image] for image in regions]
    best = None
    for repeated_side in (0, 1):
        repeated = regions[repeated_side]
        other = regions[1 - repeated_side]
        for i in range(4):
            if not valid[repeated_side][i]:
                continue
            for j in range(i + 1, 4):
                if not valid[repeated_side][j] or difference(repeated[i], repeated[j]) > 0.02:
                    continue
                for k in range(4):
                    if not valid[1 - repeated_side][k]:
                        continue
                    delta = max(difference(repeated[i], other[k]),
                                difference(repeated[j], other[k]))
                    if delta > 0.02 or (best is not None and delta >= best[0]):
                        continue
                    hashes = []
                    for pixels in (repeated[i], other[k]):
                        image = Image.frombytes("RGB", (8, 8), pixels)
                        gray = image.convert("L")
                        hashes.append(_dct_hash(gray))
                        gray.close()
                        image.close()
                    distance = hamming_distance(*hashes)
                    if distance <= 4:
                        best = (delta, distance, "candidate" if repeated_side == 0 else "example")
    return best


def compare_normalized_samples(left: str, right: str) -> dict[str, float] | None:
    """Compare portable 16×16 samples at bounded scales and by edge structure."""
    if (
        not isinstance(left, str) or not isinstance(right, str)
        or len(left) != 1536 or len(right) != 1536
        or not re.fullmatch(r"[a-fA-F0-9]{1536}", left)
        or not re.fullmatch(r"[a-fA-F0-9]{1536}", right)
    ):
        return None
    left_image = Image.frombytes("RGB", (16, 16), bytes.fromhex(left))
    right_image = Image.frombytes("RGB", (16, 16), bytes.fromhex(right))
    metrics: dict[str, float] = {}
    try:
        for size in (16, 8, 4):
            dimensions = (size, size)
            left_scaled = left_image.resize(dimensions, Image.Resampling.LANCZOS)
            right_scaled = right_image.resize(dimensions, Image.Resampling.LANCZOS)
            rgb_delta = ImageChops.difference(left_scaled, right_scaled)
            gray_delta = rgb_delta.convert("L")
            metrics[f"rgb_difference_{size}"] = (
                sum(gray_delta.tobytes()) / (size * size * 255)
            )
            left_gray = left_scaled.convert("L")
            right_gray = right_scaled.convert("L")
            left_edge_raw = left_gray.filter(ImageFilter.FIND_EDGES)
            right_edge_raw = right_gray.filter(ImageFilter.FIND_EDGES)
            metrics[f"edge_activity_{size}_left"] = (
                sum(left_edge_raw.tobytes()) / (size * size * 255)
            )
            metrics[f"edge_activity_{size}_right"] = (
                sum(right_edge_raw.tobytes()) / (size * size * 255)
            )
            left_edges = ImageOps.autocontrast(left_edge_raw)
            right_edges = ImageOps.autocontrast(right_edge_raw)
            edge_delta = ImageChops.difference(left_edges, right_edges)
            metrics[f"structure_difference_{size}"] = (
                sum(edge_delta.tobytes()) / (size * size * 255)
            )
            for image in (
                left_scaled, right_scaled, rgb_delta, gray_delta, left_gray, right_gray,
                left_edge_raw, right_edge_raw, left_edges, right_edges,
                edge_delta,
            ):
                image.close()
    finally:
        left_image.close()
        right_image.close()
    return metrics


def suggest_image_content(
    fingerprint: dict[str, Any], *, folder_components=(), confirmed_examples=(),
    release_id: str = "",
) -> list[dict[str, Any]]:
    """Rank review-only hints; confidence applies to the category, not folder details.

    Examples must be confirmed and scoped to the same explicit release. Callers
    should retrieve a bounded set of relevant examples rather than a whole catalog.
    Optional entity, role and usage hints come only from folder labels and require
    separate review. No visual entity or replacement-target identity is inferred.
    """
    features = _content_features(fingerprint)
    scores: dict[str, list[tuple[float, str]]] = {}
    folder_details: dict[str, dict[str, str]] = {}

    def add(category: str, score: float, reason: str) -> None:
        scores.setdefault(category, []).append((score, reason))

    if not isinstance(folder_components, (list, tuple)):
        folder_components = ()
    if not isinstance(confirmed_examples, (list, tuple)):
        confirmed_examples = ()
    components = [
        part for part in itertools.islice(folder_components, 32)
        if isinstance(part, str) and 0 < len(part) <= 120
        and not any(char in part for char in "/\\\x00")
    ]
    for suggestion in suggest_semantic_folder_categories(components):
        category = suggestion["category_id"]
        add(category, 0.32, suggestion["evidence"])
        details = {
            key: suggestion[key] for key in ("entity_name", "entity_type", "role", "usage_context")
            if suggestion.get(key)
        }
        if normalize_folder_component(details.get("entity_name", "")) in {
            "tbd", "to be determined", "unknown", "unclassified", "unsorted",
        }:
            for key in ("entity_name", "entity_type", "usage_context"):
                details.pop(key, None)
        if details:
            folder_details[category] = {**details, "detail_source": "folder"}

    if features:
        transparent = features["transparent"]
        partial = features["partial"]
        if features["pixels"] is not None:
            edges = features["edge_fraction"]
            colors = features["colors"]
            if transparent >= 0.1 and colors >= 3 and edges >= 0.02:
                add("builtin:interface", 0.22, "Transparent, structured image may be a UI sprite.")
                if partial >= 0.05:
                    add("builtin:effects", 0.24, "Partial transparency and image structure may indicate an effect.")
            if (transparent < 0.02 and partial < 0.02 and colors >= 8
                    and edges >= 0.08 and min(features["width"], features["height"]) >= 64):
                add("builtin:environment", 0.18, "Opaque, varied surface-like image may be environmental.")

        best: dict[str, tuple[float, str, dict[str, Any]]] = {}
        if isinstance(release_id, str) and release_id:
            for example in itertools.islice(confirmed_examples, 200):
                if (not isinstance(example, dict)
                        or example.get("classification_status") != "confirmed"
                        or example.get("release_id") != release_id):
                    continue
                category = example.get("category_id")
                if (not isinstance(category, str) or not category.strip()
                        or len(category) > 120 or any(ord(char) < 32 for char in category)):
                    continue
                other = _content_features(example.get("fingerprint"))
                if not other:
                    continue
                if features["pixels"] is not None and (
                    features["colors"] < 3 or features["edge_fraction"] < 0.02
                ):
                    continue
                if other["pixels"] is not None and (
                    other["colors"] < 3 or other["edge_fraction"] < 0.02
                ):
                    continue
                descriptor_only = (
                    features["pixels"] is None or other["pixels"] is None
                )
                if descriptor_only and (
                    features["histogram_bins"] < 6 or other["histogram_bins"] < 6
                ):
                    continue
                ratio_difference = math.log(
                    (features["width"] / features["height"])
                    / (other["width"] / other["height"])
                )
                ratio_matches = abs(ratio_difference) <= 0.3
                rotated_ratio_matches = (
                    features["pixels"] is not None and other["pixels"] is not None
                    and abs(math.log(
                        (features["width"] / features["height"])
                        * (other["width"] / other["height"])
                    )) <= 0.3
                )
                if not ratio_matches and not rotated_ratio_matches:
                    continue
                left, right = features["fingerprints"], other["fingerprints"]
                distance = color_difference = histogram_distance = None
                orientation = None
                orientation_difference = None
                orientation_phash_distance = None
                if left.get("rgba_sha256") and left["rgba_sha256"] == right.get("rgba_sha256"):
                    score, reason = 0.72, "Exact decoded pixels match a confirmed example in this release."
                elif left.get("phash64") and right.get("phash64"):
                    distance = hamming_distance(left["phash64"], right["phash64"])
                    if features["pixels"] is not None and other["pixels"] is not None:
                        color_difference = sum(abs(a - b) for a, b in zip(
                            features["pixels"], other["pixels"])) / (768 * 255)
                    alpha_difference = (abs(transparent - other["transparent"])
                                        + abs(partial - other["partial"]))
                    histogram_distance = None
                    if features["color_histogram"] and other["color_histogram"]:
                        histogram_distance = sum(abs(a - b) for a, b in zip(
                            features["color_histogram"], other["color_histogram"],
                        )) / 6
                    direct_geometry = not (rotated_ratio_matches and not ratio_matches)
                    if direct_geometry and distance <= (8 if descriptor_only else 12) \
                            and alpha_difference <= 0.2 \
                            and color_difference is not None and color_difference <= 0.16:
                        score = 0.55 - distance * 0.01 - color_difference * 0.3
                        reason = (
                            "Similar structure, color and alpha to a confirmed example "
                            f"in this release (perceptual distance {distance}/64; "
                            f"normalized RGB difference {color_difference:.3f}/1.000)."
                        )
                    elif (
                        direct_geometry
                        and distance <= (8 if descriptor_only else 12)
                        and alpha_difference <= 0.2
                        and histogram_distance is not None
                        and histogram_distance <= (0.06 if descriptor_only else 0.08)
                    ):
                        score = (
                            0.45 if descriptor_only else 0.50
                        ) - distance * 0.01 - histogram_distance * 0.25
                        rgb_measure = (
                            "unavailable (portable descriptor)"
                            if color_difference is None
                            else f"{color_difference:.3f}/1.000"
                        )
                        reason = (
                            "Similar structure and color distribution to a confirmed "
                            "example in this release "
                            f"(perceptual distance {distance}/64; color histogram "
                            f"distance {histogram_distance:.3f}/1.000; normalized "
                            f"RGB difference {rgb_measure})."
                        )
                    else:
                        aligned = (
                            _orientation_match(features["pixels"], other["pixels"])
                            if features["pixels"] is not None and other["pixels"] is not None
                            and alpha_difference <= 0.1 else None
                        )
                        if aligned is not None:
                            orientation_difference, orientation_phash_distance, orientation = aligned
                            score = (
                                0.49 - orientation_difference * 0.3
                                - orientation_phash_distance * 0.003
                            )
                            reason = (
                                "Strong visual similarity under "
                                f"{orientation}; review only (normalized RGB difference "
                                f"{orientation_difference:.3f}/1.000; perceptual distance "
                                f"{orientation_phash_distance}/64)."
                            )
                        else:
                            region_match = (
                                _repeated_region_match(features, other)
                                if ratio_matches else None
                            )
                            if region_match is None:
                                continue
                            region_delta, region_distance, repeated_side = region_match
                            score = 0.4 - region_delta * 0.3 - region_distance * 0.003
                            reason = (
                                f"Possible shared atlas or tiling content: the {repeated_side} "
                                "has repeated quadrants similar to a quadrant in the other "
                                "image; review only (normalized RGB difference "
                                f"{region_delta:.3f}, perceptual distance {region_distance}/64)."
                            )
                else:
                    continue
                if category not in best or score > best[category][0]:
                    match = {
                        "texture_id": example.get("texture_id"),
                        "pcsx2_identifier": example.get("pcsx2_identifier"),
                        "file_name": example.get("file_name"),
                        "image_role": (
                            example.get("image_role")
                            or example.get("fingerprint", {}).get("image_role")
                            or "unknown"
                        ),
                        "match_score": round(score, 3),
                        "evidence": reason,
                    }
                    if distance is not None:
                        match["perceptual_distance"] = distance
                        if color_difference is not None:
                            match["normalized_rgb_difference"] = round(
                                color_difference, 3,
                            )
                        if histogram_distance is not None:
                            match["color_histogram_distance"] = round(
                                histogram_distance, 3,
                            )
                    if orientation is not None:
                        match["orientation"] = orientation
                        match["orientation_rgb_difference"] = round(
                            orientation_difference, 3,
                        )
                        match["orientation_perceptual_distance"] = (
                            orientation_phash_distance
                        )
                    best[category] = (score, reason, match)
            for category, (score, reason, match) in best.items():
                add(category, score, reason)
    result = []
    for category, evidence in scores.items():
        # Evidence from different sources supports a suggestion, but cannot confirm it.
        score = min(0.85, max(score for score, _ in evidence)
                    + 0.08 * (len(evidence) - 1))
        result.append({
            "category_id": category, "confidence": round(score, 3),
            "evidence": [reason for _, reason in evidence[:3]], "status": "suggested",
            **(
                {"visual_matches": [best[category][2]]}
                if category in best and all(
                    isinstance(best[category][2].get(key), str)
                    and best[category][2][key]
                    for key in ("texture_id", "pcsx2_identifier", "file_name")
                )
                else {}
            ),
            **folder_details.get(category, {}),
        })
    return sorted(result, key=lambda item: (-item["confidence"], item["category_id"]))[:20]
