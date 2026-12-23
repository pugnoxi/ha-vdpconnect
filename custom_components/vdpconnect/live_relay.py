"""Loopback RTSP server handing the door call's live media to go2rtc / ffmpeg.

The monitor delivers H.264 (SWITCH, local network) and G.711 audio (SIP call) as
plain RTP. This relay repeats those packets on one RTSP URL without transcoding:

    trackID=0  door video   H.264
    trackID=1  door audio   PCMU
    trackID=2  talk-back    PCMU, only offered to clients that ask for the ONVIF
                            backchannel (go2rtc does, for two-way audio)

It listens on 127.0.0.1 only, behind a random path, and supports RTP over the
RTSP connection (interleaved), which is what go2rtc and Home Assistant use.
No Home Assistant imports, so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
import struct
import time
from collections.abc import Callable

from .vdpsip.rtp import linear_to_ulaw

_LOGGER = logging.getLogger(__name__)

VIDEO, AUDIO, TALK = 0, 1, 2
VIDEO_PT, AUDIO_PT = 96, 0
BACKCHANNEL = "www.onvif.org/ver20/backchannel"
START_CODE = b"\x00\x00\x00\x01"

MAX_GOP_PACKETS = 6000  # the monitor sends a keyframe every ~3.6 s (~110 packets)
MAX_CLIENT_BACKLOG = 2 * 1024 * 1024
PARAMETER_SET_WAIT = 4.0
CLOSE_DELAY = 2.0
SILENCE = b"\xff" * 160  # 20 ms of mu-law silence
SILENCE_AFTER = 0.2


def _alaw_to_linear(value: int) -> int:
    value ^= 0x55
    sample = (value & 0x0F) << 4
    segment = (value & 0x70) >> 4
    sample += 8 if segment == 0 else 0x108
    if segment > 1:
        sample <<= segment - 1
    return sample if value & 0x80 else -sample


ALAW_TO_ULAW = bytes(linear_to_ulaw(_alaw_to_linear(i)) for i in range(256))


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
        self.channels: dict[int, int] = {}  # track -> interleaved RTP channel
        self.playing = False
        self.synced = False  # got a keyframe

    def send(self, track: int, packet: bytes) -> None:
        channel = self.channels.get(track)
        if channel is None or self.writer.is_closing():
            return
        if self.writer.transport.get_write_buffer_size() > MAX_CLIENT_BACKLOG:
            self.writer.transport.abort()
            return
        self.writer.write(struct.pack(">cBH", b"$", channel, len(packet)) + packet)


class LiveRelay:
    """Serves the media of the current door call to local RTSP clients."""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.log = logger or _LOGGER
        self.on_talk: Callable[[bytes], None] | None = None  # PCMU from a viewer
        self.live = False
        self._server: asyncio.Server | None = None
        self._path = secrets.token_urlsafe(16)
        self._port = 0
        self._clients: set[_Client] = set()
        self._ssrc = {VIDEO: secrets.randbits(31) | 1, AUDIO: secrets.randbits(31) | 1}
        self._params: dict[int, bytes] = {}  # SPS (7) and PPS (8)
        self._params_ready = asyncio.Event()
        self._gop: list[tuple[bool, int, int, bytes]] = []  # marker, seq, ts, payload
        self._gop_ts: int | None = None
        self._audio_source: str | None = None
        self._audio_start = self._audio_last = 0.0
        self._audio_seq = self._audio_ts = 0
        self._silence_task: asyncio.Task | None = None

    # --- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self._port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.live = False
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
        """A new call starts: forget the media of the previous one."""
        self._drop(set(self._clients))
        self._params.clear()
        self._params_ready.clear()
        self._gop.clear()
        self._gop_ts = None
        self._audio_source = None
        self._audio_start = time.monotonic()
        self._audio_last = 0.0
        self._audio_ts = 0
        self.live = True
        if self._silence_task is not None:
            self._silence_task.cancel()
        self._silence_task = asyncio.create_task(self._fill_silence())

    def end(self) -> None:
        """The call is over; viewers get a moment to stop by themselves."""
        self.live = False
        clients = set(self._clients)
        if clients:
            asyncio.get_running_loop().call_later(CLOSE_DELAY, self._drop, clients)

    def _drop(self, clients: set[_Client]) -> None:
        for client in clients:
            client.writer.close()

    # --- media in -----------------------------------------------------------
    def feed_video(self, pt: int, marker: bool, seq: int, ts: int, payload: bytes) -> None:
        if not self.live or not payload:
            return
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

        packet = rtp_packet(VIDEO_PT, marker, seq, ts, self._ssrc[VIDEO], payload)
        for client in list(self._clients):
            if not client.playing or VIDEO not in client.channels:
                continue
            if client.synced:
                client.send(VIDEO, packet)
            else:
                self._send_gop(client)

    async def _fill_silence(self) -> None:
        """Keep the sound track running until the call is answered.

        Players otherwise wait several seconds for it before showing the picture.
        """
        tick = time.monotonic()
        while self.live:
            if time.monotonic() - self._audio_last > SILENCE_AFTER:
                self._send_audio(SILENCE)
            tick = max(tick + 0.02, time.monotonic() - 0.1)
            await asyncio.sleep(max(0.0, tick - time.monotonic()))

    def feed_audio(
        self, source: str, pt: int, marker: bool, seq: int, ts: int, payload: bytes
    ) -> None:
        if not self.live or pt not in (0, 8) or not payload:
            return
        if self._audio_source is None:
            self._audio_source = source
        if source != self._audio_source:
            return
        if pt == 8:
            payload = payload.translate(ALAW_TO_ULAW)
        self._audio_last = time.monotonic()
        self._send_audio(payload)

    def _send_audio(self, payload: bytes) -> None:
        # One continuous timeline for silence and sound.
        now = int((time.monotonic() - self._audio_start) * 8000)
        if now - self._audio_ts > 800:
            self._audio_ts = now
        packet = rtp_packet(
            AUDIO_PT, False, self._audio_seq, self._audio_ts, self._ssrc[AUDIO], payload
        )
        self._audio_seq += 1
        self._audio_ts += len(payload)
        for client in list(self._clients):
            if client.playing:
                client.send(AUDIO, packet)

    def _send_gop(self, client: _Client) -> None:
        """Replay the picture so far, squeezed to 1 ms per frame before 'now'."""
        if self._gop_ts is None:
            return
        frames = list(dict.fromkeys(item[2] for item in self._gop))
        last = frames[-1]
        new_ts = {ts: last - (len(frames) - 1 - i) * 90 for i, ts in enumerate(frames)}
        for marker, seq, ts, payload in self._gop:
            client.send(
                VIDEO,
                rtp_packet(VIDEO_PT, marker, seq, new_ts[ts], self._ssrc[VIDEO], payload),
            )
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
    def _sdp(self, backchannel: bool) -> bytes:
        fmtp = "packetization-mode=1"
        sps, pps = self._params.get(7), self._params.get(8)
        if sps and pps:
            sprop = ",".join(base64.b64encode(nal).decode() for nal in (sps, pps))
            fmtp += f";profile-level-id={sps[1:4].hex()};sprop-parameter-sets={sprop}"
        lines = [
            "v=0", "o=- 1 1 IN IP4 127.0.0.1", "s=Door", "c=IN IP4 0.0.0.0", "t=0 0",
            "a=control:*",
            f"m=video 0 RTP/AVP {VIDEO_PT}", f"a=rtpmap:{VIDEO_PT} H264/90000",
            f"a=fmtp:{VIDEO_PT} {fmtp}", "a=recvonly", f"a=control:trackID={VIDEO}",
            f"m=audio 0 RTP/AVP {AUDIO_PT}", f"a=rtpmap:{AUDIO_PT} PCMU/8000",
            "a=recvonly", f"a=control:trackID={AUDIO}",
        ]
        if backchannel:
            lines += [
                f"m=audio 0 RTP/AVP {AUDIO_PT}", f"a=rtpmap:{AUDIO_PT} PCMU/8000",
                "a=sendonly", f"a=control:trackID={TALK}",
            ]
        return ("\r\n".join(lines) + "\r\n").encode()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = _Client(writer)
        self._clients.add(client)
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    channel, size = struct.unpack(">BH", await reader.readexactly(3))
                    self._on_interleaved(client, channel, await reader.readexactly(size))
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

    def _on_interleaved(self, client: _Client, channel: int, data: bytes) -> None:
        if channel != client.channels.get(TALK) or not self.live:
            return
        if len(data) <= 12 or data[0] >> 6 != 2 or data[1] & 0x7F != AUDIO_PT:
            return
        offset = 12 + 4 * (data[0] & 0x0F)
        if data[0] & 0x10 and len(data) >= offset + 4:
            offset += 4 + 4 * struct.unpack_from(">H", data, offset + 2)[0]
        end = len(data) - (data[-1] if data[0] & 0x20 else 0)
        if self.on_talk and end > offset:
            self.on_talk(data[offset:end])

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
                body=self._sdp(BACKCHANNEL in headers.get("require", "")),
            )
        elif method == "SETUP":
            transport = headers.get("transport", "")
            track = uri.rpartition("trackID=")[2]
            if track not in ("0", "1", "2"):
                reply("404 Not Found")
            elif "interleaved=" not in transport:
                reply("461 Unsupported Transport")
            else:
                channel = int(transport.partition("interleaved=")[2].split("-")[0].split(";")[0])
                if not 0 <= channel <= 254:
                    raise ValueError("bad interleaved channel")
                client.channels[int(track)] = channel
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
                self.log.debug("live stream: viewer connected (tracks %s)", sorted(client.channels))
        elif method == "TEARDOWN":
            reply("200 OK", session)
            return False
        elif method in ("GET_PARAMETER", "SET_PARAMETER"):
            reply("200 OK", session)
        else:
            reply("501 Not Implemented")
        return True
