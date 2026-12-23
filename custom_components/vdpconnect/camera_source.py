"""Local camera snapshots for the door station.

Two sources, in order of preference:
  1. the H.264 video of an active SIP call (written by SipManager), and
  2. the monitor's on-demand local stream (the proprietary "SWITCH" UDP
     protocol implemented in vdpsip.local_stream).

The collected H.264 is turned into a JPEG with ffmpeg. ffmpeg ships with
Home Assistant OS/Container; elsewhere the `ffmpeg` binary must be on PATH.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from pathlib import Path

from .vdpsip.local_stream import LocalStream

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
        ffmpeg_bin: str = "ffmpeg",
        min_interval: float = 2.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.monitor_ip = monitor_ip
        self.home_id = home_id
        self.work_dir = work_dir
        self.call_video_paths = call_video_paths or []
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
        """Prefer the active call's video; else pull a fresh SWITCH stream."""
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

    async def _pull_switch(self) -> Path | None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        out = self.work_dir / "switch.h264"
        with contextlib.suppress(FileNotFoundError):
            out.unlink()
        stream = LocalStream(
            self.monitor_ip,
            self.home_id,
            local_ip=local_ip_for(self.monitor_ip),
            video_path=out,
            logger=self.log,
        )
        try:
            await stream.open()
            # Offer first: tells the monitor which ports to stream to. Without
            # it, start() is acknowledged but no video is sent.
            answer = await stream.offer(timeout=2.0)
            self.log.debug(
                "SWITCH offer answer=%s (monitor=%s home_id=%s local=%s)",
                (answer.params if answer else None),
                self.monitor_ip, self.home_id, local_ip_for(self.monitor_ip),
            )
            started = await stream.start(timeout=3.0)
            self.log.debug("SWITCH start=%s", started)
            if not started:
                return None
            # collect until a keyframe lands or ~4s pass
            for _ in range(40):
                await asyncio.sleep(0.1)
                writer = stream.video.writer
                if writer is not None and writer.has_keyframe:  # property, no ()
                    await asyncio.sleep(0.3)
                    break
        except OSError as err:
            self.log.debug("SWITCH pull failed: %s", err)
            return None
        finally:
            writer = stream.video.writer
            if writer is not None:
                self.log.debug(
                    "SWITCH video: keyframe=%s nal_counts=%s bytes=%s",
                    writer.has_keyframe, writer.nal_counts, writer.bytes_written,
                )
                with contextlib.suppress(Exception):
                    writer.close()
            with contextlib.suppress(Exception):
                stream.close()
        return out if (out.exists() and out.stat().st_size > 64) else None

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
