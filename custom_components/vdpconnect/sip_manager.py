"""SIP side of the intercom: registration, doorbell calls, call media.

Wraps the vendored `vdpsip` asyncio SIP stack. The manager keeps at most one
active call, mirrors its state, and captures the incoming H.264 video (and
G.711 audio) of the door station to files the camera entity can read.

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

from .const import CALL_ACTIVE, CALL_ENDED, CALL_IDLE, CALL_RINGING
from .vdpsip import Account, Call, SipUA

_LOGGER = logging.getLogger(__name__)

_STATE_MAP = {
    "init": CALL_RINGING,
    "ringing": CALL_RINGING,
    "early": CALL_RINGING,
    "confirmed": CALL_ACTIVE,
    "established": CALL_ACTIVE,
}


class SipManager:
    """Owns the SIP user agent and the current call for one config entry."""

    def __init__(
        self,
        account: Account,
        *,
        media_dir: Path,
        auto_early_media: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        self.log = logger or _LOGGER
        self.account = account
        self.media_dir = media_dir
        self.auto_early_media = auto_early_media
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
        self._audio_path = media_dir / "door_audio.wav"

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
    def audio_path(self) -> Path:
        return self._audio_path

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
        call.video_path = self._video_path
        call.audio_path = self._audio_path
        call.on_state = self._on_call_state
        self.last_ring = time.time()
        self.last_caller = call.remote_party
        self._set_state(CALL_RINGING)
        if self.on_doorbell:
            self.on_doorbell(self.last_caller)
        # Pull the preview video without fully answering, so a snapshot works
        # the moment the bell rings.
        if self.auto_early_media:
            asyncio.create_task(self._safe_early_media(call))

    async def _safe_early_media(self, call: Call) -> None:
        with contextlib.suppress(Exception):
            await call.early_media()

    def _on_call_state(self, call: Call) -> None:
        if call is not self.call:
            return
        if call.state in ("ended",) or call.ended.is_set():
            self._set_state(CALL_ENDED)
            self.call = None
            # settle back to idle shortly after
            asyncio.create_task(self._back_to_idle())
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
        await self.call.answer()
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


