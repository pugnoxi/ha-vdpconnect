"""Constants for the VDPConnect door intercom integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "vdpconnect"
MANUFACTURER: Final = "DT / 2EASY compatible"
MODEL: Final = "Video door intercom (VDPConnect)"

PLATFORMS: Final = [
    "binary_sensor",
    "button",
    "camera",
    "lock",
    "sensor",
]

# --- connection to the monitor (door station controller) -------------------
CONF_HOST: Final = "host"
CONF_TELNET_PORT: Final = "telnet_port"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
CONF_UART_DEVICE: Final = "uart_device"

DEFAULT_TELNET_PORT: Final = 23
DEFAULT_USERNAME: Final = "root"
DEFAULT_PASSWORD: Final = ""
DEFAULT_UART_DEVICE: Final = "/dev/ttySAK2"

# --- door opener frames (advanced; defaults captured from the monitor) ------
# UART frame = STX | len | type | payload... | checksum | ETX.
# These values were captured on a DT/2EASY monitor; other installs may differ.
CONF_FRAME_ENGAGE: Final = "frame_engage"
CONF_FRAME_UNLOCK: Final = "frame_unlock"
CONF_ENGAGE_DELAY: Final = "engage_delay"

DEFAULT_FRAME_ENGAGE: Final = "02 07 02 07 00 84 34 86 3e 85 03"
DEFAULT_FRAME_UNLOCK: Final = "02 07 02 07 00 84 34 81 39 7b 03"
DEFAULT_ENGAGE_DELAY: Final = 2.0

# --- optional doorbell / calls (SIP) ---------------------------------------
CONF_ENABLE_SIP: Final = "enable_sip"
CONF_SIP_SERVER: Final = "sip_server"
CONF_SIP_PORT: Final = "sip_port"
CONF_SIP_USERNAME: Final = "sip_username"
CONF_SIP_TOKEN: Final = "sip_token"
CONF_SIP_DOMAIN: Final = "sip_domain"
DEFAULT_SIP_PORT: Final = 5060

# --- optional local camera (SWITCH) ----------------------------------------
CONF_ENABLE_CAMERA: Final = "enable_camera"
CONF_HOME_ID: Final = "home_id"

# --- call state values ------------------------------------------------------
CALL_IDLE: Final = "idle"
CALL_RINGING: Final = "ringing"
CALL_ACTIVE: Final = "active"
CALL_ENDED: Final = "ended"

# --- services ---------------------------------------------------------------
SERVICE_OPEN_DOOR: Final = "open_door"
SERVICE_ANSWER: Final = "answer"
SERVICE_REJECT: Final = "reject"
SERVICE_HANGUP: Final = "hangup"
SERVICE_ANNOUNCE: Final = "announce"

# --- dispatcher signals (formatted with the config-entry id) ----------------
SIGNAL_DOORBELL: Final = f"{DOMAIN}_doorbell_{{}}"
SIGNAL_CALL_STATE: Final = f"{DOMAIN}_call_state_{{}}"
SIGNAL_REGISTRATION: Final = f"{DOMAIN}_registration_{{}}"

# --- HA event fired on ring -------------------------------------------------
EVENT_DOORBELL: Final = f"{DOMAIN}_doorbell"

# how long the doorbell binary_sensor stays "on" after a ring (seconds)
DOORBELL_ON_SECONDS: Final = 15
