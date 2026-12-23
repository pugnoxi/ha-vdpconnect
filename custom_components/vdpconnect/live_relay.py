"""Loopback RTSP server handing the door's live picture to go2rtc / ffmpeg.

The monitor delivers H.264 (SWITCH, local network) as plain RTP. This relay repeats
those packets on one RTSP URL without transcoding, paced evenly: over Wi-Fi they
arrive in bursts, which a viewer would see as stutter.

It listens on 127.0.0.1 only, behind a random path, and supports RTP over the
RTSP connection (interleaved), which is what go2rtc and Home Assistant use.
No Home Assistant imports, so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import logging
import secrets
import struct

_LOGGER = logging.getLogger(__name__)

VIDEO_PT = 96
START_CODE = b"\x00\x00\x00\x01"

MAX_GOP_PACKETS = 6000  # the monitor sends a keyframe every ~3.6 s (~110 packets)
MAX_CLIENT_BACKLOG = 2 * 1024 * 1024
PARAMETER_SET_WAIT = 4.0
CLOSE_DELAY = 2.0
SMOOTHING = 0.25  # seconds of delay that hide uneven arrival
CLOCK_JUMP = 1.0  # arrival this far off the timeline starts a new one
CLOCK_DRIFT = 0.0005  # per frame, lets the timeline follow a slower monitor clock


def split_nals(payload: bytes) -> list[tuple[int, bytes | None]]:
    """NAL units starting in an RTP payload as (type, bytes); fragments carry None."""
    if not payload:
        return []
    kind = payload[0] & 0x1F
    if 1 <= kind <= 23:
        return [(kind, payload)]
    if kind == 24:  # STAP-A
        nals, pos = [], 1
        while pos + 2 < len(payload):
            (size,) = struct.unpack_from(">H", payload, pos)
            nal = payload[pos + 2 : pos + 2 + size]
            if nal:
                nals.append((nal[0] & 0x1F, nal))
            pos += 2 + size
        return nals
    if kind == 28 and len(payload) > 2 and payload[1] & 0x80:  # first FU-A fragment
        return [(payload[1] & 0x1F, None)]
    return []


def rtp_packet(pt: int, marker: bool, seq: int, ts: int, ssrc: int, payload: bytes) -> bytes:
    head = struct.pack(
        ">BBHII", 0x80, (0x80 if marker else 0) | pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc
    )
    return head + payload


class _Client:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.session = secrets.token_hex(8)
        self.channel: int | None = None  # interleaved RTP channel
        self.playing = False
        self.synced = False  # got a keyframe

    def send(self, packet: bytes) -> None:
        if self.channel is None or self.writer.is_closing():
            return
        if self.writer.transport.get_write_buffer_size() > MAX_CLIENT_BACKLOG:
            self.writer.transport.abort()
            return
        self.writer.write(struct.pack(">cBH", b"$", self.channel, len(packet)) + packet)


class _Pacer:
    """When to pass on a frame, from its arrival and its RTP timestamp."""

    def __init__(self) -> None:
        self._ts: int | None = None
        self._media = 0.0  # position of the newest frame on the monitor's clock
        self._base = 0.0  # arrival minus position of the least delayed frames
        self._due = 0.0

    def due(self, now: float, ts: int) -> float:
        if ts != self._ts:
            if self._ts is not None:
                step = (ts - self._ts + 0x80000000 & 0xFFFFFFFF) - 0x80000000
                self._media += step / 90000
            offset = now - self._media
            if self._ts is None or abs(offset - self._base) > CLOCK_JUMP:
                self._base = offset
            else:
                self._base = min(self._base + CLOCK_DRIFT, offset)
            self._ts = ts
            # A frame that is later than the delay goes out at once.
            self._due = max(now, self._base + self._media + SMOOTHING)
        return self._due


class LiveRelay:
    """Serves the picture of the current door call to local RTSP clients."""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.log = logger or _LOGGER
        self.live = False
        self._server: asyncio.Server | None = None
        self._path = secrets.token_urlsafe(16)
        self._port = 0
        self._clients: set[_Client] = set()
        self._ssrc = secrets.randbits(31) | 1
        self._params: dict[int, bytes] = {}  # SPS (7) and PPS (8)
        self._params_ready = asyncio.Event()
        self._gop: list[tuple[bool, int, int, bytes]] = []  # marker, seq, ts, payload
        self._gop_ts: int | None = None
        self._pacer = _Pacer()
        # due, then the arguments of _forward: marker, seq, ts, payload
        self._waiting: collections.deque[tuple[float, bool, int, int, bytes]] = collections.deque()
        self._timer: asyncio.TimerHandle | None = None

    # --- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self._port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.live = False
        self._clear_waiting()
        if self._server is not None:
            self._server.close()
            self._server = None
        self._drop(set(self._clients))

    @property
    def url(self) -> str | None:
        """RTSP address of the live call; None while nobody is at the door."""
        if self._server is None or not self.live:
            return None
        return f"rtsp://127.0.0.1:{self._port}/{self._path}"

    def begin(self) -> None:
        """A new call starts: forget the picture of the previous one."""
        self._drop(set(self._clients))
        self._params.clear()
        self._params_ready.clear()
        self._gop.clear()
        self._gop_ts = None
        self._clear_waiting()
        self._pacer = _Pacer()
        self.live = True

    def end(self) -> None:
        """The call is over; viewers get a moment to stop by themselves."""
        self.live = False
        self._clear_waiting()
        clients = set(self._clients)
        if clients:
            asyncio.get_running_loop().call_later(CLOSE_DELAY, self._drop, clients)

    def _drop(self, clients: set[_Client]) -> None:
        for client in clients:
            client.writer.close()

    # --- picture in ---------------------------------------------------------
    def feed_video(self, pt: int, marker: bool, seq: int, ts: int, payload: bytes) -> None:
        """Take one RTP packet from the monitor and pass it on when it is due."""
        if not self.live or not payload:
            return
        loop = asyncio.get_running_loop()
        self._waiting.append((self._pacer.due(loop.time(), ts), marker, seq, ts, payload))
        if self._timer is None:
            self._timer = loop.call_at(self._waiting[0][0], self._release)

    def _release(self) -> None:
        loop = asyncio.get_running_loop()
        self._timer = None
        while self._waiting and self._waiting[0][0] <= loop.time() + 0.001:
            self._forward(*self._waiting.popleft()[1:])
        if self._waiting:
            self._timer = loop.call_at(self._waiting[0][0], self._release)

    def _clear_waiting(self) -> None:
        self._waiting.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _forward(self, marker: bool, seq: int, ts: int, payload: bytes) -> None:
        nals = split_nals(payload)
        for kind, nal in nals:
            if kind in (7, 8) and nal:
                self._params[kind] = nal
        if 7 in self._params and 8 in self._params:
            self._params_ready.set()

        # Keep everything since the last keyframe, so a viewer that joins in the
        # middle sees the door at once instead of waiting for the next keyframe.
        if any(kind == 5 for kind, _ in nals) and ts != self._gop_ts:
            self._gop = [item for item in self._gop if item[2] == ts]
            self._gop_ts = ts
        elif self._gop_ts is None:
            self._gop = [item for item in self._gop if item[2] == ts]
        elif len(self._gop) >= MAX_GOP_PACKETS:
            self._gop, self._gop_ts = [], None
        self._gop.append((marker, seq, ts, payload))

        packet = rtp_packet(VIDEO_PT, marker, seq, ts, self._ssrc, payload)
        for client in list(self._clients):
            if not client.playing or client.channel is None:
                continue
            if client.synced:
                client.send(packet)
            else:
                self._send_gop(client)

    def _send_gop(self, client: _Client) -> None:
        """Replay the picture so far, squeezed to 1 ms per frame before 'now'."""
        if self._gop_ts is None:
            return
        frames = list(dict.fromkeys(item[2] for item in self._gop))
        last = frames[-1]
        new_ts = {ts: last - (len(frames) - 1 - i) * 90 for i, ts in enumerate(frames)}
        for marker, seq, ts, payload in self._gop:
            client.send(rtp_packet(VIDEO_PT, marker, seq, new_ts[ts], self._ssrc, payload))
        client.synced = True

    def annexb(self) -> bytes | None:
        """The video since the last keyframe as an H.264 file (for snapshots)."""
        if self._gop_ts is None:
            return None
        out = bytearray()
        for kind in (7, 8):
            if kind in self._params:
                out += START_CODE + self._params[kind]
        for _, _, _, payload in self._gop:
            kind = payload[0] & 0x1F
            if kind == 28 and len(payload) > 2:
                if payload[1] & 0x80:
                    out += START_CODE + bytes([(payload[0] & 0xE0) | (payload[1] & 0x1F)])
                out += payload[2:]
            else:
                for _, nal in split_nals(payload):
                    if nal:
                        out += START_CODE + nal
        return bytes(out)

    # --- RTSP ---------------------------------------------------------------
    def _sdp(self) -> bytes:
        fmtp = "packetization-mode=1"
        sps, pps = self._params.get(7), self._params.get(8)
        if sps and pps:
            sprop = ",".join(base64.b64encode(nal).decode() for nal in (sps, pps))
            fmtp += f";profile-level-id={sps[1:4].hex()};sprop-parameter-sets={sprop}"
        lines = [
            "v=0", "o=- 1 1 IN IP4 127.0.0.1", "s=Door", "c=IN IP4 0.0.0.0", "t=0 0",
            "a=control:*",
            f"m=video 0 RTP/AVP {VIDEO_PT}", f"a=rtpmap:{VIDEO_PT} H264/90000",
            f"a=fmtp:{VIDEO_PT} {fmtp}", "a=recvonly", "a=control:trackID=0",
        ]
        return ("\r\n".join(lines) + "\r\n").encode()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = _Client(writer)
        self._clients.add(client)
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    _, size = struct.unpack(">BH", await reader.readexactly(3))
                    await reader.readexactly(size)  # receiver reports, not needed
                    continue
                if first in b"\r\n":
                    continue
                head = first + await reader.readuntil(b"\r\n\r\n")
                if not await self._on_request(client, reader, head):
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, ValueError):
            pass
        finally:
            self._clients.discard(client)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _on_request(
        self, client: _Client, reader: asyncio.StreamReader, head: bytes
    ) -> bool:
        lines = head.decode("latin-1").split("\r\n")
        method, uri, _ = lines[0].split(" ", 2)
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        if size := int(headers.get("content-length") or 0):
            await reader.readexactly(size)

        def reply(status: str, *extra: str, body: bytes = b"") -> None:
            out = [f"RTSP/1.0 {status}", f"CSeq: {headers.get('cseq', '0')}", *extra]
            if body:
                out.append(f"Content-Length: {len(body)}")
            client.writer.write(("\r\n".join(out) + "\r\n\r\n").encode() + body)

        if f"/{self._path}" not in uri or not self.live:
            reply("404 Not Found")
            return method != "DESCRIBE"
        session = f"Session: {client.session};timeout=60"

        if method == "OPTIONS":
            reply("200 OK", "Public: OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN")
        elif method == "DESCRIBE":
            # The picture starts a moment after the bell; wait for its parameters.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._params_ready.wait(), PARAMETER_SET_WAIT)
            reply(
                "200 OK",
                f"Content-Base: rtsp://127.0.0.1:{self._port}/{self._path}/",
                "Content-Type: application/sdp",
                body=self._sdp(),
            )
        elif method == "SETUP":
            transport = headers.get("transport", "")
            track = uri.rpartition("trackID=")[2]
            if track != "0":
                reply("404 Not Found")
            elif "interleaved=" not in transport:
                reply("461 Unsupported Transport")
            else:
                channel = int(transport.partition("interleaved=")[2].split("-")[0].split(";")[0])
                if not 0 <= channel <= 254:
                    raise ValueError("bad interleaved channel")
                client.channel = channel
                reply(
                    "200 OK",
                    f"Transport: RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}",
                    session,
                )
        elif method == "PLAY":
            reply("200 OK", session, "Range: npt=0.000-")
            if not client.playing:
                client.playing = True
                self._send_gop(client)
                self.log.debug("live stream: viewer connected")
        elif method == "TEARDOWN":
            reply("200 OK", session)
            return False
        elif method in ("GET_PARAMETER", "SET_PARAMETER"):
            reply("200 OK", session)
        else:
            reply("501 Not Implemented")
        return True
