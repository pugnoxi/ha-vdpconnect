"""Sensors: call state, last ring, and monitor info (diagnostics)."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SIGNAL_CALL_STATE,
    SIGNAL_DOORBELL,
)
from .entity import VdpEntity
from .hub import VdpHub


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []
    if hub.sip is not None:
        entities.append(VdpCallState(hub))
        entities.append(VdpLastDoorbell(hub))
    if hub.info.get("kernel"):
        entities.append(VdpInfoSensor(hub, "kernel", "Firmware", "mdi:chip", hub.info["kernel"]))
    if hub.info.get("hardware"):
        entities.append(VdpInfoSensor(hub, "hardware", "Hardware", "mdi:cpu-32-bit", hub.info["hardware"]))
    async_add_entities(entities)


class VdpCallState(VdpEntity, SensorEntity):
    """Current call state: idle / ringing / active / ended."""

    _attr_name = "Call state"
    _attr_icon = "mdi:phone"

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "call_state")
        self._attr_native_value = hub.call_state

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CALL_STATE.format(self._hub.entry.entry_id),
                self._on_state,
            )
        )

    @callback
    def _on_state(self, state: str) -> None:
        self._attr_native_value = state
        self.async_write_ha_state()


class VdpLastDoorbell(VdpEntity, SensorEntity):
    """Timestamp of the last doorbell ring."""

    _attr_name = "Last doorbell"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:bell"

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "last_doorbell")
        self._attr_native_value: datetime | None = None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DOORBELL.format(self._hub.entry.entry_id),
                self._on_ring,
            )
        )

    @callback
    def _on_ring(self, caller: str) -> None:
        self._attr_native_value = dt_util.utcnow()
        self.async_write_ha_state()


class VdpInfoSensor(VdpEntity, SensorEntity):
    """Static diagnostic value read from the monitor at setup."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: VdpHub, key: str, name: str, icon: str, value: str) -> None:
        super().__init__(hub, f"info_{key}")
        self._attr_name = name
        self._attr_icon = icon
        self._attr_native_value = value[:255]
