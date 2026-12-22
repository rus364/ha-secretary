"""Offline checks for Secretary's local Home Assistant brand assets (requires Pillow)."""

import unittest
from pathlib import Path

from PIL import Image

BRAND = Path(__file__).resolve().parents[1] / "custom_components" / "secretary" / "brand"


class BrandTest(unittest.TestCase):
    def test_brand_images(self):
        for name, width, height in (("icon", 256, 256), ("logo", 512, 160)):
            for theme in ("", "dark_"):
                for suffix, scale in (("", 1), ("@2x", 2)):
                    path = BRAND / f"{theme}{name}{suffix}.png"
                    with self.subTest(asset=path.name):
                        self.check_image(path, (width * scale, height * scale))

    def check_image(self, path, size):
        self.assertTrue(path.is_file(), f"Missing {path.name}")
        with Image.open(path) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, size)
            self.assertEqual(image.mode, "RGBA")
            alpha = image.getchannel("A")
            self.assertEqual(alpha.getextrema(), (0, 255))
            for x in (0, image.width - 1):
                for y in (0, image.height - 1):
                    self.assertEqual(alpha.getpixel((x, y)), 0)
