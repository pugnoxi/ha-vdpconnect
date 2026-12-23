"""Local camera pictures of the door station: snapshots and live JPEG frames.

Snapshots have two sources, in order of preference:
  1. the newest picture of the live relay (current or most recent call), and
  2. the recording of the last call, which survives a restart.

The collected H.264 is turned into a JPEG with ffmpeg. ffmpeg ships with
Home Assistant OS/Container; elsewhere the `ffmpeg` binary must be on PATH.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


def local_ip_for(remote_ip: str) -> str:
    """Pick the local source IP the OS would use to reach remote_ip."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((remote_ip, 9))
        return sock.getsockname()[0]
    except OSError:
        return "0.0.0.0"
    finally:
        sock.close()


class LiveJpeg:
    """The live picture as JPEG frames at full frame rate, for MJPEG viewers.

    All viewers share one ffmpeg, which only runs while somebody watches.
    """

    def __init__(
        self,
        url: Callable[[], str | None],
        *,
        ffmpeg_bin: str = "ffmpeg",
        logger: logging.Logger | None = None,
    ) -> None:
        self._url = url
        self.ffmpeg_bin = ffmpeg_bin
        self.log = logger or _LOGGER
        self._viewers = 0
        self._task: asyncio.Task | None = None
        self._frame = b""
        self._next: asyncio.Future[None] | None = None

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield the newest frame whenever there is one, until the picture ends.

        A slow viewer skips frames instead of falling behind.
        """
        loop = asyncio.get_running_loop()
        self._viewers += 1
        try:
            if self._task is None or self._task.done():
                self._frame = b""
                self._next = loop.create_future()
                self._task = asyncio.create_task(self._run())
            task, sent = self._task, b""
            while True:
                if self._frame is not sent and self._frame:
                    sent = self._frame
                    yield sent
                    continue
                if task.done():
                    return
                await asyncio.wait({task, self._next}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._viewers -= 1
            if not self._viewers and self._task is not None:
                self._task.cancel()
                self._task = None

    def _publish(self, frame: bytes) -> None:
        self._frame = frame
        waiting, self._next = self._next, asyncio.get_running_loop().create_future()
        if waiting is not None and not waiting.done():
            waiting.set_result(None)

    async def _run(self) -> None:
        url = self._url()
        if url is None:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                self.ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                "-probesize", "32", "-analyzeduration", "0",
                "-rtsp_transport", "tcp", "-i", url,
                # A fine time base, as frames replayed to a late viewer are 1 ms apart.
                "-an", "-fps_mode", "passthrough", "-enc_time_base", "1:90000",
                "-c:v", "mjpeg", "-q:v", "4",
                "-f", "image2pipe", "-flush_packets", "1", "-",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            self.log.warning("ffmpeg not usable for the live picture: %s", err)
            return
        try:
            data = bytearray()
            while chunk := await proc.stdout.read(65536):
                data += chunk
                # A JPEG ends with FF D9, which can't occur inside its picture data.
                while (end := data.find(b"\xff\xd9")) >= 0:
                    self._publish(bytes(data[: end + 2]))
                    del data[: end + 2]
        finally:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


class SwitchCamera:
    """Produce JPEG snapshots from the monitor's local H.264 stream."""

    def __init__(
        self,
        monitor_ip: str,
        home_id: str,
        work_dir: Path,
        *,
        call_video_paths: list[Path] | None = None,
        live_h264: Callable[[], bytes | None] | None = None,
        ffmpeg_bin: str = "ffmpeg",
        min_interval: float = 2.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.monitor_ip = monitor_ip
        self.home_id = home_id
        self.work_dir = work_dir
        self.call_video_paths = call_video_paths or []
        self.live_h264 = live_h264
        self.ffmpeg_bin = ffmpeg_bin
        self.min_interval = min_interval
        self.log = logger or _LOGGER
        self._lock = asyncio.Lock()
        self._cache: bytes | None = None
        self._cache_ts = 0.0

    async def snapshot(self) -> bytes | None:
        """Return a JPEG, using a short cache to avoid hammering the monitor."""
        now = time.monotonic()
        if self._cache is not None and (now - self._cache_ts) < self.min_interval:
            return self._cache
        async with self._lock:
            now = time.monotonic()
            if self._cache is not None and (now - self._cache_ts) < self.min_interval:
                return self._cache
            h264 = await self._collect_h264()
            if not h264 or not h264.exists() or h264.stat().st_size < 64:
                return self._cache
            jpeg = await self._to_jpeg(h264)
            if jpeg:
                self._cache = jpeg
                self._cache_ts = time.monotonic()
            return self._cache

    async def _collect_h264(self) -> Path | None:
        """The live picture if there is one, else the last recording."""
        if self.live_h264 is not None and (data := self.live_h264()):
            path = self.work_dir / "live.h264"
            await asyncio.get_running_loop().run_in_executor(None, path.write_bytes, data)
            return path
        # Prefer the most recent recording captured during a call/doorbell.
        best: Path | None = None
        best_mtime = 0.0
        for path in self.call_video_paths:
            if path and path.exists() and path.stat().st_size > 256:
                mtime = path.stat().st_mtime
                if mtime > best_mtime:
                    best_mtime, best = mtime, path
        if best is not None:
            return best
        # No on-demand SWITCH pull: the monitor only streams during an active
        # call, and pulling here would fight the doorbell capture for UDP ports.
        return None

    async def _to_jpeg(self, h264: Path) -> bytes | None:
        out = self.work_dir / "snapshot.jpg"
        with contextlib.suppress(FileNotFoundError):
            out.unlink()
        cmd = [
            self.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "h264", "-i", str(h264),
            "-update", "1", "-frames:v", "300", "-q:v", "3",
            str(out),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except (FileNotFoundError, asyncio.TimeoutError) as err:
            self.log.warning("ffmpeg not usable for snapshot: %s", err)
            return None
        if proc.returncode != 0:
            self.log.debug("ffmpeg failed: %s", stderr.decode("utf-8", "replace")[-200:])
        if out.exists() and out.stat().st_size > 0:
            return await asyncio.get_running_loop().run_in_executor(None, out.read_bytes)
        return None
