"""Shared base entity for VDPConnect."""

from __future__ import annotations

from homeassistant.helpers.entity import Entity

from .hub import VdpHub


class VdpEntity(Entity):
    """Base class wiring entities to one hub/device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: VdpHub, key: str) -> None:
        self._hub = hub
        self._attr_unique_id = f"{hub.entry.entry_id}_{key}"
        self._attr_device_info = hub.device_info
