"""Offline checks. The public .53 reference is optional; no device is accessed."""

import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from firmware_lab import bitmap_lab as lab


REFERENCE = Path(__file__).resolve().parents[1] / "output/research/firmware/reference-1.0.11.53-platform_tester.bin"


def read_png(data):
    """Independent decoder for this tool's unfiltered RGB output."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError("Invalid PNG signature")
    offset, compressed, header = 8, b"", None
    while offset < len(data):
        size = struct.unpack_from(">I", data, offset)[0]
        tag = data[offset + 4:offset + 8]
        payload = data[offset + 8:offset + 8 + size]
        crc = struct.unpack_from(">I", data, offset + 8 + size)[0]
        if crc != zlib.crc32(tag + payload):
            raise AssertionError("Invalid PNG chunk CRC")
        if tag == b"IHDR":
            header = struct.unpack(">IIBBBBB", payload)
        elif tag == b"IDAT":
            compressed += payload
        offset += 12 + size
    width, height, depth, color, compression, filtering, interlace = header
    if (depth, color, compression, filtering, interlace) != (8, 2, 0, 0, 0):
        raise AssertionError("Unexpected PNG format")
    raw = zlib.decompress(compressed)
    stride = width * 3 + 1
    if len(raw) != stride * height:
        raise AssertionError("Incorrect decompressed size")
    rows = []
    for y in range(height):
        row = raw[y * stride:(y + 1) * stride]
        if row[0] != 0:
            raise AssertionError("Unexpected row filter")
        rows.append(row[1:])
    return width, height, rows


class PixelTests(unittest.TestCase):
    def test_idx4_nibble_order_and_validation(self):
        plane = bytes([0x1F, 0x80]) + bytes(lab.PIXEL_BYTES - 2)
        self.assertEqual(lab.unpack_pixels(plane)[:4], [1, 15, 8, 0])
        self.assertEqual(lab.pack_pixels(lab.unpack_pixels(plane)), plane)
        for invalid in (plane[:-1], plane + b"\0"):
            with self.assertRaises(ValueError):
                lab.unpack_pixels(invalid)
        for invalid in ([0] * (lab.WIDTH * lab.HEIGHT - 1),
                        [16] + [0] * (lab.WIDTH * lab.HEIGHT - 1)):
            with self.assertRaises(ValueError):
                lab.pack_pixels(invalid)

    def test_png_pixels_alpha_and_scale(self):
        pixels = [0] * (lab.WIDTH * lab.HEIGHT)
        pixels[:4] = [0, 1, 8, 15]
        width, height, rows = read_png(lab.png_bytes(pixels, lab.PALETTE_BYTES))
        self.assertEqual((width, height), (144, 36))
        self.assertEqual(rows[0][:12], bytes([0, 0, 0, 0, 16, 0, 0, 127, 0, 0, 255, 0]))
        width, height, rows = read_png(lab.png_bytes(pixels, lab.PALETTE_BYTES, 8))
        self.assertEqual((width, height), (1152, 288))
        self.assertEqual(rows[0][:24], bytes(24))
        self.assertEqual(rows[0][24:48], bytes([0, 16, 0]) * 8)
        self.assertEqual(rows[0], rows[7])
        with self.assertRaises(ValueError):
            lab.png_bytes(pixels[:-1], lab.PALETTE_BYTES)
        with self.assertRaises(ValueError):
            lab.png_bytes(pixels, lab.PALETTE_BYTES[:-1])

    def test_evidence_files_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.bin"
            lab.save_new(path, b"original")
            with self.assertRaises(FileExistsError):
                lab.save_new(path, b"replacement")
            self.assertEqual(path.read_bytes(), b"original")


@unittest.skipUnless(REFERENCE.is_file(), "Download the pinned public .53 reference first; see README.")
class ReferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = REFERENCE.read_bytes()

    def test_exact_reference_and_descriptor(self):
        descriptor = lab.validate_reference(self.image)
        self.assertEqual((descriptor["cf"], descriptor["width"], descriptor["height"]), (9, 144, 36))
        self.assertEqual(descriptor["pixel_offset"], 0x4134D0)
        self.assertEqual(self.image[0x413490:0x4134D0], lab.PALETTE_BYTES)

    def test_wrong_version_size_and_tampering_rejected(self):
        for invalid in (self.image[:-1], self.image + b"\0",
                        self.image[:100] + bytes([self.image[100] ^ 1]) + self.image[101:]):
            with self.assertRaisesRegex(ValueError, "size/SHA-256"):
                lab.patch_analysis(invalid)

    def test_replacement_stays_inside_pixel_plane(self):
        replacement = bytes([0xF0]) * lab.PIXEL_BYTES
        patched, verification = lab.patch_analysis(self.image, replacement)
        self.assertEqual(len(patched), len(self.image))
        self.assertEqual(patched[:lab.PIXEL_OFFSET], self.image[:lab.PIXEL_OFFSET])
        self.assertEqual(patched[lab.PIXEL_END:], self.image[lab.PIXEL_END:])
        self.assertEqual(patched[lab.PIXEL_OFFSET:lab.PIXEL_END], replacement)
        self.assertEqual(verification["outside_pixel_changes"], 0)
        self.assertGreater(verification["changed_bytes"], 0)
        # A modified analysis image is rejected as future input, including a second patch.
        with self.assertRaisesRegex(ValueError, "size/SHA-256"):
            lab.patch_analysis(patched)
        with self.assertRaises(ValueError):
            lab.patch_analysis(self.image, replacement[:-1])


if __name__ == "__main__":
    unittest.main()
