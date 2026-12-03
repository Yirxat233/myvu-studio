"""Our MVA1 packet carrier for a future native receiver; no Bluetooth sender.

This is not a stock MYVU command. Bundles concatenate packet bodies for local
host verification only. A firmware adapter is still needed on the glasses.
"""
import argparse
from pathlib import Path
import struct

from display_frames import decode_frame

HEADER = struct.Struct("<4sIIIHH")
MAGIC, MAX_CHUNK, MAX_FRAME = b"MVA1", 1024, 38432


def encode_packets(frame, transfer_id=None, chunk_size=MAX_CHUNK):
    frame = bytes(frame)
    parsed = decode_frame(frame)
    if type(chunk_size) is not int or not 1 <= chunk_size <= MAX_CHUNK:
        raise ValueError("chunk size must be 1..1024")
    if transfer_id is None:
        transfer_id = parsed["sequence"]
    if type(transfer_id) is not int or not 0 <= transfer_id <= 0xFFFFFFFF:
        raise ValueError("transfer ID must be uint32")
    return [HEADER.pack(MAGIC, transfer_id, len(frame), offset, len(part), 0) + part
            for offset in range(0, len(frame), chunk_size)
            for part in (frame[offset:offset + chunk_size],)]


def decode_packet(packet):
    if len(packet) < HEADER.size:
        raise ValueError("truncated MVA1 header")
    magic, transfer, total, offset, size, reserved = HEADER.unpack_from(packet)
    if magic != MAGIC or reserved or not 32 < total <= MAX_FRAME:
        raise ValueError("unsupported MVA1 header")
    if not 1 <= size <= MAX_CHUNK or len(packet) != HEADER.size + size:
        raise ValueError("invalid MVA1 chunk size")
    if offset > total or size > total - offset:
        raise ValueError("MVA1 chunk exceeds frame")
    return {"transfer_id": transfer, "total": total, "offset": offset,
            "data": bytes(packet[HEADER.size:])}


def unpack_bundle(data):
    packets, cursor = [], 0
    while cursor < len(data):
        if len(data) - cursor < HEADER.size:
            raise ValueError("truncated MVA1 bundle header")
        size = struct.unpack_from("<H", data, cursor + 16)[0]
        if not 1 <= size <= MAX_CHUNK or size + HEADER.size > len(data) - cursor:
            raise ValueError("truncated or invalid MVA1 bundle packet")
        packet = bytes(data[cursor:cursor + HEADER.size + size])
        decode_packet(packet)
        packets.append(packet)
        cursor += len(packet)
    if not packets:
        raise ValueError("empty MVA1 bundle")
    return packets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("frame", type=Path, help="validated MVF1 .xfrm")
    parser.add_argument("bundle", type=Path, help="new local .mvair output (never a device)")
    parser.add_argument("--chunk", type=int, default=MAX_CHUNK)
    parser.add_argument("--transfer-id", type=int)
    args = parser.parse_args()
    packets = encode_packets(args.frame.read_bytes(), args.transfer_id, args.chunk)
    args.bundle.parent.mkdir(parents=True, exist_ok=True)
    with args.bundle.open("xb") as output:
        output.write(b"".join(packets))
    print(f"MVA1 local bundle: {len(packets)} packets, {sum(map(len, packets))} bytes")
    print("No device connection or frame upload was performed.")


if __name__ == "__main__":
    main()
