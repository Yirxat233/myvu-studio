"""PC reference codec for our MVF1 display protocol; no device transport."""
import argparse
from pathlib import Path
import struct
import zlib

MAGIC = b"MVF1"
MAX_WIDTH, MAX_HEIGHT = 640, 480
HEADER_SIZE = 32
HEADER = struct.Struct("<4sBBHIHHHHIII")


def geometry(width, height):
    if type(width) is not int or type(height) is not int or not 1 <= width <= MAX_WIDTH or not 1 <= height <= MAX_HEIGHT:
        raise ValueError("dimensions must be within 640x480")
    stride = (width + 7) // 8
    return stride, stride * height


def encode_frame(payload, width, height, sequence=0):
    stride, size = geometry(width, height)
    if type(sequence) is not int or not 0 <= sequence <= 0xFFFFFFFF:
        raise ValueError("sequence must be uint32")
    if len(payload) != size:
        raise ValueError("payload size differs from geometry")
    header = HEADER.pack(MAGIC, 1, 0, HEADER_SIZE, sequence, width, height, stride, 0,
                         size, zlib.crc32(payload), 0)
    header = header[:28] + struct.pack("<I", zlib.crc32(header[:28]))
    return header + bytes(payload)


def decode_frame(data):
    if len(data) < HEADER_SIZE:
        raise ValueError("truncated header")
    magic, version, flags, header_size, sequence, width, height, stride, reserved, size, crc, header_crc = HEADER.unpack(data[:32])
    if magic != MAGIC or version != 1 or flags != 0 or reserved != 0 or header_size != 32:
        raise ValueError("unsupported frame header")
    if zlib.crc32(data[:28]) != header_crc:
        raise ValueError("header CRC mismatch")
    expected_stride, expected_size = geometry(width, height)
    if stride != expected_stride or size != expected_size:
        raise ValueError("invalid frame geometry")
    if len(data) != HEADER_SIZE + size:
        raise ValueError("truncated or extra payload")
    payload = data[32:]
    if zlib.crc32(payload) != crc:
        raise ValueError("payload CRC mismatch")
    return {"sequence": sequence, "width": width, "height": height, "stride": stride, "payload": payload}


def pack_rgba(rgba, width, height, threshold=120, invert=False):
    stride, size = geometry(width, height)
    if len(rgba) != width * height * 4 or not 0 <= threshold <= 255:
        raise ValueError("invalid RGBA pixels or threshold")
    payload = bytearray(size)
    for y in range(height):
        for x in range(width):
            offset = (y * width + x) * 4
            r, g, b, _ = rgba[offset:offset + 4]
            bright = ((54 * r + 183 * g + 19 * b) >> 8) >= threshold
            if bright != invert:
                payload[y * stride + x // 8] |= 0x80 >> (x % 8)
    return bytes(payload)


def test_pattern(width=640, height=480):
    stride, size = geometry(width, height)
    pixels = bytearray(size)
    for y in range(height):
        for x in range(width):
            lit = x % 64 == 0 or y % 48 == 0 or x == y or x == width - 1 - y
            if lit:
                pixels[y * stride + x // 8] |= 0x80 >> (x % 8)
    return bytes(pixels)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help=".xfrm file to verify or generate")
    parser.add_argument("--pattern", action="store_true", help="generate a local 640x480 test pattern")
    parser.add_argument("--pbm", type=Path, help="write decoded frame as standard binary PBM")
    args = parser.parse_args()
    if args.pattern:
        args.path.parent.mkdir(parents=True, exist_ok=True)
        args.path.write_bytes(encode_frame(test_pattern(), 640, 480, 1))
    frame = decode_frame(args.path.read_bytes())
    if args.pbm:
        args.pbm.parent.mkdir(parents=True, exist_ok=True)
        # PBM uses 1=black, the inverse of the display protocol's 1=bright.
        args.pbm.write_bytes(f"P4\n{frame['width']} {frame['height']}\n".encode() + bytes(b ^ 0xFF for b in frame["payload"]))
    print(f"MVF1 valid: {frame['width']}x{frame['height']} seq={frame['sequence']} payload={len(frame['payload'])} B")
    print("Local codec verification only; no frame has been sent to MYVU.")


if __name__ == "__main__":
    main()
