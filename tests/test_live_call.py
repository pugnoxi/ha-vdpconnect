#!/usr/bin/env python3
"""Simulated door call: ring -> live picture -> end of the call.

Run:  python3 tests/test_live_call.py          (needs ffmpeg with libx264)
Optional: DOOR_H264=file.h264 uses a real recording instead of a test picture.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import struct
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "custom_components" / "vdpconnect"))
_pkg = types.ModuleType("vdpconnect")
_pkg.__path__ = [str(ROOT / "custom_components" / "vdpconnect")]
sys.modules["vdpconnect"] = _pkg

from fake_cloud import FakeCloud, FakeSwitchMonitor  # noqa: E402
from vdpconnect import sip_manager  # noqa: E402
from vdpconnect.camera_source import LiveJpeg, SwitchCamera  # noqa: E402
from vdpconnect.live_relay import LiveRelay  # noqa: E402
from vdpconnect.sip_manager import SipManager  # noqa: E402
from vdpconnect.vdpsip import Account  # noqa: E402
from vdpconnect.vdpsip.local_stream import LocalStream  # noqa: E402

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
         "-pix_fmt", "yuv420p", "-x264-params", "slices=1:sliced-threads=0", str(out)], check=True)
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
    """Streams a real H.264 file at 12.5 fps, every 10th frame 200 ms late (Wi-Fi)."""

    frames: list[list[bytes]] = []

    async def _stream(self, addr) -> None:
        seq, index, start = 0, 0, time.monotonic()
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
            late = 0.2 if index % 10 == 0 else 0.0
            await asyncio.sleep(max(0.0, start + index * 0.08 + late - time.monotonic()))


class DoorCloud(FakeCloud):
    """The call itself carries no media, as with a real monitor."""

    async def _send_video(self, addr, pt) -> None:
        return

    async def _send_audio(self, addr) -> None:
        return


class Setup:
    """A registered SipManager with relay, plus the simulated house around it."""

    async def __aenter__(self):
        self.tmp = Path(tempfile.mkdtemp())
        DoorMonitor.frames = frames_of(h264_source(self.tmp))
        self.monitor = DoorMonitor(HOME, reply_port=35207)
        await self.monitor.start()
        sip_manager.LocalStream = functools.partial(
            LocalStream, video_port=38280, control_port=35207, send_port=35208,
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


async def play(url: str, seconds: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-rtsp_transport", "tcp", "-i", url, "-t", str(seconds),
        "-f", "null", "-", stderr=asyncio.subprocess.PIPE)
    _, err = await asyncio.wait_for(proc.communicate(), 30)
    return proc.returncode, err.decode()


async def main() -> int:
    async with Setup() as env:
        check("no stream address while nobody is at the door", env.relay.url is None)
        ring = asyncio.ensure_future(env.cloud.ring(bye_after=5))
        await asyncio.sleep(2)
        check("ringing: stream address available", env.sip.call_state == "ringing" and bool(env.relay.url))
        code, log = await play(env.relay.url, 1.5)
        check("ringing: live video plays", code == 0 and "h264" in log and "320x240" in log, log[-200:] if code else "")
        check("the stream has no sound", "Audio:" not in log)
        jpeg = await env.camera.snapshot()
        check("ringing: snapshot of the live picture", bool(jpeg) and jpeg[:2] == b"\xff\xd8")

        live = LiveJpeg(lambda: env.relay.url)
        began, times, whole = time.monotonic(), [], True
        async for frame in live.frames():
            times.append(time.monotonic() - began)
            whole = whole and frame[:2] == b"\xff\xd8" and frame[-2:] == b"\xff\xd9"
            if times[-1] > 5:
                break
        steady = [t for t in times if t > 1]
        longest = max(b - a for a, b in zip(steady, steady[1:]))
        check("live JPEG: starts at once in the middle of a call", times[0] < 1, f"{times[0]:.2f} s")
        check("live JPEG: full frame rate", whole and len(steady) > 45, f"{len(steady)} frames in 4 s")
        check("live JPEG: late packets don't show", longest < 0.16, f"longest pause {longest * 1000:.0f} ms")
        await asyncio.sleep(0.3)
        check("live JPEG: ffmpeg stops with the last viewer", live._task is None and live._viewers == 0)

        check("answer", await env.sip.answer() and env.sip.call_state == "active")

        async def watch() -> int:
            return len([1 async for _ in live.frames()])

        viewer = asyncio.ensure_future(watch())
        await ring
        await asyncio.sleep(1.5)
        check("states ringing, active, ended, idle", env.states == ["ringing", "active", "ended", "idle"], str(env.states))
        check("no stream address after the call", env.relay.url is None)
        check("live JPEG: ends with the call", await asyncio.wait_for(viewer, 5) > 45)

        ring = asyncio.ensure_future(env.cloud.ring(bye_after=20))
        await asyncio.sleep(1.5)
        code, log = await play(env.relay.url, 1)
        await env.sip.answer()
        await asyncio.sleep(0.5)
        check("second call works, hang up ends it", code == 0 and await env.sip.hangup() and env.relay.url is None)
        ring.cancel()
    print("FAILED: " + ", ".join(FAILED) if FAILED else "all passed")
    return bool(FAILED)


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG if "-v" in sys.argv else logging.ERROR)
    sys.exit(asyncio.run(main()))
