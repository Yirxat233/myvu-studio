"""Receive one device-generated screenshot/log over BLE. No uploader/OTA writes."""
import argparse
import asyncio
from datetime import datetime, timezone, timedelta
import json
import logging
from pathlib import Path
import struct

import lab
from myvu import relay
from glass_share import ShareReceiver, parse_share, share_frame, reply, g4_preview


def unpack_tlv(data):
    fields, offset = {}, 0
    while offset < len(data):
        if len(data) - offset < 3:
            raise ValueError("truncated TLV header")
        tag, size = data[offset], struct.unpack_from(">H", data, offset + 1)[0]
        offset += 3
        if size > len(data) - offset or tag in fields:
            raise ValueError("invalid TLV length or duplicate field")
        fields[tag] = data[offset:offset + size]
        offset += size
    return fields


def share_payload(frame):
    """Known outer-only category 5, or explicitly identified SuperMessage 5."""
    if not frame or frame[0] != 1:
        return None
    outer = unpack_tlv(frame[1:])
    body = outer.get(113, b"")
    # Only try the wrapped form when its appUniteCode explicitly selects share.
    try:
        inner = unpack_tlv(body)
    except ValueError:
        inner = {}
    if inner.get(109) == b"\x05" and inner.get(100) == b"\x03" and 105 in inner:
        message = relay.parse_frame(frame)
        return inner[105], message
    if outer.get(112) == b"\x05":
        return body, None
    return None


async def run(args):
    receiver, done = ShareReceiver(), asyncio.Event()
    stats = {"share_messages": 0, "json_replies": [], "error": "", "armed": False}
    class ExportBle(lab.BleClient):
        async def _on_relay_frame(self, frame):
            try:
                shared = share_payload(frame)
            except ValueError:
                return await super()._on_relay_frame(frame)
            if shared is None:
                return await super()._on_relay_frame(frame)
            body, wrapped = shared
            try:
                message = parse_share(body)
                if wrapped is not None and wrapped.need_callback:
                    self.seq.last_recv_id = max(self.seq.last_recv_id, wrapped.msg_id)
                    await self._transport_send(self.seq.ack_frame(wrapped))
                stats["share_messages"] += 1
                answer = receiver.handle(message) if stats["armed"] else reply(11, message.task)
                await self._transport_send(share_frame(answer))
                if receiver.complete is not None or receiver.error:
                    done.set()
            except Exception as error:
                stats["error"] = type(error).__name__ + ": " + str(error)
                done.set()

        def _on_app_message(self, payload):
            from myvu.applayer import _find_json_objects
            for candidate in _find_json_objects(payload.decode("utf-8", "replace")):
                try:
                    value = json.loads(candidate)
                except ValueError:
                    continue
                if isinstance(value, dict) and value.get("action") in ("screenshot", "user_feedback") and len(stats["json_replies"]) < 20:
                    stats["json_replies"].append(value)
            super()._on_app_message(payload)

    session = lab.Session(ble_factory=ExportBle)
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    directory = Path(args.output) / (args.kind + "-" + stamp)
    directory.mkdir(parents=True, exist_ok=False)
    report = {"kind": args.kind, "purpose": "device-to-PC diagnostic export; not screen casting", "complete": False}
    try:
        print("Connecting for receive-only " + args.kind + " export...", flush=True)
        await asyncio.wait_for(session.connect(args.address, full=False), 70)
        client = session.ble
        stats["armed"] = True
        if args.kind == "screenshot":
            request = {"action": "screenshot", "data": {"action": "get_glass_screenshot", "value": json.dumps({"useEncoding": True}, separators=(",", ":"))}}
        else:
            request = {"action": "user_feedback", "data": {"action": "get_glass_log", "channel": "BLE", "filePath": "/tmp/myvu-ulog/"}}
        print("Requesting one device-generated file; no file upload or firmware write.", flush=True)
        await client.send_action(json.dumps(request, separators=(",", ":")))
        try:
            await asyncio.wait_for(done.wait(), 35)
        except asyncio.TimeoutError:
            stats["error"] = "No complete file received within 35 seconds"
        if receiver.error:
            stats["error"] = receiver.error
        if receiver.complete is not None:
            complete = receiver.complete
            raw = directory / "original.bin"
            raw.write_bytes(complete["data"])
            report.update(complete=True, bytes=len(complete["data"]), md5=complete["md5"],
                          md5_provided=complete["md5_provided"], chunks=complete["chunks"], remote_name=complete["name"])
            print("Received complete file:", len(complete["data"]), "bytes; device MD5 supplied:", complete["md5_provided"], flush=True)
            if args.kind == "screenshot":
                data = complete["data"]
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    (directory / "screenshot.png").write_bytes(data)
                elif data.startswith(b"\xff\xd8\xff"):
                    (directory / "screenshot.jpg").write_bytes(data)
                else:
                    try:
                        for mirror, name in ((False, "g4-native.png"), (True, "g4-mirrored.png")):
                            (directory / name).write_bytes(g4_preview(data, mirror=mirror))
                        report["preview"] = "Strict 640x480 RLE G4; horizontal orientation requires visual verification"
                    except ValueError as error:
                        report["preview_error"] = str(error)
        else:
            print("Export incomplete:", stats["error"] or "No validated file", flush=True)
    except Exception as error:
        stats["error"] = type(error).__name__ + ": " + str(error)
        print("Export did not complete:", stats["error"], flush=True)
    finally:
        if receiver.active is not None and session.connected:
            try:
                await asyncio.wait_for(session.ble._transport_send(share_frame(reply(11, receiver.active.task))), 3)
            except Exception:
                pass
        stats.pop("armed", None)
        report["diagnostic"] = stats
        (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        await session.close()
        print("Report saved to " + str(directory / "report.json"), flush=True)
    return report["complete"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("screenshot", "log"), default="screenshot")
    parser.add_argument("--address", default=lab.DEFAULT_ADDRESS)
    parser.add_argument("--output", default="output/research/glass-exports")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(0 if asyncio.run(run(args)) else 1)


if __name__ == "__main__":
    main()
