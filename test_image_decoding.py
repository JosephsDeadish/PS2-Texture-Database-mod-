import io
import unittest

from PIL import Image

from image_decoding import decode_image_bytes, inspection_mode_image


class SharedImageDecoderTests(unittest.TestCase):
    def setUp(self):
        self.source = Image.new("RGBA", (2, 1))
        self.source.putdata(((10, 20, 30, 40), (100, 110, 120, 255)))
        output = io.BytesIO()
        self.source.save(output, format="PNG")
        self.encoded = output.getvalue()

    def tearDown(self):
        self.source.close()

    def test_channel_views_preserve_rgb_and_extract_expected_components(self):
        decoded, metadata = decode_image_bytes(self.encoded)
        try:
            self.assertEqual(metadata["width"], 2)
            self.assertEqual(metadata["height"], 1)
            self.assertEqual(metadata["transparent_pixels"], 1)
            self.assertTrue(metadata["has_alpha"])
            views = {}
            try:
                for mode in ("RGBA", "RGB", "Alpha", "Red", "Green", "Blue"):
                    views[mode] = inspection_mode_image(decoded, mode)
                self.assertEqual(views["RGBA"].getpixel((0, 0)), (10, 20, 30, 40))
                self.assertEqual(views["RGB"].getpixel((0, 0)), (10, 20, 30, 255))
                self.assertEqual(views["Alpha"].getpixel((0, 0)), (40, 40, 40, 255))
                self.assertEqual(views["Red"].getpixel((0, 0)), (10, 10, 10, 255))
                self.assertEqual(views["Green"].getpixel((0, 0)), (20, 20, 20, 255))
                self.assertEqual(views["Blue"].getpixel((0, 0)), (30, 30, 30, 255))
                self.assertEqual(decoded.getpixel((0, 0)), (10, 20, 30, 40))
            finally:
                for view in views.values():
                    view.close()
        finally:
            decoded.close()

    def test_image_read_limit_is_enforced(self):
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            decode_image_bytes(b"x" * (8 * 1024 * 1024 + 1))


if __name__ == "__main__":
    unittest.main()
