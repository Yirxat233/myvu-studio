"""Bounded receive-only ShareAbility codec for screenshot/log research.

Wire evidence: BimaPDev/SmartGlasses at 01a374068fba8730b4b497a82bacfda730412428,
Sources/MyvuCore/Protocol/{ShareAbility,ShareReceiver}.swift. No file uploader.
"""
from dataclasses import dataclass
import hashlib
import re
import struct
import zlib

MAX_FILE = 2 * 1024 * 1024


def varint(value):
    if type(value) is not int or not 0 <= value <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("invalid protobuf integer")
    output = bytearray()
    while value >= 128:
        output.append((value & 127) | 128)
        value >>= 7
    output.append(value)
    return bytes(output)


def uint_field(number, value):
    return varint(number << 3) + varint(value)


def bytes_field(number, value):
    return varint((number << 3) | 2) + varint(len(value)) + value


def parse_fields(data):
    if len(data) > MAX_FILE + 65536:
        raise ValueError("protobuf message too large")
    offset, fields = 0, {}
    def read_int():
        nonlocal offset
        value = 0
        for shift in range(0, 70, 7):
            if offset >= len(data):
                raise ValueError("truncated protobuf integer")
            byte = data[offset]
            offset += 1
            if shift == 63 and byte > 1:
                raise ValueError("protobuf integer overflow")
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("protobuf integer overflow")
    while offset < len(data):
        tag = read_int()
        number, wire = tag >> 3, tag & 7
        if number == 0 or number > 0x1FFFFFFF:
            raise ValueError("invalid protobuf field")
        if wire == 0:
            value = read_int()
        elif wire in (1, 2, 5):
            length = read_int() if wire == 2 else (8 if wire == 1 else 4)
            if length > len(data) - offset:
                raise ValueError("truncated protobuf bytes")
            value = data[offset:offset + length]
            offset += length
        else:
            raise ValueError("unsupported protobuf wire type")
        if number in fields:
            raise ValueError("duplicate singular protobuf field")
        fields[number] = value
    return fields


@dataclass(frozen=True)
class ShareMessage:
    kind: int
    task: str
    total: int = 0
    name: str = ""
    md5: str = ""
    start: int = 0
    data: bytes = b""


def parse_share(body):
    fields = parse_fields(body)
    def integer(number):
        value = fields.get(number, 0)
        if type(value) is not int:
            raise ValueError("invalid numeric Share field")
        return value
    def text(number, limit):
        value = fields.get(number, b"")
        if not isinstance(value, bytes) or len(value) > limit:
            raise ValueError("invalid text Share field")
        return value.decode("utf-8")
    data = fields.get(14, b"")
    if not isinstance(data, bytes) or len(data) > 65536:
        raise ValueError("invalid Share chunk")
    return ShareMessage(integer(1), text(3, 128), integer(15), text(21, 256),
                        text(20, 64).lower(), integer(18), data)


def reply(kind, task, end=0):
    if kind not in (5, 8, 11, 12, 14):
        raise ValueError("receive-only reply type required")
    output = uint_field(1, kind) + bytes_field(3, task.encode("utf-8"))
    if kind == 5:
        output += uint_field(13, 4096) + uint_field(17, 0)
    elif kind == 14:
        output += uint_field(22, end)
    return output


class ShareReceiver:
    """One bounded file, in-order chunks, verified complete before exposure."""
    def __init__(self, max_size=MAX_FILE):
        if not 1 <= max_size <= MAX_FILE:
            raise ValueError("invalid receive cap")
        self.max_size, self.active, self.buffer = max_size, None, bytearray()
        self.complete, self.error, self.chunks = None, "", 0
        self.completed_task = None

    def fail(self, message, task):
        self.error = message
        self.active = None
        self.buffer.clear()
        return reply(12, task)

    def handle(self, message):
        if self.complete is not None:
            return reply(8 if message.kind == 7 and message.task == self.completed_task else 11, message.task)
        if message.kind == 4:
            if self.active is not None:
                if message == self.active:
                    return reply(5, message.task)
                return reply(12, message.task)
            if not message.task or not 0 < message.total <= self.max_size:
                return self.fail("invalid file size or task", message.task)
            if message.md5 and re.fullmatch("[0-9a-f]{32}", message.md5) is None:
                return self.fail("invalid MD5 metadata", message.task)
            self.active, self.buffer = message, bytearray()
            return reply(5, message.task)
        if self.active is None or message.task != self.active.task:
            return reply(12, message.task)
        if message.kind == 6:
            end = message.start + len(message.data)
            if not message.data or end > self.active.total:
                return self.fail("invalid chunk size", message.task)
            if message.start < len(self.buffer):
                if end <= len(self.buffer) and self.buffer[message.start:end] == message.data:
                    return reply(14, message.task, end)
                return self.fail("conflicting retransmission", message.task)
            if message.start != len(self.buffer):
                return self.fail("missing or out-of-order chunk", message.task)
            self.buffer.extend(message.data)
            self.chunks += 1
            return reply(14, message.task, end)
        if message.kind == 7:
            if len(self.buffer) != self.active.total:
                return self.fail("incomplete file", message.task)
            data = bytes(self.buffer)
            digest = hashlib.md5(data).hexdigest()
            if self.active.md5 and digest != self.active.md5:
                return self.fail("file MD5 mismatch", message.task)
            self.complete = {"data": data, "name": self.active.name, "md5": digest,
                             "md5_provided": bool(self.active.md5), "chunks": self.chunks}
            self.completed_task = message.task
            self.active = None
            self.buffer.clear()
            return reply(8, message.task)
        if message.kind in (9, 10):
            return self.fail("device cancelled file transfer", message.task)
        return reply(12, message.task)


def share_frame(body):
    # Outer-only RunAsOne category 5; no launcher SuperMessage sequence.
    if len(body) > 65535:
        raise ValueError("Share packet too large")
    return b"\x01\x70\x00\x01\x05\x71" + struct.pack(">H", len(body)) + body


def g4_preview(data, width=640, height=480, mirror=False):
    """Strict RLE G4 preview; normalized gray, unlike companion green << 4.

    Confirmed by historical companion code and one .88 device export on
    2026-10-26. This decodes device output, not a pixel-input protocol.
    """
    if width != 640 or height != 480 or len(data) % 2:
        raise ValueError("G4 layout requires exact 640x480 and value/count pairs")
    expected = width * height // 2
    packed = bytearray()
    for offset in range(0, len(data), 2):
        value, count = data[offset], data[offset + 1]
        if len(packed) + count > expected:
            raise ValueError("G4 expanded dimensions do not match the known layout")
        packed.extend(bytes([value]) * count)
    if len(packed) != expected:
        raise ValueError("G4 expanded dimensions do not match the known layout")
    gray = bytearray(width * height)
    for index, value in enumerate(packed):
        gray[index * 2] = (value >> 4) * 17
        gray[index * 2 + 1] = (value & 15) * 17
    if mirror:
        for offset in range(0, len(gray), width):
            gray[offset:offset + width] = gray[offset:offset + width][::-1]
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    rows = b"".join(b"\x00" + gray[y * width:(y + 1) * width] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
