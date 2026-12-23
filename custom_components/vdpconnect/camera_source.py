"""Local camera snapshots for the door station.

Two sources, in order of preference:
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
from collections.abc import Callable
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
