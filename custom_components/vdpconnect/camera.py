"""Camera platform: the door station's picture, live with sound during a call."""

from __future__ import annotations

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CALL_ACTIVE, CALL_RINGING, DOMAIN, SIGNAL_CALL_STATE
from .entity import VdpEntity
from .hub import VdpHub

try:  # two-way audio, only in newer Home Assistant versions
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:
    CameraEntityCapabilities = None


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    if hub.camera is not None:
        async_add_entities([VdpCamera(hub)])


class VdpCamera(Camera, VdpEntity):
    """Door station camera.

    The monitor only sends video while someone is at the door. During a call the
    entity offers a live stream and its state is "streaming"; the rest of the time
    it shows the last picture.
    """

    _attr_name = "Door camera"
    if CameraEntityCapabilities is not None:
        _attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=True)

    def __init__(self, hub: VdpHub) -> None:
        Camera.__init__(self)
        VdpEntity.__init__(self, hub, "camera")
        self.stream_options["rtsp_transport"] = "tcp"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CALL_STATE.format(self._hub.entry.entry_id),
                self._on_call_state,
            )
        )

    @callback
    def _on_call_state(self, state: str) -> None:
        self.hass.async_create_task(self._async_update_live())

    def _is_live(self) -> bool:
        return (
            self._hub.call_state in (CALL_RINGING, CALL_ACTIVE)
            and self._hub.live_url is not None
        )

    async def _async_update_live(self) -> None:
        if self._is_live() == self._attr_is_streaming:
            return
        if self._is_live():
            self._attr_supported_features = CameraEntityFeature.STREAM
            # Let go2rtc pick the camera up before announcing "streaming", so a
            # dashboard card that reacts to that state gets WebRTC (with sound).
            await self.async_refresh_providers()
            self._attr_is_streaming = self._is_live()
        if not self._is_live():
            self._attr_is_streaming = False
            self._attr_supported_features = CameraEntityFeature(0)
            if self.stream is not None:
                stream, self.stream = self.stream, None
                await stream.stop()
        self.async_write_ha_state()

    async def stream_source(self) -> str | None:
        return self._hub.live_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return await self._hub.snapshot()
