import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from pcsx2_covers import (
    DEFAULT_2D_SOURCE,
    DEFAULT_3D_SOURCE,
    assign_cover,
    cover_match_diagnostics,
    covers_directory_for_config,
    discover_installations,
    download_cover,
    find_cover,
    render_download_url,
    textures_directory_for_config,
    validate_cover_bytes,
)


def png_bytes() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (32, 48), "navy").save(output, format="PNG")
    return output.getvalue()


class MockResponse:
    def __init__(self, data: bytes, url: str) -> None:
        self.data = io.BytesIO(data)
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, size: int = -1) -> bytes:
        return self.data.read(size)

    def geturl(self) -> str:
        return self.url


class Pcsx2CoverTests(unittest.TestCase):
    def test_reads_relative_and_absolute_cover_directory_overrides(self):
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "data"
            ini_dir = data_root / "inis"
            ini_dir.mkdir(parents=True)
            config = ini_dir / "PCSX2.ini"
            config.write_text("[Folders]\nCovers = artwork\n", encoding="utf-8")
            self.assertEqual(
                covers_directory_for_config(config), (data_root / "artwork").resolve(),
            )

            absolute = Path(temporary) / "custom covers"
            config.write_text(f"[Folders]\nCovers = {absolute}\n", encoding="utf-8")
            self.assertEqual(covers_directory_for_config(config), absolute.resolve())

    def test_detects_multiple_portable_config_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = [Path(temporary) / "portable-a", Path(temporary) / "portable-b"]
            for root in roots:
                config = root / "inis" / "PCSX2.ini"
                config.parent.mkdir(parents=True)
                config.write_text("[Folders]\nCovers = covers\n", encoding="utf-8")
            installations = discover_installations(roots)
            self.assertEqual(
                {Path(item.config_path).resolve() for item in installations},
                {(root / "inis" / "PCSX2.ini").resolve() for root in roots},
            )

    def test_detects_effective_texture_and_cover_paths_without_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "portable"
            config = root / "inis" / "PCSX2.ini"
            config.parent.mkdir(parents=True)
            absolute = Path(temporary) / "custom covers"
            contents = f"[Folders]\nTextures = ../custom textures\nCovers = {absolute}\n"
            config.write_text(contents, encoding="utf-8-sig")
            with patch("pcsx2_covers._config_candidates", return_value=[]):
                installations = discover_installations([root, config])
            self.assertEqual(len(installations), 1)
            item = installations[0]
            self.assertEqual(item.data_root, root.resolve())
            self.assertEqual(item.textures_directory, (root / "../custom textures").resolve())
            self.assertEqual(item.covers_directory, absolute.resolve())
            self.assertEqual(item.config_error, "")
            self.assertEqual(textures_directory_for_config(config), item.textures_directory)
            self.assertEqual(config.read_text(encoding="utf-8-sig"), contents)
            self.assertFalse(item.textures_directory.exists())
            self.assertFalse(item.covers_directory.exists())

    def test_direct_config_and_defaults_use_its_parent_as_data_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "portable"
            root.mkdir()
            config = root / "PCSX2.ini"
            config.write_text("[Folders]\nTextures = \n", encoding="utf-8")
            with patch("pcsx2_covers._config_candidates", return_value=[]):
                item, = discover_installations([config])
            self.assertEqual(item.data_root, root.resolve())
            self.assertEqual(item.textures_directory, root / "textures")
            self.assertEqual(item.covers_directory, root / "covers")

    def test_unreadable_config_exposes_fallback_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "inis" / "PCSX2.ini"
            config.parent.mkdir()
            config.write_text("[Folders\nTextures = custom\n", encoding="utf-8")
            with patch("pcsx2_covers._config_candidates", return_value=[]):
                item, = discover_installations([root])
            self.assertTrue(item.config_error)
            self.assertEqual(item.textures_directory, root / "textures")
            self.assertEqual(item.covers_directory, root / "covers")

    def test_detects_redirected_documents_onedrive_and_custom_windows_profiles(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            profile = base / "Custom Profile"
            redirected_documents = profile / "Company Documents"
            onedrive_documents = profile / "OneDrive - Example" / "Documents"
            custom_profile_documents = profile / "Documents"
            documents_roots = (
                redirected_documents,
                onedrive_documents,
                custom_profile_documents,
            )
            for documents in documents_roots:
                config = documents / "PCSX2" / "inis" / "PCSX2.ini"
                config.parent.mkdir(parents=True)
                config.write_text("[Folders]\nCovers = covers\n", encoding="utf-8")

            with (
                patch("pcsx2_covers.Path", type(base)),
                patch("pcsx2_covers.os.name", "nt"),
                patch.dict(
                    "pcsx2_covers.os.environ",
                    {
                        "USERPROFILE": str(profile),
                        "OneDriveCommercial": "%USERPROFILE%/OneDrive - Example",
                    },
                    clear=True,
                ),
                patch("pcsx2_covers.Path.home", return_value=base / "Default Profile"),
                patch(
                    "pcsx2_covers._windows_documents_registry_paths",
                    return_value=("%USERPROFILE%/Company Documents",),
                ),
            ):
                installations = discover_installations()

            discovered_configs = {item.config_path for item in installations}
            self.assertTrue(all(
                (documents / "PCSX2" / "inis" / "PCSX2.ini").resolve()
                in discovered_configs
                for documents in documents_roots
            ))

    def test_recognizes_serial_format_variants_and_keeps_releases_distinct(self):
        with tempfile.TemporaryDirectory() as temporary:
            covers = Path(temporary)
            cover = covers / "SLUS_213.06.jpg"
            cover.write_bytes(png_bytes())
            self.assertEqual(find_cover(covers, "Example", "SLUS-21306"), cover)
            self.assertIsNone(find_cover(covers, "Example", "SLES-21306"))

    def test_crc_suffix_matches_supported_serial_spellings(self):
        for filename in (
            "SLUS_213.06_AB12CD34.png",
            "SLUS_213_06_AB12CD34.png",
            "SLUS-213.06_ab12cd34.png",
        ):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as temporary:
                covers = Path(temporary)
                cover = covers / filename
                cover.write_bytes(png_bytes())
                self.assertEqual(
                    find_cover(covers, "Example", "SLUS_213.06", "0xab12cd34"),
                    cover,
                )

    def test_exact_crc_is_preferred_over_serial_for_any_extension_and_case(self):
        with tempfile.TemporaryDirectory() as temporary:
            covers = Path(temporary)
            serial_cover = covers / "SCES-50003.jpg"
            exact = covers / "sCeS-50003_7a51F86e.PNG"
            serial_cover.write_bytes(png_bytes())
            exact.write_bytes(png_bytes())
            self.assertEqual(
                find_cover(covers, "Example", "sces_500.03", "7A51F86E"), exact,
            )
            self.assertEqual(
                find_cover(covers, "Example", "SCES-50003", "7A51F86F"),
                serial_cover,
            )
            self.assertIsNone(find_cover(covers, "", "SCES-50004", "7A51F86E"))

    def test_cover_index_refreshes_after_artwork_is_added_or_removed(self):
        with tempfile.TemporaryDirectory() as temporary:
            covers = Path(temporary)
            serial_cover = covers / "SCES-50003.jpg"
            serial_cover.write_bytes(png_bytes())
            self.assertEqual(find_cover(covers, "", "SCES-50003", "7A51F86E"), serial_cover)
            exact = covers / "sces-50003_7a51f86e.webp"
            exact.write_bytes(png_bytes())
            self.assertEqual(find_cover(covers, "", "SCES-50003", "7A51F86E"), exact)
            exact.unlink()
            self.assertEqual(find_cover(covers, "", "SCES-50003", "7A51F86E"), serial_cover)

    def test_case_insensitive_serial_crc_lookup_supports_actual_image_formats(self):
        for extension, image_format in (
            ("PNG", "PNG"), ("JPG", "JPEG"), ("JPEG", "JPEG"), ("WebP", "WEBP"),
        ):
            with self.subTest(extension=extension), tempfile.TemporaryDirectory() as temporary:
                cover = Path(temporary) / f"sces-50003_7a51f86e.{extension}"
                with Image.new("RGB", (16, 24), "navy") as image:
                    image.save(cover, format=image_format)
                self.assertEqual(
                    find_cover(temporary, "Example", "SCES_500.03", "7A51F86E"),
                    cover,
                )

    def test_diagnostics_identify_release_matches_and_unmatched_filenames(self):
        with tempfile.TemporaryDirectory() as temporary:
            covers = Path(temporary)
            (covers / "sces-50003_7a51f86e.PNG").write_bytes(png_bytes())
            (covers / "SCES-50003_12345678.png").write_bytes(png_bytes())
            detail = cover_match_diagnostics(covers, "Example", "sces_500.03", "7a51f86e")
            self.assertIn("Release serial: SCES-50003", detail)
            self.assertIn("Release CRC: 7A51F86E", detail)
            self.assertIn("Matched exact serial and CRC: sces-50003_7a51f86e.PNG", detail)
            self.assertIn("SCES-50003_12345678.png", detail)
            missing = cover_match_diagnostics(covers / "missing", "", "", "")
            self.assertIn("Directory unavailable or unreadable", missing)

    def test_pcxs2_lookup_extensions_precede_filename_specificity(self):
        with tempfile.TemporaryDirectory() as temporary:
            covers = Path(temporary)
            serial_cover = covers / "SLUS-21306.jpg"
            title_cover = covers / "Example.png"
            serial_cover.write_bytes(png_bytes())
            title_cover.write_bytes(png_bytes())
            self.assertEqual(
                find_cover(covers, "Example", "SLUS-21306"),
                serial_cover,
            )

    def test_corrupt_candidate_does_not_hide_a_valid_cover_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            covers = Path(temporary)
            (covers / "SLUS-21306.jpg").write_bytes(b"corrupt")
            valid = covers / "Example.jpg"
            valid.write_bytes(png_bytes())
            self.assertEqual(find_cover(covers, "Example", "SLUS-21306"), valid)

    def test_assign_cover_preserves_normalized_extension_and_optional_crc(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.PNG"
            source.write_bytes(png_bytes())
            covers = root / "covers"
            assigned = assign_cover(covers, "SLUS_213.06", source, crc="0xab12cd34")
            self.assertEqual(assigned.name, "SLUS-21306_AB12CD34.png")
            self.assertEqual(assigned.read_bytes(), source.read_bytes())
            self.assertEqual(find_cover(covers, "", "SLUS-21306", "AB12CD34"), assigned)
            self.assertIsNone(find_cover(covers, "", "SLUS-21306", "AB12CD35"))
            self.assertIsNone(find_cover(covers, "", "SLES-21306", "AB12CD34"))
            with self.assertRaises(FileExistsError):
                assign_cover(covers, "SLUS-21306", source, crc="AB12CD34")
            self.assertEqual(assigned.read_bytes(), png_bytes())

    def test_assign_cover_supported_source_extensions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, (extension, image_format) in enumerate((
                (".JPG", "JPEG"), (".jpeg", "JPEG"), (".png", "PNG"),
                (".webp", "WEBP"),
            )):
                with self.subTest(extension=extension):
                    source = root / ("source" + extension)
                    Image.new("RGB", (4, 4), "navy").save(source, format=image_format)
                    assigned = assign_cover(root / str(index), "SLUS-21306", source)
                    self.assertEqual(assigned.name, "SLUS-21306" + extension.lower())
                    self.assertEqual(assigned.read_bytes(), source.read_bytes())

    def test_assign_cover_rejects_invalid_serial_extension_and_mismatched_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.png"
            source.write_bytes(png_bytes())
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "not-a-serial", source)
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", root / "missing.png")
            wrong_extension = root / "source.jpg"
            wrong_extension.write_bytes(png_bytes())
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", wrong_extension)
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", source, crc="bad")
            unsupported = root / "source.gif"
            unsupported.write_bytes(png_bytes())
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", unsupported)
            source.write_bytes(b"not an image")
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", source)
            source.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", source)
            Image.new("RGB", (2001, 2000)).save(source)
            with self.assertRaises(ValueError):
                assign_cover(root / "covers", "SLUS-21306", source)
            self.assertFalse((root / "covers").exists())

    def test_assign_cover_conflict_at_publication_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.png"
            source.write_bytes(png_bytes())
            destination = root / "covers" / "SLUS-21306.png"

            def race(_temporary, target):
                Path(target).write_bytes(b"existing")
                raise FileExistsError(target)

            with patch("pcsx2_covers.os.link", side_effect=race):
                with self.assertRaises(FileExistsError):
                    assign_cover(root / "covers", "SLUS-21306", source)
            self.assertEqual(destination.read_bytes(), b"existing")
            self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_default_provider_urls_use_normalized_serial_and_known_collections(self):
        self.assertEqual(
            render_download_url(DEFAULT_2D_SOURCE, "SLUS_213.06"),
            "https://raw.githubusercontent.com/xlenore/ps2-covers/main/"
            "covers/default/SLUS-21306.jpg",
        )
        self.assertIn("/covers/3d/", DEFAULT_3D_SOURCE)
        with self.assertRaises(ValueError):
            render_download_url("http://example.test/${serial}.jpg", "SLUS-21306")

    def test_download_validates_and_publishes_without_overwriting(self):
        with tempfile.TemporaryDirectory() as temporary:
            cover_dir = Path(temporary)
            body = png_bytes()
            with patch(
                "pcsx2_covers.urllib.request.urlopen",
                return_value=MockResponse(
                    body, "https://example.test/SLUS-21306.png",
                ),
            ):
                destination = download_cover(
                    cover_dir, "SLUS-21306",
                    source_template="https://example.test/${serial}.png",
                    extension=".png",
                )
            self.assertEqual(destination.read_bytes(), body)
            with patch(
                "pcsx2_covers.urllib.request.urlopen",
                side_effect=AssertionError("existing artwork must not be fetched over"),
            ):
                with self.assertRaises(FileExistsError):
                    download_cover(
                        cover_dir, "SLUS-21306",
                        source_template="https://example.test/${serial}.png",
                        extension=".png",
                    )

    def test_invalid_images_are_rejected_without_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                validate_cover_bytes(b"not an image")
            with patch(
                "pcsx2_covers.urllib.request.urlopen",
                return_value=MockResponse(
                    b"not an image", "https://example.test/SLUS-21306.jpg",
                ),
            ):
                with self.assertRaises(ValueError):
                    download_cover(
                        temporary, "SLUS-21306",
                        source_template="https://example.test/${serial}.jpg",
                    )
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_cancelled_download_never_starts_a_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            cancellation = threading.Event()
            cancellation.set()
            destination = Path(temporary) / "not-created"
            with patch(
                "pcsx2_covers.urllib.request.urlopen",
                side_effect=AssertionError("cancelled requests must not start"),
            ):
                with self.assertRaises(InterruptedError):
                    download_cover(
                        destination, "SLUS-21306",
                        cancel_event=cancellation,
                    )
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
