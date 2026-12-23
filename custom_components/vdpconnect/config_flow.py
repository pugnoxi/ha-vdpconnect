"""Config and options flow for VDPConnect."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback

from .const import (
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
    DEFAULT_SIP_PORT,
    DEFAULT_TELNET_PORT,
    DEFAULT_UART_DEVICE,
    DEFAULT_USERNAME,
    DOMAIN,
)
from .frames import parse_hex_frame
from .telnet import MonitorTelnet, TelnetError

_LOGGER = logging.getLogger(__name__)


def _base_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
            vol.Required(CONF_TELNET_PORT, default=defaults.get(CONF_TELNET_PORT, DEFAULT_TELNET_PORT)): int,
            vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, DEFAULT_USERNAME)): str,
            vol.Optional(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): str,
            vol.Required(CONF_UART_DEVICE, default=defaults.get(CONF_UART_DEVICE, DEFAULT_UART_DEVICE)): str,
            vol.Required(CONF_ENABLE_SIP, default=defaults.get(CONF_ENABLE_SIP, False)): bool,
            vol.Required(CONF_ENABLE_CAMERA, default=defaults.get(CONF_ENABLE_CAMERA, False)): bool,
        }
    )


_SIP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SIP_SERVER): str,
        vol.Required(CONF_SIP_PORT, default=DEFAULT_SIP_PORT): int,
        vol.Required(CONF_SIP_USERNAME): str,
        vol.Optional(CONF_SIP_TOKEN, default=""): str,
        vol.Optional(CONF_SIP_DOMAIN, default=""): str,
    }
)

_CAMERA_SCHEMA = vol.Schema({vol.Required(CONF_HOME_ID): str})


async def _validate_monitor(data: dict[str, Any]) -> None:
    """Raise TelnetError if the monitor cannot be reached and logged into."""
    telnet = MonitorTelnet(
        host=data[CONF_HOST],
        port=data.get(CONF_TELNET_PORT, DEFAULT_TELNET_PORT),
        username=data.get(CONF_USERNAME, DEFAULT_USERNAME),
        password=data.get(CONF_PASSWORD, ""),
        uart_device=data.get(CONF_UART_DEVICE, DEFAULT_UART_DEVICE),
        engage=b"",
        unlock=b"",
        engage_delay=DEFAULT_ENGAGE_DELAY,
    )
    await telnet.async_test()


class VdpConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI setup flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_HOST])
            self._abort_if_unique_id_configured()
            try:
                await _validate_monitor(user_input)
            except TelnetError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating monitor")
                errors["base"] = "unknown"
            if not errors:
                self._data.update(user_input)
                if user_input.get(CONF_ENABLE_SIP):
                    return await self.async_step_sip()
                if user_input.get(CONF_ENABLE_CAMERA):
                    return await self.async_step_camera()
                return self._finish()
        return self.async_show_form(
            step_id="user", data_schema=_base_schema(user_input or {}), errors=errors
        )

    async def async_step_sip(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            if self._data.get(CONF_ENABLE_CAMERA):
                return await self.async_step_camera()
            return self._finish()
        return self.async_show_form(step_id="sip", data_schema=_SIP_SCHEMA)

    async def async_step_camera(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return self._finish()
        return self.async_show_form(step_id="camera", data_schema=_CAMERA_SCHEMA)

    def _finish(self) -> ConfigFlowResult:
        title = f"Intercom {self._data[CONF_HOST]}"
        return self.async_create_entry(title=title, data=self._data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> VdpOptionsFlow:
        return VdpOptionsFlow(config_entry)


class VdpOptionsFlow(OptionsFlow):
    """Let the user tweak frames, delay and credentials after setup."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        current = {**self._entry.data, **self._entry.options}
        if user_input is not None:
            for key in (CONF_FRAME_ENGAGE, CONF_FRAME_UNLOCK):
                try:
                    parse_hex_frame(user_input[key])
                except ValueError:
                    errors[key] = "bad_frame"
            if not errors:
                return self.async_create_entry(title="", data=user_input)
        schema = vol.Schema(
            {
                vol.Required(CONF_PASSWORD, default=current.get(CONF_PASSWORD, "")): str,
                vol.Required(CONF_UART_DEVICE, default=current.get(CONF_UART_DEVICE, DEFAULT_UART_DEVICE)): str,
                vol.Required(CONF_FRAME_ENGAGE, default=current.get(CONF_FRAME_ENGAGE, DEFAULT_FRAME_ENGAGE)): str,
                vol.Required(CONF_FRAME_UNLOCK, default=current.get(CONF_FRAME_UNLOCK, DEFAULT_FRAME_UNLOCK)): str,
                vol.Required(CONF_ENGAGE_DELAY, default=current.get(CONF_ENGAGE_DELAY, DEFAULT_ENGAGE_DELAY)): vol.Coerce(float),
                # SIP account (doorbell/calls) and camera home — edit to switch
                # Home Assistant to its own device slot.
                vol.Optional(CONF_SIP_SERVER, default=current.get(CONF_SIP_SERVER, "")): str,
                vol.Optional(CONF_SIP_PORT, default=current.get(CONF_SIP_PORT, DEFAULT_SIP_PORT)): int,
                vol.Optional(CONF_SIP_USERNAME, default=current.get(CONF_SIP_USERNAME, "")): str,
                vol.Optional(CONF_SIP_TOKEN, default=current.get(CONF_SIP_TOKEN, "")): str,
                vol.Optional(CONF_HOME_ID, default=current.get(CONF_HOME_ID, "")): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
