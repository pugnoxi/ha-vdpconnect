"""RTP endpoints: audio keep-alive, DTMF (RFC 4733 and in-band) and H.264 capture."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import random
import struct
import time
from collections.abc import Callable
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

DTMF_EVENTS = {**{str(i): i for i in range(10)}, "*": 10, "#": 11, "A": 12, "B": 13, "C": 14, "D": 15}
EVENT_DIGITS = {v: k for k, v in DTMF_EVENTS.items()}
DTMF_FREQS = {
    "1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "A": (697, 1633),
    "4": (770, 1209), "5": (770, 1336), "6": (770, 1477), "B": (770, 1633),
    "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "C": (852, 1633),
    "*": (941, 1209), "0": (941, 1336), "#": (941, 1477), "D": (941, 1633),
}
START_CODE = b"\x00\x00\x00\x01"
FRAME_SAMPLES = 160  # 20 ms at 8 kHz
MAX_TALK_FRAMES = 15  # 300 ms of buffered microphone audio


# --- G.711 ---------------------------------------------------------------
def linear_to_ulaw(sample: int) -> int:
    sample = max(-32768, min(32767, sample))
    sign = (sample >> 8) & 0x80
    if sign:
        sample = -sample
    sample = min(sample, 32635) + 0x84
    exponent = max(((sample >> 7) & 0xFF).bit_length() - 1, 0)
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


_A_SEG_END = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)


def linear_to_alaw(sample: int) -> int:
    pcm = max(-32768, min(32767, sample)) >> 3
    if pcm >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        pcm = -pcm - 1
    seg = next((i for i, end in enumerate(_A_SEG_END) if pcm <= end), 8)
    if seg >= 8:
        return 0x7F ^ mask
    aval = seg << 4
    aval |= (pcm >> 1) & 0x0F if seg < 2 else (pcm >> seg) & 0x0F
    return aval ^ mask


def ulaw_to_linear(value: int) -> int:
    value = ~value & 0xFF
    sample = ((((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)) - 0x84
    return -sample if value & 0x80 else sample


ULAW_TO_ALAW = bytes(linear_to_alaw(ulaw_to_linear(i)) for i in range(256))


def dtmf_tone(digit: str, duration_ms: int, codec: str = "PCMU", amplitude: int = 8000) -> list[bytes]:
    """Return 20 ms G.711 frames carrying an in-band DTMF tone."""
    low, high = DTMF_FREQS[digit.upper()]
    encode = linear_to_ulaw if codec == "PCMU" else linear_to_alaw
    total = int(8 * duration_ms)
    samples = [
        encode(int(amplitude * (math.sin(2 * math.pi * low * n / 8000) + math.sin(2 * math.pi * high * n / 8000)) / 2))
        for n in range(total)
    ]
    frames = [bytes(samples[i : i + FRAME_SAMPLES]) for i in range(0, total, FRAME_SAMPLES)]
    if frames and len(frames[-1]) < FRAME_SAMPLES:
        frames[-1] += bytes([encode(0)]) * (FRAME_SAMPLES - len(frames[-1]))
    return frames


# --- H.264 ---------------------------------------------------------------
class H264Writer:
    """Depacketize RTP H.264 (RFC 6184: single NAL, STAP-A, FU-A) to Annex-B."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._file = path.open("wb") if path else None
        self._fu: bytearray | None = None
        self.nal_counts: dict[int, int] = {}
        self.bytes_written = 0

    def add_sprop(self, fmtp: str | None) -> None:
        if not fmtp:
            return
        for part in fmtp.split(";"):
            key, _, value = part.strip().partition("=")
            if key.lower() == "sprop-parameter-sets":
                for item in value.split(","):
                    try:
                        self._emit(base64.b64decode(item + "=" * (-len(item) % 4)))
                    except ValueError:
                        continue

    def _emit(self, nal: bytes) -> None:
        if not nal:
            return
        nal_type = nal[0] & 0x1F
        self.nal_counts[nal_type] = self.nal_counts.get(nal_type, 0) + 1
        data = START_CODE + nal
        self.bytes_written += len(data)
        if self._file:
            self._file.write(data)

    def feed(self, payload: bytes) -> None:
        if not payload:
            return
        nal_type = payload[0] & 0x1F
        if 1 <= nal_type <= 23:
            self._emit(payload)
        elif nal_type == 24:  # STAP-A
            pos = 1
            while pos + 2 <= len(payload):
                (size,) = struct.unpack(">H", payload[pos : pos + 2])
                pos += 2
                self._emit(payload[pos : pos + size])
                pos += size
        elif nal_type == 28 and len(payload) > 2:  # FU-A
            indicator, header = payload[0], payload[1]
            if header & 0x80:
                self._fu = bytearray([(indicator & 0xE0) | (header & 0x1F)])
                self._fu += payload[2:]
            elif self._fu is not None:
                self._fu += payload[2:]
            if header & 0x40 and self._fu is not None:
                self._emit(bytes(self._fu))
                self._fu = None

    @property
    def has_keyframe(self) -> bool:
        return self.nal_counts.get(5, 0) > 0

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None


class G711WavWriter:
    """Write raw G.711 payload to a WAV file (format 7 = mu-law, 6 = A-law)."""

    def __init__(self, path: Path, codec: str = "PCMU") -> None:
        self.path = path
        self.fmt = 7 if codec == "PCMU" else 6
        self.size = 0
        self._file = path.open("wb")
        self._file.write(self._header(0))

    def _header(self, size: int) -> bytes:
        return b"".join(
            [
                b"RIFF", struct.pack("<I", 50 + size), b"WAVE",
                b"fmt ", struct.pack("<IHHIIHHH", 18, self.fmt, 1, 8000, 8000, 1, 8, 0),
                b"fact", struct.pack("<II", 4, size),
                b"data", struct.pack("<I", size),
            ]
        )

    def write(self, payload: bytes) -> None:
        if self._file:
            self._file.write(payload)
            self.size += len(payload)

    def close(self) -> None:
        if self._file:
            self._file.seek(0)
            self._file.write(self._header(self.size))
            self._file.close()
            self._file = None


# --- RTP stream ------------------------------------------------------------
class RtpStream(asyncio.DatagramProtocol):
    """One RTP media stream (audio or video) bound to a local UDP port."""

    def __init__(self, kind: str, logger: logging.Logger | None = None) -> None:
        self.kind = kind
        self.log = logger or _LOGGER
        self.transport: asyncio.DatagramTransport | None = None
        self.port = 0
        self.remote: tuple[str, int] | None = None
        self.payload_type = 0
        self.codec = "PCMU"
        self.event_pt: int | None = None
        self.ssrc = random.getrandbits(32)
        self.seq = random.getrandbits(16)
        self.timestamp = random.getrandbits(32)
        self.packets_rx = 0
        self.bytes_rx = 0
        self.packets_tx = 0
        self.packets_other = 0  # received, but not RTP
        self.payload_types_rx: set[int] = set()
        self.first_rx: float | None = None
        self.rx_from: tuple[str, int] | None = None
        self.latch = True
        self._latched = False
        self.writer: H264Writer | None = None
        self.wav: G711WavWriter | None = None
        self.on_dtmf: Callable[[str], None] | None = None
        # called for every packet as (payload type, marker, seq, timestamp, payload)
        self.on_rtp: Callable[[int, bool, int, int, bytes], None] | None = None
        self._talk = bytearray()
        self._send_task: asyncio.Task | None = None
        self._queue: list[bytes] = []
        self._event: dict | None = None
        self._last_event_ts: int | None = None

    # --- setup -------------------------------------------------------
    async def bind(self, host: str = "0.0.0.0", port_range: tuple[int, int] = (40000, 49998)) -> int:
        loop = asyncio.get_running_loop()
        last_error: OSError | None = None
        for _ in range(30):
            port = random.randrange(port_range[0], port_range[1], 2)
            try:
                self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=(host, port))
            except OSError as err:
                last_error = err
                continue
            self.port = port
            return port
        raise last_error or OSError("no free RTP port")

    def set_remote(self, address: str, port: int, payload_type: int, *, codec: str = "PCMU", event_pt: int | None = None) -> None:
        self.remote = (address, port) if port else None
        self.payload_type = payload_type
        self.codec = codec
        self.event_pt = event_pt

    def start(self) -> None:
        if self._send_task is None:
            self._send_task = asyncio.create_task(self._send_loop())

    def close(self) -> None:
        if self._send_task:
            self._send_task.cancel()
            self._send_task = None
        if self.transport:
            self.transport.close()
            self.transport = None
        if self.writer:
            self.writer.close()
        if self.wav:
            self.wav.close()

    # --- receiving ---------------------------------------------------
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        if len(data) < 12 or data[0] >> 6 != 2:
            self.packets_other += 1
            return
        if self.latch and self.remote != addr and not self._latched:
            self.log.debug("%s RTP latching to %s:%s (was %s)", self.kind, addr[0], addr[1], self.remote)
            self.remote = addr
            self._latched = True
        if self.first_rx is None:
            self.first_rx = time.monotonic()
            self.rx_from = addr
            self.log.info("%s RTP: first packet from %s:%s", self.kind, addr[0], addr[1])
        self.packets_rx += 1
        self.bytes_rx += len(data)
        csrc_count = data[0] & 0x0F
        has_ext = data[0] & 0x10
        has_pad = data[0] & 0x20
        pt = data[1] & 0x7F
        (ts,) = struct.unpack(">I", data[4:8])
        self.payload_types_rx.add(pt)
        offset = 12 + 4 * csrc_count
        if has_ext and len(data) >= offset + 4:
            (ext_len,) = struct.unpack(">H", data[offset + 2 : offset + 4])
            offset += 4 + 4 * ext_len
        end = len(data) - (data[-1] if has_pad else 0)
        payload = data[offset:end]
        if self.on_rtp is not None:
            (seq,) = struct.unpack(">H", data[2:4])
            self.on_rtp(pt, bool(data[1] & 0x80), seq, ts, payload)
        if self.kind == "video" and self.writer is not None:
            self.writer.feed(payload)
        elif self.kind == "audio" and pt in (0, 8) and self.wav is not None:
            self.wav.write(payload)
        elif self.kind == "audio" and pt == self.event_pt and len(payload) >= 4:
            event, flags = payload[0], payload[1]
            if flags & 0x80 and ts != self._last_event_ts:
                self._last_event_ts = ts
                digit = EVENT_DIGITS.get(event, str(event))
                self.log.info("received DTMF event %s (RFC 4733)", digit)
                if self.on_dtmf:
                    self.on_dtmf(digit)

    # --- sending -----------------------------------------------------
    def _packet(self, payload: bytes, pt: int, *, marker: bool = False, timestamp: int | None = None) -> bytes:
        self.seq = (self.seq + 1) & 0xFFFF
        ts = self.timestamp if timestamp is None else timestamp
        header = struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | pt, self.seq, ts & 0xFFFFFFFF, self.ssrc)
        return header + payload

    def _sendto(self, data: bytes) -> None:
        if self.transport and self.remote:
            self.transport.sendto(data, self.remote)
            self.packets_tx += 1

    async def _send_loop(self) -> None:
        if self.kind == "video":
            # No camera: keep the NAT pinhole open with an empty packet every 2 s.
            while True:
                self._sendto(self._packet(b"", self.payload_type))
                self.timestamp += 180000
                await asyncio.sleep(2)
        silence = bytes([0xFF if self.codec == "PCMU" else 0xD5]) * FRAME_SAMPLES
        next_tick = time.monotonic()
        while True:
            if self._event is not None:
                self._send_event_tick()
            else:
                frame = self._queue.pop(0) if self._queue else silence
                self._sendto(self._packet(frame, self.payload_type))
            self.timestamp += FRAME_SAMPLES
            next_tick += 0.02
            await asyncio.sleep(max(0.0, next_tick - time.monotonic()))

    def queue_ulaw(self, payload: bytes) -> None:
        """Send live mu-law audio (a microphone) instead of silence."""
        if self.codec == "PCMA":
            payload = payload.translate(ULAW_TO_ALAW)
        self._talk += payload
        while len(self._talk) >= FRAME_SAMPLES:
            self._queue.append(bytes(self._talk[:FRAME_SAMPLES]))
            del self._talk[:FRAME_SAMPLES]
        # Rather skip a bit than let the delay grow.
        if len(self._queue) > MAX_TALK_FRAMES:
            del self._queue[: len(self._queue) - MAX_TALK_FRAMES // 2]

    def _send_event_tick(self) -> None:
        ev = self._event
        assert ev is not None
        ev["ticks"] += 1
        duration = min(ev["ticks"] * FRAME_SAMPLES, 0xFFFF)
        if ev["ticks"] <= ev["total"]:
            payload = struct.pack(">BBH", ev["code"], 10, duration)
            self._sendto(self._packet(payload, self.event_pt or 101, marker=ev["ticks"] == 1, timestamp=ev["ts"]))
        else:
            payload = struct.pack(">BBH", ev["code"], 0x80 | 10, ev["total"] * FRAME_SAMPLES)
            self._sendto(self._packet(payload, self.event_pt or 101, timestamp=ev["ts"]))
            ev["end_sent"] += 1
            if ev["end_sent"] >= 3:
                if not ev["done"].done():
                    ev["done"].set_result(True)
                self._event = None

    async def send_event(self, digit: str, duration_ms: int = 200) -> None:
        """Send one RFC 4733 telephone-event."""
        if self.event_pt is None:
            self.log.warning("remote did not offer telephone-event; sending with payload type 101 anyway")
        loop = asyncio.get_running_loop()
        done: asyncio.Future = loop.create_future()
        self._event = {
            "code": DTMF_EVENTS[digit.upper()],
            "ts": self.timestamp,
            "ticks": 0,
            "total": max(1, duration_ms // 20),
            "end_sent": 0,
            "done": done,
        }
        self.start()
        await asyncio.wait_for(done, timeout=5)

    async def send_tone(self, digit: str, duration_ms: int = 200) -> None:
        """Send an in-band DTMF tone in the audio stream."""
        frames = dtmf_tone(digit, duration_ms, self.codec)
        self._queue.extend(frames)
        self.start()
        await asyncio.sleep(len(frames) * 0.02 + 0.1)

    def stats(self) -> str:
        pts = ",".join(map(str, sorted(self.payload_types_rx))) or "-"
        src = f" von {self.rx_from[0]}:{self.rx_from[1]}" if self.rx_from else ""
        dst = f" an {self.remote[0]}:{self.remote[1]}" if self.remote else ""
        return f"{self.kind}: rx {self.packets_rx} pkts/{self.bytes_rx} B (pt {pts}){src}, tx {self.packets_tx} pkts{dst}"
