"""MVB1 带封装协议编解码、智能脏带合并规划与虚拟眼镜显存模拟器。

与眼镜端 FWC_STREAM6 固件兼容的 MVB1 线协议格式：
  Header (24 bytes, little-endian "<4sIHHHHBBHI"):
    magic    : 4s  = b"MVB1"
    seq      : I   = 帧序列号 (uint32)
    x, y     : H,H = 目标左上角坐标
    w, h     : H,H = 宽高 (640x480 整帧或 640x(16*k) 带)
    flags    : B   = bit0 表示本帧最后一块 (last)
    version  : B   = 1
    reserved : H   = 0
    crc32    : I   = payload 的标准 IEEE CRC32
  Payload:
    ((w + 7) // 8) * h bytes 的 1bpp 像素数据 (MSB first, 1=点亮, 0=熄灭)
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import struct
import time
import zlib
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image

W = 640
H = 480
STRIDE = W // 8          # 80 bytes / row
FRAME_BYTES = STRIDE * H  # 38400 bytes
BAND_H = 16
TOTAL_BANDS = H // BAND_H  # 30 bands
BAND_BYTES = STRIDE * BAND_H  # 1280 bytes

ACTION_JSON = '{"action":"system","data":{"action":"get_device_info"}}'
STARRY_PKG = "com.upuphone.star.launcher"

_MVB1 = struct.Struct("<4sIHHHHBBHI")
MVB1_HEADER_SIZE = _MVB1.size  # 24 bytes

# 每条独立 StMessage + Relay TLV + BLE MIX_CTR 控制帧的大致等效开销（字节）
# 用于成本模型权衡“合并小间隔带”还是“拆分成多条消息”
PER_MSG_WIRE_OVERHEAD = 140

# 预计算 0..255 每字节置位 1 的个数查表，popcount 只需极小开销
_POPCOUNT_LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint16)


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def lit_stats(payload: bytes) -> Tuple[int, float]:
    """返回 (点亮像素数, 点亮率 0.0~1.0)。"""
    arr = np.frombuffer(payload, dtype=np.uint8)
    lit_px = int(_POPCOUNT_LUT[arr].sum())
    return lit_px, lit_px / float(W * H)


def black_payload() -> bytes:
    """全黑省电帧（点亮率 0%）。"""
    return bytes(FRAME_BYTES)


def encode_band(
    x: int,
    y: int,
    w: int,
    h: int,
    seq: int,
    payload: bytes,
    last: bool = False,
) -> bytes:
    stride = (w + 7) // 8
    if len(payload) != stride * h:
        raise ValueError(f"payload size {len(payload)} != expected {stride * h}")
    flags = 1 if last else 0
    header = _MVB1.pack(
        b"MVB1",
        seq & 0xFFFFFFFF,
        x,
        y,
        w,
        h,
        flags,
        1,
        0,
        crc32(payload),
    )
    return header + payload


@dataclass(frozen=True)
class DecodedBand:
    seq: int
    x: int
    y: int
    w: int
    h: int
    flags: int
    version: int
    crc: int
    payload: bytes

    @property
    def is_last(self) -> bool:
        return bool(self.flags & 1)


def decode_band(data: bytes) -> DecodedBand:
    if len(data) < MVB1_HEADER_SIZE:
        raise ValueError("truncated MVB1 header")
    magic, seq, x, y, w, h, flags, version, reserved, expected_crc = _MVB1.unpack_from(data)
    if magic != b"MVB1":
        raise ValueError(f"invalid MVB1 magic: {magic!r}")
    if version != 1 or reserved != 0:
        raise ValueError(f"unsupported MVB1 version={version} reserved={reserved}")
    if w == 0 or h == 0 or x + w > W or y + h > H:
        raise ValueError(f"invalid MVB1 geometry: ({x},{y},{w},{h})")
    stride = (w + 7) // 8
    payload = data[MVB1_HEADER_SIZE:]
    if len(payload) != stride * h:
        raise ValueError(f"MVB1 payload size mismatch: {len(payload)} != {stride * h}")
    if crc32(payload) != expected_crc:
        raise ValueError("MVB1 payload CRC32 mismatch")
    return DecodedBand(seq, x, y, w, h, flags, version, expected_crc, payload)


# ---------------------------------------------------------------------------
# StarryNet StMessage protobuf 编码 / 解码
# ---------------------------------------------------------------------------
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(data)) + data


def _pb_str(field: int, text: str) -> bytes:
    return _pb_bytes(field, text.encode("utf-8"))


def starry_body(action_json: str, band: bytes, msg_id: int) -> bytes:
    return (
        _pb_str(2, STARRY_PKG)
        + _pb_str(3, STARRY_PKG)
        + _pb_str(4, action_json)
        + _pb_bytes(5, band)
        + _varint((6 << 3) | 0)
        + _varint(msg_id & 0xFFFFFFFFFFFFFFFF)
    )


def parse_starry_band(body: bytes) -> Tuple[str, bytes, int]:
    """解析 StMessage protobuf，返回 (action_json, field5_band_bytes, msg_id)。"""
    pos = 0
    end = len(body)
    action_json = ""
    band = b""
    msg_id = 0

    def read_varint() -> int:
        nonlocal pos
        val = 0
        shift = 0
        while pos < end:
            b = body[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val
            shift += 7
            if shift > 70:
                raise ValueError("varint overflow")
        raise ValueError("truncated varint")

    while pos < end:
        tag = read_varint()
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            v = read_varint()
            if field == 6:
                msg_id = v
        elif wire == 2:
            ln = read_varint()
            if pos + ln > end:
                raise ValueError("truncated length-delimited field")
            chunk = body[pos : pos + ln]
            pos += ln
            if field == 4:
                action_json = chunk.decode("utf-8", "replace")
            elif field == 5:
                band = chunk
        elif wire == 1:
            pos += 8
        elif wire == 5:
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
    return action_json, band, msg_id


# ---------------------------------------------------------------------------
# 智能脏带检测与合并规划器
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BandChunk:
    y: int
    h: int
    payload: bytes


@dataclass(frozen=True)
class BandPlan:
    chunks: List[BandChunk]
    dirty_bands: List[int]
    is_full: bool
    raw_payload_bytes: int
    wire_bytes_est: int
    bytes_saved: int  # 相对整帧单消息节省的字节数


def detect_dirty_bands(
    payload: bytes,
    prev: Optional[bytes],
    noise_px_threshold: int = 0,
) -> List[int]:
    """向量化检测变化的 16px 带索引列表（0..29）。

    noise_px_threshold > 0 时，若单带内变化像素数 <= 阈值则视为抖动噪点并忽略。
    """
    if prev is None or len(prev) != FRAME_BYTES:
        return list(range(TOTAL_BANDS))
    cur_arr = np.frombuffer(payload, dtype=np.uint8).reshape(TOTAL_BANDS, BAND_BYTES)
    prev_arr = np.frombuffer(prev, dtype=np.uint8).reshape(TOTAL_BANDS, BAND_BYTES)
    xor = np.bitwise_xor(cur_arr, prev_arr)
    if noise_px_threshold <= 0:
        changed_mask = np.any(xor, axis=1)
    else:
        changed_px = _POPCOUNT_LUT[xor].sum(axis=1)
        changed_mask = changed_px > noise_px_threshold
    return np.flatnonzero(changed_mask).tolist()


def coalesce_band_ranges(dirty_bands: List[int], max_gap: int = 0) -> List[Tuple[int, int]]:
    """将脏带索引合并为连续区间 [(start_band, end_band_exclusive), ...]。

    当相邻两段脏带之间仅隔 <= max_gap 个干净带时一并合并，以减少消息数与延迟。
    """
    if not dirty_bands:
        return []
    ranges: List[Tuple[int, int]] = []
    start = dirty_bands[0]
    end = start + 1
    for b in dirty_bands[1:]:
        if b - end <= max_gap:
            end = b + 1
        else:
            ranges.append((start, end))
            start = b
            end = b + 1
    ranges.append((start, end))
    return ranges


def plan_band_updates(
    payload: bytes,
    prev: Optional[bytes],
    *,
    mode: str = "auto",
    force_full: bool = False,
    coalesce: bool = True,
    max_gap: int = 1,
    noise_px_threshold: int = 0,
    chunk_delay_ms: float = 0.0,
    full_cost_ratio: float = 0.82,
) -> BandPlan:
    """规划本次应下发的 MVB1 带列表。

    mode:
      - "auto"       : 智能成本决策（空变化不发；低变化发合并脏带；接近整帧发整帧单消息）
      - "band_delta" : 始终只发变化带（仍可按 coalesce 合并相邻带）
      - "full_band"  : 始终整帧单消息
    """
    full_wire = FRAME_BYTES + MVB1_HEADER_SIZE + PER_MSG_WIRE_OVERHEAD

    if mode == "full_band" or force_full or prev is None:
        return BandPlan(
            chunks=[BandChunk(0, H, payload)],
            dirty_bands=list(range(TOTAL_BANDS)),
            is_full=True,
            raw_payload_bytes=FRAME_BYTES,
            wire_bytes_est=full_wire,
            bytes_saved=0,
        )

    dirty = detect_dirty_bands(payload, prev, noise_px_threshold=noise_px_threshold)
    if not dirty:
        return BandPlan(
            chunks=[],
            dirty_bands=[],
            is_full=False,
            raw_payload_bytes=0,
            wire_bytes_est=0,
            bytes_saved=full_wire,
        )

    if coalesce:
        ranges = coalesce_band_ranges(dirty, max_gap=max(0, int(max_gap)))
    else:
        ranges = [(b, b + 1) for b in dirty]

    chunks: List[BandChunk] = []
    raw_bytes = 0
    for b0, b1 in ranges:
        y0 = b0 * BAND_H
        h = (b1 - b0) * BAND_H
        part = payload[y0 * STRIDE : (y0 + h) * STRIDE]
        chunks.append(BandChunk(y0, h, part))
        raw_bytes += len(part)

    # 等效成本：每个分片额外增加控制头 + chunk_delay_ms 等效带宽损耗（按 20KB/s 折算约 20B/ms）
    delay_penalty = max(0, len(chunks) - 1) * int(max(0.0, chunk_delay_ms) * 20)
    wire_est = raw_bytes + len(chunks) * (MVB1_HEADER_SIZE + PER_MSG_WIRE_OVERHEAD) + delay_penalty

    if mode == "auto":
        # 如果合并后单块就是整屏，或者总成本已接近整帧单消息，则直接整帧单消息发出
        if (len(chunks) == 1 and chunks[0].h == H) or wire_est >= int(full_wire * full_cost_ratio):
            return BandPlan(
                chunks=[BandChunk(0, H, payload)],
                dirty_bands=dirty,
                is_full=True,
                raw_payload_bytes=FRAME_BYTES,
                wire_bytes_est=full_wire,
                bytes_saved=0,
            )

    saved = max(0, full_wire - wire_est)
    return BandPlan(
        chunks=chunks,
        dirty_bands=dirty,
        is_full=False,
        raw_payload_bytes=raw_bytes,
        wire_bytes_est=wire_est,
        bytes_saved=saved,
    )


# ---------------------------------------------------------------------------
# 虚拟眼镜显存模拟器（离线开发 / 协议环回验证 / 视觉仿真）
# ---------------------------------------------------------------------------
class VirtualLens:
    """完整解析 StarryNet StMessage -> MVB1 帧并维护 640x480 虚拟光波导显存。"""

    def __init__(self) -> None:
        self.fb = bytearray(FRAME_BYTES)
        self.band_heat = np.zeros(TOTAL_BANDS, dtype=np.float32)  # 0..1 最近更新热度
        self.band_last_ts = np.zeros(TOTAL_BANDS, dtype=np.float64)
        self.last_seq = 0
        self.packets_ok = 0
        self.packets_err = 0
        self.total_rx_bytes = 0
        self.last_update_ts = 0.0
        # 简易热模型（相对热量指数 0..100，环境 28°C 估算）
        self.thermal_index = 0.0
        self._last_thermal_ts = time.monotonic()

    def clear(self) -> None:
        self.fb[:] = b"\x00" * FRAME_BYTES
        self.band_heat.fill(0.0)
        self.last_update_ts = time.time()

    def ingest_starry_body(self, body: bytes) -> DecodedBand:
        """接收与真实 BLE 字节完全一致的 StMessage，校验并写入虚拟显存。"""
        _action, raw_band, _msg_id = parse_starry_band(body)
        if not raw_band:
            self.packets_err += 1
            raise ValueError("StMessage missing field 5 (MVB1 payload)")
        return self.ingest_mvb1(raw_band, wire_len=len(body))

    def ingest_mvb1(self, raw_band: bytes, wire_len: Optional[int] = None) -> DecodedBand:
        try:
            band = decode_band(raw_band)
        except Exception:
            self.packets_err += 1
            raise
        if band.x != 0 or band.w != W:
            # 按行 bit-aligned 写入（兼容通用子矩形）
            row_stride = (band.w + 7) // 8
            if band.x % 8 == 0 and band.w % 8 == 0:
                x_byte = band.x // 8
                for row in range(band.h):
                    dst = (band.y + row) * STRIDE + x_byte
                    src = row * row_stride
                    self.fb[dst : dst + row_stride] = band.payload[src : src + row_stride]
            else:
                # 通用逐像素 fallback
                fb_bits = np.unpackbits(
                    np.frombuffer(self.fb, dtype=np.uint8).reshape(H, STRIDE), axis=1
                )
                src_bits = np.unpackbits(
                    np.frombuffer(band.payload, dtype=np.uint8).reshape(band.h, row_stride),
                    axis=1,
                )[:, : band.w]
                fb_bits[band.y : band.y + band.h, band.x : band.x + band.w] = src_bits
                self.fb[:] = np.packbits(fb_bits, axis=1).tobytes()
        else:
            start = band.y * STRIDE
            end = (band.y + band.h) * STRIDE
            self.fb[start:end] = band.payload

        now = time.time()
        b0 = band.y // BAND_H
        b1 = min(TOTAL_BANDS, (band.y + band.h + BAND_H - 1) // BAND_H)
        self.band_heat[b0:b1] = 1.0
        self.band_last_ts[b0:b1] = now
        self.last_seq = band.seq
        self.packets_ok += 1
        self.total_rx_bytes += wire_len if wire_len is not None else len(raw_band)
        self.last_update_ts = now
        return band

    def snapshot_bytes(self) -> bytes:
        return bytes(self.fb)

    def update_thermal(self, brightness: int, tx_kbps: float) -> dict:
        """依据当前点亮率、亮度挡位与无线吞吐估算相对热负载（非实测传感器，用于省电对比）。"""
        now = time.monotonic()
        dt = max(0.05, min(5.0, now - self._last_thermal_ts))
        self._last_thermal_ts = now
        lit_px, lit_ratio = lit_stats(self.fb)
        # 目标平衡热负载：光波导点亮面积 * 亮度权重 + 蓝牙射频权重
        bright_factor = max(0.15, min(1.0, brightness / 10.0))
        optical_load = lit_ratio * bright_factor * 100.0
        radio_load = min(20.0, tx_kbps * 0.35)
        target = min(100.0, optical_load * 0.92 + radio_load)
        # 一阶热惯性滤波（升温 tau~18s，降温 tau~25s）
        tau = 18.0 if target >= self.thermal_index else 25.0
        alpha = 1.0 - float(np.exp(-dt / tau))
        self.thermal_index = self.thermal_index + (target - self.thermal_index) * alpha
        est_temp_c = 28.0 + self.thermal_index * 0.24  # 约 28°C ~ 52°C 区间估算
        if lit_ratio < 0.22:
            level = "cool"
        elif lit_ratio < 0.45:
            level = "warm"
        else:
            level = "hot"
        return {
            "lit_pixels": lit_px,
            "lit_ratio": round(lit_ratio * 100.0, 1),
            "thermal_index": round(self.thermal_index, 1),
            "est_temp_c": round(est_temp_c, 1),
            "level": level,
        }

    def render_png(
        self,
        style: str = "waveguide",
        size: Tuple[int, int] = (640, 480),
        show_heatmap: bool = False,
        overlay_text: Optional[str] = None,
    ) -> bytes:
        """渲染当前显存为 PNG。

        style:
          - "waveguide": MYVU 翠绿单色光波导仿真（暗黑背景 + 发光绿色像素 + 微弱光晕）
          - "mono"     : 纯黑白 1bpp 精确视图
          - "heatmap"  : 黑白显存 + 刚刷新脏带高亮热力条
        """
        bits = np.unpackbits(
            np.frombuffer(self.fb, dtype=np.uint8).reshape(H, STRIDE), axis=1
        )[:, :W]

        now = time.time()
        # 计算 1.5 秒内刷新过的带衰减热度
        age = now - self.band_last_ts
        heat = np.clip(1.0 - age / 1.5, 0.0, 1.0)
        heat[self.band_last_ts <= 0] = 0.0

        if style == "mono" and not show_heatmap:
            img = Image.fromarray((bits * 255).astype(np.uint8), mode="L")
        else:
            rgb = np.zeros((H, W, 3), dtype=np.uint8)
            if style == "waveguide":
                # 暗玻璃底色 + MYVU 标志性 MicroLED 翠绿色 (#2bff88)
                rgb[:, :, 0] = 6
                rgb[:, :, 1] = 10
                rgb[:, :, 2] = 9
                lit = bits.astype(bool)
                rgb[lit, 0] = 48
                rgb[lit, 1] = 255
                rgb[lit, 2] = 136
            else:
                gray = (bits * 238).astype(np.uint8)
                rgb[:, :, 0] = gray
                rgb[:, :, 1] = gray
                rgb[:, :, 2] = gray

            if show_heatmap or style == "heatmap":
                # 在最近刷新的带叠加青色/琥珀边条与轻微高亮
                for bi in range(TOTAL_BANDS):
                    h_val = float(heat[bi])
                    if h_val <= 0.02:
                        continue
                    y0 = bi * BAND_H
                    y1 = y0 + BAND_H
                    # 左侧 6px 状态指示条
                    rgb[y0:y1, 0:6, 0] = int(34 + 220 * h_val)
                    rgb[y0:y1, 0:6, 1] = int(197 * h_val)
                    rgb[y0:y1, 0:6, 2] = int(255 * (1.0 - 0.5 * h_val))
                    # 带内柔和着色
                    boost = int(38 * h_val)
                    rgb[y0:y1, 6:, 2] = np.minimum(255, rgb[y0:y1, 6:, 2].astype(np.int16) + boost).astype(np.uint8)
                    rgb[y0:y1, 6:, 0] = np.minimum(255, rgb[y0:y1, 6:, 0].astype(np.int16) + boost // 2).astype(np.uint8)

            img = Image.fromarray(rgb, mode="RGB")

        if size != (W, H):
            resample = Image.Resampling.NEAREST if size[0] >= W else Image.Resampling.BILINEAR
            img = img.resize(size, resample)

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False, compress_level=1)
        return buf.getvalue()
