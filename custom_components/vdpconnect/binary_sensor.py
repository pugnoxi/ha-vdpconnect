"""Binary sensors: doorbell ring and SIP registration."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import (
    DOMAIN,
    DOORBELL_ON_SECONDS,
    SIGNAL_DOORBELL,
    SIGNAL_REGISTRATION,
)
from .entity import VdpEntity
from .hub import VdpHub


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = []
    if hub.sip is not None:
        entities.append(VdpDoorbell(hub))
        entities.append(VdpRegistered(hub))
    async_add_entities(entities)


class VdpDoorbell(VdpEntity, BinarySensorEntity):
    """On while the door station is ringing."""

    _attr_name = "Doorbell"
    _attr_icon = "mdi:bell-ring"

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "doorbell")
        self._attr_is_on = False
        self._attr_extra_state_attributes = {}
        self._cancel_off = None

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
        self._attr_is_on = True
        self._attr_extra_state_attributes = {"caller": caller}
        self.async_write_ha_state()
        if self._cancel_off:
            self._cancel_off()
        self._cancel_off = async_call_later(self.hass, DOORBELL_ON_SECONDS, self._turn_off)

    @callback
    def _turn_off(self, _now) -> None:
        self._attr_is_on = False
        self._cancel_off = None
        self.async_write_ha_state()


class VdpRegistered(VdpEntity, BinarySensorEntity):
    """Whether the SIP account is registered (connectivity)."""

    _attr_name = "SIP registered"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "sip_registered")
        self._attr_is_on = hub.registered
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_REGISTRATION.format(self._hub.entry.entry_id),
                self._on_reg,
            )
        )

    @callback
    def _on_reg(self, ok: bool, detail: str) -> None:
        self._attr_is_on = ok
        self._attr_extra_state_attributes = {"detail": detail}
        self.async_write_ha_state()
