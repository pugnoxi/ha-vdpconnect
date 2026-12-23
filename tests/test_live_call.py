#!/usr/bin/env python3
"""Simulated door call: ring -> live picture -> answer -> sound both ways.

Run:  python3 tests/test_live_call.py          (needs ffmpeg with libx264)
Optional: DOOR_H264=file.h264 uses a real recording instead of a test picture.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import os
import struct
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "custom_components" / "vdpconnect"))
_pkg = types.ModuleType("vdpconnect")
_pkg.__path__ = [str(ROOT / "custom_components" / "vdpconnect")]
sys.modules["vdpconnect"] = _pkg

from fake_cloud import FakeCloud, FakeSwitchMonitor, ulaw_decode  # noqa: E402
from vdpconnect import sip_manager  # noqa: E402
from vdpconnect.camera_source import SwitchCamera  # noqa: E402
from vdpconnect.live_relay import ALAW_TO_ULAW, LiveRelay  # noqa: E402
from vdpconnect.sip_manager import SipManager  # noqa: E402
from vdpconnect.vdpsip import Account  # noqa: E402
from vdpconnect.vdpsip.local_stream import LocalStream  # noqa: E402
from vdpconnect.vdpsip.rtp import linear_to_alaw, linear_to_ulaw  # noqa: E402

HOME = "6400000abcde"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    if not ok:
        FAILED.append(name)


def h264_source(tmp: Path) -> Path:
    if os.environ.get("DOOR_H264"):
        return Path(os.environ["DOOR_H264"])
    out = tmp / "door.h264"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x240:r=12.5:d=20",
         "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "45",
         "-pix_fmt", "yuv420p", "-x264-params", "slices=1", str(out)], check=True)
    return out


def frames_of(path: Path) -> list[list[bytes]]:
    data = path.read_bytes()
    parts = [p.rstrip(b"\0") for p in data.split(b"\0\0\1")[1:]]
    frames, pending = [], []
    for nal in parts:
        pending.append(nal)
        if nal[0] & 0x1F in (1, 5):
            frames.append(pending)
            pending = []
    return frames


class DoorMonitor(FakeSwitchMonitor):
    """Streams a real H.264 file at 12.5 fps, like the monitor does."""

    frames: list[list[bytes]] = []

    async def _stream(self, addr) -> None:
        seq, index = 0, 0
        while True:
            nals = self.frames[index % len(self.frames)]
            for i, nal in enumerate(nals):
                chunks = [nal]
                if len(nal) > 1300:
                    body = [nal[1:][k : k + 1300] for k in range(0, len(nal) - 1, 1300)]
                    chunks = [
                        bytes([(nal[0] & 0xE0) | 28,
                               (nal[0] & 0x1F) | (0x80 if k == 0 else 0) | (0x40 if k == len(body) - 1 else 0)]) + part
                        for k, part in enumerate(body)
                    ]
                for k, chunk in enumerate(chunks):
                    last = i == len(nals) - 1 and k == len(chunks) - 1
                    seq = (seq + 1) & 0xFFFF
                    self._video.sendto(
                        struct.pack(">BBHII", 0x80, (0x80 if last else 0) | 96, seq, 225000 + index * 7200, 7) + chunk, addr)
            index += 1
            await asyncio.sleep(0.08)


class DoorCloud(FakeCloud):
    """After the answer the door sends a 1 kHz tone and records what it hears."""

    async def _send_video(self, addr, pt) -> None:
        return

    async def _send_audio(self, addr) -> None:
        self.heard: list[int] = []
        plain = self.audio_sink.datagram_received

        def listen(data, src):
            if data[1] & 0x7F == 0:
                self.heard += [ulaw_decode(b) for b in data[12:]]
            plain(data, src)

        self.audio_sink.datagram_received = listen
        for n in range(100000):
            payload = bytes(linear_to_ulaw(int(9000 * math.sin(2 * math.pi * 1000 * (n * 160 + i) / 8000))) for i in range(160))
            self._audio_tr.sendto(struct.pack(">BBHII", 0x80, 0, n & 0xFFFF, n * 160, 9) + payload, addr)
            await asyncio.sleep(0.02)


class Setup:
    """A registered SipManager with relay, plus the simulated house around it."""

    async def __aenter__(self):
        self.tmp = Path(tempfile.mkdtemp())
        DoorMonitor.frames = frames_of(h264_source(self.tmp))
        self.monitor = DoorMonitor(HOME, reply_port=35207)
        await self.monitor.start()
        sip_manager.LocalStream = functools.partial(
            LocalStream, video_port=38280, audio_port=39280, control_port=35207, send_port=35208,
            monitor_control_port=self.monitor.port, multicast=None)
        self.cloud = DoorCloud("6e0000abcdef", "pw")
        await self.cloud.start()
        self.relay = LiveRelay()
        await self.relay.start()
        self.sip = SipManager(Account("6e0000abcdef", "pw", "127.0.0.1", self.cloud.port, expires=120),
                              media_dir=self.tmp / "media", monitor_ip="127.0.0.1", home_id=HOME, relay=self.relay)
        self.states: list[str] = []
        self.sip.on_call_state = self.states.append
        await self.sip.start()
        for _ in range(50):
            await asyncio.sleep(0.1)
            if self.sip.registered:
                break
        self.camera = SwitchCamera("127.0.0.1", HOME, self.tmp / "media", live_h264=self.relay.annexb)
        return self

    async def __aexit__(self, *_):
        await self.sip.stop()
        await self.relay.stop()
        self.monitor.close()
        self.cloud.close()


async def ffmpeg_level(url: str, seconds: float, *extra: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-rtsp_transport", "tcp", "-i", url, "-t", str(seconds),
        "-af", "volumedetect", *extra, "-f", "null", "-", stderr=asyncio.subprocess.PIPE)
    _, err = await asyncio.wait_for(proc.communicate(), 30)
    return proc.returncode, err.decode()


async def main() -> int:
    check("a-law audio converts to mu-law", all(
        abs(ulaw_decode(ALAW_TO_ULAW[linear_to_alaw(v)]) - v) <= max(40, abs(v) * 0.08) for v in range(-30000, 30000, 777)))
    async with Setup() as env:
        check("no stream address while nobody is at the door", env.relay.url is None)
        ring = asyncio.ensure_future(env.cloud.ring(bye_after=12))
        await asyncio.sleep(2)
        check("ringing: stream address available", env.sip.call_state == "ringing" and bool(env.relay.url))
        code, log = await ffmpeg_level(env.relay.url, 1.5, "-an")
        check("ringing: live video plays", code == 0 and "h264" in log and "320x240" in log, log[-200:] if code else "")
        jpeg = await env.camera.snapshot()
        check("ringing: snapshot of the live picture", bool(jpeg) and jpeg[:2] == b"\xff\xd8")
        check("answer", await env.sip.answer() and env.sip.call_state == "active")
        await asyncio.sleep(0.5)
        code, log = await ffmpeg_level(env.relay.url, 2)
        level = next((ln.split("mean_volume:")[1] for ln in log.splitlines() if "mean_volume" in ln), "")
        check("active: sound of the door in the stream", bool(level) and float(level.split()[0]) > -30, level)

        reader, writer = await asyncio.open_connection("127.0.0.1", env.relay._port)

        async def rtsp(method, path="", *head):
            writer.write(("\r\n".join([f"{method} {env.relay.url}{path} RTSP/1.0", "CSeq: 1", *head]) + "\r\n\r\n").encode())
            answer = (await reader.readuntil(b"\r\n\r\n")).decode()
            size = [ln for ln in answer.split("\r\n") if ln.startswith("Content-Length")]
            return answer + ((await reader.readexactly(int(size[0].split()[1]))).decode() if size else "")

        need = "Require: www.onvif.org/ver20/backchannel"
        check("talk: offered on request only", "a=sendonly" in await rtsp("DESCRIBE", "", need)
              and "a=sendonly" not in await rtsp("DESCRIBE"))
        await rtsp("SETUP", "/trackID=2", need, "Transport: RTP/AVP/TCP;unicast;interleaved=4-5")
        await rtsp("PLAY")
        env.cloud.heard.clear()
        voice = bytes(linear_to_ulaw(int(9000 * math.sin(2 * math.pi * 440 * i / 8000))) for i in range(160))
        for n in range(50):
            packet = struct.pack(">BBHII", 0x80, 0, n, n * 160, 5) + voice
            writer.write(b"$" + struct.pack(">BH", 4, len(packet)) + packet)
            await asyncio.sleep(0.02)
        loud = sum(abs(x) > 1000 for x in env.cloud.heard)
        check("talk: microphone reaches the door", loud > 4000, f"{loud} loud samples")
        writer.close()
        await ring
        await asyncio.sleep(1.5)
        check("states ringing, active, ended, idle", env.states == ["ringing", "active", "ended", "idle"], str(env.states))
        check("no stream address after the call", env.relay.url is None)

        ring = asyncio.ensure_future(env.cloud.ring(bye_after=20))
        await asyncio.sleep(1.5)
        code, log = await ffmpeg_level(env.relay.url, 1, "-an")
        await env.sip.answer()
        await asyncio.sleep(0.5)
        check("second call works, hang up ends it", code == 0 and await env.sip.hangup() and env.relay.url is None)
        ring.cancel()
    print("FAILED: " + ", ".join(FAILED) if FAILED else "all passed")
    return bool(FAILED)


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG if "-v" in sys.argv else logging.ERROR)
    sys.exit(asyncio.run(main()))
