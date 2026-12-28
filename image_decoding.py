"""Shared bounded decoder for local preview and image-inspection workflows."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from PIL import Image


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 4_000_000
ALLOWED_FORMATS = ("PNG", "GIF", "DDS", "JPEG", "BMP", "TGA", "WEBP")


def decode_image_bytes(data: bytes, *, image_name: str = "image") -> tuple[Image.Image, dict[str, Any]]:
    """Decode bounded image bytes into a detached RGBA image and basic alpha statistics."""
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 8 MiB inspection read limit.")
    with Image.open(io.BytesIO(data), formats=ALLOWED_FORMATS) as source:
        width, height = source.size
        if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
            raise ValueError("Image exceeds the 4 million pixel inspection limit.")
        image_format = source.format or Path(image_name).suffix.lstrip(".").upper()
        has_alpha = "A" in source.getbands() or "transparency" in source.info
        source.load()
        rgba = source.convert("RGBA")
    alpha = rgba.getchannel("A")
    try:
        alpha_low, alpha_high = alpha.getextrema()
        transparent_pixels = sum(1 for value in alpha.get_flattened_data() if value < 255)
    finally:
        alpha.close()
    return rgba, {
        "width": width,
        "height": height,
        "format": image_format,
        "has_alpha": has_alpha,
        "alpha_min": alpha_low,
        "alpha_max": alpha_high,
        "transparent_pixels": transparent_pixels,
        "pixel_count": width * height,
        "alpha": alpha_low < 255,
    }


def decode_local_image(path: str | Path) -> tuple[Image.Image, dict[str, Any]]:
    """Read one local image under a fixed byte bound and decode it."""
    path = Path(path)
    if path.stat().st_size > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 8 MiB inspection read limit.")
    with path.open("rb") as stream:
        data = stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 8 MiB inspection read limit.")
    return decode_image_bytes(data, image_name=path.name)


def inspection_mode_image(
    image: Image.Image,
    mode: str,
    background: tuple[int, int, int] = (255, 255, 255),
) -> Image.Image:
    """Return a detached RGBA/RGB/channel view while leaving the source unchanged."""
    rgba = image.convert("RGBA")
    if mode == "RGBA":
        return rgba
    if mode == "RGB":
        rgb = rgba.convert("RGB")
        opaque = Image.new("RGBA", rgb.size, (*background, 255))
        opaque.paste(rgb)
        rgb.close()
        rgba.close()
        return opaque
    channel_names = {"Alpha": "A", "Red": "R", "Green": "G", "Blue": "B"}
    try:
        channel = rgba.getchannel(channel_names[mode])
    except KeyError as error:
        rgba.close()
        raise ValueError(f"Unknown inspection channel: {mode}") from error
    rgba.close()
    grayscale = Image.merge("RGB", (channel, channel, channel))
    channel.close()
    output = grayscale.convert("RGBA")
    grayscale.close()
    return output
