"""Local video stream of DT/2EASY monitors ("SWITCH" protocol, as used by VDPConnect 2.35).

Observed exchange with a Mathfel monitor (Linphone 3.6.1 firmware):

1. client -> 236.6.6.1:25007 (multicast, from port 25008): SWITCH 88 88, home id, code 1,
   body "vi-u:\\0vp:28080\\0ai-u:\\0ap:29080\\0"  (offer: video/audio ports)
2. monitor -> client:25007: SWITCH 88 89, home id, code 2, same body (answer)
3. client places the SIP call to the monitor
4. client -> monitor:25007 (and multicast): code 3 (start), monitor answers code 4
5. client sends 4 zero bytes from :28080 to monitor:28080 every 0.5 s,
   monitor streams H.264 RTP to client:28080 and RTCP to client:28081

The offer and the answer also name an audio port (ap). request_audio() asks for sound
the same way step 5 asks for the picture: 4 zero bytes to the monitor's audio port.
That is an assumption by analogy with the video, not something seen in an exchange.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .rtp import H264Writer, RtpStream

_LOGGER = logging.getLogger(__name__)

MAGIC = b"SWITCH"
TO_MONITOR = b"\x88\x88"
FROM_MONITOR = b"\x88\x89"
MULTICAST_GROUP = "236.6.6.1"
CONTROL_PORT = 25007
SEND_PORT = 25008
CODE_OFFER, CODE_ANSWER, CODE_START, CODE_STARTED = 1, 2, 3, 4


@dataclass
class SwitchMessage:
    to_monitor: bool
    home_id: str
    code: int
    params: dict[str, str] = field(default_factory=dict)


def offer_body(video_port: int, audio_port: int) -> bytes:
    return b"vi-u:\0" + f"vp:{video_port}".encode() + b"\0ai-u:\0" + f"ap:{audio_port}".encode() + b"\0"


def build_message(home_id: str, code: int, body: bytes = b"") -> bytes:
    head = MAGIC + TO_MONITOR + home_id.encode()[:20].ljust(20, b"\0")
    if code == CODE_OFFER:
        # VDPConnect 2.35 writes code (u16 little endian) and body length (u16 big endian)
        return head + struct.pack("<H", code) + struct.pack(">H", len(body)) + body
    return head + struct.pack("<I", code) + body


def parse_message(data: bytes) -> SwitchMessage | None:
    if len(data) < 0x20 or not data.startswith(MAGIC) or data[6:8] not in (TO_MONITOR, FROM_MONITOR):
        return None
    home_id = data[8:0x1C].split(b"\0", 1)[0].decode("ascii", errors="replace")
    (code,) = struct.unpack("<H", data[0x1C:0x1E])
    params: dict[str, str] = {}
    start = data.find(b"vi-u:", 0x1C)
    if start >= 0:
        for item in data[start:].split(b"\0"):
            key, sep, value = item.decode("ascii", errors="replace").partition(":")
            if sep:
                params[key] = value
    return SwitchMessage(data[6:8] == TO_MONITOR, home_id, code, params)


class _Control(asyncio.DatagramProtocol):
    def __init__(self, owner: LocalStream) -> None:
        self.owner = owner

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        msg = parse_message(data)
        if msg is not None and not msg.to_monitor:
            self.owner._on_message(msg, addr)

    def error_received(self, exc: Exception) -> None:  # type: ignore[override]
        _LOGGER.debug("control socket: %s", exc)


class _Sink(asyncio.DatagramProtocol):
    """RTCP port: just absorb the sender reports."""

    def __init__(self) -> None:
        self.packets = 0

    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        self.packets += 1


class LocalStream:
    """Ask the monitor for its local H.264 stream and receive it."""

    def __init__(
        self,
        monitor_ip: str,
        home_id: str,
        *,
        local_ip: str,
        video_port: int = 28080,
        audio_port: int = 29080,
        control_port: int = CONTROL_PORT,
        send_port: int = SEND_PORT,
        monitor_control_port: int = CONTROL_PORT,
        monitor_video_port: int | None = None,
        monitor_audio_port: int | None = None,
        multicast: str | None = MULTICAST_GROUP,
        video_path: Path | None = None,
        logger: logging.Logger | None = None,
        on_message: Callable[[SwitchMessage, tuple[str, int]], None] | None = None,
    ) -> None:
        self.monitor_ip = monitor_ip
        self.home_id = home_id
        self.local_ip = local_ip
        self.video_port = video_port
        self.audio_port = audio_port
        self.control_port = control_port
        self.send_port = send_port
        self.monitor_control_port = monitor_control_port
        self.monitor_video_port = monitor_video_port or video_port
        self.monitor_audio_port = monitor_audio_port  # None: the port the monitor answers with
        self.multicast = multicast
        self.log = logger or _LOGGER
        self.on_message = on_message
        self.video = RtpStream("video", self.log)
        self.video.writer = H264Writer(video_path)
        self.audio = RtpStream("audio", self.log)  # LAN audio, if the monitor sends any
        self.answer: SwitchMessage | None = None
        self.started = False
        self._listen: asyncio.DatagramTransport | None = None
        self._sender: asyncio.DatagramTransport | None = None
        self._rtcp: asyncio.DatagramTransport | None = None
        self._rtcp_sink = _Sink()
        self._audio_rtcp: asyncio.DatagramTransport | None = None
        self._audio_rtcp_sink = _Sink()
        self._audio_target: tuple[str, int] | None = None
        self._waiters: dict[int, asyncio.Future] = {}
        self._keepalive: asyncio.Task | None = None

    async def open(self) -> None:
        loop = asyncio.get_running_loop()
        self._listen, _ = await loop.create_datagram_endpoint(lambda: _Control(self), local_addr=("0.0.0.0", self.control_port))
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self.send_port))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.local_ip))
        except OSError as err:
            self.log.debug("IP_MULTICAST_IF: %s", err)
        self._sender, _ = await loop.create_datagram_endpoint(lambda: _Control(self), sock=sock)
        await self.video.bind(port_range=(self.video_port, self.video_port + 1))
        self._rtcp, _ = await loop.create_datagram_endpoint(lambda: self._rtcp_sink, local_addr=("0.0.0.0", self.video_port + 1))
        self.video.set_remote(self.monitor_ip, self.video_port, 96, codec="H264")
        try:
            await self.audio.bind(port_range=(self.audio_port, self.audio_port + 1))
        except OSError as err:
            self.log.debug("local audio port %s: %s", self.audio_port, err)
            return
        try:
            self._audio_rtcp, _ = await loop.create_datagram_endpoint(
                lambda: self._audio_rtcp_sink, local_addr=("0.0.0.0", self.audio_port + 1))
        except OSError as err:
            self.log.debug("local audio RTCP port %s: %s", self.audio_port + 1, err)

    def _on_message(self, msg: SwitchMessage, addr: tuple[str, int]) -> None:
        if self.on_message:
            self.on_message(msg, addr)
        waiter = self._waiters.get(msg.code)
        if waiter and not waiter.done():
            waiter.set_result(msg)

    def _send(self, data: bytes, *, unicast: bool, multicast: bool) -> None:
        if self._sender is None:
            return
        if unicast:
            self._sender.sendto(data, (self.monitor_ip, self.monitor_control_port))
        if multicast and self.multicast:
            try:
                self._sender.sendto(data, (self.multicast, self.monitor_control_port))
            except OSError as err:
                self.log.debug("multicast send failed: %s", err)

    async def _exchange(self, code: int, reply: int, data: bytes, *, unicast: bool, multicast: bool, repeat: int, timeout: float) -> SwitchMessage | None:
        waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiters[reply] = waiter
        try:
            for _ in range(repeat):
                self._send(data, unicast=unicast, multicast=multicast)
                await asyncio.sleep(0.01)
            return await asyncio.wait_for(asyncio.shield(waiter), timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self._waiters.pop(reply, None)

    async def offer(self, timeout: float = 1.5) -> SwitchMessage | None:
        """Code 1 -> code 2. Sent like the app (multicast) and also directly to the monitor."""
        data = build_message(self.home_id, CODE_OFFER, offer_body(self.video_port, self.audio_port))
        self.answer = await self._exchange(CODE_OFFER, CODE_ANSWER, data, unicast=True, multicast=True, repeat=3, timeout=timeout)
        return self.answer

    async def start(self, timeout: float = 1.5) -> bool:
        """Code 3 -> code 4, then keep the stream alive."""
        data = build_message(self.home_id, CODE_START)
        reply = await self._exchange(CODE_START, CODE_STARTED, data, unicast=True, multicast=True, repeat=1, timeout=timeout)
        self.started = reply is not None
        if self._keepalive is None:
            self._keepalive = asyncio.ensure_future(self._keepalive_loop())
        return self.started

    def request_audio(self) -> None:
        """Ask for the door's sound from now on. Call it only once the call was answered."""
        if self._audio_target is not None or self.audio.transport is None:
            return
        port = self.monitor_audio_port
        if port is None:
            answered = self.answer.params.get("ap", "") if self.answer else ""
            port = int(answered) if answered.isdecimal() and 0 < int(answered) < 65536 else self.audio_port
        self._audio_target = (self.monitor_ip, port)
        self.audio.set_remote(self.monitor_ip, port, 0)
        self.log.debug("asking the monitor for local audio on port %s", port)
        self._ping_audio()

    def _ping_audio(self) -> None:
        if self._audio_target and self.audio.transport:
            for _ in range(2):
                self.audio.transport.sendto(b"\0\0\0\0", self._audio_target)

    def talk(self, ulaw: bytes) -> None:
        """Send microphone audio to where the monitor's local audio comes from."""
        self.audio.queue_ulaw(ulaw)
        self.audio.start()

    async def _keepalive_loop(self) -> None:
        while True:
            if self.video.transport:
                for _ in range(2):
                    self.video.transport.sendto(b"\0\0\0\0", (self.monitor_ip, self.monitor_video_port))
            self._ping_audio()
            await asyncio.sleep(0.5)

    def stats(self) -> str:
        return self.video.stats().replace("video:", "lokales Video:", 1) + f", RTCP rx {self._rtcp_sink.packets}"

    def audio_stats(self) -> str:
        """What arrived on the local audio port, for the log."""
        asked = f"asked port {self._audio_target[1]}" if self._audio_target else "not asked"
        return (f"LAN {self.audio.stats()}, not RTP {self.audio.packets_other}, "
                f"RTCP rx {self._audio_rtcp_sink.packets}, {asked}")

    def close(self) -> None:
        if self._keepalive:
            self._keepalive.cancel()
            self._keepalive = None
        self.video.close()
        self.audio.close()
        for transport in (self._listen, self._sender, self._rtcp, self._audio_rtcp):
            if transport:
                transport.close()
        self._listen = self._sender = self._rtcp = self._audio_rtcp = None
