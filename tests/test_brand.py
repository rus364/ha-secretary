"""Offline checks for Secretary's local Home Assistant brand assets."""

import struct
import unittest
import zlib
from pathlib import Path

BRAND = Path(__file__).resolve().parents[1] / "custom_components" / "secretary" / "brand"


def unfilter_row(method, data, previous):
    """Reverse the PNG filter for one row of four-byte RGBA pixels."""
    if method == 0:
        return data

    row = bytearray(data)
    for i, value in enumerate(data):
        left = row[i - 4] if i >= 4 else 0
        above = previous[i]
        if method == 1:
            predictor = left
        elif method == 2:
            predictor = above
        elif method == 3:
            predictor = (left + above) // 2
        elif method == 4:
            diagonal = previous[i - 4] if i >= 4 else 0
            estimate = left + above - diagonal
            # Paeth breaks ties in this order.
            predictor = min((left, above, diagonal), key=lambda v: abs(estimate - v))
        else:
            raise AssertionError(f"Unknown PNG filter {method}")
        row[i] = (value + predictor) & 0xFF
    return row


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
        raw = self.read_scanlines(path.read_bytes(), size)
        width, height = size
        stride = 1 + width * 4  # Filter byte followed by RGBA pixels.
        self.assertEqual(len(raw), height * stride)
        previous = bytes(stride - 1)
        alpha = bytearray()
        for start in range(0, len(raw), stride):
            row = unfilter_row(raw[start], raw[start + 1 : start + stride], previous)
            alpha.extend(row[3::4])
            previous = row

        self.assertEqual((min(alpha), max(alpha)), (0, 255))
        for x in (0, width - 1):
            for y in (0, height - 1):
                self.assertEqual(alpha[y * width + x], 0, (x, y))

    def read_scanlines(self, png, size):
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        offset = 8
        compressed = bytearray()
        while True:
            self.assertGreaterEqual(len(png) - offset, 12, "Missing or truncated chunk")
            length, kind = struct.unpack_from(">I4s", png, offset)
            end = offset + 8 + length
            self.assertLessEqual(end + 4, len(png), f"Truncated {kind!r}")
            data = png[offset + 8 : end]
            (crc,) = struct.unpack_from(">I", png, end)
            self.assertEqual(zlib.crc32(kind + data) & 0xFFFFFFFF, crc, kind)

            if offset == 8:
                self.assertEqual(kind, b"IHDR")
                self.assertEqual(length, 13)
                header = struct.unpack(">IIBBBBB", data)
                self.assertEqual(header, (*size, 8, 6, 0, 0, 0))
            elif kind == b"IDAT":
                compressed.extend(data)
            elif kind == b"IEND":
                self.assertEqual(length, 0)
                self.assertEqual(end + 4, len(png), "Data after IEND")
                break
            else:
                self.assertNotEqual(kind, b"IHDR", "Duplicate IHDR")
            offset = end + 4

        self.assertTrue(compressed, "Missing IDAT data")
        return zlib.decompress(compressed)
