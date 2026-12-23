"""Button platform: door opener, answer and hang up (ideal for widgets)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CALL_ACTIVE, CALL_RINGING, DOMAIN, SIGNAL_CALL_STATE
from .entity import VdpEntity
from .hub import VdpHub
from .telnet import TelnetError


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub: VdpHub = hass.data[DOMAIN][entry.entry_id]
    entities: list[ButtonEntity] = [VdpOpenButton(hub)]
    if hub.sip is not None:
        entities += [VdpAnswerButton(hub), VdpHangupButton(hub)]
    async_add_entities(entities)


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


class _CallButton(VdpEntity, ButtonEntity):
    """A button that is only available in one state of the door call."""

    _call_state: str

    @property
    def available(self) -> bool:
        return self._hub.call_state == self._call_state

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CALL_STATE.format(self._hub.entry.entry_id),
                self._on_call_state,
            )
        )

    @callback
    def _on_call_state(self, state: str) -> None:
        self.async_write_ha_state()


class VdpAnswerButton(_CallButton):
    """Answer the door call: from then on the camera stream carries sound."""

    _attr_name = "Answer call"
    _attr_icon = "mdi:phone"
    _call_state = CALL_RINGING

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "answer_button")

    async def async_press(self) -> None:
        if not await self._hub.answer():
            raise HomeAssistantError("There is no door call to answer")


class VdpHangupButton(_CallButton):
    """End the answered door call."""

    _attr_name = "Hang up"
    _attr_icon = "mdi:phone-hangup"
    _call_state = CALL_ACTIVE

    def __init__(self, hub: VdpHub) -> None:
        super().__init__(hub, "hangup_button")

    async def async_press(self) -> None:
        if not await self._hub.hangup():
            raise HomeAssistantError("There is no active door call")
