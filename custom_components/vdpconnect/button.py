"""Button platform: a one-tap door opener (ideal for widgets)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import VdpEntity
from .hub import VdpHub
from .telnet import TelnetError


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    # Versions 0.2.x had buttons to answer and hang up, only of use with sound.
    registry = er.async_get(hass)
    for key in ("answer_button", "hangup_button"):
        old = registry.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{key}")
        if old:
            registry.async_remove(old)
    async_add_entities([VdpOpenButton(hub)])


class VdpOpenButton(VdpEntity, ButtonEntity):
    """Momentary door release."""

    _attr_name = "Open door"
    _attr_icon = "mdi:door-open"

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "open_door_button")

    async def async_press(self) -> None:
        try:
            ok = await self._hub.open_door()
        except TelnetError as err:
            raise HomeAssistantError(f"Could not reach the intercom: {err}") from err
        if not ok:
            raise HomeAssistantError("Door opener was not confirmed by the monitor")
