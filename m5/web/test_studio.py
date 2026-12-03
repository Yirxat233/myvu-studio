"""MYVU Studio 自动化单元测试、端到端 HTTP 集成测试与降热/提速量化基准。"""
from __future__ import annotations

import base64
import io
import json
import socket
import threading
import time
import urllib.error
import urllib.request

import numpy as np
from PIL import Image, ImageDraw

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
    decode_band,
    encode_band,
    lit_stats,
    parse_starry_band,
    plan_band_updates,
    starry_body,
)
from server import create_server
from vision import PRESETS, encode_rgb_to_1bpp, get_cjk_font, render_hud_card_payload, render_teleprompter_payload


def make_white_document_rgb(clock_text: str = "12:00:01") -> np.ndarray:
    """模拟典型的白底黑字网页/文档界面（高发热场景基准图）。"""
    img = Image.new("RGB", (1280, 720), (246, 248, 250))
    draw = ImageDraw.Draw(img)
    f_h = get_cjk_font(36)
    f_b = get_cjk_font(22)
    draw.rectangle([40, 30, 1240, 100], fill=(230, 236, 242), outline=(180, 190, 200), width=2)
    draw.text((64, 48), f"MYVU 文档阅读与网页测试  {clock_text}", fill=(20, 24, 30), font=f_h)
    lines = [
        "1. 传统白底界面直接 1bpp 投屏会导致超过 80% 光波导像素持续点亮。",
        "2. 开启智能省电暗底（auto_dark + adaptive_text）后，白底自动转黑底白字。",
        "3. 开启相邻变化带合并与无跨带扩散抖动后，仅顶部时钟变化时只传输 1~3 个带。",
        "4. 相比旧版变化带 > 6 就回退整帧 38.4KB，有效吞吐与流畅度成倍提升。",
    ]
    y = 140
    for idx in range(10):
        txt = lines[idx % len(lines)]
        draw.text((64, y), txt, fill=(28, 32, 38), font=f_b)
        y += 50
    return np.asarray(img, dtype=np.uint8)


def test_mvb1_and_virtual_lens() -> None:
    payload = bytearray(FRAME_BYTES)
    # 点亮第 2、3 带（y=32..64）
    payload[32 * STRIDE : 64 * STRIDE] = b"\xAA" * (32 * STRIDE)
    raw_band = encode_band(0, 32, W, 32, 42, bytes(payload[32 * STRIDE : 64 * STRIDE]), last=True)
    decoded = decode_band(raw_band)
    assert decoded.seq == 42 and decoded.y == 32 and decoded.h == 32 and decoded.is_last

    # CRC 破坏必须报错
    corrupted = bytearray(raw_band)
    corrupted[-1] ^= 0x01
    try:
        decode_band(bytes(corrupted))
        raise AssertionError("corrupted CRC should fail")
    except ValueError:
        pass

    # StMessage protobuf 环回 -> VirtualLens
    body = starry_body(ACTION_JSON, raw_band, 5001)
    act, extracted, mid = parse_starry_band(body)
    assert act == ACTION_JSON and extracted == raw_band and mid == 5001

    lens = VirtualLens()
    lens.ingest_starry_body(body)
    assert lens.packets_ok == 1
    assert lens.snapshot_bytes()[32 * STRIDE : 64 * STRIDE] == bytes(payload[32 * STRIDE : 64 * STRIDE])
    assert lens.snapshot_bytes()[0 : 32 * STRIDE] == b"\x00" * (32 * STRIDE)
    png_wg = lens.render_png(style="waveguide")
    png_hm = lens.render_png(style="heatmap", show_heatmap=True)
    assert png_wg.startswith(b"\x89PNG") and png_hm.startswith(b"\x89PNG")
    print("[PASS] MVB1 编解码、CRC 校验与 VirtualLens 显存环回")


def test_band_planner_and_benchmarks() -> None:
    # 1) 10 个连续变化带场景：对比旧版（>6带回退整帧 38424B）vs 新版（合并为 1 条带 12824B）
    prev = black_payload()
    cur = bytearray(prev)
    cur[4 * BAND_H * STRIDE : 14 * BAND_H * STRIDE] = b"\xFF" * (10 * BAND_H * STRIDE)
    plan = plan_band_updates(bytes(cur), prev, mode="auto", coalesce=True, max_gap=1)
    assert not plan.is_full
    assert len(plan.chunks) == 1
    assert plan.chunks[0].y == 64 and plan.chunks[0].h == 160
    assert plan.raw_payload_bytes == 12800
    saved_vs_old = (1.0 - (plan.raw_payload_bytes + 24) / (FRAME_BYTES + 24)) * 100.0
    assert saved_vs_old > 65.0

    # 2) 零变化帧跳过
    same_plan = plan_band_updates(bytes(cur), bytes(cur), mode="auto")
    assert len(same_plan.chunks) == 0

    # 3) 噪点死区过滤（单带仅 16 个像素变动，阈值 24 时跳过）
    noisy = bytearray(cur)
    noisy[0] ^= 0xFF
    noisy[1] ^= 0xFF
    noisy_plan = plan_band_updates(bytes(noisy), bytes(cur), mode="auto", noise_px_threshold=24)
    assert len(noisy_plan.chunks) == 0

    # 4) 白底文档降热基准测试
    doc1 = make_white_document_rgb("12:00:01")
    doc2 = make_white_document_rgb("12:00:02")

    legacy_params = {"fit": "crop", "dither": "fs", "auto_dark": False, "gamma": 0.85, "threshold": 120, "invert": False, "safe_scale": 100}
    p_legacy1, m_legacy1 = encode_rgb_to_1bpp(doc1, legacy_params)
    p_legacy2, _ = encode_rgb_to_1bpp(doc2, legacy_params)
    legacy_dirty = plan_band_updates(p_legacy2, p_legacy1, mode="band_delta", coalesce=False)

    eco_params = dict(PRESETS["eco_dark"])
    eco_params["fit"] = "contain"
    p_eco1, m_eco1 = encode_rgb_to_1bpp(doc1, eco_params)
    p_eco2, _ = encode_rgb_to_1bpp(doc2, eco_params)
    eco_plan = plan_band_updates(p_eco2, p_eco1, mode="auto", coalesce=True, noise_px_threshold=24)

    outline_params = dict(PRESETS["ultra_cool"])
    outline_params["fit"] = "contain"
    _, m_outline = encode_rgb_to_1bpp(doc1, outline_params)

    fast_params = dict(PRESETS["fast_stream"])
    fast_params["fit"] = "contain"
    p_fast1, m_fast1 = encode_rgb_to_1bpp(doc1, fast_params)
    p_fast2, _ = encode_rgb_to_1bpp(doc2, fast_params)
    fast_plan = plan_band_updates(p_fast2, p_fast1, mode="auto", coalesce=True, noise_px_threshold=40)

    print(
        f"[BENCH] 白底文档点亮率对比：旧版={m_legacy1['lit_ratio']}% -> "
        f"智能暗底(eco_dark)={m_eco1['lit_ratio']}% -> 线稿(ultra_cool)={m_outline['lit_ratio']}% | "
        f"编码耗时={m_eco1['encode_ms']}ms"
    )
    print(
        f"[BENCH] 顶部局部时钟变动带宽对比：旧版整帧FS脏带={len(legacy_dirty.dirty_bands)}带 -> "
        f"eco_dark={len(eco_plan.dirty_bands)}带/{eco_plan.raw_payload_bytes}B({len(eco_plan.chunks)}条消息) | "
        f"fast_stream={len(fast_plan.dirty_bands)}带/{fast_plan.raw_payload_bytes}B"
    )
    assert m_legacy1["lit_ratio"] > 70.0
    assert m_eco1["lit_ratio"] < 25.0
    assert m_outline["lit_ratio"] < 20.0
    assert eco_plan.raw_payload_bytes < FRAME_BYTES // 3
    print("[PASS] 降热管线与增量合并提速基准均显著达标")


def test_cjk_prompter_and_hud() -> None:
    from vision import wrap_text_lines
    sample = "当眼镜完成充电后，在顶部栏一键切换到“实机 BLE”或“实机高速 RFCOMM”即可无缝接管真机。"
    lines = wrap_text_lines(sample, get_cjk_font(32), 640 - 72)
    assert any("RFCOMM" in ln for ln in lines), f"RFCOMM should not split across lines: {lines}"
    payload, meta = render_teleprompter_payload("这是一段中文提词测试文本，确保在黑底光波导上极低发热且字体清晰无方块。" * 4)
    assert len(payload) == FRAME_BYTES
    assert 1.0 < meta["lit_ratio"] < 22.0
    hud_p, hud_m = render_hud_card_payload("15:00 评审", "低发热极简 HUD 测试", big_clock=True)
    assert len(hud_p) == FRAME_BYTES and hud_m["lit_ratio"] < 15.0
    print(f"[PASS] 中文提词（点亮率 {meta['lit_ratio']}%，英文整词不折断）与 HUD 时钟（点亮率 {hud_m['lit_ratio']}%）")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_http_end_to_end() -> None:
    import tempfile
    from pathlib import Path
    import transport
    import server
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmpdir, (
        patch.object(transport, "CONFIG_PATH", Path(tmpdir) / "test_config.json")
    ), patch.object(transport, "EXPORTS_DIR", Path(tmpdir) / "exports"), patch.object(
        server, "EXPORTS_DIR", Path(tmpdir) / "exports"
    ):
        port = _find_free_port()
        httpd, ctrl = create_server("127.0.0.1", port, initial_backend="simulator")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"

        def req_json(path: str, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"} if data is not None else {}
            r = urllib.request.Request(base + path, data=data, headers=headers)
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            # 等待模拟眼镜自动连接
            for _ in range(30):
                _, st = req_json("/api/state")
                if st.get("connected"):
                    break
                time.sleep(0.05)
            assert st["connected"] and st["backend"] == "simulator"

            # 静态资源与“你画我猜”命名检查
            with urllib.request.urlopen(base + "/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
                assert "MYVU Studio" in html
                assert "你画我猜" in html and "幕布画板" not in html
            with urllib.request.urlopen(base + "/static/app.js", timeout=5) as resp:
                js_src = resp.read().decode("utf-8")
                assert resp.status == 200 and "getDisplayMedia" in js_src and "你画我猜" in js_src
            with urllib.request.urlopen(base + "/static/styles.css", timeout=5) as resp:
                assert resp.status == 200

            # 测试浏览器共享屏幕二进制帧推流（/api/stream/push_frame）
            _, b_start = req_json("/api/stream/browser_state", {"active": True})
            assert b_start["ok"] and b_start["browser_streaming"] is True
            doc_img = Image.fromarray(make_white_document_rgb("22:55:00"))
            jbuf = io.BytesIO()
            doc_img.save(jbuf, format="JPEG", quality=85)
            jpeg_bytes = jbuf.getvalue()
            req_frame = urllib.request.Request(
                base + "/api/stream/push_frame?cap_ms=3.2",
                data=jpeg_bytes,
                headers={"Content-Type": "image/jpeg"},
            )
            with urllib.request.urlopen(req_frame, timeout=15) as resp:
                push1 = json.loads(resp.read().decode("utf-8"))
            assert push1["ok"] is True and push1["lit_ratio"] < 20.0
            # 第二帧相同内容应直接跳过（0 字节蓝牙发射）
            with urllib.request.urlopen(req_frame, timeout=15) as resp:
                push2 = json.loads(resp.read().decode("utf-8"))
            assert push2["ok"] is True and push2["skipped"] is True
            _, b_stop = req_json("/api/stream/browser_state", {"active": False})
            assert b_stop["ok"] and b_stop["running"] is False

            # 路径穿越防护
            try:
                urllib.request.urlopen(base + "/api/exports/..%2F..%2Fserver.py", timeout=5)
                raise AssertionError("path traversal should be rejected")
            except urllib.error.HTTPError as e:
                assert e.code in (403, 404)

            # 测试内置测试卡异步投屏（模拟模式高速无限制）
            req_json("/api/backend", {"backend": "simulator", "sim_bandwidth": "unlimited"})
            req_json("/api/params", {"source": "test_card", "fps": 8.0, "mode": "auto", "coalesce_bands": True})
            req_json("/api/start", {})
            time.sleep(1.3)
            _, st_run = req_json("/api/state")
            assert st_run["running"] is True
            assert st_run["stats"]["frames"] >= 2
            assert st_run["stats"]["lit_ratio"] < 20.0
            req_json("/api/stop", {})
            time.sleep(0.25)

            # 测试画板推送 + 图片导入转换
            img = Image.new("L", (640, 480), 0)
            ImageDraw.Draw(img).rectangle([100, 100, 500, 320], outline=255, width=6)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
            _, draw_res = req_json("/api/draw", {"png": data_url, "full": False})
            assert draw_res["ok"] is True

            _, imp_res = req_json("/api/draw/import", {"image": data_url, "mode": "eco_dark"})
            assert imp_res["ok"] is True and imp_res["preview"].startswith("data:image/png;base64,")

            # 测试提词、HUD、原生通知、硬件设置、紧急黑屏降温
            _, pr_res = req_json("/api/prompter/render", {"title": "测试", "text": "第一行\n第二行\n第三行", "push": True})
            assert pr_res["ok"] is True
            _, hud_res = req_json("/api/hud", {"headline": "测试看板", "subtext": "低发热", "big_clock": False})
            assert hud_res["ok"] is True
            _, nt_res = req_json("/api/notify", {"title": "测试", "content": "你好 MYVU"})
            assert nt_res["ok"] is True
            _, dev_res = req_json("/api/device/settings", {"brightness": 4, "air_mode": True})
            assert dev_res["ok"] is True and dev_res["device"]["brightness"] == 4
            _, blk_res = req_json("/api/blackout", {})
            assert blk_res["ok"] is True and blk_res["lit_ratio"] == 0.0

            # 确认窗口/显示器列表接口 200 正常（修复 EnumWindows pywin32 异常）
            st_win, wins = req_json("/api/windows")
            assert st_win == 200 and isinstance(wins, list)
            st_mon, mons = req_json("/api/monitors")
            assert st_mon == 200 and isinstance(mons, list) and len(mons) >= 1

            # 确认历史截屏归档接口正常
            _, exp_res = req_json("/api/exports")
            assert exp_res["items"] == []
            _, captured = req_json("/api/exports/capture", {})
            assert captured["ok"]
            _, exp_res = req_json("/api/exports")
            assert [item["id"] for item in exp_res["items"]] == [captured["id"]]
            with urllib.request.urlopen(base + "/api/exports/" + captured["id"] + "/g4-mirrored.png", timeout=5) as resp:
                assert resp.read(8) == b"\x89PNG\r\n\x1a\n"

            # 确认预览图 PNG 可读取
            with urllib.request.urlopen(base + "/api/preview.png?style=heatmap", timeout=5) as resp:
                assert resp.read().startswith(b"\x89PNG")

            print(
                f"[PASS] HTTP 端到端全链路测试通过（测试卡投屏 {st_run['stats']['frames']} 帧，"
                f"点亮率 {st_run['stats']['lit_ratio']}%，归档记录 {len(exp_res['items'])} 条）"
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctrl.shutdown()


if __name__ == "__main__":
    test_mvb1_and_virtual_lens()
    test_band_planner_and_benchmarks()
    test_cjk_prompter_and_hud()
    test_http_end_to_end()
    print("\nALL TESTS PASSED.")
