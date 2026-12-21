"""Asyncio Telnet client for the intercom monitor.

The monitor is a small busybox/Linux board that drives the 2-wire door bus
through a serial line (default /dev/ttySAK2). Writing the captured "engage"
and "unlock" frames to that line opens the door. We reach the board over
Telnet (busybox telnetd), log in, and emit the frames with `printf` so
nothing has to be stored on the device.

Only the user's own device is ever contacted, with credentials the user
supplies. No manufacturer protection is bypassed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

_LOGGER = logging.getLogger(__name__)

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240


class TelnetError(Exception):
    """Raised when the Telnet exchange fails."""


# Completion marker. run_command() appends it via a shell variable so the
# device's command echo contains only "VDPDONE_$vdpd" — never the literal
# token — and therefore can't be mistaken for the command having finished.
_DONE_TOKEN = "VDPDONE_OK"
_DONE_APPEND = '; vdpd=OK; echo "VDPDONE_$vdpd"'


def printf_octal(data: bytes) -> str:
    """Return a busybox-printf argument emitting exactly these bytes (\\ooo)."""
    return "".join(f"\\{b:03o}" for b in data)


def build_open_command(engage: bytes, unlock: bytes, device: str, delay: float) -> str:
    """Shell one-liner: engage the door station, wait, then unlock twice."""
    eng = printf_octal(engage)
    unl = printf_octal(unlock)
    d = f"{max(delay, 0.0):.1f}"
    return (
        f"printf '{eng}' > {device}; sleep {d}; "
        f"printf '{unl}' > {device}; sleep 1; "
        f"printf '{unl}' > {device}"
    )


class _Session:
    """One short-lived Telnet login session."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._acc = ""

    def _filter(self, data: bytes) -> str:
        out = bytearray()
        i = 0
        resp = bytearray()
        while i < len(data):
            b = data[i]
            if b == IAC and i + 1 < len(data):
                cmd = data[i + 1]
                if cmd in (DO, DONT, WILL, WONT) and i + 2 < len(data):
                    opt = data[i + 2]
                    if cmd == DO:
                        resp += bytes([IAC, WONT, opt])
                    elif cmd == WILL:
                        resp += bytes([IAC, DONT, opt])
                    i += 3
                    continue
                if cmd == SB:
                    j = data.find(bytes([IAC, SE]), i)
                    i = (j + 2) if j >= 0 else len(data)
                    continue
                i += 2
                continue
            out.append(b)
            i += 1
        if resp:
            self._writer.write(bytes(resp))
        return out.decode("latin-1", "replace")

    async def expect(self, needles: list[str], timeout: float) -> str:
        """Read until any needle appears (case-insensitive) or timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            low = self._acc.lower()
            if any(n.lower() in low for n in needles):
                return self._acc
            remaining = deadline - loop.time()
            if remaining <= 0:
                return self._acc
            try:
                data = await asyncio.wait_for(self._reader.read(4096), timeout=min(remaining, 0.5))
            except asyncio.TimeoutError:
                continue
            if data == b"":
                return self._acc
            self._acc += self._filter(data)

    async def send_line(self, text: str) -> None:
        self._writer.write(text.encode("latin-1", "replace") + b"\r\n")
        with contextlib.suppress(Exception):
            await self._writer.drain()

    def reset(self) -> None:
        self._acc = ""


class MonitorTelnet:
    """Reusable configuration for talking to one monitor over Telnet."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        uart_device: str,
        engage: bytes,
        unlock: bytes,
        engage_delay: float,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.uart_device = uart_device
        self.engage = engage
        self.unlock = unlock
        self.engage_delay = engage_delay

    async def _login(self, session: _Session) -> None:
        await session.expect(["login:", "username:"], 8.0)
        await session.send_line(self.username)
        got = await session.expect(["assword", "#", "$"], 6.0)
        if "assword" in got.lower():
            await session.send_line(self.password)
            await session.expect(["#", "$"], 6.0)

    async def run_command(self, command: str, *, read_timeout: float = 12.0) -> str:
        """Log in, run one command, return the shell output (best effort)."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=8.0
            )
        except (OSError, asyncio.TimeoutError) as err:
            raise TelnetError(f"connect failed: {err}") from err
        session = _Session(reader, writer)
        try:
            await self._login(session)
            session.reset()
            # Append the completion marker; wait for it to appear in the real
            # output (not the echo) before closing, so a command with internal
            # sleeps always runs to the end.
            await session.send_line(command + _DONE_APPEND)
            out = await session.expect([_DONE_TOKEN], read_timeout)
            with contextlib.suppress(Exception):
                await session.send_line("exit")
            return out
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=3.0)

    async def open_door(self) -> bool:
        """Engage the door station and send the unlock frames."""
        command = build_open_command(
            self.engage, self.unlock, self.uart_device, self.engage_delay
        )
        last: Exception | None = None
        for attempt in range(2):
            try:
                out = await self.run_command(command, read_timeout=14.0)
                if _DONE_TOKEN in out:
                    return True
                _LOGGER.debug("open_door: no confirmation (attempt %s): %r", attempt + 1, out[-200:])
            except TelnetError as err:
                last = err
                _LOGGER.debug("open_door attempt %s failed: %s", attempt + 1, err)
            await asyncio.sleep(0.5)
        if last:
            raise last
        return False

    async def fetch_info(self) -> dict[str, str]:
        """Best-effort device facts for diagnostics (kernel, hardware).

        The output is labelled (``VK:`` / ``VH:``) so the shell's command echo
        — which itself contains words like 'hardware' — can never be mistaken
        for a value. Lines are only accepted when they start with a label and
        carry no unexpanded ``$(`` (which would mean we caught the echo).
        """
        cmd = (
            'echo "VK:$(uname -s -r -m 2>/dev/null)"; '
            "echo \"VH:$(grep -i -m1 'system type\\|hardware\\|machine' "
            "/proc/cpuinfo 2>/dev/null | cut -d: -f2-)\""
        )
        info: dict[str, str] = {}
        try:
            out = await self.run_command(cmd, read_timeout=8.0)
        except TelnetError:
            return info
        for raw in out.splitlines():
            line = raw.strip()
            for prefix, key in (("VK:", "kernel"), ("VH:", "hardware")):
                if line.startswith(prefix) and key not in info:
                    value = line[len(prefix):].strip()
                    if value and "$(" not in value:
                        info[key] = value[:120]
        return info

    async def async_test(self) -> None:
        """Raise TelnetError if the monitor cannot be reached / logged in."""
        out = await self.run_command(":", read_timeout=8.0)
        if _DONE_TOKEN not in out:
            raise TelnetError("login/prompt not detected")
