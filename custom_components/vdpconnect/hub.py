"""Central hub object for one VDPConnect config entry."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .camera_source import LiveJpeg, SwitchCamera
from .const import (
    CALL_IDLE,
    CONF_ENABLE_CAMERA,
    CONF_ENABLE_SIP,
    CONF_ENGAGE_DELAY,
    CONF_FRAME_ENGAGE,
    CONF_FRAME_UNLOCK,
    CONF_HOME_ID,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SIP_DOMAIN,
    CONF_SIP_PORT,
    CONF_SIP_SERVER,
    CONF_SIP_TOKEN,
    CONF_SIP_USERNAME,
    CONF_TELNET_PORT,
    CONF_UART_DEVICE,
    CONF_USERNAME,
    DEFAULT_ENGAGE_DELAY,
    DEFAULT_FRAME_ENGAGE,
    DEFAULT_FRAME_UNLOCK,
    DEFAULT_TELNET_PORT,
    DEFAULT_UART_DEVICE,
    DEFAULT_USERNAME,
    DOMAIN,
    EVENT_DOORBELL,
    SIGNAL_CALL_STATE,
    SIGNAL_DOORBELL,
    SIGNAL_REGISTRATION,
)
from .frames import parse_hex_frame
from .live_relay import LiveRelay
from .sip_manager import SipManager
from .telnet import MonitorTelnet
from .vdpsip import Account

_LOGGER = logging.getLogger(__name__)


def _clean(value: str | None) -> str | None:
    """Drop obviously-bad diagnostic strings (shell echo, overlong, metachars)."""
    if not value:
        return None
    value = value.strip()
    if not value or len(value) > 80 or any(c in value for c in ";|`$"):
        return None
    return value


class VdpHub:
    """Owns the per-entry connections and exposes high-level actions."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        data = {**entry.data, **entry.options}
        self.host: str = data[CONF_HOST]
        self.unique_id = entry.entry_id

        engage = parse_hex_frame(data.get(CONF_FRAME_ENGAGE, DEFAULT_FRAME_ENGAGE))
        unlock = parse_hex_frame(data.get(CONF_FRAME_UNLOCK, DEFAULT_FRAME_UNLOCK))
        self.telnet = MonitorTelnet(
            host=self.host,
            port=data.get(CONF_TELNET_PORT, DEFAULT_TELNET_PORT),
            username=data.get(CONF_USERNAME, DEFAULT_USERNAME),
            password=data.get(CONF_PASSWORD, ""),
            uart_device=data.get(CONF_UART_DEVICE, DEFAULT_UART_DEVICE),
            engage=engage,
            unlock=unlock,
            engage_delay=float(data.get(CONF_ENGAGE_DELAY, DEFAULT_ENGAGE_DELAY)),
        )

        self.sip: SipManager | None = None
        self.camera: SwitchCamera | None = None
        self.relay: LiveRelay | None = None
        self.live_jpeg = LiveJpeg(lambda: self.live_url, logger=_LOGGER)
        self.info: dict[str, str] = {}
        self.available = True

        media_dir = Path(hass.config.path(f".storage/{DOMAIN}/{entry.entry_id}"))

        if data.get(CONF_ENABLE_CAMERA) and data.get(CONF_HOME_ID):
            self.relay = LiveRelay(logger=_LOGGER)

        if data.get(CONF_ENABLE_SIP) and data.get(CONF_SIP_SERVER) and data.get(CONF_SIP_USERNAME):
            account = Account(
                username=data[CONF_SIP_USERNAME],
                password=data.get(CONF_SIP_TOKEN, ""),
                server=data[CONF_SIP_SERVER],
                port=int(data.get(CONF_SIP_PORT, 5060)),
                domain=data.get(CONF_SIP_DOMAIN) or None,
            )
            self.sip = SipManager(
                account,
                media_dir=media_dir,
                monitor_ip=self.host,
                home_id=data.get(CONF_HOME_ID, ""),
                relay=self.relay,
                logger=_LOGGER,
            )
            self.sip.on_doorbell = self._on_doorbell
            self.sip.on_call_state = self._on_call_state
            self.sip.on_registration_change = self._on_registration

        if data.get(CONF_ENABLE_CAMERA) and data.get(CONF_HOME_ID):
            paths = [self.sip.video_path, self.sip.switch_path] if self.sip else []
            self.camera = SwitchCamera(
                monitor_ip=self.host,
                home_id=data[CONF_HOME_ID],
                work_dir=media_dir,
                call_video_paths=paths,
                live_h264=self.relay.annexb if self.relay else None,
                logger=_LOGGER,
            )

    # --- lifecycle ----------------------------------------------------------
    async def async_setup(self) -> None:
        try:
            self.info = await self.telnet.fetch_info()
            self.available = True
        except Exception as err:  # noqa: BLE001 - diagnostics only
            _LOGGER.debug("info fetch failed: %s", err)
            self.available = False
        if self.relay is not None:
            await self.relay.start()
        if self.sip is not None:
            await self.sip.start()

    async def async_unload(self) -> None:
        if self.sip is not None:
            await self.sip.stop()
        if self.relay is not None:
            await self.relay.stop()

    # --- device registry ----------------------------------------------------
    @property
    def device_info(self) -> dict:
        from homeassistant.helpers.device_registry import DeviceInfo

        from .const import MANUFACTURER, MODEL

        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=self.entry.title,
            manufacturer=MANUFACTURER,
            model=_clean(self.info.get("hardware")) or MODEL,
            sw_version=_clean(self.info.get("kernel")),
            configuration_url=f"http://{self.host}",
        )

    # --- actions ------------------------------------------------------------
    async def open_door(self) -> bool:
        return await self.telnet.open_door()

    async def answer(self) -> bool:
        return bool(self.sip and await self.sip.answer())

    async def reject(self) -> bool:
        return bool(self.sip and await self.sip.reject())

    async def hangup(self) -> bool:
        return bool(self.sip and await self.sip.hangup())

    async def snapshot(self) -> bytes | None:
        if self.camera is None:
            return None
        return await self.camera.snapshot()

    @property
    def live_url(self) -> str | None:
        return self.relay.url if self.relay else None

    @property
    def call_state(self) -> str:
        return self.sip.call_state if self.sip else CALL_IDLE

    @property
    def registered(self) -> bool:
        return bool(self.sip and self.sip.registered)

    # --- SIP callbacks -> HA dispatcher ------------------------------------
    @callback
    def _on_doorbell(self, caller: str) -> None:
        self.hass.bus.async_fire(EVENT_DOORBELL, {"entry_id": self.entry.entry_id, "caller": caller})
        async_dispatcher_send(self.hass, SIGNAL_DOORBELL.format(self.entry.entry_id), caller)

    @callback
    def _on_call_state(self, state: str) -> None:
        async_dispatcher_send(self.hass, SIGNAL_CALL_STATE.format(self.entry.entry_id), state)

    @callback
    def _on_registration(self, ok: bool, detail: str) -> None:
        async_dispatcher_send(self.hass, SIGNAL_REGISTRATION.format(self.entry.entry_id), ok, detail)
