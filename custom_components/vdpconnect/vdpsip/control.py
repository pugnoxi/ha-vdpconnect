"""Cleartext control channel of DT/2EASY intercoms (TCP, as used by VDPConnect 2.35).

Observed on port 8850 between the app and the OpenSIPS cloud (47.91.88.33). All
messages are plain, unencrypted TCP. The app logs in with the account id, a token
and the home id, then sends short text commands; the door unlock the app sends is
one such command. This talks to the user's own account on their own system.

Message layout seen in captures:
  login request   : 02 10 01 00 | user(32) token(16) home(32)
  login response  : 03 10 01 00 | user(32) token(16) home(32) session(6)
  keepalive (srv) : 00 40 00 00 01 00 06 00 01 00 00 00 00 00
  keepalive (app) : 01 40 00 00 01 00 06 00 01 00 00 00 00 00 00 00
  command  (app)  : 10 10 01 00 02 00 | <ascii payload>      e.g. "0x34#"
  ack      (srv)  : 11 10 <h0 h1> 02 00 00 00 | <ascii>
"""

from __future__ import annotations

import asyncio
import logging

_LOGGER = logging.getLogger(__name__)

OP_LOGIN = 0x02
OP_LOGIN_OK = 0x03
OP_KEEPALIVE_SRV = 0x00
OP_KEEPALIVE_APP = 0x01
OP_COMMAND = 0x10
OP_ACK = 0x11
LOGIN_HEADER = bytes([OP_LOGIN, 0x10, 0x01, 0x00])
LOGIN_OK_HEADER = bytes([OP_LOGIN_OK, 0x10, 0x01, 0x00])
# Command header: 10 10 01 00 <sub> 00 [payload]. sub 0x02 carries the ascii setup
# string "0x34#" (sent automatically on connect); sub 0x01 with no payload is the
# door unlock the app sends on each button press (confirmed by a two-press capture).
COMMAND_HEADER = bytes([OP_COMMAND, 0x10, 0x01, 0x00])
SETUP_FRAME = COMMAND_HEADER + bytes([0x02, 0x00]) + b"0x34#"
UNLOCK_FRAME = COMMAND_HEADER + bytes([0x01, 0x00])
KEEPALIVE_APP = bytes.fromhex("01400000010006000100000000000000")


def _field(value: str, size: int) -> bytes:
    return value.encode("ascii")[:size].ljust(size, b"\0")


def build_login(username: str, token: str, home_id: str) -> bytes:
    return LOGIN_HEADER + _field(username, 32) + _field(token, 16) + _field(home_id, 32)


def build_command(sub: int, payload: bytes = b"") -> bytes:
    return COMMAND_HEADER + bytes([sub, 0x00]) + payload


class ControlError(Exception):
    pass


class ControlChannel:
    """One cleartext control connection. Logs in, sends a command, reads the ack."""

    def __init__(self, host: str, port: int, username: str, token: str, home_id: str, *, logger: logging.Logger | None = None) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.token = token
        self.home_id = home_id
        self.log = logger or _LOGGER
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.session: bytes | None = None
        self.on_message = None  # Callable[[bytes], None] | None

    async def connect(self, timeout: float = 8.0) -> None:
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), timeout)

    async def login(self, timeout: float = 8.0) -> bytes:
        assert self.writer and self.reader
        self.writer.write(build_login(self.username, self.token, self.home_id))
        await self.writer.drain()
        data = await asyncio.wait_for(self.reader.read(256), timeout)
        if self.on_message:
            self.on_message(data)
        if not data.startswith(LOGIN_OK_HEADER):
            raise ControlError(f"unerwartete Antwort auf Login: {data[:4].hex()}")
        self.session = data[84:90] if len(data) >= 90 else b""
        return data

    async def send_frame(self, frame: bytes, *, expect_sub: int | None = None, wait_ack: float = 4.0) -> bytes | None:
        """Send one control frame and wait for its ack (answering keepalives).

        The ack echoes the command's sub-code at byte 4 (setup 0x02, unlock 0x01);
        if expect_sub is given, only an ack with that sub-code counts.
        """
        assert self.writer and self.reader
        self.writer.write(frame)
        await self.writer.drain()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_ack
        while loop.time() < deadline:
            try:
                data = await asyncio.wait_for(self.reader.read(256), deadline - loop.time())
            except asyncio.TimeoutError:
                return None
            if not data:
                raise ControlError("Verbindung vom Server geschlossen")
            if self.on_message:
                self.on_message(data)
            if data[0] == OP_KEEPALIVE_SRV:
                self.writer.write(KEEPALIVE_APP)
                await self.writer.drain()
            elif data[0] == OP_ACK and (expect_sub is None or (len(data) > 4 and data[4] == expect_sub)):
                return data
        return None

    async def unlock(self, *, setup: bool = True) -> bytes | None:
        """Open the door: optionally send the setup frame, then the unlock frame.

        Mirrors the app, which sends the setup (0x34#) once on connect and the
        unlock frame on each button press. Returns the unlock ack (sub 0x01), or None.
        """
        if setup:
            await self.send_frame(SETUP_FRAME, expect_sub=0x02, wait_ack=3.0)
        return await self.send_frame(UNLOCK_FRAME, expect_sub=0x01, wait_ack=4.0)

    async def pump_keepalive(self) -> None:
        """Answer server keepalives until the connection closes (optional background task)."""
        assert self.reader and self.writer
        while True:
            data = await self.reader.read(256)
            if not data:
                return
            if self.on_message:
                self.on_message(data)
            if data[0] == OP_KEEPALIVE_SRV:
                self.writer.write(KEEPALIVE_APP)
                await self.writer.drain()

    async def close(self) -> None:
        if self.writer:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except OSError:
                pass
            self.writer = None
