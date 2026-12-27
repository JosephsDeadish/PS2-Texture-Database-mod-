import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageOps

from database import SQLiteCatalog
from image_fingerprints import (
    alpha_fingerprint_is_informative, file_content_signature, fingerprint_bytes,
    fingerprint_file, hamming_distance, suggest_image_content,
)


def image_bytes(image, image_format="PNG"):
    from io import BytesIO

    output = BytesIO()
    image.save(output, format=image_format)
    return output.getvalue()


def repeated_and_atlas_images():
    tile = Image.new("RGB", (64, 64), (35, 75, 120))
    draw = ImageDraw.Draw(tile)
    draw.rectangle((4, 5, 28, 29), fill=(240, 40, 35))
    draw.ellipse((30, 8, 58, 38), fill=(30, 220, 100))
    draw.polygon(((8, 40), (48, 34), (45, 59)), fill=(235, 210, 30))
    tiled = Image.new("RGB", (128, 128))
    for y in (0, 64):
        for x in (0, 64):
            tiled.paste(tile, (x, y))
    atlas = Image.new("RGB", (128, 128))
    for index, (x, y) in enumerate(((0, 0), (64, 0), (0, 64), (64, 64))):
        if index == 2:
            atlas.paste(tile, (x, y))
        else:
            draw = ImageDraw.Draw(atlas)
            draw.rectangle((x, y, x + 63, y + 63), fill=(40 + index * 45, 30, 180))
            draw.rectangle((x + 8, y + 10, x + 50, y + 45), fill=(20, 120 + index * 30, 70))
    return tiled, atlas


class ImageFingerprintTests(unittest.TestCase):
    def test_lossless_formats_share_decoded_hashes_but_not_file_hashes(self):
        image = Image.new("RGB", (24, 16), (40, 100, 170))
        png = fingerprint_bytes(image_bytes(image, "PNG"))
        bmp = fingerprint_bytes(image_bytes(image, "BMP"))
        png_hashes = {item["algorithm"]: item["digest"] for item in png["fingerprints"]}
        bmp_hashes = {item["algorithm"]: item["digest"] for item in bmp["fingerprints"]}

        self.assertNotEqual(png_hashes["file_sha256"], bmp_hashes["file_sha256"])
        for algorithm in (
            "rgba_sha256", "rgb_sha256", "alpha_sha256", "phash64", "alpha_phash64",
        ):
            self.assertEqual(png_hashes[algorithm], bmp_hashes[algorithm])

    def test_perceptual_hash_v1_digest_remains_stable(self):
        image = Image.new("RGB", (16, 12), (40, 100, 170))
        result = fingerprint_bytes(image_bytes(image))
        perceptual_hash = next(
            item["digest"] for item in result["fingerprints"]
            if item["algorithm"] == "phash64"
        )
        self.assertEqual(perceptual_hash, "f7c3594b83b67840")

    def test_rgb_alpha_and_rgba_fingerprints_are_distinct_signals(self):
        opaque = Image.new("RGBA", (16, 16), (220, 30, 80, 255))
        transparent = Image.new("RGBA", (16, 16), (220, 30, 80, 0))
        opaque_result = fingerprint_bytes(image_bytes(opaque))
        transparent_result = fingerprint_bytes(image_bytes(transparent))
        opaque_hashes = {item["algorithm"]: item["digest"] for item in opaque_result["fingerprints"]}
        transparent_hashes = {
            item["algorithm"]: item["digest"] for item in transparent_result["fingerprints"]
        }

        self.assertEqual(opaque_hashes["rgb_sha256"], transparent_hashes["rgb_sha256"])
        self.assertNotEqual(opaque_hashes["rgba_sha256"], transparent_hashes["rgba_sha256"])
        self.assertNotEqual(opaque_hashes["alpha_sha256"], transparent_hashes["alpha_sha256"])
        self.assertNotEqual(opaque_hashes["alpha_phash64"], transparent_hashes["alpha_phash64"])
        self.assertEqual(
            transparent_result["characteristics"]["transparent_pixels"], 256
        )
        self.assertEqual(
            len(opaque_result["characteristics"]["normalized_rgb_16"]), 16 * 16 * 3 * 2,
        )
        histogram = opaque_result["characteristics"]["color_histogram_16"]
        self.assertEqual(len(histogram), 48)
        self.assertAlmostEqual(sum(histogram[:16]), 1.0, places=3)

    def test_uniform_alpha_plane_is_marked_non_informative(self):
        opaque = fingerprint_bytes(image_bytes(Image.new("RGBA", (12, 12), (30, 80, 140, 255))))
        transparent_pattern = Image.new("RGBA", (12, 12), (30, 80, 140, 255))
        ImageDraw.Draw(transparent_pattern).rectangle((3, 3, 8, 8), fill=(30, 80, 140, 0))
        transparent = fingerprint_bytes(image_bytes(transparent_pattern))

        self.assertFalse(opaque["characteristics"]["alpha_phash64_informative"])
        self.assertTrue(transparent["characteristics"]["alpha_phash64_informative"])
        self.assertFalse(next(
            item["characteristics"]["alpha_phash64_informative"]
            for item in opaque["fingerprints"] if item["algorithm"] == "alpha_phash64"
        ))

    def test_sparse_alpha_perceptual_signal_remains_similarity_evidence(self):
        image = Image.new("RGBA", (64, 64), (30, 80, 140, 255))
        image.putpixel((0, 0), (30, 80, 140, 0))
        fingerprints = {
            item["algorithm"]: item for item in fingerprint_bytes(image_bytes(image))["fingerprints"]
        }
        self.assertTrue(alpha_fingerprint_is_informative(fingerprints["alpha_phash64"]))
        self.assertTrue(alpha_fingerprint_is_informative(fingerprints["alpha_sha256"]))

        # Older manifests may not contain the pixel counts.
        legacy = dict(fingerprints["alpha_phash64"])
        legacy["characteristics"] = {"alpha_min": 0, "alpha_max": 255}
        self.assertTrue(alpha_fingerprint_is_informative(legacy))
        image.putpixel((0, 0), (30, 80, 140, 255))
        ImageDraw.Draw(image).rectangle((0, 0, 15, 15), fill=(30, 80, 140, 0))
        dense = next(item for item in fingerprint_bytes(image_bytes(image))["fingerprints"]
                     if item["algorithm"] == "alpha_phash64")
        self.assertTrue(alpha_fingerprint_is_informative(dense))
    def test_resized_visual_pattern_has_small_perceptual_distance(self):
        image = Image.new("RGB", (48, 48), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 8, 23, 39), fill="white")
        draw.ellipse((26, 10, 42, 26), fill=(120, 120, 120))
        resized = image.resize((96, 96), Image.Resampling.NEAREST)
        left = fingerprint_bytes(image_bytes(image))
        right = fingerprint_bytes(image_bytes(resized))
        left_hash = next(item["digest"] for item in left["fingerprints"]
                         if item["algorithm"] == "phash64")
        right_hash = next(item["digest"] for item in right["fingerprints"]
                          if item["algorithm"] == "phash64")
        self.assertLessEqual(hamming_distance(left_hash, right_hash), 14)

    def test_content_suggestions_combine_explainable_folder_and_image_evidence(self):
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 8, 30, 48), fill=(220, 30, 50, 255))
        draw.ellipse((25, 16, 54, 45), fill=(30, 160, 220, 120))
        result = suggest_image_content(
            fingerprint_bytes(image_bytes(image)), folder_components=["interface"],
        )
        self.assertEqual(result[0]["category_id"], "builtin:interface")
        self.assertGreater(len(result[0]["evidence"]), 1)
        self.assertIn("builtin:effects", [item["category_id"] for item in result])
        self.assertTrue(all(item["status"] == "suggested" and item["confidence"] < 1
                            for item in result))

    def test_content_examples_require_confirmed_same_release_and_real_visual_evidence(self):
        image = Image.new("RGB", (48, 48), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 8, 23, 39), fill="red")
        draw.ellipse((26, 10, 42, 26), fill="blue")
        original = fingerprint_bytes(image_bytes(image))
        resized = fingerprint_bytes(image_bytes(
            image.resize((96, 96), Image.Resampling.NEAREST)))
        example = {
            "release_id": "release-1", "classification_status": "confirmed",
            "category_id": "characters", "fingerprint": original,
            "texture_id": "confirmed-texture",
            "pcsx2_identifier": "target-original",
            "file_name": "target-original.png", "image_role": "original",
        }
        same = suggest_image_content(original, confirmed_examples=[example],
                                     release_id="release-1")
        self.assertEqual(same[0]["category_id"], "characters")
        self.assertIn("Exact decoded pixels", same[0]["evidence"][0])
        self.assertEqual(same[0]["visual_matches"], [{
            "texture_id": "confirmed-texture",
            "pcsx2_identifier": "target-original",
            "file_name": "target-original.png",
            "image_role": "original",
            "match_score": 0.72,
            "evidence": "Exact decoded pixels match a confirmed example in this release.",
        }])
        self.assertNotIn("path", repr(same[0]["visual_matches"]).casefold())
        similar = suggest_image_content(resized, confirmed_examples=[example],
                                        release_id="release-1")
        self.assertIn("characters", [item["category_id"] for item in similar])
        self.assertIn("confirmed-texture", repr(similar[0]["visual_matches"]))
        for altered in (
            dict(example, release_id="release-2"),
            dict(example, classification_status="suggested"),
            dict(example, fingerprint={"version": 1}),
        ):
            result = suggest_image_content(original, confirmed_examples=[altered],
                                           release_id="release-1")
            self.assertNotIn("characters", [item["category_id"] for item in result])
        self.assertEqual(suggest_image_content(original, confirmed_examples=[example],
                                               release_id=""), [])
        blank = fingerprint_bytes(image_bytes(Image.new("RGBA", (48, 48), (0, 0, 0, 0))))
        self.assertEqual(suggest_image_content(blank, confirmed_examples=[example],
                                               release_id="release-1"), [])
        flat = fingerprint_bytes(image_bytes(Image.new("RGB", (48, 48), "red")))
        flat_example = dict(example, fingerprint=flat)
        self.assertEqual(suggest_image_content(flat, confirmed_examples=[flat_example],
                                               release_id="release-1"), [])

    def test_confirmed_examples_match_rotated_and_mirrored_images_for_review_only(self):
        image = Image.new("RGB", (96, 64))
        draw = ImageDraw.Draw(image)
        colors = [
            (230, 35, 40), (20, 190, 90), (40, 75, 230),
            (235, 205, 25), (170, 50, 200), (20, 190, 210),
        ]
        for y in range(4):
            for x in range(6):
                color = colors[(x * 3 + y * 5 + x * y) % len(colors)]
                draw.rectangle((x * 16, y * 16, x * 16 + 15, y * 16 + 15), fill=color)
                if (x + y) % 2:
                    draw.ellipse(
                        (x * 16 + 3, y * 16 + 3, x * 16 + 8, y * 16 + 9),
                        fill=tuple(255 - channel for channel in color),
                    )
        original = fingerprint_bytes(image_bytes(image))
        example = {
            "release_id": "release-1", "classification_status": "confirmed",
            "category_id": "characters", "fingerprint": original,
            "texture_id": "confirmed-texture", "pcsx2_identifier": "known-target",
            "file_name": "known.png",
        }
        transforms = (
            Image.Transpose.ROTATE_90,
            Image.Transpose.ROTATE_180,
            Image.Transpose.ROTATE_270,
            Image.Transpose.FLIP_LEFT_RIGHT,
            Image.Transpose.FLIP_TOP_BOTTOM,
            Image.Transpose.TRANSPOSE,
            Image.Transpose.TRANSVERSE,
        )

        for transform in transforms:
            with self.subTest(transform=transform):
                result = suggest_image_content(
                    fingerprint_bytes(image_bytes(image.transpose(transform))),
                    confirmed_examples=[example], release_id="release-1",
                )
                suggestion = next(
                    item for item in result if item["category_id"] == "characters"
                )
                match = suggestion["visual_matches"][0]
                self.assertEqual(suggestion["status"], "suggested")
                self.assertLess(suggestion["confidence"], 0.72)
                self.assertIn("under", match["evidence"])
                self.assertIn("review only", match["evidence"])
                self.assertLessEqual(match["orientation_rgb_difference"], 0.1)
                self.assertLessEqual(match["orientation_perceptual_distance"], 8)

        shuffled = Image.new("RGB", image.size)
        shuffled_draw = ImageDraw.Draw(shuffled)
        layout = [(x * 3 + y * 5 + x * y) % len(colors)
                  for y in range(4) for x in range(6)]
        for y in range(4):
            for x in range(6):
                color = colors[layout[-(y * 6 + x + 1)]]
                shuffled_draw.rectangle(
                    (x * 16, y * 16, x * 16 + 15, y * 16 + 15), fill=color,
                )
                if (x + y) % 2:
                    shuffled_draw.ellipse(
                        (x * 16 + 3, y * 16 + 3, x * 16 + 8, y * 16 + 9),
                        fill=tuple(255 - channel for channel in color),
                    )
        unrelated = fingerprint_bytes(image_bytes(shuffled))
        self.assertEqual(
            original["characteristics"]["color_histogram_16"],
            unrelated["characteristics"]["color_histogram_16"],
        )
        unrelated_suggestions = suggest_image_content(
            unrelated, confirmed_examples=[example], release_id="release-1",
        )
        self.assertNotIn(
            "characters", [item["category_id"] for item in unrelated_suggestions],
        )

    def test_repeated_regions_suggest_possible_shared_atlas_content(self):
        tiled, atlas = repeated_and_atlas_images()
        tile_fp = fingerprint_bytes(image_bytes(tiled))
        atlas_fp = fingerprint_bytes(image_bytes(atlas))
        example = {
            "release_id": "release-1", "classification_status": "confirmed",
            "category_id": "characters", "fingerprint": tile_fp,
            "texture_id": "reference", "pcsx2_identifier": "ref-slot",
            "file_name": "ref-slot.png",
        }
        for candidate, reference in ((atlas_fp, tile_fp), (tile_fp, atlas_fp)):
            with self.subTest(repeated_candidate=candidate is tile_fp):
                result = suggest_image_content(
                    candidate, confirmed_examples=[dict(example, fingerprint=reference)],
                    release_id="release-1",
                )
                suggestion = next(item for item in result if item["category_id"] == "characters")
                self.assertEqual(suggestion["status"], "suggested")
                self.assertLess(suggestion["confidence"], 0.4)
                self.assertIn("repeated quadrants", suggestion["visual_matches"][0]["evidence"])
                self.assertIn("review only", suggestion["evidence"][0])

        for altered in (
            dict(example, release_id="release-2"),
            dict(example, classification_status="suggested"),
        ):
            result = suggest_image_content(atlas_fp, confirmed_examples=[altered],
                                           release_id="release-1")
            self.assertNotIn("characters", [item["category_id"] for item in result])

        other_atlas = atlas.copy()
        draw = ImageDraw.Draw(other_atlas)
        for x, y, color in (
            (0, 0, (200, 30, 110)), (64, 0, (20, 200, 180)),
            (64, 64, (150, 100, 30)),
        ):
            draw.rectangle((x, y, x + 63, y + 63), fill=color)
            draw.ellipse((x + 5, y + 9, x + 45, y + 50), fill=(40, 50, 90))
        shared_without_repetition = suggest_image_content(
            fingerprint_bytes(image_bytes(other_atlas)),
            confirmed_examples=[dict(example, fingerprint=atlas_fp)],
            release_id="release-1",
        )
        self.assertNotIn("repeated quadrants", repr(shared_without_repetition))

        flat_tile = Image.new("RGB", (128, 128), (60, 110, 150))
        flat_atlas = atlas.copy()
        ImageDraw.Draw(flat_atlas).rectangle((0, 0, 63, 63), fill=(60, 110, 150))
        self.assertNotIn("repeated quadrants", repr(suggest_image_content(
            fingerprint_bytes(image_bytes(flat_atlas)),
            confirmed_examples=[dict(example, fingerprint=fingerprint_bytes(image_bytes(flat_tile)))],
            release_id="release-1",
        )))

        unrelated = Image.new("RGB", (128, 128), (60, 110, 150))
        draw = ImageDraw.Draw(unrelated)
        draw.rectangle((12, 12, 50, 50), fill=(230, 120, 40))
        draw.ellipse((70, 70, 120, 120), fill=(10, 200, 140))
        solid = Image.new("RGB", (128, 128), "red")
        for candidate, reference in ((unrelated, tiled), (solid, solid), (atlas, atlas)):
            # Whole-image matches may legitimately suggest a category; only the
            # repeated-region evidence must be absent for these cases.
            result = suggest_image_content(
                fingerprint_bytes(image_bytes(candidate)),
                confirmed_examples=[dict(example, fingerprint=fingerprint_bytes(image_bytes(reference)))],
                release_id="release-1",
            )
            self.assertNotIn("repeated quadrants", repr(result))

        transparent = tiled.convert("RGBA")
        transparent.putalpha(0)
        self.assertNotIn("characters", [
            item["category_id"] for item in suggest_image_content(
                fingerprint_bytes(image_bytes(transparent)),
                confirmed_examples=[example], release_id="release-1",
            )
        ])
        legacy = dict(tile_fp, characteristics=dict(tile_fp["characteristics"]))
        legacy["characteristics"].pop("normalized_rgb_16")
        self.assertNotIn("repeated quadrants", repr(suggest_image_content(
            atlas_fp, confirmed_examples=[dict(example, fingerprint=legacy)],
            release_id="release-1",
        )))
        self.assertNotIn("characters", [
            item["category_id"] for item in suggest_image_content(
                atlas_fp, confirmed_examples=[dict(example, release_id="other")] * 200 + [example],
                release_id="release-1",
            )
        ])

    def test_color_histogram_recovers_spatial_color_variants_as_review_only_evidence(self):
        original = Image.new("RGB", (96, 96))
        draw = ImageDraw.Draw(original)
        colors = [(255, 0, 0), (0, 145, 0), (0, 0, 255), (255, 255, 0)]
        for y in range(2):
            for x in range(2):
                color = colors[y * 2 + x]
                draw.rectangle((x * 48, y * 48, x * 48 + 47, y * 48 + 47), fill=color)
        recolored = original.copy()
        draw = ImageDraw.Draw(recolored)
        draw.rectangle((0, 0, 47, 47), fill=colors[1])
        draw.rectangle((48, 0, 95, 47), fill=colors[0])
        original_fingerprint = fingerprint_bytes(image_bytes(original))
        recolored_fingerprint = fingerprint_bytes(image_bytes(recolored))
        example = {
            "release_id": "release-1", "classification_status": "confirmed",
            "category_id": "characters", "fingerprint": original_fingerprint,
            "texture_id": "confirmed-texture", "pcsx2_identifier": "known-slot",
            "file_name": "known.png",
        }

        suggestions = suggest_image_content(
            recolored_fingerprint, confirmed_examples=[example], release_id="release-1",
        )

        self.assertEqual(len(suggestions), 1)
        suggestion = suggestions[0]
        match = suggestion["visual_matches"][0]
        self.assertEqual(suggestion["category_id"], "characters")
        self.assertEqual(suggestion["status"], "suggested")
        self.assertLess(suggestion["confidence"], 0.72)
        self.assertEqual(match["color_histogram_distance"], 0.0)
        self.assertGreater(match["normalized_rgb_difference"], 0.16)
        self.assertLessEqual(match["perceptual_distance"], 12)
        self.assertIn("color histogram distance", match["evidence"])
        self.assertNotIn("path", repr(suggestion).casefold())

        portable_reference = dict(original_fingerprint)
        portable_reference["characteristics"] = dict(
            original_fingerprint["characteristics"],
        )
        portable_reference["characteristics"].pop("normalized_rgb_16")
        portable_example = dict(example, fingerprint=portable_reference)
        portable_suggestions = suggest_image_content(
            recolored_fingerprint, confirmed_examples=[portable_example],
            release_id="release-1",
        )
        self.assertEqual(portable_suggestions[0]["category_id"], "characters")
        portable_evidence = portable_suggestions[0]["visual_matches"][0]["evidence"]
        self.assertIn("portable descriptor", portable_evidence)
        self.assertLess(portable_suggestions[0]["confidence"], suggestion["confidence"])

        def without_pixel_samples(fingerprint):
            descriptor = dict(fingerprint)
            descriptor["characteristics"] = dict(fingerprint["characteristics"])
            descriptor["characteristics"].pop("normalized_rgb_16")
            return descriptor

        gridless_candidate = without_pixel_samples(recolored_fingerprint)
        gridless_example = dict(
            example,
            fingerprint=without_pixel_samples(original_fingerprint),
        )
        gridless_suggestions = suggest_image_content(
            gridless_candidate, confirmed_examples=[gridless_example],
            release_id="release-1",
        )
        self.assertEqual(gridless_suggestions[0]["category_id"], "characters")
        gridless_match = gridless_suggestions[0]["visual_matches"][0]
        self.assertIn("portable descriptor", gridless_match["evidence"])
        self.assertNotIn("normalized_rgb_difference", gridless_match)

        weak_candidate = without_pixel_samples(recolored_fingerprint)
        weak_candidate["characteristics"]["color_histogram_16"] = [
            1.0 if index in (0, 16, 32) else 0.0 for index in range(48)
        ]
        self.assertEqual(
            suggest_image_content(
                weak_candidate, confirmed_examples=[gridless_example],
                release_id="release-1",
            ),
            [],
        )
        malformed_candidate = without_pixel_samples(recolored_fingerprint)
        malformed_candidate["characteristics"]["color_histogram_16"] = [
            10 ** 1000
        ] * 48
        self.assertEqual(
            suggest_image_content(
                malformed_candidate, confirmed_examples=[gridless_example],
                release_id="release-1",
            ),
            [],
        )
        weak_example = dict(gridless_example)
        weak_example["fingerprint"] = without_pixel_samples(original_fingerprint)
        weak_example["fingerprint"]["characteristics"]["color_histogram_16"] = [
            1.0 if index in (0, 16, 32) else 0.0 for index in range(48)
        ]
        self.assertEqual(
            suggest_image_content(
                gridless_candidate, confirmed_examples=[weak_example],
                release_id="release-1",
            ),
            [],
        )
        malformed_example_histogram = dict(gridless_example)
        malformed_example_histogram["fingerprint"] = without_pixel_samples(
            original_fingerprint,
        )
        malformed_example_histogram["fingerprint"]["characteristics"][
            "color_histogram_16"
        ] = [10 ** 1000] * 48
        self.assertEqual(
            suggest_image_content(
                gridless_candidate, confirmed_examples=[malformed_example_histogram],
                release_id="release-1",
            ),
            [],
        )
        malformed_hash_example = dict(
            gridless_example,
            fingerprint=without_pixel_samples(original_fingerprint),
        )
        malformed_hash_example["fingerprint"]["fingerprints"] = [{
            "algorithm": "phash64", "version": 1, "digest": "invalid",
        }]
        self.assertEqual(
            suggest_image_content(
                gridless_candidate, confirmed_examples=[malformed_hash_example],
                release_id="release-1",
            ),
            [],
        )

        # A legacy fingerprint without histogram evidence stays on the stricter RGB gate.
        legacy_fingerprint = dict(original_fingerprint)
        legacy_fingerprint["characteristics"] = dict(
            original_fingerprint["characteristics"],
        )
        legacy_fingerprint["characteristics"].pop("color_histogram_16")
        legacy_example = dict(example, fingerprint=legacy_fingerprint)
        self.assertEqual(
            suggest_image_content(
                recolored_fingerprint, confirmed_examples=[legacy_example],
                release_id="release-1",
            ),
            [],
        )

    def test_color_histogram_cannot_override_structural_disagreement_or_bad_data(self):
        original = Image.new("RGB", (96, 96))
        draw = ImageDraw.Draw(original)
        colors = [(255, 0, 0), (0, 145, 0), (0, 0, 255), (255, 255, 0)]
        for y in range(2):
            for x in range(2):
                color = colors[y * 2 + x]
                draw.rectangle((x * 48, y * 48, x * 48 + 47, y * 48 + 47), fill=color)
        unrelated = Image.new("RGB", original.size)
        unrelated_draw = ImageDraw.Draw(unrelated)
        for (x, y), color in zip(
            ((0, 0), (48, 0), (0, 48), (48, 48)),
            (colors[1], colors[2], colors[0], colors[3]),
        ):
            unrelated_draw.rectangle((x, y, x + 47, y + 47), fill=color)
        reference = fingerprint_bytes(image_bytes(original))
        candidate = fingerprint_bytes(image_bytes(unrelated))
        example = {
            "release_id": "release-1", "classification_status": "confirmed",
            "category_id": "characters", "fingerprint": reference,
        }

        self.assertEqual(
            reference["characteristics"]["color_histogram_16"],
            candidate["characteristics"]["color_histogram_16"],
        )
        self.assertEqual(
            suggest_image_content(
                candidate, confirmed_examples=[example], release_id="release-1",
            ),
            [],
        )

        malformed = dict(reference)
        malformed["characteristics"] = dict(reference["characteristics"])
        malformed["characteristics"]["color_histogram_16"] = [10 ** 1000] * 48
        malformed_example = dict(example, fingerprint=malformed)
        self.assertEqual(
            suggest_image_content(
                candidate, confirmed_examples=[malformed_example],
                release_id="release-1",
            ),
            [],
        )

    def test_content_details_come_only_from_folder_labels(self):
        image = Image.new("RGB", (48, 48), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 8, 23, 39), fill="red")
        draw.ellipse((26, 10, 42, 26), fill="blue")
        fingerprint = fingerprint_bytes(image_bytes(image))
        example = {
            "release_id": "release-1", "classification_status": "confirmed",
            "category_id": "builtin:characters", "fingerprint": fingerprint,
            "entity_name": "Different character", "role": "Hair",
            "usage_context": "cutscene",
        }
        visual_only = suggest_image_content(fingerprint, confirmed_examples=[example],
                                            release_id="release-1")[0]
        for key in ("entity_name", "entity_type", "role", "usage_context", "detail_source"):
            self.assertNotIn(key, visual_only)
        combined = suggest_image_content(
            fingerprint, folder_components=["characters", "Auron", "faces"],
            confirmed_examples=[example], release_id="release-1",
        )[0]
        self.assertEqual(combined["entity_name"], "Auron")
        self.assertEqual(combined["entity_type"], "Character")
        self.assertEqual(combined["role"], "Face")
        self.assertEqual(combined["usage_context"], "face")
        self.assertEqual(combined["detail_source"], "folder")
        self.assertEqual(combined["status"], "suggested")

        placeholder = suggest_image_content(
            fingerprint, folder_components=["characters", "unknown", "faces"],
        )[0]
        self.assertNotIn("entity_name", placeholder)
        self.assertNotIn("usage_context", placeholder)
        self.assertEqual(placeholder["role"], "Face")

    def test_content_suggestions_are_bounded_and_do_not_expose_paths(self):
        image = fingerprint_bytes(image_bytes(Image.new("RGB", (16, 16), "red")))
        example = {"release_id": "release-1", "classification_status": "confirmed",
                   "category_id": "objects", "fingerprint": image}
        suggestions = suggest_image_content(
            image, folder_components=["/private/interface", "objects"],
            confirmed_examples=[None] * 200 + [example], release_id="release-1",
        )
        self.assertEqual([item["category_id"] for item in suggestions], ["builtin:objects"])
        self.assertTrue(all("private" not in text for item in suggestions
                            for text in item["evidence"]))
        self.assertEqual(len(suggestions[0]["evidence"]), 1)

    def test_corrupt_and_oversized_images_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "corrupt|Unsupported"):
            fingerprint_bytes(b"not an image")
        with self.assertRaisesRegex(ValueError, "64 MiB"):
            fingerprint_bytes(b"x" * (64 * 1024 * 1024 + 1))

    def test_file_fingerprints_and_signatures_reject_unstable_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "texture.png"
            Image.new("RGB", (16, 16), "blue").save(path)
            actual = path.stat()

            def modified(**changes):
                attributes = {
                    name: getattr(actual, name) for name in (
                        "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
                    )
                }
                attributes.update(changes)
                return SimpleNamespace(**attributes)

            for operation in (fingerprint_file, file_content_signature):
                for changed in (
                    modified(st_ctime_ns=actual.st_ctime_ns + 1),
                    modified(st_ino=actual.st_ino + 1),
                    modified(st_dev=actual.st_dev + 1),
                ):
                    with self.subTest(operation=operation.__name__, changed=changed):
                        with mock.patch.object(Path, "stat", side_effect=[actual, changed]):
                            with self.assertRaisesRegex(ValueError, "changed"):
                                operation(path)
                with self.subTest(operation=operation.__name__, changed="open descriptor"):
                    with mock.patch(
                        "image_fingerprints.os.fstat",
                        side_effect=[actual, modified(st_ctime_ns=actual.st_ctime_ns + 1)],
                    ):
                        with self.assertRaisesRegex(ValueError, "changed"):
                            operation(path)

            fingerprint = fingerprint_file(path)
            signature = file_content_signature(path)
            self.assertEqual(fingerprint["source_file_sha256"], signature["file_sha256"])
            for key in ("file_size", "mtime_ns", "ctime_ns", "inode"):
                self.assertEqual(fingerprint[key], signature[key])


class SQLiteImageFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database_path = self.root / "catalog.ps2tdb"
        self.catalog = SQLiteCatalog(self.database_path)
        self.addCleanup(self.catalog.close)

    def add_texture(self, texture_id, path, *, serial="SLUS-12345", target=None,
                    source_kind="replacement", game="Example Game", region="", revision=""):
        self.catalog.import_records([{
            "id": texture_id,
            "game": game,
            "game_serial": serial,
            "file_name": f"{target or texture_id}.png",
            "pcsx2_identifier": target or texture_id,
            "pcsx2_identifier_explicit": True,
            "source_kind": source_kind,
            "region": region,
            "revision": revision,
            "path": str(path),
            "folder": "organized/dumps",
            "description": "Manual documentation",
            "tags": ["confirmed"],
        }])

    def _add_visual_example_pair(self):
        image = Image.new("RGB", (48, 48), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 8, 23, 39), fill="red")
        draw.ellipse((26, 10, 42, 26), fill="blue")
        reference_path = self.root / "confirmed-reference.png"
        candidate_path = self.root / "unclassified-candidate.png"
        image.save(reference_path)
        image.save(candidate_path)
        self.add_texture("confirmed-reference", reference_path, target="ref-slot")
        self.add_texture("unclassified-candidate", candidate_path, target="candidate-slot")
        category_id = self.catalog.add_category("Characters")
        self.catalog.set_texture_category("confirmed-reference", category_id)
        self.catalog.generate_missing_fingerprints()
        return category_id

    def test_category_suggestions_retain_bounded_exact_visual_example(self):
        category_id = self._add_visual_example_pair()

        suggestions = self.catalog.suggest_texture_image_content(
            "unclassified-candidate",
        )
        suggestion = next(item for item in suggestions if item["category_id"] == category_id)

        self.assertEqual(suggestion["visual_matches"][0]["texture_id"], "confirmed-reference")
        self.assertEqual(
            suggestion["visual_matches"][0]["pcsx2_identifier"], "ref-slot",
        )
        self.assertEqual(
            suggestion["visual_matches"][0]["file_name"], "ref-slot.png",
        )
        self.assertEqual(suggestion["visual_matches"][0]["image_role"], "replacement")
        self.assertEqual(len(suggestion["visual_matches"]), 1)
        self.assertNotIn(str(self.root), repr(suggestion["visual_matches"]))
        self.assertTrue(self.catalog.image_content_suggestion_evidence_is_current(
            "unclassified-candidate", category_id,
        ))

    def test_repeated_region_evidence_survives_durable_review(self):
        tiled, atlas = repeated_and_atlas_images()
        reference_path = self.root / "tiled.png"
        candidate_path = self.root / "atlas.png"
        tiled.save(reference_path)
        atlas.save(candidate_path)
        self.add_texture("reference", reference_path, target="ref-slot")
        self.add_texture("candidate", candidate_path, target="candidate-slot")
        category_id = self.catalog.add_category("Characters")
        self.catalog.set_texture_category("reference", category_id)
        self.catalog.generate_missing_fingerprints()

        result = self.catalog.suggest_texture_image_content("candidate")
        suggestion = next(item for item in result if item["category_id"] == category_id)
        self.assertEqual(suggestion["status"], "suggested")
        self.assertIn("repeated quadrants", suggestion["visual_matches"][0]["evidence"])
        self.assertNotIn(str(self.root), repr(suggestion))
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.database_path)
        self.addCleanup(self.catalog.close)
        suggestion = next(
            item for item in self.catalog.image_content_suggestions("candidate")
            if item["category_id"] == category_id
        )
        self.assertIn("repeated quadrants", suggestion["visual_matches"][0]["evidence"])
        self.assertTrue(self.catalog.image_content_suggestion_evidence_is_current(
            "candidate", category_id,
        ))
        self.catalog.review_image_content_suggestion("candidate", category_id, status="rejected")
        self.assertEqual(
            next(item for item in self.catalog.image_content_suggestions("candidate")
                 if item["category_id"] == category_id)["status"],
            "rejected",
        )

    def test_confirm_rejects_visual_suggestion_after_example_loses_confirmation(self):
        category_id = self._add_visual_example_pair()
        self.catalog.suggest_texture_image_content("unclassified-candidate")

        self.catalog.connection.execute(
            """UPDATE texture_categories SET confirmation_status='suggested'
               WHERE texture_id='confirmed-reference' AND category_id=?""",
            (category_id,),
        )
        self.catalog.connection.commit()

        self.assertFalse(self.catalog.image_content_suggestion_evidence_is_current(
            "unclassified-candidate", category_id,
        ))
        with self.assertRaisesRegex(ValueError, "Current image evidence changed"):
            self.catalog.review_image_content_suggestion(
                "unclassified-candidate", category_id, status="confirmed",
            )
        self.assertFalse(self.catalog.connection.execute(
            """SELECT 1 FROM texture_categories
               WHERE texture_id='unclassified-candidate' AND category_id=?
                 AND confirmation_status='confirmed'""",
            (category_id,),
        ).fetchone())

    def test_texture_search_complete_beyond_limit_and_without_shared_bands(self):
        count = 5105
        self.catalog.import_records(
            {"id": f"t-{index:05d}", "game": "Example", "game_serial": "SLUS-12345",
             "file_name": f"{index:05d}.png", "pcsx2_identifier": f"{index:05d}"}
            for index in range(count)
        )
        with self.catalog.transaction() as connection:
            for index in range(count):
                self.catalog._insert_image_fingerprint(
                    connection, f"t-{index:05d}",
                    {"algorithm": "phash64", "version": 1, "image_role": "original",
                     "digest": "0101010101010101" if index == count - 1 else "0" * 16},
                )
        query = [{"algorithm": "phash64", "version": 1, "digest": "0" * 16}]
        progress = []
        result = self.catalog.search_similar_textures(
            query, max_hamming=8, offset=5100, candidate_limit=1,
            progress_callback=lambda done, total: progress.append((done, total)),
        )
        self.assertEqual(result["total"], count)
        self.assertFalse(result["candidates_truncated"])
        self.assertIn(f"t-{count - 1:05d}", [item["texture_id"] for item in result["results"]])
        self.assertEqual(progress[-1], (count, count))
        from database import FingerprintGenerationCancelled
        cancel = threading.Event()
        with self.assertRaises(FingerprintGenerationCancelled):
            self.catalog.search_similar_textures(
                query, max_hamming=8, cancel_event=cancel,
                progress_callback=lambda _done, _total: cancel.set(),
            )
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE name LIKE '%search%'"
        ).fetchone()[0], 0)

    def test_region_search_complete_beyond_limit_and_without_shared_bands(self):
        self.add_texture("atlas", "", target="atlas")
        count = 5105
        for index in range(count):
            identifier = self.catalog.create_atlas_region(
                "atlas", region_id=f"r-{index:05d}", name=f"Region {index:05d}",
                reference_width=16, reference_height=16, x=0, y=0, width=8, height=8,
            )
            self.catalog._insert_atlas_region_fingerprint(
                self.catalog.connection, identifier, "a" * 64,
                {"algorithm": "phash64", "version": 1, "width": 8, "height": 8,
                 "digest": "0101010101010101" if index == count - 1 else "0" * 16},
            )
        self.catalog.connection.commit()
        query = [{"algorithm": "phash64", "version": 1, "digest": "0" * 16}]
        result = self.catalog.search_similar_atlas_regions(
            query, max_hamming=8, offset=5100, candidate_limit=1,
        )
        self.assertEqual(result["total"], count)
        self.assertIn(f"r-{count - 1:05d}", [item["region_id"] for item in result["results"]])
        self.assertFalse(result["candidates_truncated"])

    def test_texture_search_matches_exhaustive_reference_and_cancels(self):
        from database import FingerprintGenerationCancelled

        digests = [f"{index * 987654321:016x}" for index in range(80)]
        self.catalog.import_records(
            {"id": f"reference-{index:03d}", "game": "Example",
             "file_name": f"{index:03d}.png", "pcsx2_identifier": f"{index:03d}"}
            for index in range(len(digests))
        )
        with self.catalog.transaction() as connection:
            for index, digest in enumerate(digests):
                self.catalog._insert_image_fingerprint(
                    connection, f"reference-{index:03d}",
                    {"algorithm": "phash64", "version": 1, "digest": digest},
                )
        for index, digest in enumerate(digests):
            identifier = self.catalog.create_atlas_region(
                f"reference-{index:03d}", region_id=f"region-{index:03d}",
                name=f"Region {index:03d}", reference_width=8, reference_height=8,
                x=0, y=0, width=8, height=8,
            )
            self.catalog._insert_atlas_region_fingerprint(
                self.catalog.connection, identifier, "a" * 64,
                {"algorithm": "phash64", "version": 1, "digest": digest,
                 "width": 8, "height": 8},
            )
        self.catalog.connection.commit()
        query = [{"algorithm": "phash64", "version": 1, "digest": digests[27]}]
        for threshold in (0, 7, 8, 14, 64):
            expected = {
                f"reference-{index:03d}" for index, digest in enumerate(digests)
                if hamming_distance(digests[27], digest) <= threshold
            }
            result = self.catalog.search_similar_textures(query, max_hamming=threshold, limit=100)
            self.assertEqual({item["texture_id"] for item in result["results"]}, expected)
            self.assertEqual(result["total"], len(expected))
            regions = self.catalog.search_similar_atlas_regions(
                query, max_hamming=threshold, limit=100,
            )
            self.assertEqual({item["texture_id"] for item in regions["results"]}, expected)
            self.assertEqual(regions["total"], len(expected))
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(FingerprintGenerationCancelled):
            self.catalog.search_similar_textures(query, cancel_event=cancel)
        with self.assertRaises(FingerprintGenerationCancelled):
            self.catalog.search_similar_atlas_regions(query, cancel_event=cancel)
        cancel.clear()
        with self.assertRaises(FingerprintGenerationCancelled):
            self.catalog.search_similar_textures(
                query, max_hamming=64, cancel_event=cancel,
                progress_callback=lambda _done, _total: cancel.set(),
            )
        self.assertEqual(
            self.catalog.search_similar_textures(query)["total"],
            sum(hamming_distance(digests[27], digest) <= 14 for digest in digests),
        )

    def test_large_fingerprint_history_retains_only_best_matching_evidence(self):
        references = {
            "phash64": [{"version": 1, "digest": "0" * 16}],
            "rgb_sha256": [{"version": 1, "digest": "a" * 64}],
        }
        retained = {}
        for index in range(10000):
            self.catalog._retain_search_fingerprint(
                retained, "phash64", {"version": 1, "digest": f"{index:016x}"}, references,
            )
            self.catalog._retain_search_fingerprint(
                retained, "rgb_sha256",
                {"version": 1, "digest": "a" * 64 if index == 9999 else "b" * 64},
                references,
            )
            self.assertLessEqual(sum(map(len, retained.values())), 2)
        self.assertEqual(retained["phash64"][0]["digest"], "0" * 16)
        self.assertEqual(retained["rgb_sha256"][0]["digest"], "a" * 64)

    def test_generation_is_idempotent_and_preserves_distinct_replacement_targets(self):
        source = self.root / "reference.png"
        duplicate = self.root / "duplicate.png"
        replacement = Image.new("RGBA", (20, 20), (20, 90, 150, 255))
        replacement.save(source)
        replacement.save(duplicate)
        self.add_texture("reference", source, target="replacement-A")
        self.add_texture(
            "other-game-target", duplicate, serial="SLES-54321",
            target="replacement-B", game="Another Game",
        )

        first = self.catalog.generate_missing_fingerprints()
        second = self.catalog.generate_missing_fingerprints()

        self.assertEqual(first["fingerprinted"], 2)
        self.assertEqual(second["fingerprinted"], 0)
        self.assertEqual(second["unchanged"], 2)
        phash = next(
            item for item in self.catalog.image_fingerprints("reference")
            if item["algorithm"] == "phash64"
        )
        self.assertIn("normalized_rgb_16", phash["characteristics"])
        self.catalog.connection.execute(
            """UPDATE image_fingerprints SET characteristics_json='{}'
               WHERE texture_id='reference' AND algorithm='phash64'"""
        )
        refreshed = self.catalog.generate_missing_fingerprints(texture_ids=("reference",))
        self.assertEqual(refreshed["fingerprinted"], 1)
        self.assertIn(
            "normalized_rgb_16",
            next(
                item for item in self.catalog.image_fingerprints("reference")
                if item["algorithm"] == "phash64"
            )["characteristics"],
        )
        self.assertEqual(self.catalog.table_count("textures"), 2)
        self.assertEqual(len(self.catalog.image_fingerprints("reference")), 6)
        self.assertEqual(
            self.catalog.get_texture("other-game-target")["pcsx2_identifier"],
            "replacement-B",
        )
        matches = self.catalog.search_similar_textures(
            fingerprint_file(source), exclude_texture_id="reference",
        )["results"]
        self.assertEqual([item["texture_id"] for item in matches], ["other-game-target"])
        self.assertEqual(matches[0]["image_role"], "replacement")
        self.assertIn("Exact file SHA-256", matches[0]["evidence"])

    def test_scan_root_scopes_fingerprints_and_image_suggestions(self):
        scan_root = self.root / "scan"
        nested = scan_root / "characters" / "Ada"
        nested.mkdir(parents=True)
        scanned_image = nested / "head.png"
        outside_image = self.root / "outside.png"
        Image.new("RGBA", (32, 32), (100, 130, 160, 255)).save(scanned_image)
        Image.new("RGBA", (32, 32), (160, 130, 100, 255)).save(outside_image)
        self.add_texture("scanned", scanned_image)
        self.add_texture("outside", outside_image)

        generated = self.catalog.generate_missing_fingerprints(path_root=scan_root)

        self.assertEqual(generated["fingerprinted"], 1)
        self.assertTrue(self.catalog.image_fingerprints("scanned"))
        self.assertFalse(self.catalog.image_fingerprints("outside"))
        suggestions = self.catalog.generate_image_content_suggestions(
            path_root=scan_root, limit=10,
        )
        self.assertEqual(suggestions["total"], 1)
        self.assertEqual(suggestions["processed"], 1)

        with self.assertRaises(ValueError):
            self.catalog.generate_missing_fingerprints(path_root=self.root / "missing")

    def test_scan_root_suggestions_use_fingerprint_for_scanned_file_version(self):
        scan_root = self.root / "scan"
        scan_root.mkdir()
        scanned_image = scan_root / "target.png"
        preferred_image = self.root / "preferred.png"
        Image.new("RGBA", (32, 32), (30, 80, 210, 255)).save(scanned_image)
        Image.new("RGBA", (32, 32), (210, 80, 30, 255)).save(preferred_image)
        self.add_texture("multi-version", preferred_image)

        scanned_record = self.catalog.get_texture("multi-version")
        scanned_record["path"] = str(scanned_image)
        self.catalog.attach_file_versions([("multi-version", scanned_record)])
        self.catalog.generate_missing_fingerprints()
        self.catalog.generate_missing_fingerprints(path_root=scan_root)

        preferred = self.catalog._image_content_fingerprint("multi-version")
        scanned = self.catalog._image_content_fingerprint(
            "multi-version", path_root=scan_root,
        )
        self.assertNotEqual(preferred["fingerprints"], scanned["fingerprints"])

        with mock.patch("image_fingerprints.suggest_image_content", return_value=[]) as suggest:
            self.catalog.generate_image_content_suggestions(path_root=scan_root, limit=10)

        self.assertEqual(suggest.call_args.args[0]["fingerprints"], scanned["fingerprints"])

    def test_lod_suggestions_rejection_family_sharing_portability_and_undo(self):
        detailed = Image.new("RGBA", (128, 128), (40, 60, 90, 255))
        draw = ImageDraw.Draw(detailed)
        draw.rectangle((15, 18, 110, 110), fill=(160, 110, 45, 255))
        draw.ellipse((35, 34, 92, 95), fill=(30, 140, 130, 255))
        draw.rectangle((50, 85, 80, 110), fill=(235, 210, 120, 255))
        for y in range(24, 105, 6):
            for x in range(22, 105, 6):
                if (x + y) % 3:
                    draw.point((x, y), fill=(220, 180, 90, 255))
        detailed_path = self.root / "surface-hi.png"
        reduced_path = self.root / "surface-low.png"
        resized_path = self.root / "surface-resized.png"
        mipmap_path = self.root / "surface-mipmap.png"
        lod_path = self.root / "surface-lod.png"
        regional_path = self.root / "surface-regional.png"
        detailed.save(detailed_path)
        detailed.resize((32, 32), Image.Resampling.LANCZOS).save(reduced_path)
        detailed.resize((64, 64), Image.Resampling.LANCZOS).save(resized_path)
        detailed.resize((64, 64), Image.Resampling.LANCZOS).save(mipmap_path)
        reduced_detail = Image.new("RGBA", (32, 32), (40, 60, 90, 255))
        reduced_draw = ImageDraw.Draw(reduced_detail)
        reduced_draw.rectangle((4, 4, 27, 27), fill=(160, 110, 45, 255))
        reduced_draw.ellipse((9, 8, 23, 23), fill=(30, 140, 130, 255))
        reduced_draw.rectangle((12, 21, 20, 27), fill=(235, 210, 120, 255))
        reduced_detail.save(lod_path)
        detailed.resize((32, 32), Image.Resampling.LANCZOS).save(regional_path)
        unrelated_path = self.root / "unrelated.png"
        unrelated = Image.new("RGBA", (32, 32), (20, 20, 230, 255))
        ImageDraw.Draw(unrelated).rectangle((4, 4, 27, 27), fill=(230, 20, 20, 255))
        unrelated.save(unrelated_path)
        self.add_texture("surface-hi", detailed_path, target="surface-hi")
        self.add_texture("surface-low", reduced_path, target="surface-low")
        self.add_texture("surface-resized", resized_path, target="surface-resized")
        self.add_texture("surface-mipmap", mipmap_path, target="surface-mipmap")
        self.add_texture("surface-lod", lod_path, target="surface-lod")
        self.catalog.update_texture_fields("surface-mipmap", {"mipmap_count": 4})
        self.add_texture(
            "surface-regional", regional_path, target="surface-regional", region="EU",
        )
        self.add_texture("unrelated", unrelated_path, target="unrelated")
        self.catalog.generate_missing_fingerprints()

        candidates = self.catalog.suggest_lod_candidates("surface-hi")
        self.assertIn("surface-low", [item["texture_id"] for item in candidates])
        suggested = next(item for item in candidates if item["texture_id"] == "surface-low")
        self.assertIn(suggested["confidence"], ("medium", "high"))
        self.assertEqual(suggested["relationship_hint"], "possible_resized_version")
        self.assertTrue(any("normalized perceptual distance" in text
                            for text in suggested["lod_explanation"]))
        self.assertTrue(any(
            "structure difference at 16/8/4" in text
            for text in suggested["lod_explanation"]
        ))
        lod_candidate = next(item for item in candidates if item["texture_id"] == "surface-lod")
        self.assertEqual(lod_candidate["relationship_hint"], "possible_multiscale_lod")
        self.assertEqual(suggested["record"]["pcsx2_identifier"], "surface-low")
        self.assertNotIn("unrelated", [item["texture_id"] for item in candidates])
        self.assertNotIn("surface-regional", [item["texture_id"] for item in candidates])
        resized = next(item for item in candidates if item["texture_id"] == "surface-resized")
        self.assertTrue(resized["review_warning"])
        self.assertEqual(resized["relationship_hint"], "possible_resized_version")
        self.assertIn("resized replacement", " ".join(resized["lod_explanation"]))
        mipmap = next(item for item in candidates if item["texture_id"] == "surface-mipmap")
        self.assertIn("mipmap metadata", " ".join(mipmap["lod_explanation"]))

        rejection_token = self.catalog.create_catalog_undo_capture()
        self.catalog.reject_lod_candidate("surface-hi", "surface-low")
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(rejection_token), 0)
        self.assertNotIn(
            "surface-low",
            [item["texture_id"] for item in self.catalog.suggest_lod_candidates("surface-hi")],
        )
        self.catalog.apply_catalog_undo_capture(rejection_token, undo=True)
        self.assertIn(
            "surface-low",
            [item["texture_id"] for item in self.catalog.suggest_lod_candidates("surface-hi")],
        )
        self.catalog.apply_catalog_undo_capture(rejection_token, undo=False)
        self.assertNotIn(
            "surface-hi",
            [item["texture_id"] for item in self.catalog.suggest_lod_candidates("surface-low")],
        )
        rejection_manifest = self.root / "lod-rejection.ps2tdb.json"
        self.catalog.export_manifest(rejection_manifest)
        with SQLiteCatalog(self.root / "rejection-recipient.ps2tdb") as recipient:
            recipient.import_manifest(rejection_manifest)
            self.assertNotIn(
                "surface-low",
                [item["texture_id"] for item in recipient.suggest_lod_candidates("surface-hi")],
            )

        token = self.catalog.create_catalog_undo_capture()
        family_category = self.catalog.add_category("Architecture")
        family_id = self.catalog.save_lod_family(
            ("surface-low", "surface-hi"), "Stone arch LODs",
            "Shared notes about the arch surface.",
            category_ids=(family_category,), tags=("stone arch", "exterior"),
        )
        with self.assertRaisesRegex(ValueError, "same game release"):
            self.catalog.save_lod_family(
                ("surface-hi", "surface-regional"), "Cross-release family",
                family_id=family_id,
            )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)
        family = self.catalog.get_entity(family_id)
        self.assertEqual(family["description"], "Shared notes about the arch surface.")
        self.assertEqual([item["id"] for item in family["categories"]], [family_category])
        self.assertEqual(family["metadata"]["tags"], ["stone arch", "exterior"])
        self.assertEqual(self.catalog.search_entities("exterior")[1], 1)
        self.assertEqual(
            [item["id"] for item in self.catalog.lod_family_members(family_id)],
            ["surface-low", "surface-hi"],
        )
        self.assertEqual(
            {item["id"] for item in self.catalog.lod_families_for_texture("surface-hi")},
            {family_id},
        )
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertIsNone(self.catalog.get_entity(family_id))
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertEqual(
            [item["id"] for item in self.catalog.lod_family_members(family_id)],
            ["surface-low", "surface-hi"],
        )

        manifest_path = self.root / "lod-family.ps2tdb.json"
        self.catalog.export_manifest(manifest_path)
        malformed = json.loads(manifest_path.read_text(encoding="utf-8"))
        family_record = next(
            item for item in malformed["entities"] if item["id"] == family_id
        )
        family_record["metadata"]["lod_release_game_id"] = (
            self.catalog.get_texture("surface-regional")["game_id"]
        )
        malformed_path = self.root / "malformed-lod-family.ps2tdb.json"
        malformed_path.write_text(json.dumps(malformed), encoding="utf-8")
        with SQLiteCatalog(self.root / "malformed-family-recipient.ps2tdb") as recipient:
            with self.assertRaisesRegex(ValueError, "cannot cross game releases"):
                recipient.import_manifest(malformed_path)
        recipient_path = self.root / "lod-recipient.ps2tdb"
        with SQLiteCatalog(recipient_path) as recipient:
            recipient.import_manifest(manifest_path)
            self.assertEqual(
                [item["id"] for item in recipient.lod_family_members(family_id)],
                ["surface-low", "surface-hi"],
            )
            self.assertNotIn(
                "surface-low",
                [item["texture_id"] for item in recipient.suggest_lod_candidates("surface-hi")],
            )
            self.assertEqual(
                recipient.get_entity(family_id)["description"],
                "Shared notes about the arch surface.",
            )
            self.assertEqual(
                [item["name"] for item in recipient.get_entity(family_id)["categories"]],
                ["Architecture"],
            )
            self.assertEqual(
                recipient.get_entity(family_id)["metadata"]["tags"],
                ["stone arch", "exterior"],
            )
        with SQLiteCatalog(self.root / "lod-merged.ps2tdb") as merged:
            merged.merge_from(self.catalog)
            self.assertEqual(
                [item["id"] for item in merged.lod_family_members(family_id)],
                ["surface-low", "surface-hi"],
            )
            self.assertEqual(
                merged.get_entity(family_id)["metadata"]["tags"],
                ["stone arch", "exterior"],
            )
            self.catalog.save_lod_family(
                ("surface-hi", "surface-low"), "Stone arch LODs",
                "Shared notes about the arch surface.",
                family_id=family_id, category_ids=(family_category,),
                tags=("stone arch", "exterior"),
            )
            with self.assertRaisesRegex(ValueError, "association conflict"):
                merged.merge_from(self.catalog)

    def test_lod_review_distinguishes_same_scale_recolor_from_lod(self):
        gray = Image.new("L", (64, 64), 18)
        draw = ImageDraw.Draw(gray)
        draw.rectangle((7, 8, 56, 55), fill=170)
        draw.ellipse((18, 17, 48, 47), fill=80)
        for y in range(12, 54, 5):
            for x in range(12, 54, 5):
                if (x + y) % 3:
                    draw.point((x, y), fill=235)
        reference_path = self.root / "gray-surface.png"
        recolor_path = self.root / "red-surface.png"
        gray.convert("RGB").save(reference_path)
        ImageOps.colorize(gray, black=(0, 0, 0), white=(255, 0, 0)).save(recolor_path)
        self.add_texture("gray-surface", reference_path, target="gray-surface")
        self.add_texture("red-surface", recolor_path, target="red-surface")
        material_category = self.catalog.add_category("Stone material")
        self.catalog.set_texture_category("gray-surface", material_category)
        self.catalog.set_texture_category("red-surface", material_category)
        self.catalog.generate_missing_fingerprints()

        candidates = self.catalog.suggest_lod_candidates("gray-surface")

        recolor = next(item for item in candidates if item["texture_id"] == "red-surface")
        self.assertEqual(recolor["relationship_hint"], "possible_recolor_or_variant")
        self.assertTrue(recolor["review_warning"])
        self.assertTrue(any(
            "possible recolor or related variant" in item
            for item in recolor["lod_explanation"]
        ))
        self.assertTrue(any(
            "structure difference at 16/8/4" in item
            for item in recolor["lod_explanation"]
        ))
        self.assertTrue(any(
            "shared confirmed categories: Stone material" in item
            for item in recolor["lod_explanation"]
        ))

    def test_lod_member_annotations_preserve_metadata_and_round_trip(self):
        path = self.root / "member.png"
        Image.new("RGBA", (8, 8), (20, 60, 100, 255)).save(path)
        self.add_texture("member-a", path, target="member-a")
        self.add_texture("member-b", path, target="member-b")
        self.add_texture("member-c", path, target="member-c")
        self.add_texture("other-release", path, target="other-release", region="EU")
        family_id = self.catalog.save_lod_family(("member-a", "member-b"), "Family")
        other_family = self.catalog.create_entity(
            "Other family", "LOD family",
            metadata={"lod_release_game_id": self.catalog.get_texture("member-a")["game_id"]},
        )
        self.catalog.update_entity(family_id, confirmation_status="unverified")
        self.catalog.connection.execute(
            "DELETE FROM texture_entity_associations WHERE texture_id=? AND entity_id=?",
            ("member-a", family_id),
        )
        self.catalog.associate_texture(
            "member-a", family_id, role="Base level", usage_context="Gameplay",
            confirmation_status="suggested", metadata={"lod_order": 0, "custom": "keep"},
        )
        extra_association = self.catalog.associate_texture(
            "member-b", family_id, role="Distant level", usage_context="Cutscene",
            confirmation_status="unverified", metadata={"custom": "untouched"},
        )
        other_association = self.catalog.associate_texture(
            "member-a", other_family, role="Distant level", usage_context="Other family",
            confirmation_status="confirmed", metadata={"other": "preserve"},
        )
        new_member_association = self.catalog.associate_texture(
            "member-c", other_family, role="Base level", usage_context="Other usage",
            confirmation_status="confirmed", metadata={"notes": "retain"},
        )
        with self.assertRaisesRegex(ValueError, "already belongs to another LOD family"):
            self.catalog.save_lod_family(
                ("member-b", "member-a", "member-c"), "Family", family_id=family_id,
                member_annotations={"member-c": {"role": "Near"}},
            )
        other_row = self.catalog.connection.execute(
            "SELECT usage_context,confirmation_status,metadata_json "
            "FROM texture_entity_associations WHERE id=?", (other_association,),
        ).fetchone()
        self.assertEqual(tuple(other_row)[:2], ("Other family", "confirmed"))
        self.assertEqual(json.loads(other_row["metadata_json"]), {"other": "preserve"})
        new_member_row = self.catalog.connection.execute(
            "SELECT usage_context,confirmation_status,metadata_json "
            "FROM texture_entity_associations WHERE id=?", (new_member_association,),
        ).fetchone()
        self.assertEqual(tuple(new_member_row)[:2], ("Other usage", "confirmed"))
        self.assertEqual(json.loads(new_member_row["metadata_json"]), {"notes": "retain"})
        before_texture = self.catalog.get_texture("member-a")
        token = self.catalog.create_catalog_undo_capture()
        self.catalog.save_lod_family(
            ("member-b", "member-a"), "Family", family_id=family_id,
            member_annotations={
                "member-a": {"role": " Close-up ", "usage_context": "Near camera"},
                "member-b": {"role": "Distant", "usage_context": "Far camera"},
            },
        )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)
        members = self.catalog.lod_family_members(family_id)
        self.assertEqual([item["id"] for item in members], ["member-b", "member-a"])
        self.assertEqual(members[1]["association_metadata"], {
            "lod_order": 1, "custom": "keep", "lod_member_role": "Close-up",
            "lod_usage_context": "Near camera",
        })
        association = self.catalog.connection.execute(
            "SELECT confirmation_status FROM texture_entity_associations WHERE id=?",
            (members[1]["association_id"],),
        ).fetchone()
        self.assertEqual(association["confirmation_status"], "suggested")
        rows = list(self.catalog.connection.execute(
            """SELECT r.name,a.usage_context,a.confirmation_status,a.metadata_json
               FROM texture_entity_associations a JOIN texture_roles r ON r.id=a.role_id
               WHERE a.entity_id=? AND a.texture_id=? ORDER BY r.name""",
            (family_id, "member-a"),
        ))
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0])[:3], ("Base level", "Gameplay", "suggested"))
        extra = self.catalog.connection.execute(
            "SELECT usage_context,confirmation_status,metadata_json "
            "FROM texture_entity_associations WHERE id=?", (extra_association,),
        ).fetchone()
        self.assertEqual(tuple(extra)[:2], ("Cutscene", "unverified"))
        self.assertEqual(json.loads(extra["metadata_json"]), {"custom": "untouched"})
        self.assertEqual(
            {item["id"] for item in self.catalog.lod_families_for_texture("member-a")},
            {family_id, other_family},
        )
        self.assertEqual(tuple(self.catalog.connection.execute(
            "SELECT usage_context,confirmation_status,metadata_json "
            "FROM texture_entity_associations WHERE id=?", (other_association,),
        ).fetchone()), tuple(other_row))
        self.assertEqual(self.catalog.get_entity(family_id)["confirmation_status"], "unverified")
        self.assertEqual(self.catalog.get_texture("member-a"), before_texture)
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertEqual(
            self.catalog.lod_family_members(family_id)[0]["association_metadata"],
            {"lod_order": 0, "custom": "keep"},
        )
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertEqual(self.catalog.lod_family_members(family_id), members)
        manifest_path = self.root / "member-annotations.ps2tdb.json"
        self.catalog.export_manifest(manifest_path)
        with SQLiteCatalog(self.root / "member-recipient.ps2tdb") as recipient:
            recipient.import_manifest(manifest_path)
            self.assertEqual(recipient.lod_family_members(family_id), members)
            imported = recipient.connection.execute(
                """SELECT r.name,a.usage_context,a.confirmation_status
                   FROM texture_entity_associations a JOIN texture_roles r ON r.id=a.role_id
                   WHERE a.id=?""",
                (members[1]["association_id"],),
            ).fetchone()
            self.assertEqual(tuple(imported), ("Base level", "Gameplay", "suggested"))
        legacy_metadata = dict(members[1]["association_metadata"])
        legacy_metadata["legacy_path"] = "/home/example/private/file"
        self.catalog.connection.execute(
            "UPDATE texture_entity_associations SET metadata_json=? WHERE id=?",
            (json.dumps(legacy_metadata), members[1]["association_id"]),
        )
        self.catalog.save_lod_family(
            ("member-b", "member-a"), "Family", family_id=family_id,
            member_annotations={"member-a": {"role": ""}},
        )
        metadata = self.catalog.lod_family_members(family_id)[1]["association_metadata"]
        self.assertNotIn("lod_member_role", metadata)
        self.assertEqual(metadata["lod_usage_context"], "Near camera")
        self.assertEqual(metadata["custom"], "keep")
        self.assertEqual(metadata["legacy_path"], "/home/example/private/file")
        for annotations in (
            {"other-release": {"role": "wrong"}},
            {"member-a": {"role": "x" * 121}},
            {"member-a": {"usage_context": "x\x00y"}},
            {"member-a": {"unknown": "value"}},
        ):
            with self.subTest(annotations=annotations), self.assertRaises(ValueError):
                self.catalog.save_lod_family(
                    ("member-b", "member-a"), "Family", family_id=family_id,
                    member_annotations=annotations,
                )
        with self.assertRaisesRegex(ValueError, "same game release"):
            self.catalog.save_lod_family(
                ("member-a", "other-release"), "Family", family_id=family_id,
                member_annotations={"member-a": {"role": "wrong release"}},
            )

    def test_lod_family_falls_back_when_saved_order_is_invalid(self):
        high_path = self.root / "high-detail.png"
        low_path = self.root / "low-detail.png"
        Image.new("RGBA", (16, 16), (20, 60, 100, 255)).save(high_path)
        Image.new("RGBA", (8, 8), (20, 60, 100, 255)).save(low_path)
        self.add_texture("lod-high", high_path, target="lod-high")
        self.add_texture("lod-low", low_path, target="lod-low")
        family_id = self.catalog.save_lod_family(
            ("lod-low", "lod-high"), "Invalid order fallback",
        )

        for texture_id in ("lod-low", "lod-high"):
            self.catalog.associate_texture(
                texture_id, family_id, role="LOD family member",
                confirmation_status="confirmed", metadata={"lod_order": 0},
            )

        self.assertEqual(
            [item["id"] for item in self.catalog.lod_family_members(family_id)],
            ["lod-high", "lod-low"],
        )

        self.catalog.associate_texture(
            "lod-low", family_id, role="LOD family member",
            confirmation_status="confirmed", metadata={"lod_order": 0},
        )
        self.catalog.associate_texture(
            "lod-high", family_id, role="LOD family member",
            confirmation_status="confirmed", metadata={},
        )
        self.assertEqual(
            [item["id"] for item in self.catalog.lod_family_members(family_id)],
            ["lod-low", "lod-high"],
        )

    def test_search_filters_by_game_release_role_and_paginates(self):
        paths = []
        for index in range(3):
            path = self.root / f"version-{index}.png"
            Image.new("RGBA", (16, 16), (80, 80, 80, 255)).save(path)
            paths.append(path)
            self.add_texture(
                f"target-{index}", path, serial="SLUS-12345" if index < 2 else "SLES-54321",
                target=f"target-{index}",
                source_kind="dump" if index == 1 else "replacement",
            )
        self.catalog.generate_missing_fingerprints()

        query = fingerprint_file(paths[0])
        first = self.catalog.search_similar_textures(
            query, game_serial="SLUS 12345", image_role="replacement", limit=1,
        )
        next_page = self.catalog.search_similar_textures(
            query, game_serial="SLUS 12345", image_role="replacement", limit=1, offset=1,
        )
        originals = self.catalog.search_similar_textures(
            query, image_role="original",
        )

        self.assertEqual(first["total"], 1)
        self.assertEqual(first["results"][0]["texture_id"], "target-0")
        self.assertEqual(next_page["results"], [])
        self.assertEqual(originals["total"], 1)
        self.assertEqual(originals["results"][0]["texture_id"], "target-1")

    def test_search_prefers_local_version_classification_to_fingerprint_role(self):
        path = self.root / "classified-version.png"
        Image.new("RGBA", (16, 16), (80, 80, 80, 255)).save(path)
        self.add_texture(
            "classified-target", path, serial="SLUS-12345", target="classified-target",
            source_kind="replacement",
        )
        self.catalog.generate_missing_fingerprints()
        query = fingerprint_file(path)
        # Simulate a reviewed per-version classification that differs from the
        # fingerprint's original image_role evidence.
        version = next(
            item for item in self.catalog.file_versions("classified-target")
            if item["file_sha256"] == query["source_file_sha256"]
        )
        stored_role = self.catalog.connection.execute(
            "SELECT DISTINCT image_role FROM image_fingerprints WHERE file_version_id=?",
            (version["id"],),
        ).fetchone()[0]
        self.catalog.set_file_version_classification(
            "classified-target", version["id"], expected=version,
            classification="original",
        )
        self.assertEqual(
            next(
                item for item in self.catalog.file_versions("classified-target")
                if item["id"] == version["id"]
            )["classification_status"],
            "confirmed",
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT DISTINCT image_role FROM image_fingerprints WHERE file_version_id=?",
                (version["id"],),
            ).fetchone()[0],
            stored_role,
        )

        originals = self.catalog.search_similar_textures(query, image_role="original")
        replacements = self.catalog.search_similar_textures(query, image_role="replacement")

        self.assertEqual(originals["total"], 1)
        self.assertEqual(originals["results"][0]["image_role"], "original")
        self.assertEqual(replacements["total"], 0)

    def test_perceptual_and_transparency_matches_are_evidence_not_identity(self):
        reference = Image.new("RGB", (48, 48), "black")
        draw = ImageDraw.Draw(reference)
        draw.rectangle((8, 8, 23, 39), fill="white")
        draw.ellipse((26, 10, 42, 26), fill=(120, 120, 120))
        resized = reference.resize((96, 96), Image.Resampling.NEAREST)
        reference_path = self.root / "visual-reference.png"
        resized_path = self.root / "visually-similar.png"
        reference.save(reference_path)
        resized.save(resized_path)
        self.add_texture("visual-reference", reference_path)
        self.add_texture("visual-resized", resized_path)

        visual_result = self.catalog.generate_missing_fingerprints()
        visual_matches = self.catalog.search_similar_textures(
            fingerprint_file(reference_path),
            exclude_texture_id="visual-reference",
            max_hamming=14,
        )["results"]

        self.assertEqual(visual_result["fingerprinted"], 2)
        self.assertEqual([item["texture_id"] for item in visual_matches], ["visual-resized"])
        self.assertTrue(any("Perceptual image pattern distance" in evidence
                            for evidence in visual_matches[0]["evidence"]))
        self.assertEqual(visual_matches[0]["image_info"]["width"], 96)
        self.assertEqual(visual_matches[0]["image_info"]["height"], 96)
        self.assertEqual(
            visual_matches[0]["image_info"]["characteristics"]["alpha_min"], 255,
        )
        self.assertEqual(self.catalog.table_count("textures"), 2)

        alpha_a = Image.new("RGBA", (16, 16), (230, 20, 20, 255))
        alpha_b = Image.new("RGBA", (16, 16), (20, 20, 230, 255))
        for image in (alpha_a, alpha_b):
            ImageDraw.Draw(image).rectangle((4, 4, 11, 11), fill=(0, 0, 0, 0))
        alpha_reference = self.root / "alpha-reference.png"
        alpha_match = self.root / "alpha-match.png"
        alpha_a.save(alpha_reference)
        alpha_b.save(alpha_match)
        self.add_texture("alpha-reference", alpha_reference)
        self.add_texture("alpha-match", alpha_match)
        self.catalog.generate_missing_fingerprints()
        alpha_query = [
            item for item in fingerprint_file(alpha_reference)["fingerprints"]
            if item["algorithm"] in ("alpha_sha256", "alpha_phash64")
        ]
        alpha_matches = self.catalog.search_similar_textures(
            alpha_query,
            exclude_texture_id="alpha-reference",
            max_hamming=0,
        )["results"]
        self.assertTrue(any(item["texture_id"] == "alpha-match" for item in alpha_matches))
        alpha_info = next(
            item["image_info"] for item in alpha_matches
            if item["texture_id"] == "alpha-match"
        )
        self.assertEqual(alpha_info["characteristics"]["alpha_min"], 0)
        self.assertTrue(any("Transparency pattern distance 0/64" in evidence
                            for item in alpha_matches if item["texture_id"] == "alpha-match"
                            for evidence in item["evidence"]))

    def test_changed_local_image_creates_a_new_version_and_keeps_old_evidence(self):
        path = self.root / "change.png"
        Image.new("RGBA", (16, 16), (10, 20, 30, 255)).save(path)
        self.add_texture("changing", path)
        original_query = fingerprint_file(path)
        self.catalog.generate_missing_fingerprints()

        Image.new("RGBA", (16, 16), (200, 30, 40, 255)).save(path)
        changed_query = fingerprint_file(path)
        result = self.catalog.generate_missing_fingerprints()

        versions = self.catalog.file_versions("changing")
        self.assertEqual(result["fingerprinted"], 1)
        self.assertEqual(len(versions), 3)
        self.assertEqual(sum(item["available"] for item in versions), 1)
        old_match = self.catalog.search_similar_textures(
            original_query, exclude_texture_id="not-the-source",
        )["results"]
        new_match = self.catalog.search_similar_textures(changed_query)["results"]
        self.assertFalse(old_match[0]["local_image_available"])
        self.assertTrue(new_match[0]["local_image_available"])

    def test_cancel_keeps_completed_batches_and_reports_cancellation(self):
        for index in range(2):
            path = self.root / f"cancel-{index}.png"
            Image.new("RGB", (8, 8), (index * 40, 50, 60)).save(path)
            self.add_texture(f"cancel-{index}", path)
        cancellation = threading.Event()

        def cancel_after_one(processed, _fingerprinted, _skipped):
            if processed == 1:
                cancellation.set()

        result = self.catalog.generate_missing_fingerprints(
            progress=cancel_after_one, cancel_check=cancellation,
        )
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["fingerprinted"], 1)
        stored = self.catalog.connection.execute(
            """SELECT COUNT(DISTINCT texture_id) FROM image_fingerprints
               WHERE algorithm_version=1"""
        ).fetchone()[0]
        self.assertEqual(stored, 1)

    def test_corrupt_local_images_are_skipped_without_affecting_other_records(self):
        invalid = self.root / "broken.png"
        valid = self.root / "valid.png"
        invalid.write_bytes(b"broken")
        Image.new("RGB", (8, 8), "blue").save(valid)
        self.add_texture("broken", invalid)
        self.add_texture("valid", valid)

        result = self.catalog.generate_missing_fingerprints()

        self.assertEqual(result["fingerprinted"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["errors"][0]["texture_id"], "broken")
        self.assertEqual(len(self.catalog.image_fingerprints("valid")), 6)

    def test_unstable_file_is_skipped_and_can_be_retried(self):
        path = self.root / "changing.png"
        Image.new("RGB", (16, 16), "blue").save(path)
        self.add_texture("changing", path)
        actual = path.stat()
        changed = SimpleNamespace(**{
            name: getattr(actual, name) for name in (
                "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
            )
        })
        changed.st_ctime_ns += 1
        with mock.patch("image_fingerprints.os.fstat", side_effect=[actual, changed]):
            result = self.catalog.generate_missing_fingerprints()
        self.assertEqual(result["skipped"], 1)
        self.assertIn("changed", result["errors"][0]["error"])
        self.assertEqual(self.catalog.image_fingerprints("changing"), [])

        result = self.catalog.generate_missing_fingerprints()
        self.assertEqual(result["fingerprinted"], 1)
        self.assertEqual(len(self.catalog.image_fingerprints("changing")), 6)

    def test_portable_round_trip_keeps_fingerprints_but_omits_local_paths(self):
        path = self.root / "portable.png"
        image = Image.new("RGBA", (12, 12), (35, 60, 90, 200))
        draw = ImageDraw.Draw(image)
        draw.rectangle((2, 2, 5, 9), fill=(220, 40, 70, 200))
        draw.rectangle((6, 2, 9, 9), fill=(40, 190, 80, 200))
        image.save(path)
        self.add_texture("portable", path)
        category_id = self.catalog.add_category("Example")
        self.catalog.set_texture_category(
            "portable", category_id, confirmation_status="confirmed",
        )
        self.catalog.generate_missing_fingerprints()
        manifest_path = self.root / "portable.ps2tdb.json"
        self.catalog.export_manifest(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        recipient_path = self.root / "recipient.ps2tdb"
        with SQLiteCatalog(recipient_path) as recipient:
            recipient.import_manifest(manifest_path)
            self.assertEqual(recipient.import_manifest(manifest_path), 0)
            record = recipient.get_texture("portable")
            self.assertEqual(len(record["fingerprints"]), 6)
            self.assertEqual(record["path"], "")
            release_id = record["game_id"]
            examples = recipient.get_confirmed_image_content_examples(release_id)
            self.assertEqual(len(examples), 1)
            self.assertNotIn(
                "normalized_rgb_16", examples[0]["fingerprint"]["characteristics"],
            )
            suggestions = suggest_image_content(
                fingerprint_file(path), confirmed_examples=examples,
                release_id=release_id,
            )
            self.assertEqual(suggestions[0]["category_id"], category_id)
            self.assertEqual(
                recipient.search_similar_textures(
                    fingerprint_file(path),
                )["total"],
                1,
            )
            match = recipient.search_similar_textures(
                fingerprint_file(path),
            )["results"][0]
            self.assertFalse(match["local_image_available"])
            self.assertEqual(match["image_info"]["width"], 12)
            self.assertEqual(match["image_info"]["height"], 12)
            self.assertEqual(match["image_info"]["characteristics"]["alpha_min"], 200)
            self.assertEqual(
                match["image_info"]["characteristics"]["color_histogram_16"],
                fingerprint_file(path)["characteristics"]["color_histogram_16"],
            )
            self.assertNotIn(
                "normalized_rgb_16", match["image_info"]["characteristics"],
            )
        exported = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn(str(path), exported)
        with SQLiteCatalog(recipient_path) as reopened:
            reopened_record = reopened.get_texture("portable")
            self.assertEqual(reopened_record["path"], "")
            reopened_match = reopened.search_similar_textures(
                fingerprint_file(path),
            )["results"][0]
            self.assertEqual(
                reopened_match["image_info"]["characteristics"]["color_histogram_16"],
                fingerprint_file(path)["characteristics"]["color_histogram_16"],
            )
            self.assertNotIn(
                "normalized_rgb_16",
                reopened_match["image_info"]["characteristics"],
            )
            self.assertEqual(len(reopened_record["fingerprints"]), 6)

    def test_similarity_does_not_use_uniform_opaque_alpha_as_evidence(self):
        reference = Image.new("RGBA", (32, 32), (0, 0, 0, 255))
        ImageDraw.Draw(reference).rectangle((3, 5, 13, 26), fill=(255, 255, 255, 255))
        unrelated = Image.new("RGBA", (32, 32), (255, 255, 255, 255))
        ImageDraw.Draw(unrelated).ellipse((4, 4, 27, 27), fill=(0, 0, 0, 255))
        reference_path = self.root / "opaque-reference.png"
        unrelated_path = self.root / "opaque-unrelated.png"
        reference.save(reference_path)
        unrelated.save(unrelated_path)
        self.add_texture("opaque-reference", reference_path)
        self.add_texture("opaque-unrelated", unrelated_path)
        self.catalog.generate_missing_fingerprints()

        matches = self.catalog.search_similar_textures(
            fingerprint_file(reference_path), exclude_texture_id="opaque-reference",
            max_hamming=0,
        )["results"]

        self.assertFalse(any(item["texture_id"] == "opaque-unrelated" for item in matches))

    def test_similarity_keeps_sparse_alpha_perceptual_evidence(self):
        for name, color, dense in (
            ("sparse-a", "red", False), ("sparse-b", "blue", False),
            ("dense-a", "green", True), ("dense-b", "yellow", True),
        ):
            image = Image.new("RGBA", (64, 64), color)
            if dense:
                ImageDraw.Draw(image).rectangle((0, 0, 15, 15), fill=(0, 0, 0, 0))
            else:
                image.putpixel((0, 0), (0, 0, 0, 0))
            path = self.root / f"{name}.png"
            image.save(path)
            self.add_texture(name, path)
        self.catalog.generate_missing_fingerprints()

        def evidence(reference, candidate):
            results = self.catalog.search_similar_textures(
                fingerprint_file(self.root / f"{reference}.png"),
                exclude_texture_id=reference, max_hamming=64,
            )["results"]
            return next(item["evidence"] for item in results if item["texture_id"] == candidate)

        sparse = evidence("sparse-a", "sparse-b")
        self.assertIn("Exact alpha channel", sparse)
        self.assertTrue(any(item.startswith("Transparency pattern") for item in sparse))
        self.assertTrue(any(item.startswith("Transparency pattern")
                            for item in evidence("dense-a", "dense-b")))

    def test_unknown_linked_version_classification_is_authoritative(self):
        path = self.root / "unknown-version-role.png"
        Image.new("RGBA", (16, 16), (80, 80, 80, 255)).save(path)
        self.add_texture("unknown-role", path, source_kind="replacement")
        self.catalog.generate_missing_fingerprints()
        source_hash = fingerprint_file(path)["source_file_sha256"]
        version = next(
            item for item in self.catalog.file_versions("unknown-role")
            if item["file_sha256"] == source_hash
        )
        self.catalog.set_file_version_classification(
            "unknown-role", version["id"], expected=version, classification="unknown",
        )

        query = fingerprint_file(path)
        any_role = self.catalog.search_similar_textures(query)
        originals = self.catalog.search_similar_textures(query, image_role="original")
        replacements = self.catalog.search_similar_textures(query, image_role="replacement")

        self.assertEqual(any_role["total"], 1)
        self.assertEqual(any_role["results"][0]["image_role"], "unknown")
        self.assertEqual(originals["total"], 0)
        self.assertEqual(replacements["total"], 0)
