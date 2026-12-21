"""Camera platform: snapshots of the door station via the local stream."""

from __future__ import annotations

from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import VdpEntity
from .hub import VdpHub


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    if hub.camera is not None:
        async_add_entities([VdpCamera(hub)])


class VdpCamera(Camera, VdpEntity):
    """Door station camera (JPEG snapshots from the monitor's local stream)."""

    _attr_name = "Door camera"

    def __init__(self, hub: VdpHub) -> None:
        Camera.__init__(self)
        VdpEntity.__init__(self, hub, "camera")

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return await self._hub.snapshot()
