"""Tiny SDP builder/parser covering what intercoms use (RFC 4566 subset)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

AUDIO_CODECS = {0: "PCMU", 8: "PCMA"}
TELEPHONE_EVENT = "telephone-event"


@dataclass
class Media:
    kind: str
    port: int
    proto: str
    formats: list[int]
    connection: str | None = None
    rtpmap: dict[int, tuple[str, int]] = field(default_factory=dict)
    fmtp: dict[int, str] = field(default_factory=dict)
    direction: str = "sendrecv"
    attributes: list[str] = field(default_factory=list)

    def codec_name(self, pt: int) -> str:
        if pt in self.rtpmap:
            return self.rtpmap[pt][0]
        return AUDIO_CODECS.get(pt, str(pt))

    def find(self, name: str) -> int | None:
        for pt in self.formats:
            if self.codec_name(pt).lower() == name.lower():
                return pt
        return None


@dataclass
class SessionDescription:
    connection: str | None = None
    media: list[Media] = field(default_factory=list)
    raw: str = ""

    def get(self, kind: str) -> Media | None:
        for media in self.media:
            if media.kind == kind:
                return media
        return None

    def address_for(self, media: Media) -> str | None:
        return media.connection or self.connection

    def summary(self) -> str:
        parts = []
        for media in self.media:
            codecs = ",".join(media.codec_name(pt) for pt in media.formats)
            addr = self.address_for(media)
            parts.append(f"{media.kind} {addr}:{media.port} [{codecs}] {media.direction}")
        return "; ".join(parts) or "(no media)"


def parse_sdp(text: str) -> SessionDescription:
    sd = SessionDescription(raw=text)
    current: Media | None = None
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        kind, value = line[0], line[2:]
        if kind == "c":
            addr = value.split()[-1].split("/")[0]
            if current is None:
                sd.connection = addr
            else:
                current.connection = addr
        elif kind == "m":
            parts = value.split()
            fmts = [int(p) for p in parts[3:] if p.isdigit()]
            current = Media(parts[0], int(parts[1].split("/")[0]), parts[2], fmts)
            sd.media.append(current)
        elif kind == "a" and current is not None:
            current.attributes.append(value)
            name, _, rest = value.partition(":")
            if name == "rtpmap":
                pt, _, enc = rest.partition(" ")
                enc_name, _, clock = enc.partition("/")
                clock_rate = clock.split("/")[0]
                if pt.isdigit():
                    current.rtpmap[int(pt)] = (enc_name, int(clock_rate) if clock_rate.isdigit() else 0)
            elif name == "fmtp":
                pt, _, params = rest.partition(" ")
                if pt.isdigit():
                    current.fmtp[int(pt)] = params.strip()
            elif name in ("sendrecv", "sendonly", "recvonly", "inactive"):
                current.direction = name
    return sd


def build_offer(address: str, audio_port: int, video_port: int | None, *, video_direction: str = "sendrecv") -> str:
    session = int(time.time())
    lines = [
        "v=0",
        f"o=- {session} {session} IN IP4 {address}",
        "s=ha-vdpconnect",
        f"c=IN IP4 {address}",
        "t=0 0",
        f"m=audio {audio_port} RTP/AVP 0 8 101",
        "a=rtpmap:0 PCMU/8000",
        "a=rtpmap:8 PCMA/8000",
        "a=rtpmap:101 telephone-event/8000",
        "a=fmtp:101 0-15",
        "a=ptime:20",
        "a=sendrecv",
    ]
    if video_port:
        lines += [
            f"m=video {video_port} RTP/AVP 96",
            "a=rtpmap:96 H264/90000",
            "a=fmtp:96 profile-level-id=42e01f;packetization-mode=1",
            f"a={video_direction}",
        ]
    return "\r\n".join(lines) + "\r\n"


def _answer_direction(offered: str) -> str:
    return {"sendonly": "recvonly", "recvonly": "sendonly", "inactive": "inactive"}.get(offered, "sendrecv")


def build_answer(offer: SessionDescription, address: str, audio_port: int, video_port: int | None) -> str:
    """Answer an offer with PCMU/PCMA (+telephone-event) and H.264 if offered."""
    session = int(time.time())
    lines = [
        "v=0",
        f"o=- {session} {session} IN IP4 {address}",
        "s=ha-vdpconnect",
        f"c=IN IP4 {address}",
        "t=0 0",
    ]
    for media in offer.media:
        if media.kind == "audio":
            codec = next((pt for pt in media.formats if media.codec_name(pt) in ("PCMU", "PCMA")), None)
            if codec is None or not audio_port:
                lines.append(f"m=audio 0 {media.proto} {media.formats[0] if media.formats else 0}")
                continue
            event = media.find(TELEPHONE_EVENT)
            fmts = [codec] + ([event] if event is not None else [])
            lines.append(f"m=audio {audio_port} {media.proto} {' '.join(map(str, fmts))}")
            lines.append(f"a=rtpmap:{codec} {media.codec_name(codec)}/8000")
            if event is not None:
                lines.append(f"a=rtpmap:{event} telephone-event/8000")
                lines.append(f"a=fmtp:{event} 0-15")
            lines.append("a=ptime:20")
            lines.append(f"a={_answer_direction(media.direction)}")
        elif media.kind == "video":
            h264 = media.find("H264")
            if h264 is None or not video_port or media.port == 0:
                lines.append(f"m=video 0 {media.proto} {media.formats[0] if media.formats else 96}")
                continue
            lines.append(f"m=video {video_port} {media.proto} {h264}")
            lines.append(f"a=rtpmap:{h264} H264/90000")
            if h264 in media.fmtp:
                lines.append(f"a=fmtp:{h264} {media.fmtp[h264]}")
            lines.append(f"a={_answer_direction(media.direction)}")
        else:
            lines.append(f"m={media.kind} 0 {media.proto} {media.formats[0] if media.formats else 0}")
    return "\r\n".join(lines) + "\r\n"
