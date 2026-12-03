"""MYVU Windows validation panel; recording only via its explicit test button."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import ttk

ROOT = Path(__file__).resolve().parent
VENDOR = ROOT / "vendor" / "Meizu-Myvu-Client"
sys.path.insert(0, str(VENDOR / "python"))

from bleak import BleakScanner
from myvu.client import MyvuClient
from myvu.rfcomm_client import MyvuRfcommClient

DEFAULT_ADDRESS = ""


def load_init_script():
    # Upstream Python omits this asset; the same repository ships it for Android.
    path = VENDOR / "android/app/src/main/assets/captured_init.txt"
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            frame, kind, data = line.strip().split("\t")
            entries.append((frame, kind, bytes.fromhex(data)))
    return entries


class BleClient(MyvuClient):
    _load_init_script = staticmethod(load_init_script)


class RelayClient(MyvuRfcommClient):
    _load_init_script = staticmethod(load_init_script)


async def scan():
    found = await BleakScanner.discover(timeout=8, return_adv=True)
    matches = []
    for device, adv in found.values():
        name = adv.local_name or device.name or ""
        if device.address.upper() == DEFAULT_ADDRESS or any(
            word in name.lower() for word in ("myvu", "star", "flyme")
        ):
            matches.append(f"{name or 'MYVU'}  {device.address}  RSSI {adv.rssi}")
    return "\n".join(matches) or "未发现目标眼镜。请开机、靠近电脑，并断开手机连接后重试。"


def audio_devices():
    import sounddevice as sd
    rows = []
    for index, dev in enumerate(sd.query_devices()):
        if "MYVU" not in dev["name"]:
            continue
        api = sd.query_hostapis(dev["hostapi"])["name"]
        name = " ".join(dev["name"].split())
        rows.append(f"{index}: {name} | 输入 {dev['max_input_channels']} / 输出 {dev['max_output_channels']} | {api}")
    return "\n".join(rows) or "尚未发现 MYVU 音频端点。设备栏目分类不能代替实际音频检查。"


class Session:
    def __init__(self, *, ble_factory=None):
        self.ble = None
        self.relay = None
        self._ble_factory = ble_factory or BleClient

    @property
    def connected(self):
        return bool(self.ble and self.ble.is_connected)

    async def close(self):
        clients = (self.relay, self.ble)
        self.relay = self.ble = None
        errors = []
        for client in clients:
            if client is None:
                continue
            tasks = list(getattr(client, "_drain_tasks", []))
            tasks += [getattr(client, "_drain_task", None), getattr(client, "_heartbeat_task", None)]
            tasks = [task for task in tasks if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.wait_for(client.close(), timeout=8)
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            logging.warning("关闭连接时出现问题：%s", "; ".join(errors))

    async def connect(self, address, full=False):
        if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", address):
            raise ValueError("蓝牙地址格式应为 AA:BB:CC:DD:EE:FF")
        await self.close()
        try:
            self.ble = self._ble_factory(address, device_name="MYVU Windows Lab")
            await self.ble.connect()
            await self.ble.pair()
            await self.ble.establish_session()
            self.ble.start_drains()
            await self.ble.send_init_burst()
            if not self.connected:
                raise RuntimeError("低功耗蓝牙连接在初始化期间断开。")
            if not full:
                return
            for _ in range(40):
                if self.ble.spp_uuid:
                    break
                await asyncio.sleep(0.5)
            if not self.ble.spp_uuid:
                raise RuntimeError("眼镜未提供数据通道，请确认 Windows 音频配对及手机已断开。")
            self.relay = RelayClient(address, device_name="MYVU Windows Lab", service_uuid=self.ble.spp_uuid)
            await self.relay.connect()
            await self.relay.establish_session()
            self.relay.start_drains()
            await self.relay.send_init_burst()
            if not self.connected or not self.relay.is_connected:
                raise RuntimeError("连接在初始化期间断开。")
        except BaseException:
            await self.close()
            raise

    async def send(self, text, prompter=False):
        if not self.connected:
            raise RuntimeError("请先连接眼镜；如果连接已断开，请重新连接。")
        if not text.strip():
            raise ValueError("请先输入文字。")
        if len(text) > 500:
            raise ValueError("验证版单次限制 500 字，请缩短文字。")
        if prompter:
            if not self.relay or not self.relay.is_connected:
                raise RuntimeError("提词需要完整数据连接；请先完成 Windows 音频配对，再点“完整连接”。通知可直接发送。")
            await self.relay.open_teleprompter(text, title="我的眼镜助手")
        else:
            client = self.relay if self.relay and self.relay.is_connected else self.ble
            await client.push_notification("我的眼镜助手", text, app_name="MYVU Lab")


class QueueLog(logging.Handler):
    def __init__(self, events):
        super().__init__()
        self.events = events

    def emit(self, record):
        self.events.put(self.format(record))


class Panel:
    def __init__(self, root):
        self.root = root
        self.busy = False
        self.closing = False
        self.events = queue.Queue()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.session = Session()
        root.title("我的眼镜助手 · Windows 验证版")
        root.geometry("860x680")
        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="MYVU · 我的眼镜助手", font=("Microsoft YaHei UI", 20, "bold")).pack(anchor="w")
        ttk.Label(frame, text="中文显示与本地音频测试；尚未接入语音识别和 AI。", wraplength=800).pack(anchor="w", pady=(6, 12))
        ttk.Label(frame, text="请断开手机。音频是否可用以“检查音频”为准，无需纠结 Windows 的设备分类。", wraplength=800).pack(anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=12)
        self.address = tk.StringVar(value=DEFAULT_ADDRESS)
        ttk.Entry(row, textvariable=self.address, width=23).pack(side="left", padx=(0, 10))
        self.buttons = []
        for label, callback in (
            ("扫描眼镜", lambda: self.submit("scan")),
            ("检查音频", lambda: self.submit("audio")),
            ("连接", lambda: self.submit("connect", self.address.get().strip())),
            ("完整连接", lambda: self.submit("full", self.address.get().strip())),
            ("断开", lambda: self.submit("disconnect")),
        ):
            button = ttk.Button(row, text=label, command=callback)
            button.pack(side="left", padx=3)
            self.buttons.append(button)
        ttk.Label(frame, text="发送到眼前的文字").pack(anchor="w")
        self.text = tk.Text(frame, height=5, font=("Microsoft YaHei UI", 12), wrap="word")
        self.text.pack(fill="x", pady=6)
        self.text.insert("1.0", "你好，这是我们自己的眼镜助手。\n中文显示测试：今天也可以把想法变成现实。")
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        for label, action in (("发送通知卡片", "notify"), ("打开提词文字", "prompter")):
            button = ttk.Button(actions, text=label, command=lambda a=action: self.submit(a, self.text.get("1.0", "end-1c")))
            button.pack(side="left", padx=(0, 8))
            self.buttons.append(button)
        record_button = ttk.Button(actions, text="录音 5 秒并回放", command=lambda: self.submit("record"))
        record_button.pack(side="left", padx=(0, 8))
        self.buttons.append(record_button)
        ttk.Label(frame, text="录音仅在点击按钮后进行，倒数 3 秒开始，仅保存在本机。", wraplength=800).pack(anchor="w", pady=(6, 0))
        self.status = tk.StringVar(value="未连接")
        ttk.Label(frame, textvariable=self.status).pack(anchor="w", pady=10)
        self.output = tk.Text(frame, height=15, state="disabled", wrap="word", font=("Consolas", 10))
        self.output.pack(fill="both", expand=True)
        self.handler = QueueLog(self.events)
        logging.getLogger("myvu").addHandler(self.handler)
        logging.getLogger("myvu").setLevel(logging.INFO)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self.poll)

    async def operate(self, action, value):
        if action == "scan":
            return await scan()
        if action == "audio":
            return await asyncio.to_thread(audio_devices)
        if action == "record":
            env = dict(os.environ, PYTHONUTF8="1")
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-u", str(ROOT / "audio_check.py"), "--record",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env=env, cwd=str(ROOT), creationflags=0x08000000,
            )
            try:
                async for line in process.stdout:
                    self.events.put(line.decode("utf-8", errors="replace").rstrip())
                if await process.wait():
                    raise RuntimeError("录音测试失败，详情见上方日志。")
                return "音频测试结束，请确认是否听到了清晰的录音回放。"
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        if action in ("connect", "full"):
            await self.session.connect(value, full=action == "full")
            return "协议连接已建立。请发送测试文字，并在镜片上确认实际显示。"
        if action == "disconnect":
            await self.session.close()
            return "已断开。"
        await self.session.send(value, prompter=action == "prompter")
        return "文字已提交到蓝牙通道；是否显示成功，需要你查看镜片确认。"

    def submit(self, action, value=None):
        if self.busy or self.closing:
            return
        self.busy = True
        for button in self.buttons:
            button.state(["disabled"])
        self.status.set("正在处理…")

        async def job():
            try:
                result = await asyncio.wait_for(self.operate(action, value), timeout=75)
                self.events.put(result)
            except Exception as exc:
                self.events.put(f"操作失败：{type(exc).__name__}: {exc}")
            finally:
                self.events.put(("done", self.session.connected))

        asyncio.run_coroutine_threadsafe(job(), self.loop)

    def poll(self):
        if self.closing:
            return
        while not self.events.empty():
            item = self.events.get_nowait()
            if isinstance(item, tuple):
                self.busy = False
                for button in self.buttons:
                    button.state(["!disabled"])
                self.status.set("连接已建立；发送前会再次核验" if item[1] else "未连接")
            else:
                self.output.configure(state="normal")
                self.output.insert("end", str(item) + "\n")
                self.output.see("end")
                self.output.configure(state="disabled")
        self.root.after(100, self.poll)

    def close(self):
        self.closing = True
        self.root.withdraw()

        async def cleanup():
            current = asyncio.current_task()
            tasks = [task for task in asyncio.all_tasks() if task is not current]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.session.close()

        future = asyncio.run_coroutine_threadsafe(cleanup(), self.loop)

        def finish():
            if not future.done():
                self.root.after(100, finish)
                return
            logging.getLogger("myvu").removeHandler(self.handler)
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.root.destroy()

        finish()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--audio", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.scan:
        print(asyncio.run(scan()))
    elif args.audio:
        print(audio_devices())
    elif args.check:
        from myvu import relay, tlv
        entries = load_init_script()
        messages = [relay.parse_frame(data) for _, _, data in entries]
        assert any(message and message.msg_type == tlv.MSG_SEND for message in messages)
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        print(f"初始化资源可读取：{len(entries)} 条；蓝牙模块与 Tk 桌面组件可加载。尚未验证实机。")
    else:
        root = tk.Tk()
        Panel(root)
        root.mainloop()


if __name__ == "__main__":
    main()
