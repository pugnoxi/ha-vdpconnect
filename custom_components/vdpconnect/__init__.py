"""The VDPConnect door intercom integration."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    DOMAIN,
    PLATFORMS,
    SERVICE_ANSWER,
    SERVICE_HANGUP,
    SERVICE_OPEN_DOOR,
    SERVICE_REJECT,
)
from .hub import VdpHub

_LOGGER = logging.getLogger(__name__)

_SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_DEVICE_ID): cv.string})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up VDPConnect from a config entry."""
    hub = VdpHub(hass, entry)
    await hub.async_setup()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    _register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hub: VdpHub = hass.data[DOMAIN].pop(entry.entry_id)
        await hub.async_unload()
        if not hass.data[DOMAIN]:
            _unregister_services(hass)
    return unload_ok


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _resolve_hub(hass: HomeAssistant, call: ServiceCall) -> VdpHub:
    """Pick the hub a service call targets (by device, or the only one)."""
    hubs: dict[str, VdpHub] = hass.data.get(DOMAIN, {})
    if not hubs:
        raise HomeAssistantError("VDPConnect is not set up")
    device_id = call.data.get(ATTR_DEVICE_ID)
    if device_id:
        device = dr.async_get(hass).async_get(device_id)
        if device:
            for entry_id in device.config_entries:
                if entry_id in hubs:
                    return hubs[entry_id]
        raise HomeAssistantError(f"No VDPConnect device for {device_id}")
    if len(hubs) == 1:
        return next(iter(hubs.values()))
    raise HomeAssistantError("Multiple intercoms configured; specify device_id")


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_OPEN_DOOR):
        return

    async def _open_door(call: ServiceCall) -> None:
        await _resolve_hub(hass, call).open_door()

    async def _answer(call: ServiceCall) -> None:
        await _resolve_hub(hass, call).answer()

    async def _reject(call: ServiceCall) -> None:
        await _resolve_hub(hass, call).reject()

    async def _hangup(call: ServiceCall) -> None:
        await _resolve_hub(hass, call).hangup()

    hass.services.async_register(DOMAIN, SERVICE_OPEN_DOOR, _open_door, schema=_SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_ANSWER, _answer, schema=_SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_REJECT, _reject, schema=_SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_HANGUP, _hangup, schema=_SERVICE_SCHEMA)


def _unregister_services(hass: HomeAssistant) -> None:
    for service in (SERVICE_OPEN_DOOR, SERVICE_ANSWER, SERVICE_REJECT, SERVICE_HANGUP):
        hass.services.async_remove(DOMAIN, service)
