"""SIP side of the intercom: registration, doorbell calls, call media.

Wraps the vendored `vdpsip` asyncio SIP stack. The manager keeps at most one
active call, mirrors its state, and hands the door video (SWITCH) and the call's
audio to the live relay, which the camera entity streams from.

Callbacks (set by the hub) are plain callables so this module stays free of
Home Assistant imports and is unit-testable on its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from pathlib import Path

from .camera_source import local_ip_for
from .live_relay import LiveRelay
from .const import CALL_ACTIVE, CALL_ENDED, CALL_IDLE, CALL_RINGING
from .vdpsip import Account, Call, SipUA
from .vdpsip.local_stream import LocalStream

_LOGGER = logging.getLogger(__name__)

MAX_CALL_SECONDS = 300  # never leave the door station open indefinitely
AUDIO_CHECK_SECONDS = 4

_STATE_MAP = {
    "init": CALL_RINGING,
    "ringing": CALL_RINGING,
    "early": CALL_RINGING,
    "confirmed": CALL_ACTIVE,
    "established": CALL_ACTIVE,
}


def _media_lines(sdp: str | None) -> str:
    """The address, port and direction lines of an SDP, for the log."""
    keep = ("c=", "m=", "a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive")
    return " | ".join(ln for ln in (sdp or "").splitlines() if ln.startswith(keep)) or "none"


class SipManager:
    """Owns the SIP user agent and the current call for one config entry."""

    def __init__(
        self,
        account: Account,
        *,
        media_dir: Path,
        monitor_ip: str = "",
        home_id: str = "",
        auto_early_media: bool = True,
        relay: LiveRelay | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.log = logger or _LOGGER
        self.account = account
        self.media_dir = media_dir
        self.monitor_ip = monitor_ip
        self.home_id = home_id
        self.auto_early_media = auto_early_media
        self.relay = relay
        if relay is not None:
            relay.on_talk = self._on_talk
        self.ua = SipUA(account, sdp_address="local", logger=self.log)
        self.ua.on_incoming_call = self._on_incoming
        self.ua.on_registration = self._on_registration

        self.registered = False
        self.register_detail = ""
        self.call: Call | None = None
        self.call_state = CALL_IDLE
        self.last_ring: float | None = None
        self.last_caller = ""

        # hub-supplied listeners
        self.on_doorbell: Callable[[str], None] | None = None
        self.on_call_state: Callable[[str], None] | None = None
        self.on_registration_change: Callable[[bool, str], None] | None = None

        self._video_path = media_dir / "door_video.h264"
        self._switch_path = media_dir / "door_switch.h264"
        self._audio_path = media_dir / "door_audio.wav"
        self._switch_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._stream: LocalStream | None = None  # SWITCH stream of the current call
        self._lan_audio = False  # the door's sound arrives over the LAN

    # --- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        await self.ua.start()
        self.ua.start_registration()
        self.log.debug("SIP user agent started on port %s", self.ua.local_port)

    async def stop(self) -> None:
        if self.call is not None:
            with contextlib.suppress(Exception):
                await self.call.hangup()
        with contextlib.suppress(Exception):
            await self.ua.close(unregister=True)

    @property
    def video_path(self) -> Path:
        return self._video_path

    @property
    def switch_path(self) -> Path:
        return self._switch_path

    @property
    def audio_path(self) -> Path:
        return self._audio_path

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- registration -------------------------------------------------------
    def _on_registration(self, ok: bool, detail: str) -> None:
        self.registered = ok
        self.register_detail = detail
        if self.on_registration_change:
            self.on_registration_change(ok, detail)

    # --- incoming call (doorbell) ------------------------------------------
    def _on_incoming(self, call: Call) -> None:
        # Replace any stale call reference.
        self.call = call
        # Don't record the SIP call's own media (it carries little/no video);
        # the door video is captured via SWITCH below. Leaving these unset also
        # avoids opening files on the event loop during early media.
        call.video_path = None
        call.audio_path = None
        call.on_state = self._on_call_state
        self._lan_audio = False
        if self.relay is not None:
            self.relay.begin()
            call.audio.on_rtp = lambda *rtp: self._on_audio(call, "sip", *rtp)
        self.log.debug("doorbell media offer: %s", _media_lines(call.offer))
        self.last_ring = time.time()
        self.last_caller = call.remote_party
        self._set_state(CALL_RINGING)
        if self.on_doorbell:
            self.on_doorbell(self.last_caller)
        # Pull the preview video without fully answering, so a snapshot works
        # the moment the bell rings.
        if self.auto_early_media:
            self._spawn(self._safe_early_media(call))
        # While the call is active the monitor streams the door video over the
        # local SWITCH protocol — capture it so the camera shows the door.
        if self.monitor_ip and self.home_id:
            if self._switch_task and not self._switch_task.done():
                self._switch_task.cancel()
            self._switch_task = asyncio.create_task(self._switch_capture(call))

    async def _safe_early_media(self, call: Call) -> None:
        with contextlib.suppress(Exception):
            await call.early_media()

    # --- live audio ---------------------------------------------------------
    def _on_audio(self, call: Call, source: str, *rtp) -> None:
        """Pass the door's audio on, but only once the call was answered."""
        if self.relay is not None and call is self.call and call.state == "confirmed":
            self.relay.feed_audio(source, *rtp)

    def _on_lan_audio(self, call: Call, stream: LocalStream, *rtp) -> None:
        if call is self.call and not self._lan_audio and rtp[0] in (0, 8):
            self._lan_audio = True
            # Talk back in the codec the monitor uses itself.
            stream.audio.payload_type = rtp[0]
            stream.audio.codec = "PCMA" if rtp[0] == 8 else "PCMU"
        self._on_audio(call, "lan", *rtp)

    def _on_talk(self, payload: bytes) -> None:
        """Microphone audio of a viewer, sent to the door during a call."""
        if self.call is None or self.call.state != "confirmed":
            return
        # Answer on the path the door's sound comes in on.
        if self._lan_audio and not self.call.audio.packets_rx and self._stream is not None:
            self._stream.talk(payload)
        else:
            self.call.audio.queue_ulaw(payload)

    async def _check_audio(self, call: Call) -> None:
        await asyncio.sleep(AUDIO_CHECK_SECONDS)
        if call.ended.is_set():
            return
        lan = self._stream.audio_stats() if self._stream is not None else "LAN audio: no stream"
        if self._lan_audio or call.audio.payload_types_rx & {0, 8}:
            self.log.debug("door audio is arriving: SIP %s; %s", call.audio.stats(), lan)
        else:
            self.log.warning(
                "Call answered, but no door audio after %s s (SIP %s; %s; answered with: %s)",
                AUDIO_CHECK_SECONDS, call.audio.stats(), lan,
                _media_lines((call.local_sdp or b"").decode("utf-8", "replace")),
            )

    async def _switch_capture(self, call: Call) -> None:
        """Record the door video via SWITCH for as long as the call is alive."""
        # Creating the stream opens the capture file; do it off the event loop.
        loop = asyncio.get_running_loop()
        stream = await loop.run_in_executor(
            None,
            lambda: LocalStream(
                self.monitor_ip,
                self.home_id,
                local_ip=local_ip_for(self.monitor_ip),
                video_path=self._switch_path,
                logger=self.log,
            ),
        )
        if self.relay is not None:
            stream.video.on_rtp = self.relay.feed_video
            stream.audio.on_rtp = lambda *rtp: self._on_lan_audio(call, stream, *rtp)
        try:
            await stream.open()
            self._stream = stream
            await stream.offer(timeout=2.0)
            started = await stream.start(timeout=3.0)
            self.log.debug("doorbell SWITCH start=%s", started)
            deadline = time.monotonic() + MAX_CALL_SECONDS
            while self.call is call and not call.ended.is_set():
                if time.monotonic() > deadline:
                    self.log.info("door call reached %s s, hanging up", MAX_CALL_SECONDS)
                    await call.hangup()
                    break
                if call.state == "confirmed" and self.relay is not None:
                    stream.request_audio()  # never before someone answered
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self.log.debug("doorbell SWITCH failed: %s", err)
        finally:
            if self._stream is stream:
                self._stream = None
            writer = stream.video.writer
            if writer is not None:
                self.log.debug(
                    "doorbell SWITCH video: keyframe=%s bytes=%s",
                    writer.has_keyframe, writer.bytes_written,
                )
                with contextlib.suppress(Exception):
                    writer.close()
            with contextlib.suppress(Exception):
                stream.close()

    def _on_call_state(self, call: Call) -> None:
        if call is not self.call:
            return
        if call.state in ("ended",) or call.ended.is_set():
            lan = self._stream.audio_stats() if self._stream is not None else "LAN audio: no stream"
            self.log.debug("door call ended (%s); SIP %s; %s", call.end_reason, call.audio.stats(), lan)
            self.call = None
            if self.relay is not None:
                self.relay.end()
            self._set_state(CALL_ENDED)
            # settle back to idle shortly after
            self._spawn(self._back_to_idle())
            return
        mapped = _STATE_MAP.get(call.state)
        if mapped:
            self._set_state(mapped)

    async def _back_to_idle(self) -> None:
        await asyncio.sleep(1.0)
        if self.call is None:
            self._set_state(CALL_IDLE)

    def _set_state(self, state: str) -> None:
        if state == self.call_state:
            return
        self.call_state = state
        if self.on_call_state:
            self.on_call_state(state)

    # --- call control -------------------------------------------------------
    async def answer(self) -> bool:
        if self.call is None:
            return False
        call = self.call
        await call.answer()
        if call.state != "confirmed":
            return False
        self._spawn(self._check_audio(call))
        return True

    async def reject(self) -> bool:
        if self.call is None:
            return False
        self.call.reject()
        return True

    async def hangup(self) -> bool:
        if self.call is None:
            return False
        await self.call.hangup()
        return True

    async def send_dtmf(self, digits: str) -> bool:
        if self.call is None:
            return False
        for digit in digits:
            with contextlib.suppress(Exception):
                await self.call.audio.send_tone(digit)
        return True


