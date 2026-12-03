#!/usr/bin/env python
"""MYVU Studio — 集成式镜片低发热投屏、你画我猜、提词与设备控制台。

运行：
  python server.py --port 8099 --mode rfcomm --address <YOUR_DEVICE_ADDRESS>
  python server.py --port 8099 --mode sim   # 离线模拟眼镜模式（默认）
  python server.py --port 8099 --mode ble   # 启动即切到实机 BLE 模式
打开：
  http://127.0.0.1:8099/
"""
from __future__ import annotations

import argparse
import json
import mimetypes
from pathlib import Path
import queue
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

from transport import (
    DEFAULT_ADDRESS,
    DEFAULT_PROJECT,
    EXPORTS_DIR,
    MyvuController,
    SIM_BANDWIDTH_PROFILES,
)
from vision import PRESETS, list_monitors, list_windows

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONTROLLER: Optional[MyvuController] = None


def _safe_child(base: Path, *parts: str) -> Optional[Path]:
    """防止路径穿越，仅允许访问 base 目录内的合法文件。"""
    try:
        base_resolved = base.resolve()
        target = base_resolved.joinpath(*parts).resolve()
        target.relative_to(base_resolved)
        return target
    except Exception:
        return None


class StudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "myvu-studio/3.0"

    def _send_bytes(self, code: int, ctype: str, body: bytes, cache: str = "no-store") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def _json(self, obj: dict | list, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, "application/json; charset=utf-8", raw)

    def _serve_file(self, path: Path, cache: str = "no-store") -> None:
        if not path.exists() or not path.is_file():
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        self._send_bytes(200, ctype, path.read_bytes(), cache=cache)

    def _handle_sse(self) -> None:
        assert CONTROLLER is not None
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub = CONTROLLER.bus.subscribe()
        try:
            # 首次立即下发完整状态快照
            init_payload = json.dumps(CONTROLLER.get_state_snapshot(include_logs=True), ensure_ascii=False)
            self.wfile.write(f"event: init\ndata: {init_payload}\n\n".encode("utf-8"))
            self.wfile.flush()

            while True:
                try:
                    event, data = sub.get(timeout=15.0)
                    msg = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            CONTROLLER.bus.unsubscribe(sub)

    def do_GET(self) -> None:
        assert CONTROLLER is not None
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._serve_file(STATIC_DIR / "index.html")
            return
        if path == "/draw":
            # 兼容旧书签 /draw：直接重定向到集成工作台的画板模块
            self.send_response(302)
            self.send_header("Location", "/#draw")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/static/"):
            rel = unquote(path[len("/static/") :])
            target = _safe_child(STATIC_DIR, rel)
            if target is None:
                self._send_bytes(403, "text/plain", b"Forbidden")
                return
            self._serve_file(target)
            return

        if path == "/api/events":
            self._handle_sse()
            return
        if path == "/api/state":
            self._json(CONTROLLER.get_state_snapshot(include_logs=True))
            return
        if path == "/api/presets":
            self._json({"presets": PRESETS, "sim_bandwidths": list(SIM_BANDWIDTH_PROFILES.keys())})
            return
        if path == "/api/windows":
            try:
                self._json(list_windows())
            except Exception as exc:
                self._json({"error": str(exc)}, code=500)
            return
        if path == "/api/monitors":
            try:
                self._json(list_monitors())
            except Exception as exc:
                self._json({"error": str(exc)}, code=500)
            return
        if path in ("/api/preview.png", "/api/draw_preview.png"):
            style = (qs.get("style") or [None])[0]
            if path == "/api/draw_preview.png" and not style:
                style = "mono"
            scale = int((qs.get("scale") or ["1"])[0] or 1)
            data = CONTROLLER.render_preview_png(style=style, scale=scale)
            self._send_bytes(200, "image/png", data)
            return
        if path == "/api/exports":
            self._json({"items": CONTROLLER.list_exports()})
            return
        if path.startswith("/api/exports/"):
            parts = [unquote(p) for p in path[len("/api/exports/") :].split("/") if p]
            if len(parts) != 2:
                self._send_bytes(404, "text/plain", b"Not Found")
                return
            target = _safe_child(EXPORTS_DIR, parts[0], parts[1])
            if target is None:
                self._send_bytes(403, "text/plain", b"Forbidden")
                return
            self._serve_file(target, cache="public, max-age=3600")
            return

        self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self) -> None:
        assert CONTROLLER is not None
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""

        # 高频二进制视频帧推流路径（免 JSON / Base64 开销）
        if path == "/api/stream/push_frame":
            try:
                cap_ms = float((qs.get("cap_ms") or ["0"])[0] or 0.0)
                res = CONTROLLER.push_browser_frame(raw, capture_ms=cap_ms)
                self._json(res)
            except Exception as exc:
                self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, code=400)
            return

        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                body = {}
        except ValueError:
            body = {}

        try:
            if path == "/api/params":
                self._json(CONTROLLER.update_params(body))
            elif path == "/api/stream/browser_state":
                self._json(CONTROLLER.set_browser_stream_state(bool(body.get("active", False))))
            elif path == "/api/preset":
                self._json(CONTROLLER.apply_preset(str(body.get("id") or "")))
            elif path == "/api/backend":
                snap = CONTROLLER.set_backend(
                    str(body.get("backend") or CONTROLLER.backend),
                    address=body.get("address"),
                    sim_bandwidth=body.get("sim_bandwidth"),
                )
                self._json({"ok": True, "state": snap})
            elif path == "/api/preview_style":
                style = str(body.get("style") or "waveguide")
                if style in ("waveguide", "mono", "heatmap"):
                    with CONTROLLER.lock:
                        CONTROLLER.preview_style = style
                    CONTROLLER.save_config()
                    CONTROLLER._broadcast_state()
                self._json({"ok": True, "style": CONTROLLER.preview_style})
            elif path in ("/api/connect", "/api/warmup"):
                CONTROLLER.connect_async()
                self._json({"ok": True})
            elif path == "/api/disconnect":
                CONTROLLER.disconnect()
                self._json({"ok": True})
            elif path == "/api/start":
                CONTROLLER.start_stream()
                self._json({"ok": True})
            elif path == "/api/stop":
                CONTROLLER.stop_stream()
                self._json({"ok": True})
            elif path == "/api/blackout":
                res = CONTROLLER.blackout()
                self._json({"ok": True, **res})
            elif path == "/api/refresh":
                res = CONTROLLER.force_refresh()
                self._json({"ok": True, **res})
            elif path == "/api/draw":
                if not CONTROLLER.is_connected:
                    self._json({"ok": False, "error": "设备未连接，请先点击顶部“连接”按钮"}, code=409)
                    return
                png = str(body.get("png") or "")
                res = CONTROLLER.send_draw_png(png, full=bool(body.get("full")))
                self._json({"ok": True, **res})
            elif path == "/api/draw/import":
                data_url = str(body.get("image") or "")
                res = CONTROLLER.import_image_for_draw(
                    data_url,
                    mode=str(body.get("mode") or "eco_dark"),
                    threshold=int(body.get("threshold", 128)),
                    invert=bool(body.get("invert", False)),
                    push=bool(body.get("push", False)),
                )
                self._json(res)
            elif path == "/api/prompter/render":
                res = CONTROLLER.update_prompter(body, push=bool(body.get("push", True)))
                self._json(res)
            elif path == "/api/prompter/autoscroll":
                res = CONTROLLER.set_prompter_auto_scroll(
                    bool(body.get("enabled", False)),
                    interval_s=body.get("interval_s"),
                )
                self._json(res)
            elif path == "/api/prompter/native":
                res = CONTROLLER.send_native_teleprompter(
                    str(body.get("text") or ""),
                    title=str(body.get("title") or "MYVU Studio"),
                )
                self._json(res)
            elif path == "/api/hud":
                res = CONTROLLER.send_hud_card(
                    str(body.get("headline") or ""),
                    str(body.get("subtext") or ""),
                    big_clock=bool(body.get("big_clock", False)),
                )
                self._json(res)
            elif path == "/api/notify":
                res = CONTROLLER.send_native_notification(
                    str(body.get("title") or "提醒"),
                    str(body.get("content") or ""),
                    app_name=str(body.get("app_name") or "MYVU Studio"),
                )
                self._json(res)
            elif path == "/api/device/settings":
                res = CONTROLLER.apply_device_settings(body)
                self._json(res)
            elif path == "/api/device/sync_time":
                self._json(CONTROLLER.sync_device_time())
            elif path == "/api/bluetooth/on":
                self._json(CONTROLLER.bluetooth_power_on())
            elif path == "/api/bluetooth/scan":
                timeout = max(2.0, min(15.0, float(body.get("timeout", 6.0))))
                self._json(CONTROLLER.scan_ble_devices(timeout=timeout))
            elif path == "/api/exports/capture":
                self._json(CONTROLLER.capture_glass_screenshot())
            elif path == "/api/logs/clear":
                with CONTROLLER.lock:
                    CONTROLLER.logs.clear()
                CONTROLLER._broadcast_state()
                self._json({"ok": True})
            else:
                self._json({"ok": False, "error": f"未知接口：{path}"}, code=404)
        except Exception as exc:
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, code=400)

    def log_message(self, fmt: str, *args) -> None:
        pass


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8099,
    address: str = DEFAULT_ADDRESS,
    project_root: Path = DEFAULT_PROJECT,
    initial_backend: str = "simulator",
) -> tuple[ReusableThreadingHTTPServer, MyvuController]:
    global CONTROLLER
    ctrl = MyvuController(address=address, project_root=project_root, initial_backend=initial_backend)
    ctrl.launch()
    CONTROLLER = ctrl
    httpd = ReusableThreadingHTTPServer((host, port), StudioHandler)
    return httpd, ctrl


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--address", default=DEFAULT_ADDRESS)
    ap.add_argument("--project-root", default=str(DEFAULT_PROJECT))
    ap.add_argument(
        "--mode",
        choices=("sim", "ble", "rfcomm"),
        default="sim",
        help="启动默认运行后端：sim（离线模拟眼镜，默认）/ ble / rfcomm",
    )
    args = ap.parse_args()
    backend_map = {"sim": "simulator", "ble": "ble", "rfcomm": "rfcomm"}
    httpd, ctrl = create_server(
        host=args.host,
        port=args.port,
        address=args.address,
        project_root=Path(args.project_root),
        initial_backend=backend_map[args.mode],
    )
    print(f"MYVU Studio 已启动：http://{args.host}:{args.port}/ （模式：{backend_map[args.mode]}）", flush=True)
    # 启动即自动连接实机（实机模式），打开即用的软件体验
    if args.mode in ("ble", "rfcomm"):
        ctrl.connect_async()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        ctrl.shutdown()


if __name__ == "__main__":
    main()
