"""MYVU Studio 核心控制器：多后端传输、离线模拟器、生产者-消费者投屏流水线与设备管理。

核心改进：
  * 统一传输后端：simulator（离线虚拟眼镜）/ ble（实机 BLE）/ rfcomm（实机双通道高速）
  * 生产者-消费者异步流水线：后台线程抓屏编码与 asyncio 发送完全解耦，永不积压旧帧
  * 智能静止休眠（Idle Throttling）：0 变化带零蓝牙发射，静止自动降采样频次
  * 跨模式共享帧状态与单调序列号：投屏 / 画板 / 提词 / 卡片 / 黑屏切换零残影
  * 自动热负载监控与控温保护联动（点亮率过高自动降亮度保护）
  * 直接集成蓝牙开关、BLE 扫描、原生设备控制、通知/提词、在线截屏归档（免断线）
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import queue
import sys
import threading
import time
import traceback

import numpy as np
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from mvb1 import (
    ACTION_JSON,
    BAND_H,
    FRAME_BYTES,
    H,
    STRIDE,
    TOTAL_BANDS,
    VirtualLens,
    W,
    black_payload,
    encode_band,
    lit_stats,
    plan_band_updates,
    starry_body,
)
from vision import (
    PRESETS,
    capture_and_encode,
    convert_uploaded_image,
    decode_image_bytes_to_rgb,
    encode_rgb_to_1bpp,
    list_monitors,
    list_windows,
    pack_png_to_payload,
    probe_desktop_capture,
    render_hud_card_payload,
    render_teleprompter_payload,
)

FW_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROJECT = FW_ROOT / "runtime" / "proj"
EXPORTS_DIR = FW_ROOT / "build" / "out" / "glass-exports"
CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
DEFAULT_ADDRESS = ""

# 模拟眼镜各带宽档位参数：(每秒字节数, 每条消息固定延迟秒)
SIM_BANDWIDTH_PROFILES: Dict[str, Tuple[float, float]] = {
    "ble_12k": (12_000.0, 0.025),
    "ble_24k": (24_000.0, 0.015),
    "rfcomm_80k": (80_000.0, 0.006),
    "unlimited": (0.0, 0.0),
}

DEFAULT_STREAM_PARAMS: Dict[str, Any] = {
    "preset": "eco_dark",
    "source": "browser",        # browser | screen | monitor | window | test_card
    "monitor_index": 0,
    "window_title": "",
    "roi_x": 0,
    "roi_y": 0,
    "roi_w": 100,
    "roi_h": 100,
    "fit": "contain",           # contain | crop | stretch
    "safe_scale": 92,           # 50..100 %
    "dither": "adaptive_text",  # adaptive_text | outline | bayer4 | fs_banded | fs | none
    "auto_dark": True,
    "gamma": 0.95,
    "threshold": 128,
    "invert": False,
    "eco_pattern": "off",       # off | checker | scanline
    "lit_cap_pct": 35,          # 0=关闭，10..80 点亮率上限保护
    "fps": 4.0,
    "chunk_delay_ms": 1,
    "mode": "auto",             # auto | band_delta | full_band
    "coalesce_bands": True,     # 合并相邻变化带（加速关键）
    "max_gap_bands": 1,         # 间隔 <=1 个干净带一并合并
    "noise_px_threshold": 24,   # 单带噪点死区像素数
    "full_every": 0,            # 0=不强制周期整帧（减少无谓带宽浪费）
    "idle_throttle": True,      # 静止自动跳过发送并降频
    "idle_blackout_s": 8.0,     # 画面静止超过 N 秒发送全黑帧降温（0=关闭）
    "thermal_guard": True,      # 持续高热负载自动临时降亮度
}

DEFAULT_DEVICE_SETTINGS: Dict[str, Any] = {
    "brightness": 5,
    "volume": 8,
    "screen_off_time": 1800,
    "wear_detection": False,
    "zen_mode": True,
    "air_mode": False,
    "music_tp_control": False,
    "standby_position": 0,
    "wifi": False,
}


class EventBus:
    """线程安全 SSE 事件广播器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: List["queue.Queue[Tuple[str, dict]]"] = []

    def subscribe(self) -> "queue.Queue[Tuple[str, dict]]":
        q: "queue.Queue[Tuple[str, dict]]" = queue.Queue(maxsize=48)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue[Tuple[str, dict]]") -> None:
        with self._lock:
            try:
                self._subs.remove(q)
            except ValueError:
                pass

    def publish(self, event: str, data: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait((event, data))
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait((event, data))
                except queue.Full:
                    pass


class MyvuController:
    """MYVU Studio 全局业务与传输核心控制器。"""

    def __init__(
        self,
        address: str = DEFAULT_ADDRESS,
        project_root: Path = DEFAULT_PROJECT,
        initial_backend: str = "simulator",
    ) -> None:
        self.project_root = Path(project_root)
        self.lock = threading.RLock()
        self.bus = EventBus()

        # 核心配置
        self.address = address
        self.backend = initial_backend if initial_backend in ("simulator", "ble", "rfcomm") else "simulator"
        self.sim_bandwidth = "ble_24k"
        self.params: Dict[str, Any] = dict(DEFAULT_STREAM_PARAMS)
        self.device: Dict[str, Any] = dict(DEFAULT_DEVICE_SETTINGS)
        self.preview_style = "waveguide"  # waveguide | mono | heatmap

        # 加载持久化配置（命令行显式指定的 address/backend 优先）
        self._load_config()

        # 探测本机后台直抓权限；若当前服务运行在后台受限会话，自动优先选用“浏览器共享屏幕”
        cap_ok, cap_reason = probe_desktop_capture()
        self.desktop_capture_ok = cap_ok
        self.desktop_capture_reason = "" if cap_ok else cap_reason
        if cap_ok and self.params.get("source") == "browser":
            # 能直接抓桌面时优先本机直抓（内嵌浏览器不支持 getDisplayMedia）
            self.params["source"] = "screen"
        elif not cap_ok and self.params.get("source") in ("screen", "monitor", "window"):
            self.params["source"] = "browser"

        # 运行态
        self.running = False
        self.browser_streaming = False
        self._browser_fps_times: Deque[float] = deque(maxlen=60)
        self._browser_frame_idx = 0
        self._browser_epoch = 0
        self.connecting = False
        self.active_mode = "idle"  # idle | stream | draw | prompter | hud | blackout
        self.sim_connected = False
        self.rfcomm_active = False
        self.thermal_throttled = False
        self._saved_brightness: Optional[int] = None
        self._hot_since: Optional[float] = None

        # 底层连接对象
        self.session = None
        self.ble_client = None
        self.relay_client = None
        self._active_share_receiver = None
        self._active_share_done: Optional[asyncio.Event] = None
        self._active_share_stats: Dict[str, Any] = {}

        # 共享帧状态 & 虚拟/影子显存
        self.lens = VirtualLens()
        self._last_sent_payload: Optional[bytes] = None
        self._idle_reference: Optional[bytes] = None
        self._seq = 0
        self._app_msg_id = 5000
        self._frame_version = 0

        # 提词器状态
        self.prompter: Dict[str, Any] = {
            "title": "演讲提词",
            "text": (
                "欢迎使用 MYVU Studio 集成控制台。\n"
                "当前处于极低发热黑底光波导模式，仅有白色文字笔画点亮，发热量极低且对比度锐利。\n\n"
                "提示：你可以使用上下键、翻页按钮或开启自动滚动来控制提词进度。\n"
                "当眼镜完成充电后，在顶部栏一键切换到“实机 BLE”或“实机高速 RFCOMM”即可无缝接管真机。"
            ),
            "font_size": 32,
            "line_spacing": 1.38,
            "scroll_line": 0,
            "total_lines": 0,
            "visible_lines": 0,
            "max_scroll": 0,
            "align": "left",
            "auto_scroll": False,
            "scroll_interval_s": 2.5,
        }

        # 统计与遥测
        self.stats: Dict[str, Any] = {
            "frames": 0,
            "skipped_frames": 0,
            "idle_blackout": False,
            "fps": 0.0,
            "capture_ms": 0.0,
            "encode_ms": 0.0,
            "send_ms": 0.0,
            "bytes": 0,
            "kbps": 0.0,
            "bands": 0,
            "dirty_bands": 0,
            "is_full": False,
            "saved_pct": 0.0,
            "total_bytes_sent": 0,
            "total_bytes_saved": 0,
            "lit_ratio": 0.0,
            "lit_pixels": 0,
            "thermal_index": 0.0,
            "est_temp_c": 28.0,
            "thermal_level": "cool",
            "auto_inverted": False,
            "cap_triggered": False,
            "seq": 0,
            "last_error": "",
            "started_at": 0.0,
        }
        self.history: Deque[dict] = deque(maxlen=60)
        self.logs: Deque[str] = deque(maxlen=200)
        self.notifications_log: Deque[dict] = deque(maxlen=30)
        self.scan_results: List[dict] = []
        self.device_info: Dict[str, Any] = {
            "name": "MYVU 模拟眼镜",
            "battery": 100,
            "firmware": "FWC_STREAM6 / MVB1",
            "transport": "simulator",
        }

        # 异步事件循环线程
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="myvu-asyncio", daemon=True)
        self._tx_lock: Optional[asyncio.Lock] = None
        self._connect_lock: Optional[asyncio.Lock] = None
        self._stream_task: Optional[asyncio.Task] = None
        self._prompter_task: Optional[asyncio.Task] = None
        self._telemetry_task: Optional[asyncio.Task] = None
        self._tx_bytes_window: Deque[Tuple[float, int]] = deque(maxlen=200)

        # 渲染初始低发热欢迎画面到模拟显存，方便离线刚打开就有直观效果
        init_payload, init_meta = render_hud_card_payload(
            "MYVU Studio 已就绪",
            "当前为离线模拟模式 · 点亮率极低\n可体验投屏降热优化、画板、提词与热力图",
            show_clock=True,
        )
        self._write_initial_preview(init_payload, init_meta)

    def _write_initial_preview(self, payload: bytes, meta: dict) -> None:
        band = encode_band(0, 0, W, H, 0, payload, last=True)
        self.lens.ingest_mvb1(band)
        self.lens.packets_ok = 0
        self.lens.total_rx_bytes = 0
        self.lens.band_last_ts.fill(0.0)
        self.stats["lit_ratio"] = meta.get("lit_ratio", 0.0)
        self.stats["lit_pixels"] = meta.get("lit_pixels", 0)

    # -----------------------------------------------------------------------
    # 配置持久化
    # -----------------------------------------------------------------------
    def _load_config(self) -> None:
        if not CONFIG_PATH.exists():
            return
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data.get("params"), dict):
                for k, v in data["params"].items():
                    if k in self.params:
                        self.params[k] = v
            if isinstance(data.get("device"), dict):
                for k, v in data["device"].items():
                    if k in self.device:
                        self.device[k] = v
            if data.get("sim_bandwidth") in SIM_BANDWIDTH_PROFILES:
                self.sim_bandwidth = data["sim_bandwidth"]
            if data.get("preview_style") in ("waveguide", "mono", "heatmap"):
                self.preview_style = data["preview_style"]
            if not self.address and isinstance(data.get("address"), str) and data["address"].strip():
                self.address = data["address"].strip()
        except Exception:
            pass

    def save_config(self) -> None:
        try:
            with self.lock:
                payload = {
                    "address": self.address,
                    "backend": self.backend,
                    "sim_bandwidth": self.sim_bandwidth,
                    "preview_style": self.preview_style,
                    "params": dict(self.params),
                    "device": dict(self.device),
                }
            CONFIG_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # -----------------------------------------------------------------------
    # 日志与生命周期
    # -----------------------------------------------------------------------
    def log(self, msg: str, level: str = "info") -> None:
        line = f"{time.strftime('%H:%M:%S')}  {msg}"
        with self.lock:
            self.logs.append(line)
        print(line, flush=True)
        self.bus.publish("log", {"line": line, "level": level})

    def launch(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()
            self._loop_ready.wait(timeout=5.0)
            # 离线模拟模式启动即默认连通，打开页面立即可玩
            if self.backend == "simulator":
                self.connect_async()

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._tx_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._telemetry_task = self._loop.create_task(self._telemetry_loop())
        self._loop_ready.set()
        self._loop.run_forever()

    def shutdown(self) -> None:
        if self._loop is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(), self._loop)
            fut.result(timeout=8.0)
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass

    async def _shutdown_async(self) -> None:
        await self._stop_stream_async()
        await self._stop_prompter_scroll_async()
        if self._telemetry_task:
            self._telemetry_task.cancel()
        await self._disconnect_async()

    # -----------------------------------------------------------------------
    # 连接状态 & 后端切换
    # -----------------------------------------------------------------------
    @property
    def is_connected(self) -> bool:
        if self.backend == "simulator":
            return self.sim_connected
        return bool(self.ble_client is not None and self.ble_client.is_connected)

    def _active_tx_client(self):
        """实机模式下返回用于下发数据的客户端（RFCOMM 优先或 BLE）。"""
        if self.backend == "rfcomm" and self.relay_client is not None and self.relay_client.is_connected:
            return self.relay_client
        return self.ble_client

    def _broadcast_state(self) -> None:
        self.bus.publish("state", self.get_state_snapshot(include_logs=False))

    def set_backend(self, backend: str, address: Optional[str] = None, sim_bandwidth: Optional[str] = None) -> dict:
        if backend not in ("simulator", "ble", "rfcomm"):
            raise ValueError(f"不支持的后端模式：{backend}")
        need_reconnect = False
        with self.lock:
            changed_backend = backend != self.backend
            if address and address.strip():
                if address.strip() != self.address:
                    self.address = address.strip()
                    changed_backend = True
            if sim_bandwidth and sim_bandwidth in SIM_BANDWIDTH_PROFILES:
                self.sim_bandwidth = sim_bandwidth
            if changed_backend:
                need_reconnect = True
        if need_reconnect:
            self.disconnect()
            with self.lock:
                self.backend = backend
                self._last_sent_payload = None
                if backend == "simulator":
                    self.device_info = {
                        "name": "MYVU 模拟眼镜",
                        "battery": 100,
                        "firmware": "FWC_STREAM6 / MVB1",
                        "transport": "simulator",
                    }
            self.log(f"已切换运行后端 -> {backend}")
            if backend == "simulator":
                self.connect_async()
        self.save_config()
        self._broadcast_state()
        return self.get_state_snapshot(include_logs=False)

    def _import_runtime_modules(self):
        proj_str = str(self.project_root)
        vendor_str = str(self.project_root / "vendor" / "Meizu-Myvu-Client" / "python")
        if proj_str not in sys.path:
            sys.path.insert(0, proj_str)
        if vendor_str not in sys.path:
            sys.path.insert(0, vendor_str)
        import lab  # type: ignore
        import glass_export  # type: ignore
        import glass_share  # type: ignore

        return lab, glass_export, glass_share

    def _make_ble_class(self, lab, glass_export, glass_share):
        ctrl = self

        class StudioBleClient(lab.BleClient):
            def _on_disconnect(self, client) -> None:
                super()._on_disconnect(client)
                ctrl.rfcomm_active = False
                ctrl.log("BLE 连接已由眼镜端断开", level="warn")
                ctrl._broadcast_state()

            async def _on_relay_frame(self, frame):
                # 若当前处于在线截屏模式，优先拦截 category 5 ShareAbility 帧
                if ctrl._active_share_receiver is not None:
                    try:
                        shared = glass_export.share_payload(frame)
                    except ValueError:
                        shared = None
                    if shared is not None:
                        body, wrapped = shared
                        try:
                            message = glass_share.parse_share(body)
                            if wrapped is not None and wrapped.need_callback:
                                self.seq.last_recv_id = max(self.seq.last_recv_id, wrapped.msg_id)
                                await self._transport_send(self.seq.ack_frame(wrapped))
                            ctrl._active_share_stats["share_messages"] = (
                                ctrl._active_share_stats.get("share_messages", 0) + 1
                            )
                            answer = ctrl._active_share_receiver.handle(message)
                            await self._transport_send(glass_share.share_frame(answer))
                            if ctrl._active_share_receiver.complete is not None or ctrl._active_share_receiver.error:
                                if ctrl._active_share_done is not None:
                                    ctrl._active_share_done.set()
                        except Exception as exc:
                            ctrl._active_share_stats["error"] = f"{type(exc).__name__}: {exc}"
                            if ctrl._active_share_done is not None:
                                ctrl._active_share_done.set()
                        return
                await super()._on_relay_frame(frame)

            def _on_app_message(self, payload):
                if ctrl._active_share_receiver is not None:
                    try:
                        from myvu.applayer import _find_json_objects  # type: ignore

                        for cand in _find_json_objects(payload.decode("utf-8", "replace")):
                            val = json.loads(cand)
                            if isinstance(val, dict) and val.get("action") in ("screenshot", "user_feedback"):
                                replies = ctrl._active_share_stats.setdefault("json_replies", [])
                                if len(replies) < 20:
                                    replies.append(val)
                    except Exception:
                        pass
                super()._on_app_message(payload)

        return StudioBleClient

    async def _connect_async(self) -> None:
        assert self._connect_lock is not None
        async with self._connect_lock:
            if self.is_connected:
                return
            with self.lock:
                self.connecting = True
                self.stats["last_error"] = ""
            self._broadcast_state()
            try:
                if self.backend == "simulator":
                    await asyncio.sleep(0.12)
                    with self.lock:
                        self.sim_connected = True
                        self.rfcomm_active = self.sim_bandwidth == "rfcomm_80k"
                        self._last_sent_payload = None
                        self.device_info = {
                            "name": "MYVU 模拟眼镜",
                            "battery": 96,
                            "firmware": "FWC_STREAM6 / MVB1 环回",
                            "transport": f"simulator ({self.sim_bandwidth})",
                        }
                    self.log(f"模拟眼镜已连接（带宽配置：{self.sim_bandwidth}）")
                    return

                lab, glass_export, glass_share = self._import_runtime_modules()
                ble_cls = self._make_ble_class(lab, glass_export, glass_share)
                want_full = self.backend == "rfcomm"
                self.log(
                    f"正在连接实机 {self.address}（{'BLE + RFCOMM 双通道' if want_full else 'BLE 直连'}）..."
                )
                session = lab.Session(ble_factory=ble_cls)
                last_exc: Optional[Exception] = None
                for attempt in range(1, 3):
                    try:
                        await asyncio.wait_for(session.connect(self.address, full=want_full), timeout=65)
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if want_full:
                            self.log(f"RFCOMM 双通道连接失败（{exc}），尝试降级为 BLE 直连...", level="warn")
                            try:
                                await asyncio.wait_for(session.connect(self.address, full=False), timeout=60)
                                last_exc = None
                                break
                            except Exception as exc2:
                                last_exc = exc2
                        self.log(f"蓝牙连接失败（第 {attempt}/2 次）：{last_exc}", level="warn")
                        await asyncio.sleep(1.5)
                if last_exc is not None:
                    raise RuntimeError(f"蓝牙连接失败：{last_exc}")

                self.session = session
                self.ble_client = session.ble
                self.relay_client = session.relay
                self.rfcomm_active = bool(session.relay and session.relay.is_connected)
                self._last_sent_payload = None

                dev = (self.ble_client.peer_info or {}).get("device") or {}
                with self.lock:
                    self.device_info = {
                        "name": dev.get("name") or "MYVU Glasses",
                        "battery": dev.get("battery", "--"),
                        "firmware": "FWC_STREAM6 / MVB1",
                        "transport": "RFCOMM + BLE" if self.rfcomm_active else "BLE",
                    }
                self.log(
                    f"实机已连接：{self.device_info['name']}（电量 {self.device_info['battery']}%，通道 {self.device_info['transport']}）"
                )
                await self._apply_device_defaults_async()
            except Exception as exc:
                with self.lock:
                    self.stats["last_error"] = f"{type(exc).__name__}: {exc}"
                self.log(f"连接失败：{exc}", level="error")
                raise
            finally:
                with self.lock:
                    self.connecting = False
                self._broadcast_state()

    async def _apply_device_defaults_async(self) -> None:
        if self.backend == "simulator" or self.ble_client is None or not self.ble_client.is_connected:
            return
        with self.lock:
            dev = dict(self.device)
        try:
            await self.ble_client.set_screen_off_time(int(dev["screen_off_time"]))
            await self.ble_client.set_wear_detection(bool(dev["wear_detection"]))
            await self.ble_client.set_zen_mode(bool(dev["zen_mode"]))
            await self.ble_client.set_brightness(int(dev["brightness"]))
            self.log(
                f"已下发默认眼镜设置：亮度={dev['brightness']} 息屏={dev['screen_off_time']}s "
                f"佩戴检测={'开' if dev['wear_detection'] else '关'} 禅定={'开' if dev['zen_mode'] else '关'}"
            )
        except Exception as exc:
            self.log(f"默认设置下发跳过：{exc}", level="warn")

    def connect_async(self) -> None:
        if self._loop is None:
            return

        async def _job():
            try:
                await self._connect_async()
            except Exception:
                pass

        self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_job()))

    async def _disconnect_async(self) -> None:
        await self._stop_stream_async()
        await self._stop_prompter_scroll_async()
        if self.session is not None:
            try:
                await self.session.close()
            except Exception as exc:
                self.log(f"断开连接异常：{exc}", level="warn")
        self.session = None
        self.ble_client = None
        self.relay_client = None
        self.sim_connected = False
        self.rfcomm_active = False
        self._last_sent_payload = None
        self.active_mode = "idle"
        self.log("设备连接已断开")
        self._broadcast_state()

    def disconnect(self) -> None:
        if self._loop is None:
            return
        fut = asyncio.run_coroutine_threadsafe(self._disconnect_async(), self._loop)
        try:
            fut.result(timeout=20.0)
        except Exception as exc:
            self.log(f"断开超时：{exc}", level="warn")

    # -----------------------------------------------------------------------
    # 核心底层帧发送（全模式统一走此处，保证序列号一致 + 零残影 + 热监控）
    # -----------------------------------------------------------------------
    async def _transmit_starry_body(self, body: bytes) -> None:
        if self.backend == "simulator":
            bps, msg_lat = SIM_BANDWIDTH_PROFILES.get(self.sim_bandwidth, (24_000.0, 0.015))
            if bps > 0:
                await asyncio.sleep(msg_lat + len(body) / bps)
            # 完整解包验证 MVB1 + CRC32 并写入虚拟显存
            self.lens.ingest_starry_body(body)
            return

        # Pixel frames go through the BLE launcher ingress. The optional RFCOMM
        # session remains available to native features such as the teleprompter.
        client = self.ble_client
        if client is None or not client.is_connected:
            raise RuntimeError("设备未连接，请先连接眼镜")
        await client.send_relay_data(body, need_callback=0)
        # 同步更新本地影子显存，使右侧镜片监视器与热力图准确同步
        self.lens.ingest_starry_body(body)

    async def _send_payload_async(
        self,
        payload: bytes,
        *,
        source_tag: str,
        force_full: bool = False,
        mode: Optional[str] = None,
        coalesce: Optional[bool] = None,
        max_gap: Optional[int] = None,
        noise_px_threshold: int = 0,
        chunk_delay_ms: float = 0.0,
        capture_ms: float = 0.0,
        encode_ms: float = 0.0,
        extra_meta: Optional[dict] = None,
        browser_ticket: Optional[Tuple[int, int]] = None,
    ) -> dict:
        if not self.is_connected:
            raise RuntimeError("设备未连接，请先在顶部栏点击“连接”")
        assert self._tx_lock is not None
        async with self._tx_lock:
            with self.lock:
                if browser_ticket is not None and (
                    not self.browser_streaming or browser_ticket != (self._browser_epoch, self._browser_frame_idx)
                ):
                    return {"skipped": True, "superseded": True, "bytes": 0}
                params = dict(self.params)
            eff_mode = mode or params.get("mode", "auto")
            eff_coalesce = params.get("coalesce_bands", True) if coalesce is None else coalesce
            eff_gap = int(params.get("max_gap_bands", 1) if max_gap is None else max_gap)

            idle_blackout = source_tag == "idle_blackout"
            if idle_blackout:
                idle_limit = float(params.get("idle_blackout_s", 0))
                if (not self.running or self._idle_reference is not None or idle_limit <= 0
                        or self._last_sent_payload is None or time.time() - self._last_meaningful_ts < idle_limit):
                    return {"skipped": True}
            if source_tag != "stream" and not idle_blackout:
                self._idle_reference = None
                # 手动内容（画板 / HUD / 提词器 / 通知 / 黑屏）优先，且会唤醒实时投屏
                self._idle_blacked = False
                self._last_meaningful_ts = time.time()
            plan = plan_band_updates(
                payload,
                self._idle_reference if source_tag == "stream" and self._idle_reference is not None else self._last_sent_payload,
                mode=eff_mode,
                force_full=force_full,
                coalesce=bool(eff_coalesce),
                max_gap=eff_gap,
                noise_px_threshold=noise_px_threshold,
                chunk_delay_ms=chunk_delay_ms,
            )

            plan_meaningful = (
                plan.is_full
                or len(plan.dirty_bands) >= 3
                or sum(len(chunk.payload) for chunk in plan.chunks) >= 6000
            )
            if self._idle_reference is not None and source_tag == "stream":
                # During blackout compare against the last visible source, so a still
                # bright page stays asleep and typing in one band can wake the lens.
                changed = np.bitwise_xor(np.frombuffer(payload, dtype=np.uint8),
                                         np.frombuffer(self._idle_reference, dtype=np.uint8))
                if lit_stats(changed.tobytes())[0] < max(48, noise_px_threshold + 1):
                    with self.lock:
                        self.stats["skipped_frames"] += 1
                    return {
                        "skipped": True,
                        "bands": 0,
                        "dirty_bands": 0,
                        "bytes": 0,
                        "ms": 0.0,
                        "seq": self._seq,
                        "saved_pct": 100.0,
                    }
                # 有足够大的变化：退出黑屏，整帧恢复
                self._idle_reference = None
                self._idle_blacked = False
                plan_meaningful = True
                plan = plan_band_updates(
                    payload,
                    self._last_sent_payload,
                    mode=eff_mode,
                    force_full=True,
                    coalesce=bool(eff_coalesce),
                    max_gap=eff_gap,
                    noise_px_threshold=noise_px_threshold,
                    chunk_delay_ms=chunk_delay_ms,
                )
            if plan_meaningful and not idle_blackout:
                self._last_meaningful_ts = time.time()

            if not plan.chunks:
                with self.lock:
                    self.stats["skipped_frames"] += 1
                    self.stats["capture_ms"] = round(capture_ms, 1)
                    self.stats["encode_ms"] = round(encode_ms, 1)
                    self.stats["send_ms"] = 0.0
                    self.stats["bytes"] = 0
                    self.stats["bands"] = 0
                    self.stats["dirty_bands"] = 0
                    self.stats["is_full"] = False
                    self.stats["saved_pct"] = 100.0
                return {
                    "skipped": True,
                    "bands": 0,
                    "dirty_bands": 0,
                    "bytes": 0,
                    "ms": 0.0,
                    "seq": self._seq,
                    "saved_pct": 100.0,
                }

            self._seq += 1
            seq = self._seq
            t0 = time.perf_counter()
            sent_bytes = 0
            delay_s = max(0.0, float(chunk_delay_ms)) / 1000.0

            previous_payload = self._last_sent_payload
            # A cancelled partial transfer requires a complete frame on retry.
            self._last_sent_payload = None
            for idx, chunk in enumerate(plan.chunks):
                band = encode_band(
                    0,
                    chunk.y,
                    W,
                    chunk.h,
                    seq,
                    chunk.payload,
                    last=(idx == len(plan.chunks) - 1),
                )
                self._app_msg_id += 1
                if self.ble_client is not None:
                    self.ble_client.app_msg_id = self._app_msg_id
                body = starry_body(ACTION_JSON, band, self._app_msg_id)
                await self._transmit_starry_body(body)
                sent_bytes += len(band)
                if delay_s > 0 and idx < len(plan.chunks) - 1:
                    await asyncio.sleep(delay_s)

            send_ms = (time.perf_counter() - t0) * 1000.0
            self._last_sent_payload = payload if plan.is_full or noise_px_threshold <= 0 else self.lens.snapshot_bytes()
            if idle_blackout:
                self._idle_reference = previous_payload
                self._idle_blacked = previous_payload is not None
            self._frame_version += 1
            self.active_mode = "blackout" if idle_blackout else source_tag

            now = time.time()
            self._tx_bytes_window.append((now, sent_bytes))
            while self._tx_bytes_window and now - self._tx_bytes_window[0][0] > 3.0:
                self._tx_bytes_window.popleft()
            win_span = max(0.25, now - self._tx_bytes_window[0][0]) if len(self._tx_bytes_window) > 1 else max(0.05, send_ms / 1000.0)
            kbps = sum(b for _, b in self._tx_bytes_window) / 1024.0 / win_span

            full_ref = FRAME_BYTES + 24
            saved_pct = max(0.0, min(100.0, (1.0 - sent_bytes / float(full_ref)) * 100.0)) if not plan.is_full else 0.0
            lit_px, lit_ratio = lit_stats(payload)
            thermal = self.lens.update_thermal(int(self.device.get("brightness", 5)), kbps)

            with self.lock:
                self.stats.update(
                    {
                        "frames": self.stats["frames"] + 1,
                        "seq": seq,
                        "capture_ms": round(capture_ms, 1),
                        "encode_ms": round(encode_ms, 1),
                        "send_ms": round(send_ms, 1),
                        "bytes": sent_bytes,
                        "kbps": round(kbps, 1),
                        "bands": len(plan.chunks),
                        "dirty_bands": len(plan.dirty_bands),
                        "is_full": plan.is_full,
                        "saved_pct": round(saved_pct, 1),
                        "total_bytes_sent": self.stats["total_bytes_sent"] + sent_bytes,
                        "total_bytes_saved": self.stats["total_bytes_saved"] + plan.bytes_saved,
                        "lit_pixels": lit_px,
                        "lit_ratio": round(lit_ratio * 100.0, 1),
                        "thermal_index": thermal["thermal_index"],
                        "est_temp_c": thermal["est_temp_c"],
                        "thermal_level": thermal["level"],
                        "last_error": "",
                    }
                )
                if extra_meta:
                    if "auto_inverted" in extra_meta:
                        self.stats["auto_inverted"] = bool(extra_meta["auto_inverted"])
                    if "cap_triggered" in extra_meta:
                        self.stats["cap_triggered"] = bool(extra_meta["cap_triggered"])

            self.bus.publish("frame", {"version": self._frame_version, "seq": seq})
            return {
                "skipped": False,
                "bands": len(plan.chunks),
                "dirty_bands": len(plan.dirty_bands),
                "is_full": plan.is_full,
                "bytes": sent_bytes,
                "ms": round(send_ms, 1),
                "seq": seq,
                "saved_pct": round(saved_pct, 1),
                "lit_ratio": round(lit_ratio * 100.0, 1),
            }

    # -----------------------------------------------------------------------
    # 生产者-消费者异步实时投屏引擎
    # -----------------------------------------------------------------------
    def start_stream(self) -> None:
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._spawn_stream)

    def stop_stream(self) -> None:
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._stop_stream_async()))

    def _spawn_stream(self) -> None:
        if self._stream_task and not self._stream_task.done():
            return
        self._stream_task = asyncio.create_task(self._stream_run())

    async def _stop_stream_async(self) -> None:
        self.browser_streaming = False
        if self._stream_task and not self._stream_task.done():
            self._stream_task.cancel()
            try:
                await self._stream_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._stream_task = None
        with self.lock:
            self.running = False
            self.stats["fps"] = 0.0
            if self.active_mode == "stream":
                self.active_mode = "idle"
        self._broadcast_state()

    def set_browser_stream_state(self, active: bool) -> dict:
        if active:
            self._run_coro_sync(self._stop_prompter_scroll_async())
            if self._stream_task and not self._stream_task.done():
                self._run_coro_sync(self._stop_stream_async())
            with self.lock:
                self._browser_epoch += 1
                self._idle_reference = None
                self._idle_blacked = False
                self._last_meaningful_ts = time.time()
                self._last_sent_payload = None
                self.browser_streaming = True
                self.running = True
                self.active_mode = "stream"
                self._browser_fps_times.clear()
                self._browser_frame_idx = 0
                self.stats["started_at"] = time.time()
                self.stats["last_error"] = ""
            self.log("浏览器屏幕共享投屏已启动")
        else:
            with self.lock:
                was = self.browser_streaming
                self.browser_streaming = False
                self.running = False
                self.stats["fps"] = 0.0
                if self.active_mode == "stream":
                    self.active_mode = "idle"
            if was:
                self.log("浏览器屏幕共享投屏已停止")
        self._broadcast_state()
        return {"ok": True, "running": self.running, "browser_streaming": self.browser_streaming}

    def push_browser_frame(self, raw_image_bytes: bytes, capture_ms: float = 0.0) -> dict:
        """接收浏览器共享屏幕抓到的帧，走完整低发热编码与 MVB1 增量下发管线。"""
        if not self.is_connected:
            raise RuntimeError("设备未连接，请先在顶部栏点击“连接”")
        with self.lock:
            if not self.browser_streaming:
                return {"ok": True, "skipped": True, "superseded": True, "bytes": 0}
            self._browser_frame_idx += 1
            ticket = (self._browser_epoch, self._browser_frame_idx)
        t_dec = time.perf_counter()
        rgb = decode_image_bytes_to_rgb(raw_image_bytes)
        dec_ms = (time.perf_counter() - t_dec) * 1000.0
        with self.lock:
            params = dict(self.params)
            # 浏览器侧已捕获图像，此处支持 ROI 裁剪
            rx = max(0.0, min(90.0, float(params.get("roi_x", 0.0) or 0.0))) / 100.0
            ry = max(0.0, min(90.0, float(params.get("roi_y", 0.0) or 0.0))) / 100.0
            rw = max(10.0, min(100.0 - rx * 100.0, float(params.get("roi_w", 100.0) or 100.0))) / 100.0
            rh = max(10.0, min(100.0 - ry * 100.0, float(params.get("roi_h", 100.0) or 100.0))) / 100.0
        if rx > 0.0 or ry > 0.0 or rw < 0.999 or rh < 0.999:
            sh, sw = rgb.shape[:2]
            x0, y0 = int(sw * rx), int(sh * ry)
            x1 = max(x0 + 16, int(sw * (rx + rw)))
            y1 = max(y0 + 16, int(sh * (ry + rh)))
            rgb = rgb[y0:y1, x0:x1]

        payload, meta = encode_rgb_to_1bpp(rgb, params)
        fe = int(params.get("full_every", 0) or 0)
        force_full = bool(fe > 0 and ticket[1] % fe == 0)

        res = self._run_coro_sync(
            self._send_payload_async(
                payload,
                source_tag="stream",
                force_full=force_full,
                mode=params.get("mode", "auto"),
                coalesce=bool(params.get("coalesce_bands", True)),
                max_gap=int(params.get("max_gap_bands", 1) or 0),
                noise_px_threshold=int(params.get("noise_px_threshold", 0) or 0),
                chunk_delay_ms=float(params.get("chunk_delay_ms", 1) or 0.0),
                browser_ticket=ticket,
                capture_ms=capture_ms + dec_ms,
                encode_ms=float(meta.get("encode_ms", 0.0)),
                extra_meta=meta,
            ),
            timeout=30.0,
        )

        now = time.time()
        with self.lock:
            if not res.get("skipped"):
                self._browser_fps_times.append(now)
                while self._browser_fps_times and now - self._browser_fps_times[0] > 4.0:
                    self._browser_fps_times.popleft()
            eff_fps = (
                (len(self._browser_fps_times) - 1) / max(0.05, self._browser_fps_times[-1] - self._browser_fps_times[0])
                if len(self._browser_fps_times) > 1
                else (1.0 if self._browser_fps_times and (now - self._browser_fps_times[-1]) < 1.5 else 0.0)
            )
            self.stats["fps"] = round(eff_fps, 2)
        self._broadcast_state()
        return {"ok": True, **res}

    async def _stream_run(self) -> None:
        await self._stop_prompter_scroll_async()
        with self.lock:
            self.running = True
            self.active_mode = "stream"
            self.stats["started_at"] = time.time()
            self.stats["last_error"] = ""
            # 每次开始投屏都强制首帧整帧重绘，并重置空闲黑屏计时
            self._last_sent_payload = None
            self._idle_reference = None
            self._idle_blacked = False
            self._last_meaningful_ts = time.time()
        self._broadcast_state()
        self.log("实时投屏已启动")

        stop_evt = threading.Event()
        slot_lock = threading.Lock()
        latest_slot: Dict[str, Any] = {"item": None}
        frame_ready = asyncio.Event()
        idle_counter = {"n": 0}
        loop = asyncio.get_running_loop()

        def capture_producer() -> None:
            while not stop_evt.is_set():
                t_start = time.perf_counter()
                with self.lock:
                    params = dict(self.params)
                try:
                    payload, cap_ms, meta = capture_and_encode(params)
                    with slot_lock:
                        latest_slot["item"] = (payload, cap_ms, meta, params)
                    loop.call_soon_threadsafe(frame_ready.set)
                except Exception as exc:
                    with slot_lock:
                        latest_slot["item"] = ("__error__", exc)
                    loop.call_soon_threadsafe(frame_ready.set)
                    time.sleep(0.5)
                    continue

                target_fps = max(0.2, min(15.0, float(params.get("fps", 4.0) or 4.0)))
                # Keep a fresh sample available when a slow send completes.
                # The consumer independently caps transmitted frames at the selected fps.
                sample_fps = min(18.0, target_fps * 2) if target_fps >= 2 else target_fps
                if params.get("idle_throttle", True) and idle_counter["n"] >= 6:
                    sample_fps = min(sample_fps, 6.0)
                interval = 1.0 / sample_fps
                spent = time.perf_counter() - t_start
                remain = interval - spent
                if remain > 0.002:
                    stop_evt.wait(remain)

        producer = threading.Thread(target=capture_producer, name="myvu-capture", daemon=True)
        fps_times: Deque[float] = deque(maxlen=60)
        local_frame_idx = 0
        last_send_start = 0.0

        try:
            if not self.is_connected:
                await self._connect_async()
            producer.start()

            while True:
                await frame_ready.wait()
                with self.lock:
                    fps_limit = max(0.2, min(15.0, float(self.params.get("fps", 4.0) or 4.0)))
                remaining = last_send_start + 1.0 / fps_limit - time.perf_counter()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                frame_ready.clear()
                with slot_lock:
                    item = latest_slot["item"]
                    latest_slot["item"] = None
                if item is None:
                    continue
                if isinstance(item[0], str) and item[0] == "__error__":
                    raise item[1]

                payload, cap_ms, meta, params = item
                local_frame_idx += 1
                fe = int(params.get("full_every", 0) or 0)
                force_full = bool(fe > 0 and local_frame_idx % fe == 0)

                send_start = time.perf_counter()
                res = await self._send_payload_async(
                    payload,
                    source_tag="stream",
                    force_full=force_full,
                    mode=params.get("mode", "auto"),
                    coalesce=bool(params.get("coalesce_bands", True)),
                    max_gap=int(params.get("max_gap_bands", 1) or 0),
                    noise_px_threshold=int(params.get("noise_px_threshold", 0) or 0),
                    chunk_delay_ms=float(params.get("chunk_delay_ms", 1) or 0.0),
                    capture_ms=cap_ms,
                    encode_ms=float(meta.get("encode_ms", 0.0)),
                    extra_meta=meta,
                )

                now = time.time()
                if res.get("skipped"):
                    idle_counter["n"] += 1
                else:
                    idle_counter["n"] = 0
                    last_send_start = send_start
                    fps_times.append(now)
                    while fps_times and now - fps_times[0] > 4.0:
                        fps_times.popleft()

                eff_fps = (
                    (len(fps_times) - 1) / max(0.05, fps_times[-1] - fps_times[0])
                    if len(fps_times) > 1
                    else (1.0 if fps_times and (now - fps_times[-1]) < 1.2 else 0.0)
                )
                with self.lock:
                    self.stats["fps"] = round(eff_fps, 2)
                self._broadcast_state()
        except asyncio.CancelledError:
            self.log("实时投屏已停止")
        except Exception as exc:
            traceback.print_exc()
            with self.lock:
                self.stats["last_error"] = f"{type(exc).__name__}: {exc}"
            self.log(f"投屏异常：{exc}", level="error")
        finally:
            stop_evt.set()
            if producer.is_alive():
                await asyncio.to_thread(producer.join, 1.5)
            with self.lock:
                self.running = False
                self.stats["fps"] = 0.0
                if self.active_mode == "stream":
                    self.active_mode = "idle"
            self._broadcast_state()

    # -----------------------------------------------------------------------
    # 定时遥测采集 & 自动防过热控温保护（每 1 秒执行一次）
    # -----------------------------------------------------------------------
    async def _telemetry_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(1.0)
                now = time.time()
                while self._tx_bytes_window and now - self._tx_bytes_window[0][0] > 3.0:
                    self._tx_bytes_window.popleft()
                kbps = (
                    sum(b for _, b in self._tx_bytes_window) / 1024.0 / 3.0
                    if self._tx_bytes_window
                    else 0.0
                )
                brightness = int(self.device.get("brightness", 5))
                thermal = self.lens.update_thermal(brightness, kbps)

                # 自动控温保护：当热负载持续偏高（thermal_index >= 58）且开启 thermal_guard，临时降低亮度
                if self.params.get("thermal_guard", True) and self.is_connected:
                    if thermal["thermal_index"] >= 58.0:
                        if self._hot_since is None:
                            self._hot_since = now
                        elif (now - self._hot_since >= 8.0) and not self.thermal_throttled and brightness > 3:
                            self._saved_brightness = brightness
                            self.thermal_throttled = True
                            self.log(
                                f"过热保护触发（热负载 {thermal['thermal_index']}%）：亮度自动从 {brightness} 降至 3",
                                level="warn",
                            )
                            await self._apply_device_setting_async("brightness", 3, save=False)
                    else:
                        self._hot_since = None
                        if self.thermal_throttled and thermal["thermal_index"] <= 34.0 and self._saved_brightness is not None:
                            restore = self._saved_brightness
                            self._saved_brightness = None
                            self.thermal_throttled = False
                            self.log(f"热负载已回落，自动恢复亮度至 {restore}")
                            await self._apply_device_setting_async("brightness", restore, save=False)

                # 空闲自动黑屏：长时间没有“有意义的变化”时，发送全黑帧把镜片功耗降到最低
                idle_limit = float(self.params.get("idle_blackout_s", 0) or 0.0)
                if (
                    idle_limit > 0
                    and self.running
                    and self.is_connected
                    and not getattr(self, "_idle_blacked", False)
                    and (now - getattr(self, "_last_meaningful_ts", now)) >= idle_limit
                ):
                    try:
                        result = await self._send_payload_async(
                            black_payload(),
                            source_tag="idle_blackout",
                            force_full=True,
                            mode="full_band",
                            capture_ms=0.0,
                            encode_ms=0.0,
                        )
                        if not result.get("skipped"):
                            self.log("空闲省电：已发送全黑帧（点亮 0%），等待画面变化 …")
                    except Exception as exc:
                        self.log(f"空闲黑屏发送失败：{exc}", level="warn")

                with self.lock:
                    self.stats["kbps"] = round(kbps, 1)
                    self.stats["idle_blackout"] = bool(getattr(self, "_idle_blacked", False))
                    self.stats["lit_pixels"] = thermal["lit_pixels"]
                    self.stats["lit_ratio"] = thermal["lit_ratio"]
                    self.stats["thermal_index"] = thermal["thermal_index"]
                    self.stats["est_temp_c"] = thermal["est_temp_c"]
                    self.stats["thermal_level"] = thermal["level"]
                    if not self.running:
                        self.stats["fps"] = 0.0
                    point = {
                        "t": int(now),
                        "fps": self.stats["fps"],
                        "kbps": self.stats["kbps"],
                        "lit": self.stats["lit_ratio"],
                        "thermal": self.stats["thermal_index"],
                        "saved": self.stats["saved_pct"],
                    }
                    self.history.append(point)
                self._broadcast_state()
            except asyncio.CancelledError:
                return
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # 画板 / 图片 / 黑屏 / 整屏刷新
    # -----------------------------------------------------------------------
    def send_draw_png(self, png_data_url: str, full: bool = False) -> dict:
        payload = pack_png_to_payload(png_data_url)
        return self._run_coro_sync(self._send_still_stop_stream(payload, "draw", full=full))

    def import_image_for_draw(self, data_url: str, mode: str = "eco_dark", threshold: int = 128, invert: bool = False, push: bool = False) -> dict:
        payload, preview_url, meta = convert_uploaded_image(data_url, mode=mode, threshold=threshold, invert=invert)
        out: Dict[str, Any] = {"ok": True, "preview": preview_url, **meta}
        if push and self.is_connected:
            res = self._run_coro_sync(self._send_still_stop_stream(payload, "draw", full=False))
            out["push"] = res
        return out

    def blackout(self) -> dict:
        """紧急黑屏休眠降温：立即停推并发送全黑 0% 点亮率帧。"""
        self.log("执行紧急黑屏降温（光波导 0% 点亮）")
        return self._run_coro_sync(self._send_still_stop_stream(black_payload(), "blackout", full=True))

    def force_refresh(self) -> dict:
        """强制将当前显存整帧单消息重新同步到眼镜。"""
        payload = self._last_sent_payload or self.lens.snapshot_bytes()
        return self._run_coro_sync(
            self._send_payload_async(payload, source_tag=self.active_mode or "draw", force_full=True)
        )

    async def _send_still_stop_stream(self, payload: bytes, tag: str, full: bool = False) -> dict:
        if self.running:
            await self._stop_stream_async()
        if tag != "prompter":
            await self._stop_prompter_scroll_async()
        res = await self._send_payload_async(payload, source_tag=tag, force_full=full)
        self._broadcast_state()
        return res

    # -----------------------------------------------------------------------
    # 黑底光波导提词器 & HUD 便签看板
    # -----------------------------------------------------------------------
    def update_prompter(self, body: dict, push: bool = True) -> dict:
        with self.lock:
            for k in ("title", "text", "font_size", "line_spacing", "scroll_line", "align", "scroll_interval_s"):
                if k in body and body[k] is not None:
                    self.prompter[k] = body[k]
            if "delta_lines" in body:
                self.prompter["scroll_line"] = max(0, int(self.prompter["scroll_line"]) + int(body["delta_lines"]))
            p = dict(self.prompter)

        payload, meta = render_teleprompter_payload(
            str(p["text"]),
            title=str(p["title"]),
            font_size=int(p["font_size"]),
            line_spacing=float(p["line_spacing"]),
            scroll_line=int(p["scroll_line"]),
            align=str(p["align"]),
        )
        with self.lock:
            self.prompter["scroll_line"] = meta["scroll_line"]
            self.prompter["total_lines"] = meta["total_lines"]
            self.prompter["visible_lines"] = meta["visible_lines"]
            self.prompter["max_scroll"] = meta["max_scroll"]

        res: Dict[str, Any] = {"ok": True, "prompter": dict(self.prompter), **meta}
        if push:
            if self.is_connected:
                tx = self._run_coro_sync(self._send_still_stop_stream(payload, "prompter", full=bool(body.get("full"))))
                res["tx"] = tx
            else:
                # 未连接时仍可在本地预览区渲染显示
                band = encode_band(0, 0, W, H, self._seq, payload, last=True)
                self.lens.ingest_mvb1(band)
                self._frame_version += 1
                self.bus.publish("frame", {"version": self._frame_version, "seq": self._seq})
        self._broadcast_state()
        return res

    def set_prompter_auto_scroll(self, enabled: bool, interval_s: Optional[float] = None) -> dict:
        with self.lock:
            if interval_s is not None:
                self.prompter["scroll_interval_s"] = max(0.6, min(15.0, float(interval_s)))
            self.prompter["auto_scroll"] = bool(enabled)
        if enabled:
            self._run_coro_sync(self._start_prompter_scroll_async())
        else:
            self._run_coro_sync(self._stop_prompter_scroll_async())
        self._broadcast_state()
        return {"ok": True, "prompter": dict(self.prompter)}

    async def _start_prompter_scroll_async(self) -> None:
        await self._stop_stream_async()
        await self._stop_prompter_scroll_async()
        self._prompter_task = asyncio.create_task(self._prompter_scroll_loop())

    async def _stop_prompter_scroll_async(self) -> None:
        with self.lock:
            self.prompter["auto_scroll"] = False
        if self._prompter_task and not self._prompter_task.done():
            self._prompter_task.cancel()
            try:
                await self._prompter_task
            except asyncio.CancelledError:
                pass
        self._prompter_task = None

    async def _prompter_scroll_loop(self) -> None:
        self.log("提词器自动滚动已开启")
        try:
            while True:
                with self.lock:
                    p = dict(self.prompter)
                interval = max(0.6, min(15.0, float(p.get("scroll_interval_s", 2.5))))
                await asyncio.sleep(interval)
                with self.lock:
                    cur = int(self.prompter["scroll_line"])
                    max_s = int(self.prompter["max_scroll"])
                    if cur >= max_s:
                        self.prompter["auto_scroll"] = False
                        self.log("提词器已滚动到底部")
                        break
                    self.prompter["scroll_line"] = cur + 1
                    p = dict(self.prompter)
                payload, meta = render_teleprompter_payload(
                    str(p["text"]),
                    title=str(p["title"]),
                    font_size=int(p["font_size"]),
                    line_spacing=float(p["line_spacing"]),
                    scroll_line=int(p["scroll_line"]),
                    align=str(p["align"]),
                )
                with self.lock:
                    self.prompter.update(
                        {
                            "scroll_line": meta["scroll_line"],
                            "total_lines": meta["total_lines"],
                            "visible_lines": meta["visible_lines"],
                            "max_scroll": meta["max_scroll"],
                        }
                    )
                if self.is_connected:
                    await self._send_payload_async(payload, source_tag="prompter")
                self._broadcast_state()
        except asyncio.CancelledError:
            pass
        finally:
            with self.lock:
                self.prompter["auto_scroll"] = False
            self._broadcast_state()

    def send_hud_card(self, headline: str, subtext: str = "", big_clock: bool = False) -> dict:
        payload, meta = render_hud_card_payload(headline, subtext, big_clock=big_clock)
        if self.is_connected:
            tx = self._run_coro_sync(self._send_still_stop_stream(payload, "hud", full=False))
            return {"ok": True, **meta, "tx": tx}
        band = encode_band(0, 0, W, H, self._seq, payload, last=True)
        self.lens.ingest_mvb1(band)
        self._frame_version += 1
        self.bus.publish("frame", {"version": self._frame_version, "seq": self._seq})
        return {"ok": True, **meta}

    # -----------------------------------------------------------------------
    # 眼镜原生协议控制（亮度 / 音量 / 息屏 / 通知 / 原生提词 / 蓝牙工具）
    # -----------------------------------------------------------------------
    async def _apply_device_setting_async(self, key: str, value: Any, save: bool = True) -> None:
        with self.lock:
            self.device[key] = value
        if save:
            self.save_config()

        if self.backend == "simulator":
            self.log(f"[模拟] 眼镜设置 {key} = {value}")
            self._broadcast_state()
            return

        client = self.ble_client
        if client is None or not client.is_connected:
            self.log(f"已保存设置 {key} = {value}（连上实机后生效）")
            self._broadcast_state()
            return

        if key == "brightness":
            await client.set_brightness(max(0, min(10, int(value))))
        elif key == "volume":
            await client.set_volume(max(0, min(15, int(value))))
        elif key == "screen_off_time":
            await client.set_screen_off_time(max(15, min(7200, int(value))))
        elif key == "wear_detection":
            await client.set_wear_detection(bool(value))
        elif key == "zen_mode":
            await client.set_zen_mode(bool(value))
        elif key == "air_mode":
            await client.set_air_mode(bool(value))
        elif key == "music_tp_control":
            await client.set_music_tp_control(bool(value))
        elif key == "standby_position":
            await client.set_standby_position(max(0, min(3, int(value))))
        elif key == "wifi":
            await client.toggle_wifi(bool(value))
        self.log(f"已下发眼镜设置：{key} = {value}")
        self._broadcast_state()

    def apply_device_settings(self, updates: dict) -> dict:
        async def _apply():
            for k, v in updates.items():
                if k in self.device:
                    if k == "brightness":
                        self.thermal_throttled = False
                        self._saved_brightness = None
                    await self._apply_device_setting_async(k, v)

        self._run_coro_sync(_apply())
        return {"ok": True, "device": dict(self.device)}

    def sync_device_time(self) -> dict:
        async def _job():
            if self.backend == "simulator":
                self.log(f"[模拟] 已同步系统时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
                return
            if not self.is_connected or self.ble_client is None:
                raise RuntimeError("设备未连接")
            await self.ble_client.sync_time()
            self.log("已同步电脑时间到眼镜")

        self._run_coro_sync(_job())
        return {"ok": True}

    def send_native_notification(self, title: str, content: str, app_name: str = "MYVU Studio") -> dict:
        if not content.strip():
            raise ValueError("通知内容不能为空")

        async def _job():
            entry = {
                "time": time.strftime("%H:%M:%S"),
                "title": title.strip() or "提醒",
                "content": content.strip(),
                "app": app_name.strip() or "MYVU Studio",
                "backend": self.backend,
            }
            if self.backend == "simulator":
                self.notifications_log.appendleft(entry)
                self.log(f"[模拟] 眼镜收到原生通知：{entry['title']} - {entry['content'][:36]}")
                return entry
            client = self._active_tx_client()
            if client is None or not client.is_connected:
                raise RuntimeError("设备未连接")
            await client.push_notification(entry["title"], entry["content"], app_name=entry["app"])
            self.notifications_log.appendleft(entry)
            self.log(f"已推送原生通知卡片：{entry['title']}")
            return entry

        entry = self._run_coro_sync(_job())
        self._broadcast_state()
        return {"ok": True, "notification": entry}

    def send_native_teleprompter(self, text: str, title: str = "MYVU Studio") -> dict:
        if not text.strip():
            raise ValueError("提词文字不能为空")

        async def _job():
            if self.backend == "simulator":
                self.log(f"[模拟] 已推送原生提词器（{len(text)} 字）")
                return
            if self.relay_client is None or not self.relay_client.is_connected:
                raise RuntimeError("眼镜原生提词器需要经典蓝牙 RFCOMM 通道，请在顶部切换至“实机高速 RFCOMM”，或使用左侧“黑底像素提词模式”（BLE 可直接用且更省电）。")
            await self.relay_client.open_teleprompter(text, title=title or "MYVU Studio")
            self.log(f"已发送至眼镜原生提词器（{len(text)} 字）")

        self._run_coro_sync(_job())
        return {"ok": True}

    def bluetooth_power_on(self) -> dict:
        async def _job():
            from winrt.windows.devices.radios import Radio, RadioState  # type: ignore

            await Radio.request_access_async()
            states = []
            for r in await Radio.get_radios_async():
                if "BLUETOOTH" in str(r.kind).upper():
                    if r.state != RadioState.ON:
                        await r.set_state_async(RadioState.ON)
                    states.append(str(r.state))
            self.log(f"系统蓝牙状态检查：{', '.join(states) or '未检测到蓝牙适配器'}")
            return states

        states = self._run_coro_sync(_job(), timeout=15.0)
        return {"ok": True, "states": states}

    def scan_ble_devices(self, timeout: float = 6.0) -> dict:
        async def _job():
            from bleak import BleakScanner  # type: ignore

            self.log(f"正在扫描附近 MYVU BLE 设备（{timeout:.0f}s）...")
            found = await BleakScanner.discover(timeout=timeout, return_adv=True)
            matches = []
            all_count = len(found)
            for dev, adv in found.values():
                name = adv.local_name or dev.name or ""
                is_target = dev.address.upper() == self.address.upper() or any(
                    k in name.lower() for k in ("myvu", "star", "flyme", "xr")
                )
                if is_target:
                    matches.append(
                        {
                            "address": dev.address.upper(),
                            "name": name or "MYVU Device",
                            "rssi": adv.rssi,
                            "is_default": dev.address.upper() == self.address.upper(),
                        }
                    )
            matches.sort(key=lambda x: (not x["is_default"], -(x["rssi"] if x["rssi"] is not None else -999)))
            with self.lock:
                self.scan_results = matches
            self.log(f"BLE 扫描完成：共发现 {all_count} 台蓝牙设备，匹配 MYVU {len(matches)} 台")
            return matches

        matches = self._run_coro_sync(_job(), timeout=timeout + 12.0)
        self._broadcast_state()
        return {"ok": True, "devices": matches}

    # -----------------------------------------------------------------------
    # 截屏导出（支持在线实机 ShareAbility 截屏 + 模拟显存归档 + 历史浏览）
    # -----------------------------------------------------------------------
    def list_exports(self) -> List[dict]:
        items: List[dict] = []
        if not EXPORTS_DIR.exists():
            return items
        for folder in sorted(EXPORTS_DIR.iterdir(), key=lambda p: p.name, reverse=True):
            if not folder.is_dir():
                continue
            rep_path = folder / "report.json"
            report = {}
            if rep_path.exists():
                try:
                    report = json.loads(rep_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            files = {p.name for p in folder.iterdir() if p.is_file()}
            preview_name = (
                "g4-mirrored.png"
                if "g4-mirrored.png" in files
                else ("screenshot.png" if "screenshot.png" in files else ("g4-native.png" if "g4-native.png" in files else ""))
            )
            items.append(
                {
                    "id": folder.name,
                    "kind": report.get("kind", "screenshot"),
                    "complete": bool(report.get("complete", True)),
                    "bytes": report.get("bytes", 0),
                    "md5": report.get("md5", ""),
                    "preview_url": f"/api/exports/{folder.name}/{preview_name}" if preview_name else "",
                    "native_url": f"/api/exports/{folder.name}/g4-native.png" if "g4-native.png" in files else "",
                    "mirrored_url": f"/api/exports/{folder.name}/g4-mirrored.png" if "g4-mirrored.png" in files else "",
                    "waveguide_url": f"/api/exports/{folder.name}/waveguide.png" if "waveguide.png" in files else "",
                }
            )
        return items[:30]

    def capture_glass_screenshot(self) -> dict:
        """截取当前眼镜画面并归档到 build/out/glass-exports/。"""
        return self._run_coro_sync(self._capture_glass_screenshot_async(), timeout=50.0)

    async def _capture_glass_screenshot_async(self) -> dict:
        stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
        EXPORTS_DIR.mkdir(parents=True, exist_ok=True)

        if self.backend == "simulator":
            folder = EXPORTS_DIR / f"sim-screenshot-{stamp}"
            folder.mkdir(parents=True, exist_ok=True)
            mono_png = self.lens.render_png(style="mono", size=(W, H))
            wg_png = self.lens.render_png(style="waveguide", size=(W, H))
            (folder / "g4-mirrored.png").write_bytes(mono_png)
            (folder / "waveguide.png").write_bytes(wg_png)
            report = {
                "kind": "sim-screenshot",
                "complete": True,
                "bytes": FRAME_BYTES,
                "lit_ratio": self.stats.get("lit_ratio", 0.0),
                "seq": self.lens.last_seq,
                "created_at": stamp,
            }
            (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            self.log(f"[模拟] 已保存虚拟镜片截图：{folder.name}")
            return {"ok": True, "id": folder.name, "report": report}

        if not self.is_connected or self.ble_client is None:
            raise RuntimeError("请先连接实机眼镜，再抓取真机截屏")

        _lab, _glass_export, glass_share = self._import_runtime_modules()
        folder = EXPORTS_DIR / f"screenshot-{stamp}"
        folder.mkdir(parents=True, exist_ok=True)

        receiver = glass_share.ShareReceiver()
        done = asyncio.Event()
        self._active_share_receiver = receiver
        self._active_share_done = done
        self._active_share_stats = {"share_messages": 0, "json_replies": [], "error": ""}
        report: Dict[str, Any] = {"kind": "screenshot", "complete": False}
        try:
            self.log("正在向实机请求真机显存截屏（ShareAbility）...")
            req = {
                "action": "screenshot",
                "data": {
                    "action": "get_glass_screenshot",
                    "value": json.dumps({"useEncoding": True}, separators=(",", ":")),
                },
            }
            await self.ble_client.send_action(json.dumps(req, separators=(",", ":")))
            try:
                await asyncio.wait_for(done.wait(), timeout=35.0)
            except asyncio.TimeoutError:
                self._active_share_stats["error"] = "35 秒内未收到完整截屏数据"
            if receiver.error:
                self._active_share_stats["error"] = receiver.error
            if receiver.complete is not None:
                comp = receiver.complete
                data = comp["data"]
                (folder / "original.bin").write_bytes(data)
                report.update(
                    complete=True,
                    bytes=len(data),
                    md5=comp["md5"],
                    md5_provided=comp["md5_provided"],
                    chunks=comp["chunks"],
                    remote_name=comp["name"],
                )
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    (folder / "screenshot.png").write_bytes(data)
                else:
                    for mirror, fname in ((False, "g4-native.png"), (True, "g4-mirrored.png")):
                        (folder / fname).write_bytes(glass_share.g4_preview(data, mirror=mirror))
                self.log(f"真机截屏完成：{folder.name}（{len(data)} B）")
            else:
                self.log(f"真机截屏未完成：{self._active_share_stats.get('error')}", level="warn")
        finally:
            self._active_share_receiver = None
            self._active_share_done = None
            report["diagnostic"] = dict(self._active_share_stats)
            (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": bool(report["complete"]), "id": folder.name, "report": report}

    # -----------------------------------------------------------------------
    # 参数更新 / 预设应用 / 快照查询
    # -----------------------------------------------------------------------
    def apply_preset(self, preset_id: str) -> dict:
        if preset_id not in PRESETS:
            raise ValueError(f"未知预设：{preset_id}")
        preset = PRESETS[preset_id]
        with self.lock:
            self.params["preset"] = preset_id
            for k, v in preset.items():
                if k in self.params:
                    self.params[k] = v
        self.save_config()
        self.log(f"已应用画面/降热预设：{preset['label']}")
        self._broadcast_state()
        return {"ok": True, "params": dict(self.params)}

    def update_params(self, updates: dict) -> dict:
        with self.lock:
            for k, v in updates.items():
                if k in self.params:
                    self.params[k] = v
            if any(k in updates for k in ("dither", "auto_dark", "eco_pattern", "lit_cap_pct")) and "preset" not in updates:
                self.params["preset"] = "custom"
        self.save_config()
        self._broadcast_state()
        return {"ok": True, "params": dict(self.params)}

    def get_state_snapshot(self, include_logs: bool = True) -> dict:
        with self.lock:
            snap: Dict[str, Any] = {
                "running": self.running,
                "browser_streaming": self.browser_streaming,
                "desktop_capture_ok": self.desktop_capture_ok,
                "desktop_capture_reason": self.desktop_capture_reason,
                "connected": self.is_connected,
                "connecting": self.connecting,
                "backend": self.backend,
                "address": self.address,
                "sim_bandwidth": self.sim_bandwidth,
                "rfcomm_active": self.rfcomm_active,
                "display_transport": "simulator" if self.backend == "simulator" else "BLE",
                "active_mode": self.active_mode,
                "preview_style": self.preview_style,
                "thermal_throttled": self.thermal_throttled,
                "frame_version": self._frame_version,
                "params": dict(self.params),
                "device": dict(self.device),
                "device_info": dict(self.device_info),
                "stats": dict(self.stats),
                "prompter": dict(self.prompter),
                "history": list(self.history),
                "notifications": list(self.notifications_log),
                "scan_results": list(self.scan_results),
            }
            if include_logs:
                snap["log"] = list(self.logs)[-100:]
            return snap

    def render_preview_png(self, style: Optional[str] = None, scale: int = 1) -> bytes:
        eff_style = style or self.preview_style
        show_hm = eff_style == "heatmap"
        size = (W, H) if scale >= 1 else (320, 240)
        return self.lens.render_png(style=eff_style, size=size, show_heatmap=show_hm)

    def _run_coro_sync(self, coro, timeout: float = 45.0):
        if self._loop is None:
            raise RuntimeError("控制器尚未初始化")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)
