"""Offline .53 reference-image bitmap experiment. No device or OTA operations.

Output .analysis.bin files deliberately retain stale firmware checksums and are
NOT installable firmware. Only this exact public reference image is accepted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import zlib
from pathlib import Path


REFERENCE_SHA256 = "1bde4643cfc0d25dcf6b738adecdf941995332c55e19ff038600a5a5f9abfd61"
REFERENCE_SIZE = 7_042_632
BUILD = b"Flyme XR 1.0.11.53.20241126_Air_intl_FR"
BUILD_OFFSETS = (0x40BF4, 0x15B085, 0x6B7422)
DESCRIPTOR_OFFSET = 0x413450
DESCRIPTOR_BYTES = bytes.fromhex("09408204600a000040b13e3c")
DATA_DELTA = 0x3BFD7CB0
DATA_OFFSET = 0x413490
PALETTE_BYTES = bytes.fromhex(
    "0000000000ff001000ff002000ff003000ff004000ff005000ff006000fe0070"
    "00ff007f00ff008f00ff009f00ff00af00fe00bf00fe00de00fe00ef00ff00ff"
)
WIDTH, HEIGHT = 144, 36
PIXEL_OFFSET = DATA_OFFSET + 64
PIXEL_BYTES = WIDTH * HEIGHT // 2
PIXEL_END = PIXEL_OFFSET + PIXEL_BYTES
SOURCE_URL = (
    "https://raw.githubusercontent.com/BimaPDev/SmartGlasses/"
    "01a374068fba8730b4b497a82bacfda730412428/Reverse/firmware/firmware_1.0.11.53.zip"
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_reference(image: bytes) -> dict:
    if len(image) != REFERENCE_SIZE or sha256(image) != REFERENCE_SHA256:
        raise ValueError("Rejected: image is not the exact known .53 reference (size/SHA-256).")
    if image.count(BUILD) != len(BUILD_OFFSETS) or any(
        image[offset:offset + len(BUILD)] != BUILD for offset in BUILD_OFFSETS
    ):
        raise ValueError("Rejected: expected .53 build signatures differ.")
    if image[DESCRIPTOR_OFFSET:DESCRIPTOR_OFFSET + 12] != DESCRIPTOR_BYTES:
        raise ValueError("Rejected: descriptor original-byte signature differs.")
    header, size, pointer = struct.unpack_from("<III", image, DESCRIPTOR_OFFSET)
    geometry = (header & 31, (header >> 10) & 2047, (header >> 21) & 2047)
    if geometry != (9, WIDTH, HEIGHT) or size != 64 + PIXEL_BYTES:
        raise ValueError("Rejected: indexed-4 descriptor format/geometry/data size differs.")
    if pointer - DATA_DELTA != DATA_OFFSET:
        raise ValueError("Rejected: this build's data pointer does not map to expected file bytes.")
    if image[DATA_OFFSET:PIXEL_OFFSET] != PALETTE_BYTES:
        raise ValueError("Rejected: palette original-byte signature differs.")
    return {"cf": 9, "width": WIDTH, "height": HEIGHT, "data_size": size,
            "descriptor_offset": DESCRIPTOR_OFFSET, "data_pointer": pointer,
            "palette_offset": DATA_OFFSET, "pixel_offset": PIXEL_OFFSET,
            "pixel_end_exclusive": PIXEL_END, "pixel_bytes": PIXEL_BYTES}


def unpack_pixels(packed: bytes) -> list[int]:
    if len(packed) != PIXEL_BYTES:
        raise ValueError("Incorrect pixel-plane length.")
    return [n for byte in packed for n in (byte >> 4, byte & 15)]


def pack_pixels(indices: list[int]) -> bytes:
    if len(indices) != WIDTH * HEIGHT or any(not 0 <= x < 16 for x in indices):
        raise ValueError("Incorrect palette-index plane.")
    return bytes((indices[i] << 4) | indices[i + 1] for i in range(0, len(indices), 2))


def new_pattern() -> list[int]:
    """Our own border, grid and X. Does not use a system font or upstream art."""
    out = []
    for y in range(HEIGHT):
        for x in range(WIDTH):
            level = 2 if x % 12 == 0 or y % 6 == 0 else 0
            if x in (0, WIDTH - 1) or y in (0, HEIGHT - 1):
                level = 8
            if abs(x - y * (WIDTH - 1) / (HEIGHT - 1)) <= 2.2:
                level = 15
            if abs(x - (HEIGHT - 1 - y) * (WIDTH - 1) / (HEIGHT - 1)) <= 2.2:
                level = 15
            out.append(level)
    return out


def png_bytes(indices: list[int], palette: bytes, scale: int = 1) -> bytes:
    """Render original BGRA palette over black; unfiltered RGB PNG, stdlib only."""
    if scale not in (1, 8):
        raise ValueError("Preview scale must be 1 or 8.")
    pack_pixels(indices)  # Reject malformed planes before emitting a PNG header.
    if len(palette) != 64:
        raise ValueError("Expected exactly 16 BGRA palette entries.")
    pixels = []
    for index in indices:
        blue, green, red, alpha = palette[index * 4:index * 4 + 4]
        pixels.append(bytes((red * alpha // 255, green * alpha // 255, blue * alpha // 255)))
    rows = []
    for y in range(HEIGHT):
        row = b"\0" + b"".join(pixel * scale for pixel in pixels[y * WIDTH:(y + 1) * WIDTH])
        rows.extend([row] * scale)
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))
    header = struct.pack(">IIBBBBB", WIDTH * scale, HEIGHT * scale, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")


def patch_analysis(image: bytes, replacement: bytes | None = None) -> tuple[bytes, dict]:
    validate_reference(image)
    if replacement is None:
        replacement = pack_pixels(new_pattern())
    unpack_pixels(replacement)  # Exactly 2,592 bytes; every nibble is a valid index.
    patched = image[:PIXEL_OFFSET] + replacement + image[PIXEL_END:]
    if len(patched) != len(image):
        raise AssertionError("Image length changed.")
    if patched[:PIXEL_OFFSET] != image[:PIXEL_OFFSET] or patched[PIXEL_END:] != image[PIXEL_END:]:
        raise AssertionError("Unexpected change outside pixel plane.")
    changed = [i for i, (old, new) in enumerate(zip(image, patched)) if old != new]
    if not changed or min(changed) < PIXEL_OFFSET or max(changed) >= PIXEL_END:
        raise AssertionError("Invalid change bounds.")
    return patched, {"changed_bytes": len(changed), "first_changed_offset": min(changed),
                     "last_changed_offset": max(changed), "outside_pixel_changes": 0,
                     "length_unchanged": True, "output_sha256": sha256(patched)}


def save_new(path: Path, data: bytes) -> None:
    # Never overwrite a reference, previous evidence or another experiment.
    with path.open("xb") as stream:
        stream.write(data)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pixel-plane", type=Path,
                        help="Optional own 2,592-byte indexed-4 pixel plane; defaults to our X/grid.")
    parser.add_argument("--verified-reference-wordmark", choices=["MYVU"],
                        help="Enable replacement only after visually checking extracted original PNG reads MYVU.")
    args = parser.parse_args()
    if args.pixel_plane and not args.verified_reference_wordmark:
        parser.error("--pixel-plane requires --verified-reference-wordmark MYVU after inspecting the original.")
    image = args.image.read_bytes()
    descriptor = validate_reference(image)
    args.out.mkdir(parents=True, exist_ok=True)
    source_pixels = unpack_pixels(image[PIXEL_OFFSET:PIXEL_END])
    pixel_path = args.out / "original-pixels.idx4"
    if not pixel_path.exists():
        save_new(pixel_path, image[PIXEL_OFFSET:PIXEL_END])
    for scale in (1, 8):
        path = args.out / f"original-{scale}x.png"
        if not path.exists():
            save_new(path, png_bytes(source_pixels, PALETTE_BYTES, scale))
    report = {"purpose": "OFFLINE ANALYSIS ONLY — not installable firmware; BES checksum not recalculated.",
              "reference_source": SOURCE_URL, "reference_sha256": sha256(image),
              "build": BUILD.decode(), "descriptor": descriptor,
              "replacement_enabled": args.verified_reference_wordmark == "MYVU",
              "live_1_0_12_88_supported": False}
    if args.verified_reference_wordmark:
        replacement = args.pixel_plane.read_bytes() if args.pixel_plane else pack_pixels(new_pattern())
        patched, diff = patch_analysis(image, replacement)
        save_new(args.out / "custom-wordmark.analysis.bin", patched)
        for scale in (1, 8):
            save_new(args.out / f"custom-wordmark-{scale}x.png",
                     png_bytes(unpack_pixels(replacement), PALETTE_BYTES, scale))
        report["verification"] = diff
        report["replacement"] = {"kind": "indexed-4 pixel plane" if args.pixel_plane else "generated X/grid",
                                 "pixel_sha256": sha256(replacement)}
        report["original_visual_confirmation"] = "Operator inspected original PNG and supplied MYVU."
    report_path = args.out / ("replacement-report.json" if args.verified_reference_wordmark else "extraction-report.json")
    save_new(report_path, json.dumps(report, indent=2, ensure_ascii=False).encode("utf-8"))
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
