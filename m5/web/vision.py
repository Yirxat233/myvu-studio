"""高性能 Windows 抓屏、低发热光波导图像管线与中文字体渲染引擎。

核心针对 MYVU 单色绿光 MicroLED 光波导的两个痛点优化：
  1. 降低发热：智能暗底自动反色、边缘线稿模式、文档自适应黑底、安全区居中、
     50% 棋盘/隔行稀疏点阵、硬性点亮率上限保护（Lit Cap）。
  2. 提高传输速率：GDI BitBlt 极速抓屏、OpenCV SIMD 加速编码、无跨带扩散的
     Bayer4 与按 16px 带隔离的 fs_banded 抖动，最大化增量带压缩率。
"""
from __future__ import annotations

import base64
from functools import lru_cache
import io
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageGrab

from mvb1 import BAND_H, FRAME_BYTES, H, STRIDE, TOTAL_BANDS, W, lit_stats

# ---------------------------------------------------------------------------
# 预计算矩阵（零运行时分配）
# ---------------------------------------------------------------------------
_BAYER4_BASE = np.array(
    [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]],
    dtype=np.float32,
)
_BAYER4_THR = (
    (_BAYER4_BASE[(np.arange(H) % 4)[:, None], (np.arange(W) % 4)[None, :]] + 0.5)
    / 16.0
    * 255.0
).astype(np.float32)

# 50% 棋盘稀疏掩码 & 50% 隔行扫描掩码
_CHECKER_MASK = (((np.arange(H)[:, None] + np.arange(W)[None, :]) & 1) == 0).astype(np.uint8)
_SCANLINE_MASK = ((np.arange(H)[:, None] & 1) == 0).astype(np.uint8) * np.ones((1, W), dtype=np.uint8)

# 场景一键预设（供前端与后端共用）
PRESETS: Dict[str, Dict[str, Any]] = {
    "eco_dark": {
        "label": "智能省电暗底（推荐）",
        "desc": "白底自动反黑、文字锐利、光波导发热量大幅降低",
        "dither": "adaptive_text",
        "fps": 3.0,
        "auto_dark": True,
        "invert": False,
        "gamma": 0.95,
        "threshold": 128,
        "eco_pattern": "off",
        "lit_cap_pct": 35,
        "safe_scale": 92,
        "coalesce_bands": True,
        "noise_px_threshold": 24,
        "idle_blackout_s": 8,
        "idle_throttle": True,
        "thermal_guard": True,
    },
    "ultra_cool": {
        "label": "极速降温线稿",
        "desc": "Canny 轮廓线稿 + 严格点亮限制，点亮率约 6%~12%",
        "dither": "outline",
        "fps": 3.0,
        "auto_dark": False,
        "invert": False,
        "gamma": 1.0,
        "threshold": 95,
        "eco_pattern": "off",
        "lit_cap_pct": 22,
        "safe_scale": 90,
        "coalesce_bands": True,
        "noise_px_threshold": 32,
        "idle_blackout_s": 8,
        "idle_throttle": True,
        "thermal_guard": True,
    },
    "fast_stream": {
        "label": "流畅动态投屏",
        "desc": "无跨带扩散 Bayer4 + 带合并，最大限度提升蓝牙帧率",
        "dither": "bayer4",
        "fps": 5.0,
        "auto_dark": True,
        "invert": False,
        "gamma": 0.85,
        "threshold": 124,
        "eco_pattern": "checker",
        "lit_cap_pct": 38,
        "safe_scale": 100,
        "coalesce_bands": True,
        "noise_px_threshold": 40,
        "idle_blackout_s": 8,
        "idle_throttle": True,
        "thermal_guard": True,
    },
    "cinema_detail": {
        "label": "细腻灰阶（按带隔离）",
        "desc": "16px 分带误差扩散，兼顾灰阶细节与局部刷新速率",
        "dither": "fs_banded",
        "fps": 3.0,
        "auto_dark": False,
        "invert": False,
        "gamma": 0.85,
        "threshold": 120,
        "eco_pattern": "off",
        "lit_cap_pct": 50,
        "safe_scale": 100,
        "coalesce_bands": True,
        "noise_px_threshold": 20,
        "idle_blackout_s": 8,
        "idle_throttle": True,
        "thermal_guard": True,
    },
    "sharp_code": {
        "label": "代码 / 文档阅读",
        "desc": "高对比二值化 + 自动反色，适合阅读网页、文档与终端",
        "dither": "none",
        "fps": 3.0,
        "auto_dark": True,
        "invert": False,
        "gamma": 0.90,
        "threshold": 136,
        "eco_pattern": "off",
        "lit_cap_pct": 30,
        "safe_scale": 95,
        "coalesce_bands": True,
        "noise_px_threshold": 16,
        "idle_blackout_s": 8,
        "idle_throttle": True,
        "thermal_guard": True,
    },
    "classic_wow": {
        "label": "经典惊艳（旧版效果 · 高发热）",
        "desc": "旧版全帧细腻灰阶 + 高帧率，画面最惊艳；点亮率高、发热明显，建议短时间使用",
        "dither": "fs",
        "auto_dark": False,
        "invert": False,
        "gamma": 0.90,
        "threshold": 128,
        "eco_pattern": "off",
        "lit_cap_pct": 0,
        "safe_scale": 100,
        "fit": "crop",
        "coalesce_bands": True,
        "noise_px_threshold": 0,
        "fps": 6.0,
        "chunk_delay_ms": 0,
        "mode": "auto",
        "max_gap_bands": 1,
        "full_every": 0,
        "idle_throttle": False,
        "idle_blackout_s": 0,
        "thermal_guard": False,
    },
}


@lru_cache(maxsize=64)
def _gamma_lut(gamma_key: int) -> np.ndarray:
    gamma = max(0.05, gamma_key / 100.0)
    vals = np.clip(np.linspace(0.0, 1.0, 256) ** (1.0 / gamma), 0.0, 1.0)
    return np.round(vals * 255.0).astype(np.uint8)


def apply_gamma(gray: np.ndarray, gamma: float) -> np.ndarray:
    g_key = int(round(max(0.05, min(4.0, float(gamma))) * 100))
    if g_key == 100:
        return gray
    return cv2.LUT(gray, _gamma_lut(g_key))


# ---------------------------------------------------------------------------
# Windows 显示器 / 窗口枚举与极速 GDI BitBlt 抓屏
# ---------------------------------------------------------------------------
def list_monitors() -> List[Dict[str, Any]]:
    monitors: List[Dict[str, Any]] = []
    try:
        import win32api  # type: ignore

        for idx, (hmon, _hdc, rect) in enumerate(win32api.EnumDisplayMonitors()):
            info = win32api.GetMonitorInfo(hmon)
            l, t, r, b = rect
            monitors.append(
                {
                    "index": idx,
                    "name": info.get("Device", f"Display {idx + 1}"),
                    "primary": bool(info.get("Flags", 0) & 1),
                    "rect": [int(l), int(t), int(r), int(b)],
                    "width": int(r - l),
                    "height": int(b - t),
                }
            )
    except Exception:
        pass
    if not monitors:
        monitors.append(
            {"index": 0, "name": "主屏幕", "primary": True, "rect": [0, 0, 1920, 1080], "width": 1920, "height": 1080}
        )
    return monitors


def list_windows() -> List[Dict[str, Any]]:
    """返回可见顶层窗口列表 [{"title", "rect", "width", "height"}]。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    out: List[Dict[str, Any]] = []
    seen = set()

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or title in seen:
                return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w < 64 or h < 64:
                return True
            seen.add(title)
            out.append(
                {
                    "title": title,
                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                    "width": int(w),
                    "height": int(h),
                }
            )
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        pass
    return out


def _grab_gdi_bbox(rect: Tuple[int, int, int, int]) -> Optional[np.ndarray]:
    """用 Windows GDI BitBlt 抓取桌面指定区域，返回 RGB uint8 ndarray (H, W, 3)。"""
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        return None
    try:
        import win32con  # type: ignore
        import win32gui  # type: ignore
        import win32ui  # type: ignore
    except Exception:
        return None

    hwnd = win32gui.GetDesktopWindow()
    hdc_win = None
    src_dc = None
    mem_dc = None
    bmp = None
    try:
        hdc_win = win32gui.GetWindowDC(hwnd)
        src_dc = win32ui.CreateDCFromHandle(hdc_win)
        mem_dc = src_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src_dc, w, h)
        mem_dc.SelectObject(bmp)
        mem_dc.BitBlt((0, 0), (w, h), src_dc, (left, top), win32con.SRCCOPY)
        raw = bmp.GetBitmapBits(True)
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
        # BGRA -> RGB
        return cv2.cvtColor(arr, cv2.COLOR_BGRA2RGB)
    except Exception:
        return None
    finally:
        try:
            if bmp is not None:
                win32gui.DeleteObject(bmp.GetHandle())
        except Exception:
            pass
        try:
            if mem_dc is not None:
                mem_dc.DeleteDC()
        except Exception:
            pass
        try:
            if src_dc is not None:
                src_dc.DeleteDC()
        except Exception:
            pass
        try:
            if hdc_win is not None:
                win32gui.ReleaseDC(hwnd, hdc_win)
        except Exception:
            pass


def probe_desktop_capture() -> Tuple[bool, str]:
    """探测当前后端进程是否具有 Windows 交互桌面抓屏权限。"""
    try:
        rgb = _grab_gdi_bbox((0, 0, 4, 4))
        if rgb is not None and rgb.size > 0:
            return True, "gdi"
    except Exception:
        pass
    try:
        im = ImageGrab.grab(bbox=(0, 0, 4, 4), all_screens=True)
        if im is not None and im.size[0] > 0:
            return True, "pil"
    except Exception as exc:
        return False, str(exc)
    return False, "当前进程无交互桌面抓屏权限"


def decode_image_bytes_to_rgb(raw_bytes: bytes) -> np.ndarray:
    """将浏览器推送的 JPEG/PNG/WebP 字节极速解码为 RGB uint8 ndarray。"""
    arr = np.frombuffer(raw_bytes, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is not None:
        return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    return np.asarray(img, dtype=np.uint8)


def grab_source_rgb(params: Dict[str, Any]) -> Tuple[np.ndarray, float]:
    """按参数抓取画面，返回 (RGB ndarray, capture_ms)。"""
    t0 = time.perf_counter()
    source = params.get("source", "screen")
    bbox: Optional[Tuple[int, int, int, int]] = None

    if source == "window" and params.get("window_title"):
        target = params["window_title"]
        for item in list_windows():
            if item["title"] == target:
                r = item["rect"]
                bbox = (r[0], r[1], r[2], r[3])
                break
        if bbox is None:
            raise RuntimeError(f"找不到指定窗口：{target}")
    elif source == "monitor":
        mons = list_monitors()
        idx = int(params.get("monitor_index", 0) or 0)
        if 0 <= idx < len(mons):
            r = mons[idx]["rect"]
            bbox = (r[0], r[1], r[2], r[3])
    elif source == "test_card":
        img = generate_demo_rgb(time.time())
        return img, (time.perf_counter() - t0) * 1000.0
    else:
        # 主屏幕（优先使用主显示器矩形以支持 GDI 快速抓取；全虚拟桌面则交由 bbox）
        mons = list_monitors()
        primary = next((m for m in mons if m.get("primary")), mons[0])
        r = primary["rect"]
        bbox = (r[0], r[1], r[2], r[3])

    # 可选百分比 ROI 裁剪（用于聚焦局部阅读区，如屏幕中央 60% 区域）
    if bbox is not None:
        rx = max(0.0, min(90.0, float(params.get("roi_x", 0.0) or 0.0))) / 100.0
        ry = max(0.0, min(90.0, float(params.get("roi_y", 0.0) or 0.0))) / 100.0
        rw = max(10.0, min(100.0 - rx * 100.0, float(params.get("roi_w", 100.0) or 100.0))) / 100.0
        rh = max(10.0, min(100.0 - ry * 100.0, float(params.get("roi_h", 100.0) or 100.0))) / 100.0
        if rx > 0.0 or ry > 0.0 or rw < 0.999 or rh < 0.999:
            l, t, r, b = bbox
            bw, bh = r - l, b - t
            nl = int(l + bw * rx)
            nt = int(t + bh * ry)
            nr = max(nl + 16, int(l + bw * (rx + rw)))
            nb = max(nt + 16, int(t + bh * (ry + rh)))
            bbox = (nl, nt, nr, nb)

    rgb = _grab_gdi_bbox(bbox) if bbox is not None else None
    if rgb is None:
        try:
            pil_img = ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")
            rgb = np.asarray(pil_img, dtype=np.uint8)
        except OSError as exc:
            raise RuntimeError(
                "当前后端进程处于后台受限会话，无法直接抓取系统桌面。"
                "请将输入源切换为“浏览器共享屏幕 / 窗口（推荐）”即可直接投屏，"
                "或双击 m5/web/start_studio.bat 在本地桌面启动服务。"
            ) from exc
    return rgb, (time.perf_counter() - t0) * 1000.0


def generate_demo_rgb(ts: float) -> np.ndarray:
    """内置动态演示测试画面（便于离线无窗口环境下测试局部刷新与降热）。"""
    img = Image.new("RGB", (W, H), (10, 12, 16))
    draw = ImageDraw.Draw(img)
    f_title = get_cjk_font(34)
    f_body = get_cjk_font(22)
    f_small = get_cjk_font(18)

    # 顶部静态标题栏（理想情况下不会每帧变化，便于观察增量带节省效果！）
    draw.rectangle([20, 18, 620, 74], outline=(235, 235, 235), width=2)
    draw.text((38, 28), "MYVU Studio · 低发热局部刷新测试信号", fill=(255, 255, 255), font=f_body)

    # 中部静态中文说明区
    draw.text((36, 108), "顶部与中部文字保持静止，仅底部时间条和滑块运动。", fill=(220, 220, 220), font=f_small)
    draw.text((36, 146), "开启“合并变化带”与“热力图”视图，可直观看到：", fill=(220, 220, 220), font=f_small)
    draw.text((36, 184), "• 静止区域 0 字节重传，显著提升蓝牙等效帧率", fill=(255, 255, 255), font=f_small)
    draw.text((36, 222), "• 纯黑底白字将光波导点亮率控制在 8% 以内", fill=(255, 255, 255), font=f_small)

    # 底部动态区域（仅占据最下方 6~7 个 16px band）
    clock_str = time.strftime("%H:%M:%S")
    draw.text((36, 336), f"实时时钟  {clock_str}", fill=(255, 255, 255), font=f_title)
    bar_x = 36 + int(((ts * 120.0) % 500))
    draw.rectangle([36, 404, 604, 434], outline=(180, 180, 180), width=2)
    draw.rectangle([bar_x, 408, min(600, bar_x + 68), 430], fill=(255, 255, 255))
    return np.asarray(img, dtype=np.uint8)


# ---------------------------------------------------------------------------
# 低发热 1bpp 编码管线
# ---------------------------------------------------------------------------
def fit_to_canvas(rgb: np.ndarray, mode: str, safe_scale: int = 100) -> Tuple[np.ndarray, np.ndarray]:
    """将输入 RGB 图像适配为 640x480，同时返回有效内容掩码（用于精确自动暗底判定）。"""
    src_h, src_w = rgb.shape[:2]
    scale_pct = max(50, min(100, int(safe_scale or 100)))
    tgt_w = max(64, int(round(W * scale_pct / 100.0)))
    tgt_h = max(48, int(round(H * scale_pct / 100.0)))

    interp = cv2.INTER_AREA if (src_w > tgt_w or src_h > tgt_h) else cv2.INTER_LINEAR

    if mode == "stretch":
        fitted = cv2.resize(rgb, (tgt_w, tgt_h), interpolation=interp)
    elif mode == "crop":
        scale = max(tgt_w / src_w, tgt_h / src_h)
        nw = max(1, int(round(src_w * scale)))
        nh = max(1, int(round(src_h * scale)))
        resized = cv2.resize(rgb, (nw, nh), interpolation=interp)
        x0 = (nw - tgt_w) // 2
        y0 = (nh - tgt_h) // 2
        fitted = resized[y0 : y0 + tgt_h, x0 : x0 + tgt_w]
    else:  # contain
        scale = min(tgt_w / src_w, tgt_h / src_h)
        nw = max(1, int(round(src_w * scale)))
        nh = max(1, int(round(src_h * scale)))
        fitted = cv2.resize(rgb, (nw, nh), interpolation=interp)

    canvas = np.zeros((H, W, 3), dtype=np.uint8)
    mask = np.zeros((H, W), dtype=bool)
    fh, fw = fitted.shape[:2]
    ox = (W - fw) // 2
    oy = (H - fh) // 2
    canvas[oy : oy + fh, ox : ox + fw] = fitted
    mask[oy : oy + fh, ox : ox + fw] = True
    return canvas, mask


def _fs_banded(gray: np.ndarray) -> np.ndarray:
    """按 16px 带隔离的 Floyd-Steinberg 抖动：杜绝误差跨带传播导致整屏重传。"""
    out = np.empty((H, W), dtype=np.uint8)
    for bi in range(TOTAL_BANDS):
        y0 = bi * BAND_H
        band_img = Image.fromarray(gray[y0 : y0 + BAND_H], mode="L").convert(
            "1", dither=Image.Dither.FLOYDSTEINBERG
        )
        out[y0 : y0 + BAND_H] = np.asarray(band_img, dtype=np.uint8)
    return out


def encode_rgb_to_1bpp(rgb: np.ndarray, params: Dict[str, Any]) -> Tuple[bytes, Dict[str, Any]]:
    """将任意 RGB 图像编码为 640x480 1bpp payload（38400B）并输出省电遥测信息。"""
    t0 = time.perf_counter()
    fit_mode = str(params.get("fit", "contain") or "contain")
    safe_scale = int(params.get("safe_scale", 100) or 100)
    canvas, valid_mask = fit_to_canvas(rgb, fit_mode, safe_scale=safe_scale)

    gray = cv2.cvtColor(canvas, cv2.COLOR_RGB2GRAY)

    # 1) 智能暗底检测（只在有效画面区域计算平均亮度，避免被黑边误导）
    auto_dark = bool(params.get("auto_dark", False))
    auto_inverted = False
    dither = str(params.get("dither", "adaptive_text") or "adaptive_text")

    if auto_dark and dither != "outline":
        valid_pixels = gray[valid_mask]
        mean_luma = float(valid_pixels.mean()) if valid_pixels.size else 0.0
        if mean_luma > 135.0:
            gray = 255 - gray
            auto_inverted = True

    # 2) 伽马校正
    gamma = float(params.get("gamma", 0.9) or 0.9)
    if abs(gamma - 1.0) > 1e-3:
        gray = apply_gamma(gray, gamma)

    # 3) 锐化/边缘/抖动/二值化
    threshold = max(0, min(255, int(params.get("threshold", 120))))
    if dither == "outline":
        # 极低发热线稿模式：平滑去噪 + 自适应 Canny 边缘
        blurred = cv2.GaussianBlur(gray, (3, 3), 0)
        low_t = max(15, int(threshold * 0.55))
        high_t = max(low_t + 25, int(threshold * 1.45))
        edges = cv2.Canny(blurred, low_t, high_t)
        bits = (edges > 0).astype(np.uint8)
    elif dither == "adaptive_text":
        # 文档/界面极清暗底：先针对亮文字增强，再用自适应局部阈值提取笔画
        # 确保背景暗、笔画亮：比较局部均值，突出比背景更亮的内容
        c_bias = int(round((threshold - 128) * 0.14)) - 7
        adap = cv2.adaptiveThreshold(
            gray,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            15,
            -c_bias,
        )
        # 抑制纯黑底里的微弱噪点
        bits = ((adap > 0) & (gray >= max(24, threshold // 3))).astype(np.uint8)
    elif dither == "bayer4":
        # 融合阈值偏移到有序矩阵，无跨带误差扩散
        shift = float(threshold - 128)
        bits = ((gray.astype(np.float32) - shift) > _BAYER4_THR).astype(np.uint8)
    elif dither == "fs_banded":
        # 按 16px 带独立 FS 抖动
        if threshold != 128:
            adj = np.clip(gray.astype(np.int16) + (128 - threshold), 0, 255).astype(np.uint8)
        else:
            adj = gray
        bits = _fs_banded(adj)
    elif dither == "fs":
        if threshold != 128:
            adj = np.clip(gray.astype(np.int16) + (128 - threshold), 0, 255).astype(np.uint8)
        else:
            adj = gray
        img_1 = Image.fromarray(adj, mode="L").convert("1", dither=Image.Dither.FLOYDSTEINBERG)
        bits = np.asarray(img_1, dtype=np.uint8)
    else:  # "none" 纯阈值二值化
        bits = (gray >= threshold).astype(np.uint8)

    # 4) 用户手动反色（仅作用于有效区，保持安全区外圈恒黑省电！）
    if params.get("invert"):
        bits = np.where(valid_mask, 1 - bits, 0).astype(np.uint8)
    else:
        bits = np.where(valid_mask, bits, 0).astype(np.uint8)

    # 5) 省电稀疏点阵（棋盘 / 隔行）
    eco_pattern = str(params.get("eco_pattern", "off") or "off")
    if eco_pattern == "checker":
        bits = bits & _CHECKER_MASK
    elif eco_pattern == "scanline":
        bits = bits & _SCANLINE_MASK

    # 6) 硬性点亮率上限保护（防过热兜底）
    lit_cap = float(params.get("lit_cap_pct", 0) or 0)
    cap_triggered = False
    if lit_cap > 0:
        cur_ratio = float(bits.mean()) * 100.0
        if cur_ratio > lit_cap:
            # 若点亮率 > 52%，优先尝试翻转有效区为暗底
            if cur_ratio > 52.0:
                flipped = np.where(valid_mask, 1 - bits, 0).astype(np.uint8)
                if float(flipped.mean()) * 100.0 < cur_ratio:
                    bits = flipped
                    auto_inverted = not auto_inverted
                    cap_triggered = True
                    cur_ratio = float(bits.mean()) * 100.0
            # 若仍高于上限，叠加棋盘稀疏直接压半
            if cur_ratio > lit_cap and eco_pattern == "off":
                bits = bits & _CHECKER_MASK
                cap_triggered = True

    payload = np.packbits(bits, axis=1).tobytes()
    lit_px, lit_ratio = lit_stats(payload)
    encode_ms = (time.perf_counter() - t0) * 1000.0
    return payload, {
        "encode_ms": round(encode_ms, 2),
        "lit_pixels": lit_px,
        "lit_ratio": round(lit_ratio * 100.0, 1),
        "auto_inverted": auto_inverted,
        "cap_triggered": cap_triggered,
    }


def capture_and_encode(params: Dict[str, Any]) -> Tuple[bytes, float, Dict[str, Any]]:
    rgb, cap_ms = grab_source_rgb(params)
    payload, meta = encode_rgb_to_1bpp(rgb, params)
    return payload, cap_ms, meta


# ---------------------------------------------------------------------------
# 画板 / 图片导入转换
# ---------------------------------------------------------------------------
def pack_png_to_payload(data_url: str, threshold: int = 128, invert: bool = False) -> bytes:
    """Canvas PNG (data URL 或 base64) -> 640x480 1bpp payload (1=白/点亮, 0=黑/熄灭)。"""
    if "," in data_url:
        data_url = data_url.split(",", 1)[1]
    raw = base64.b64decode(data_url)
    img = Image.open(io.BytesIO(raw)).convert("L")
    if img.size != (W, H):
        img = img.resize((W, H), Image.Resampling.BILINEAR)
    gray = np.asarray(img, dtype=np.uint8)
    bits = (gray >= threshold).astype(np.uint8)
    if invert:
        bits = 1 - bits
    return np.packbits(bits, axis=1).tobytes()


def convert_uploaded_image(data_url: str, mode: str = "eco_dark", threshold: int = 128, invert: bool = False) -> Tuple[bytes, str, Dict[str, Any]]:
    """把任意上传/粘贴图片转换为 640x480 黑底省电 1bpp，返回 (payload, preview_data_url, meta)。"""
    if "," in data_url:
        data_url = data_url.split(",", 1)[1]
    raw = base64.b64decode(data_url)
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    rgb = np.asarray(img, dtype=np.uint8)

    params: Dict[str, Any] = {
        "fit": "contain",
        "safe_scale": 100,
        "threshold": threshold,
        "invert": invert,
        "gamma": 0.95,
        "auto_dark": mode in ("eco_dark", "adaptive_text"),
        "dither": "adaptive_text" if mode == "eco_dark" else mode,
        "eco_pattern": "off",
        "lit_cap_pct": 0,
    }
    payload, meta = encode_rgb_to_1bpp(rgb, params)
    bits = np.unpackbits(np.frombuffer(payload, dtype=np.uint8).reshape(H, STRIDE), axis=1)[:, :W]
    out_img = Image.fromarray((bits * 255).astype(np.uint8), mode="L")
    buf = io.BytesIO()
    out_img.save(buf, format="PNG")
    preview_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    return payload, preview_url, meta


# ---------------------------------------------------------------------------
# 中文字体探测 & 低发热光波导提词器 / 大字看板渲染
# ---------------------------------------------------------------------------
_CJK_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\Deng.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\arial.ttf",
]


@lru_cache(maxsize=32)
def get_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = max(12, min(96, int(size)))
    for path in _CJK_FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def wrap_text_lines(text: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
    """按实际像素宽度支持中英文混排折行（保留英文/数字整词，避免单词被拆断）。"""
    import re

    dummy = Image.new("L", (1, 1), 0)
    draw = ImageDraw.Draw(dummy)
    token_re = re.compile(r"[A-Za-z0-9_.\-/:%]+|\s+|.")

    @lru_cache(maxsize=1024)
    def text_w(s: str) -> int:
        if not s:
            return 0
        bbox = draw.textbbox((0, 0), s, font=font)
        return bbox[2] - bbox[0]

    lines: List[str] = []
    for raw_para in (text or "").replace("\r\n", "\n").split("\n"):
        if not raw_para:
            lines.append("")
            continue
        cur = ""
        for tok in token_re.findall(raw_para):
            if not cur and tok.isspace():
                continue
            candidate = cur + tok
            if text_w(candidate) <= max_width:
                cur = candidate
                continue
            if cur:
                lines.append(cur.rstrip())
                cur = ""
            if tok.isspace():
                continue
            if text_w(tok) <= max_width:
                cur = tok
            else:
                # 单个超长英文词超过整行宽度时退化为按字符切分
                for ch in tok:
                    if cur and text_w(cur + ch) > max_width:
                        lines.append(cur)
                        cur = ch
                    else:
                        cur += ch
        if cur:
            lines.append(cur.rstrip())
    return lines or [""]


@lru_cache(maxsize=8)
def _prompter_lines(text: str, font_size: int, usable_width: int) -> Tuple[str, ...]:
    return tuple(wrap_text_lines(text, get_cjk_font(font_size), usable_width))


def render_teleprompter_payload(
    text: str,
    *,
    title: str = "提词器",
    font_size: int = 34,
    line_spacing: float = 1.38,
    scroll_line: int = 0,
    show_header: bool = True,
    show_progress: bool = True,
    align: str = "left",
    margin_x: int = 36,
) -> Tuple[bytes, Dict[str, Any]]:
    """将长文本渲染为极低发热纯黑底白字 640x480 1bpp 光波导画面。"""
    img = Image.new("L", (W, H), 0)
    draw = ImageDraw.Draw(img)

    font = get_cjk_font(font_size)
    small_font = get_cjk_font(18)

    top_y = 22
    if show_header:
        header_left = title[:18] if title else "MYVU 提词"
        clock = time.strftime("%H:%M")
        draw.text((margin_x, 14), header_left, fill=255, font=small_font)
        cw = draw.textbbox((0, 0), clock, font=small_font)[2]
        draw.text((W - margin_x - cw, 14), clock, fill=255, font=small_font)
        draw.line([(margin_x, 42), (W - margin_x, 42)], fill=255, width=1)
        top_y = 56

    bottom_limit = H - (34 if show_progress else 20)
    usable_w = max(120, W - margin_x * 2)
    lines = _prompter_lines(text, font_size, usable_w)

    line_h = max(font_size + 6, int(round(font_size * max(1.1, min(2.2, line_spacing)))))
    visible_lines = max(1, (bottom_limit - top_y) // line_h)
    max_scroll = max(0, len(lines) - visible_lines)
    cur_scroll = max(0, min(int(scroll_line), max_scroll))

    y = top_y
    for idx in range(cur_scroll, min(len(lines), cur_scroll + visible_lines)):
        line = lines[idx]
        if align == "center":
            lw = draw.textbbox((0, 0), line, font=font)[2]
            x = max(margin_x, (W - lw) // 2)
        else:
            x = margin_x
        # 首行左侧绘制小指示三角，方便视线快速定位
        if idx == cur_scroll and line.strip():
            cy = y + font_size // 2 + 2
            draw.polygon([(margin_x - 18, cy - 6), (margin_x - 18, cy + 6), (margin_x - 8, cy)], fill=255)
        draw.text((x, y), line, fill=255, font=font)
        y += line_h

    if show_progress:
        # 避开固件最底部 y=472..479 的 8px 诊断状态条
        bar_y = H - 20
        draw.line([(margin_x, bar_y), (W - margin_x, bar_y)], fill=255, width=1)
        if len(lines) > 0:
            ratio = (cur_scroll + visible_lines) / float(len(lines))
            ratio = max(0.05, min(1.0, ratio))
            fill_x = margin_x + int((W - margin_x * 2) * ratio)
            draw.rectangle([margin_x, bar_y - 3, fill_x, bar_y + 2], fill=255)

    gray = np.asarray(img, dtype=np.uint8)
    bits = (gray >= 120).astype(np.uint8)
    payload = np.packbits(bits, axis=1).tobytes()
    lit_px, lit_ratio = lit_stats(payload)
    return payload, {
        "total_lines": len(lines),
        "visible_lines": visible_lines,
        "scroll_line": cur_scroll,
        "max_scroll": max_scroll,
        "lit_pixels": lit_px,
        "lit_ratio": round(lit_ratio * 100.0, 1),
    }


def render_hud_card_payload(
    headline: str,
    subtext: str = "",
    *,
    show_clock: bool = True,
    big_clock: bool = False,
) -> Tuple[bytes, Dict[str, Any]]:
    """极简低发热 HUD 便签 / 时钟看板（点亮率通常 < 8%）。"""
    img = Image.new("L", (W, H), 0)
    draw = ImageDraw.Draw(img)

    if big_clock:
        f_clock = get_cjk_font(88)
        f_date = get_cjk_font(26)
        f_note = get_cjk_font(28)
        now_t = time.strftime("%H:%M")
        now_d = time.strftime("%Y-%m-%d  %a")
        tw = draw.textbbox((0, 0), now_t, font=f_clock)[2]
        dw = draw.textbbox((0, 0), now_d, font=f_date)[2]
        draw.text(((W - tw) // 2, 74), now_t, fill=255, font=f_clock)
        draw.text(((W - dw) // 2, 188), now_d, fill=255, font=f_date)
        draw.line([(96, 240), (W - 96, 240)], fill=255, width=2)
        note_lines = wrap_text_lines(headline or subtext, f_note, W - 96)[:4]
        y = 268
        for ln in note_lines:
            lw = draw.textbbox((0, 0), ln, font=f_note)[2]
            draw.text(((W - lw) // 2, y), ln, fill=255, font=f_note)
            y += 40
    else:
        f_head = get_cjk_font(40)
        f_sub = get_cjk_font(26)
        f_small = get_cjk_font(18)
        if show_clock:
            ts = time.strftime("%H:%M:%S")
            tw = draw.textbbox((0, 0), ts, font=f_small)[2]
            draw.text((W - 36 - tw, 18), ts, fill=255, font=f_small)
        draw.rounded_rectangle([24, 52, W - 24, H - 30], radius=16, outline=255, width=2)
        h_lines = wrap_text_lines(headline or "MYVU 看板", f_head, W - 96)[:3]
        y = 82
        for ln in h_lines:
            draw.text((48, y), ln, fill=255, font=f_head)
            y += 52
        if subtext:
            y += 12
            draw.line([(48, y), (W - 48, y)], fill=255, width=1)
            y += 20
            for ln in wrap_text_lines(subtext, f_sub, W - 96)[:6]:
                draw.text((48, y), ln, fill=255, font=f_sub)
                y += 38

    gray = np.asarray(img, dtype=np.uint8)
    bits = (gray >= 120).astype(np.uint8)
    payload = np.packbits(bits, axis=1).tobytes()
    lit_px, lit_ratio = lit_stats(payload)
    return payload, {"lit_pixels": lit_px, "lit_ratio": round(lit_ratio * 100.0, 1)}
