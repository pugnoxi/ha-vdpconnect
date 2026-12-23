"""A fake intercom cloud for tests: registrar with digest auth, a monitor that
answers calls (407 challenge, 183 early media, 200 with Record-Route) and can
ring the registered client. Sends H.264 and PCMU RTP, detects DTMF the client
sends (SIP INFO, RFC 4733 and in-band tones)."""

from __future__ import annotations

import asyncio
import hashlib
import math
import secrets
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "vdpconnect"))

from vdpsip.auth import parse_challenge  # noqa: E402
from vdpsip.message import SipMessage, new_branch, new_tag, parse_name_addr, parse_uri  # noqa: E402
from vdpsip.local_stream import FROM_MONITOR, MAGIC, parse_message  # noqa: E402
from vdpsip.sdp import parse_sdp  # noqa: E402

SPS = bytes.fromhex("6742e01fda014016c4")
PPS = bytes.fromhex("68ce3c80")
IDR = bytes([0x65]) + bytes(range(256)) * 6
PFRAME = bytes([0x41]) + bytes(200)
DTMF_LOW = (697, 770, 852, 941)
DTMF_HIGH = (1209, 1336, 1477)
DTMF_KEYS = {(697, 1209): "1", (697, 1336): "2", (697, 1477): "3", (770, 1209): "4", (770, 1336): "5",
             (770, 1477): "6", (852, 1209): "7", (852, 1336): "8", (852, 1477): "9", (941, 1209): "*",
             (941, 1336): "0", (941, 1477): "#"}
EVENT_DIGITS = {**{i: str(i) for i in range(10)}, 10: "*", 11: "#"}


def md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()  # noqa: S324


def ulaw_decode(byte: int) -> int:
    byte = ~byte & 0xFF
    sign, exponent, mantissa = byte & 0x80, (byte >> 4) & 7, byte & 0x0F
    sample = (((mantissa << 3) + 0x84) << exponent) - 0x84
    return -sample if sign else sample


def goertzel(samples: list[int], freq: float) -> float:
    coeff = 2 * math.cos(2 * math.pi * freq / 8000)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + coeff * s1 - s2, s1
    return s1 * s1 + s2 * s2 - coeff * s1 * s2


class MediaSink(asyncio.DatagramProtocol):
    """Receives the client's RTP and decodes DTMF."""

    def __init__(self, cloud: FakeCloud, kind: str) -> None:
        self.cloud = cloud
        self.kind = kind
        self.packets = 0
        self._tone: str | None = None
        self._last_event_ts = None

    def datagram_received(self, data, addr):  # noqa: D401
        if len(data) < 12:
            return
        self.packets += 1
        pt = data[1] & 0x7F
        (ts,) = struct.unpack(">I", data[4:8])
        payload = data[12:]
        if self.kind != "audio":
            return
        if pt == 101 and len(payload) >= 4 and payload[1] & 0x80 and ts != self._last_event_ts:
            self._last_event_ts = ts
            self.cloud.rfc_digits.append(EVENT_DIGITS.get(payload[0], "?"))
        elif pt == 0 and len(payload) == 160:
            samples = [ulaw_decode(b) for b in payload]
            energy = sum(x * x for x in samples) or 1
            low = max(DTMF_LOW, key=lambda f: goertzel(samples, f))
            high = max(DTMF_HIGH, key=lambda f: goertzel(samples, f))
            ratio = (goertzel(samples, low) + goertzel(samples, high)) / (energy * len(samples))
            digit = DTMF_KEYS.get((low, high)) if ratio > 0.3 else None
            if digit and digit != self._tone:
                self.cloud.tone_digits.append(digit)
            self._tone = digit


class FakeCloud(asyncio.DatagramProtocol):
    def __init__(self, username: str, password: str, *, monitor_user: str = "64000002d7ff", nat_ip: str | None = None) -> None:
        self.username = username
        self.password = password
        self.monitor_user = monitor_user
        self.nat_ip = nat_ip
        self.realm = "fakecloud"
        self.transport = None
        self.port = 0
        self.client_addr = None
        self.bindings: dict[str, int] = {}
        self.register_requests: list[SipMessage] = []
        self.info_digits: list[str] = []
        self.rfc_digits: list[str] = []
        self.tone_digits: list[str] = []
        self.log: list[str] = []
        self.answer_delay = 0.3
        self.no_answer = False
        self._pending: dict[str, asyncio.Future] = {}
        self._invites: dict[str, SipMessage] = {}
        self._media_tasks: list[asyncio.Task] = []
        self.audio_sink = MediaSink(self, "audio")
        self.video_sink = MediaSink(self, "video")
        self.audio_port = self.video_port = 0
        self._responses: list[SipMessage] = []

    async def start(self) -> int:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("127.0.0.1", 0))
        self.port = self.transport.get_extra_info("sockname")[1]
        audio, _ = await loop.create_datagram_endpoint(lambda: self.audio_sink, local_addr=("127.0.0.1", 0))
        video, _ = await loop.create_datagram_endpoint(lambda: self.video_sink, local_addr=("127.0.0.1", 0))
        self.audio_port = audio.get_extra_info("sockname")[1]
        self.video_port = video.get_extra_info("sockname")[1]
        self._audio_tr, self._video_tr = audio, video
        return self.port

    def close(self):
        for task in self._media_tasks:
            task.cancel()
        for tr in (self.transport, self._audio_tr, self._video_tr):
            if tr:
                tr.close()

    # ------------------------------------------------------------------ helpers
    def send(self, msg: SipMessage, addr) -> None:
        self.log.append(f">> {msg.start_line}")
        self.transport.sendto(msg.to_bytes(), addr)

    def reply(self, req: SipMessage, addr, status: int, reason: str, *, to_tag=None, extra=(), body=b"", via_params="") -> SipMessage:
        resp = SipMessage.response(status, reason)
        vias = req.get_all("Via")
        for i, via in enumerate(vias):
            if i == 0 and via_params:
                via = via.replace(";rport", "") + via_params
            resp.add("Via", via)
        resp.add("From", req.get("From"))
        to = req.get("To")
        if to_tag and ";tag=" not in to:
            to += f";tag={to_tag}"
        resp.add("To", to)
        resp.add("Call-ID", req.call_id)
        resp.add("CSeq", req.get("CSeq"))
        for k, v in extra:
            resp.add(k, v)
        if body:
            resp.add("Content-Type", "application/sdp")
            resp.body = body
        self.send(resp, addr)
        return resp

    def check_auth(self, req: SipMessage, header: str) -> bool:
        value = req.get(header)
        if not value:
            return False
        p = parse_challenge(value)
        ha1 = md5(f"{p['username']}:{self.realm}:{self.password}")
        ha2 = md5(f"{req.method}:{p['uri']}")
        if p.get("qop"):
            expected = md5(f"{ha1}:{p['nonce']}:{p['nc']}:{p['cnonce']}:{p['qop']}:{ha2}")
        else:
            expected = md5(f"{ha1}:{p['nonce']}:{ha2}")
        return p["username"] == self.username and p.get("response") == expected

    def sdp(self, direction: str = "sendrecv") -> bytes:
        return (
            "v=0\r\no=fake 1 1 IN IP4 127.0.0.1\r\ns=fake\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {self.audio_port} RTP/AVP 0 101\r\na=rtpmap:0 PCMU/8000\r\na=rtpmap:101 telephone-event/8000\r\n"
            f"a=fmtp:101 0-15\r\na=sendrecv\r\n"
            f"m=video {self.video_port} RTP/AVP 97\r\na=rtpmap:97 H264/90000\r\n"
            f"a=fmtp:97 profile-level-id=42e01f;packetization-mode=1\r\na={direction}\r\n"
        ).encode()

    # ------------------------------------------------------------------ media out
    def start_media(self, remote_sdp: str) -> None:
        sd = parse_sdp(remote_sdp)
        audio, video = sd.get("audio"), sd.get("video")
        if video and video.port:
            self._media_tasks.append(asyncio.ensure_future(self._send_video(("127.0.0.1", video.port), video.formats[0])))
        if audio and audio.port:
            self._media_tasks.append(asyncio.ensure_future(self._send_audio(("127.0.0.1", audio.port))))

    async def _send_video(self, addr, pt: int) -> None:
        seq = 0

        def pkt(payload, marker=False):
            nonlocal seq
            seq += 1
            return struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | pt, seq, seq * 3000, 0x1234) + payload

        stap = bytes([24]) + struct.pack(">H", len(SPS)) + SPS + struct.pack(">H", len(PPS)) + PPS
        chunks = [IDR[1:][i : i + 500] for i in range(0, len(IDR) - 1, 500)]
        packets = [pkt(stap)]
        for i, chunk in enumerate(chunks):
            header = 0x05 | (0x80 if i == 0 else 0) | (0x40 if i == len(chunks) - 1 else 0)
            packets.append(pkt(bytes([0x7C, header]) + chunk, marker=i == len(chunks) - 1))
        packets += [pkt(PFRAME, marker=True) for _ in range(5)]
        for data in packets:
            self._video_tr.sendto(data, addr)
            await asyncio.sleep(0.01)

    async def _send_audio(self, addr) -> None:
        for seq in range(25):
            self._audio_tr.sendto(struct.pack(">BBHII", 0x80, 0, seq, seq * 160, 0x5678) + b"\xff" * 160, addr)
            await asyncio.sleep(0.02)

    # ------------------------------------------------------------------ SIP in
    def datagram_received(self, data, addr):
        if not data.strip():
            return
        msg = SipMessage.parse(data)
        self.log.append(f"<< {msg.start_line}")
        if not msg.is_request:
            fut = self._pending.get(f"{msg.call_id}:{msg.cseq[1]}")
            if fut and not fut.done() and msg.status >= 180:
                fut.set_result(msg)
            elif fut is None and msg.status >= 180:
                self.log.append(f"   (unmatched {msg.status})")
            self._responses.append(msg)
            return
        handler = getattr(self, f"on_{msg.method.lower()}", None)
        if handler:
            handler(msg, addr)
        else:
            self.reply(msg, addr, 200, "OK")

    def on_register(self, msg, addr):
        self.register_requests.append(msg)
        if not self.check_auth(msg, "Authorization"):
            nonce = secrets.token_hex(8)
            self.reply(msg, addr, 401, "Unauthorized",
                       extra=[("WWW-Authenticate", f'Digest realm="{self.realm}", nonce="{nonce}", qop="auth", algorithm=MD5')])
            return
        self.client_addr = addr
        for value in msg.get_all("Contact"):
            na = parse_name_addr(value)
            exp = int(na.params.get("expires") or msg.get("Expires") or 60)
            if exp == 0:
                self.bindings.pop(na.uri, None)
            else:
                self.bindings[na.uri] = min(exp, 60)
        contacts = [("Contact", f"<sip:{self.username}@100.64.1.2:5068>;expires=1800")]
        contacts += [("Contact", f"<{uri}>;expires={exp}") for uri, exp in self.bindings.items()]
        received = self.nat_ip or addr[0]
        self.reply(msg, addr, 200, "OK", to_tag=new_tag(), extra=contacts, via_params=f";received={received};rport={addr[1]}")

    def on_options(self, msg, addr):
        self.reply(msg, addr, 200, "OK", to_tag=new_tag(), extra=[("Server", "FakeMonitor/1.0"), ("Allow", "INVITE, ACK, BYE, CANCEL, INFO, OPTIONS")])

    def on_invite(self, msg, addr):
        user = parse_uri(msg.uri).user
        if user != self.monitor_user:
            self.reply(msg, addr, 404, "Not Found", to_tag=new_tag())
            return
        if not self.check_auth(msg, "Proxy-Authorization"):
            nonce = secrets.token_hex(8)
            self.reply(msg, addr, 407, "Proxy Authentication Required", to_tag=new_tag(),
                       extra=[("Proxy-Authenticate", f'Digest realm="{self.realm}", nonce="{nonce}", algorithm=MD5')])
            return
        self._invites[msg.call_id] = msg
        asyncio.ensure_future(self._answer(msg, addr))

    async def _answer(self, msg, addr):
        tag = new_tag()
        self.reply(msg, addr, 100, "Trying")
        self.reply(msg, addr, 180, "Ringing", to_tag=tag)
        self.reply(msg, addr, 183, "Session Progress", to_tag=tag, body=self.sdp())
        if self.no_answer:
            return
        await asyncio.sleep(self.answer_delay)
        if msg.call_id not in self._invites:
            return
        self.reply(msg, addr, 200, "OK", to_tag=tag, body=self.sdp(), extra=[
            ("Contact", f"<sip:{self.monitor_user}@127.0.0.1:{self.port}>"),
            ("Record-Route", f"<sip:127.0.0.1:{self.port};lr>"),
        ])

    def on_cancel(self, msg, addr):
        self.reply(msg, addr, 200, "OK")
        inv = self._invites.pop(msg.call_id, None)
        if inv:
            self.reply(inv, addr, 487, "Request Terminated", to_tag=new_tag())

    def on_ack(self, msg, addr):
        inv = self._invites.get(msg.call_id)
        if inv is not None and msg.get("Route"):
            self.log.append("   ACK with Route")
        if inv is not None and inv.body:
            self.start_media(inv.body.decode())

    def on_info(self, msg, addr):
        for line in msg.body.decode().splitlines():
            if line.lower().startswith("signal="):
                self.info_digits.append(line.split("=", 1)[1].strip())
        self.reply(msg, addr, 200, "OK")

    def on_bye(self, msg, addr):
        self._invites.pop(msg.call_id, None)
        self.reply(msg, addr, 200, "OK")

    # ------------------------------------------------------------------ ring the client
    async def ring(self, *, cancel_after: float | None = None, bye_after: float = 1.0) -> list[int]:
        """Call the registered client like the monitor does when someone rings."""
        assert self.client_addr, "client not registered"
        self._responses = []
        call_id = secrets.token_hex(8) + "@fake"
        tag = new_tag()
        branch = new_branch()
        uri = next(iter(self.bindings), f"sip:{self.username}@127.0.0.1")
        inv = SipMessage.request("INVITE", uri)
        inv.add("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch={branch}")
        inv.add("Record-Route", f"<sip:127.0.0.1:{self.port};lr>")
        inv.add("From", f'"DT-DS1" <sip:{self.monitor_user}@127.0.0.1>;tag={tag}')
        inv.add("To", f"<sip:{self.username}@127.0.0.1>")
        inv.add("Call-ID", call_id)
        inv.add("CSeq", "1 INVITE")
        inv.add("Contact", f"<sip:{self.monitor_user}@127.0.0.1:{self.port}>")
        inv.add("User-Agent", "FakeMonitor/1.0")
        inv.add("Content-Type", "application/sdp")
        inv.body = self.sdp("sendonly")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[f"{call_id}:INVITE"] = fut
        self.send(inv, self.client_addr)
        statuses = []
        if cancel_after is not None:
            await asyncio.sleep(cancel_after)
            cancel = SipMessage.request("CANCEL", uri)
            cancel.add("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch={branch}")
            cancel.add("From", inv.get("From"))
            cancel.add("To", inv.get("To"))
            cancel.add("Call-ID", call_id)
            cancel.add("CSeq", "1 CANCEL")
            self.send(cancel, self.client_addr)
        final = None
        deadline = loop.time() + 10
        while loop.time() < deadline:
            await asyncio.sleep(0.05)
            for resp in self._responses:
                if resp.call_id == call_id and resp.status not in statuses:
                    statuses.append(resp.status)
                if resp.call_id == call_id and resp.cseq[1] == "INVITE" and resp.status >= 200:
                    final = resp
            if final:
                break
        if final is None:
            return statuses
        ack = SipMessage.request("ACK", parse_name_addr(final.get("Contact") or f"<{uri}>").uri)
        ack.add("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch={branch if final.status >= 300 else new_branch()}")
        ack.add("From", inv.get("From"))
        ack.add("To", final.get("To"))
        ack.add("Call-ID", call_id)
        ack.add("CSeq", "1 ACK")
        self.send(ack, self.client_addr)
        if final.status == 200:
            self.start_media(final.body.decode())
            await asyncio.sleep(bye_after)
            bye = SipMessage.request("BYE", parse_name_addr(final.get("Contact")).uri)
            bye.add("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch={new_branch()}")
            bye.add("From", inv.get("From"))
            bye.add("To", final.get("To"))
            bye.add("Call-ID", call_id)
            bye.add("CSeq", "2 BYE")
            self.send(bye, self.client_addr)
            await asyncio.sleep(0.3)
            statuses += [r.status for r in self._responses if r.cseq[1] == "BYE"]
        return statuses


class FakeSwitchMonitor(asyncio.DatagramProtocol):
    """The monitor side of the local video ("SWITCH") protocol."""

    def __init__(self, home_id: str, reply_port: int) -> None:
        self.home_id = home_id
        self.reply_port = reply_port
        self.codes: list[int] = []
        self.keepalives = 0
        self.port = 0
        self.transport = None
        self._video = None
        self._task = None

    async def start(self) -> int:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("127.0.0.1", 0))
        self.port = self.transport.get_extra_info("sockname")[1]
        outer = self

        class VideoPort(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if data == b"\0\0\0\0":
                    outer.keepalives += 1

        self._video, _ = await loop.create_datagram_endpoint(VideoPort, local_addr=("127.0.0.1", 0))
        return self.port

    @property
    def video_port(self) -> int:
        return self._video.get_extra_info("sockname")[1]

    def reply(self, addr, code: int, extra: bytes) -> None:
        msg = MAGIC + FROM_MONITOR + self.home_id.encode().ljust(20, b"\0") + struct.pack("<I", code) + extra
        self.transport.sendto(msg, (addr[0], self.reply_port))

    def datagram_received(self, data, addr):
        msg = parse_message(data)
        if msg is None or not msg.to_monitor or msg.home_id != self.home_id:
            return
        self.codes.append(msg.code)
        if msg.code == 1:
            self.vp = int(msg.params.get("vp", "0"))
            body = data[0x20:]
            self.reply(addr, 2, struct.pack("<H", len(body)) + body)
        elif msg.code == 3:
            self.reply(addr, 4, b"\0\0")
            if self._task:
                self._task.cancel()
            self._task = asyncio.ensure_future(self._stream((addr[0], self.vp)))

    async def _stream(self, addr) -> None:
        seq = 0

        def pkt(payload, marker=False):
            nonlocal seq
            seq += 1
            return struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | 96, seq, seq * 3000, 0x4242) + payload

        stap = bytes([24]) + struct.pack(">H", len(SPS)) + SPS + struct.pack(">H", len(PPS)) + PPS
        chunks = [IDR[1:][i : i + 500] for i in range(0, len(IDR) - 1, 500)]
        packets = [pkt(stap)]
        for i, chunk in enumerate(chunks):
            header = 0x05 | (0x80 if i == 0 else 0) | (0x40 if i == len(chunks) - 1 else 0)
            packets.append(pkt(bytes([0x7C, header]) + chunk, marker=i == len(chunks) - 1))
        packets += [pkt(PFRAME, marker=True) for _ in range(20)]
        for data in packets:
            self._video.sendto(data, addr)
            await asyncio.sleep(0.02)

    def close(self):
        if self._task:
            self._task.cancel()
        for tr in (self.transport, self._video):
            if tr:
                tr.close()


class FakeControlServer:
    """Cleartext control channel (port 8850): login, keepalive and command ack."""

    def __init__(self, username: str, token: str, home_id: str, *, unlock_code: str = "0x34#") -> None:
        from vdpsip.control import LOGIN_HEADER, LOGIN_OK_HEADER
        self.username = username
        self.token = token
        self.home_id = home_id
        self.unlock_code = unlock_code
        self._login_header = LOGIN_HEADER
        self._ok_header = LOGIN_OK_HEADER
        self.logins = 0
        self.unlocks = 0
        self.commands: list[str] = []
        self.server = None
        self.port = 0

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def _handle(self, reader, writer):
        try:
            data = await reader.read(256)
            if not data.startswith(self._login_header):
                writer.close()
                return
            user = data[4:36].split(b"\0")[0].decode()
            if user != self.username:
                writer.close()
                return
            self.logins += 1
            writer.write(self._ok_header + data[4:84] + b"\xaa\xbb\x00\x01\x00\x00")
            await writer.drain()
            while True:
                msg = await reader.read(256)
                if not msg:
                    return
                if msg[0] == 0x10 and len(msg) >= 6:
                    sub = msg[4]
                    if sub == 0x02:  # setup "0x34#"
                        self.commands.append("setup")
                        writer.write(bytes([0x11, 0x10, 0x29, 0x6b, 0x02, 0x00, 0x00, 0x00]) + b"0x34")
                    elif sub == 0x01:  # unlock
                        self.commands.append("unlock")
                        self.unlocks += 1
                        writer.write(bytes([0x11, 0x10, 0x29, 0x6b, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00]))
                    await writer.drain()
        except (ConnectionResetError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    def close(self):
        if self.server:
            self.server.close()
