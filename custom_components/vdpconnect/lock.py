"""Lock platform: the electric door strike as a momentary lock."""

from __future__ import annotations

import asyncio

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import VdpEntity
from .hub import VdpHub
from .telnet import TelnetError

# how long the lock shows "unlocked" after releasing the strike
RELEASE_SECONDS = 5


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([VdpLock(hub)])


class VdpLock(VdpEntity, LockEntity):
    """A door strike: unlocking releases it briefly, then it relocks."""

    _attr_name = "Door"
    _attr_icon = "mdi:door"

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "door_lock")
        self._attr_is_locked = True
        self._timer: asyncio.Task | None = None

    async def async_unlock(self, **kwargs) -> None:
        try:
            ok = await self._hub.open_door()
        except TelnetError as err:
            raise HomeAssistantError(f"Could not reach the intercom: {err}") from err
        if not ok:
            raise HomeAssistantError("Door opener was not confirmed by the monitor")
        self._attr_is_locked = False
        self.async_write_ha_state()
        if self._timer:
            self._timer.cancel()
        self._timer = asyncio.create_task(self._relock())

    async def async_lock(self, **kwargs) -> None:
        # A strike cannot be actively locked; just reflect the latched state.
        self._attr_is_locked = True
        self.async_write_ha_state()

    async def _relock(self) -> None:
        try:
            await asyncio.sleep(RELEASE_SECONDS)
        except asyncio.CancelledError:
            return
        self._attr_is_locked = True
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        if self._timer:
            self._timer.cancel()
