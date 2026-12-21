"""Asyncio SIP user agent over UDP: registration, calls and DTMF.

Written for DT/2EASY style door intercoms (sold e.g. by Mathfel with the
VDPConnect app). Only what those devices need is implemented.
"""

from __future__ import annotations

import asyncio
import logging
import random
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .auth import build_authorization, parse_challenge
from .message import SipMessage, new_branch, new_call_id, new_tag, parse_name_addr, parse_uri
from .rtp import DTMF_EVENTS, G711WavWriter, H264Writer, RtpStream
from .sdp import build_answer, build_offer, parse_sdp

_LOGGER = logging.getLogger(__name__)

T1 = 0.5
T2 = 4.0
TIMER_B = 32.0
ALLOW = "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO, NOTIFY, MESSAGE"
DTMF_METHODS = ("info", "rfc2833", "inband")

TraceFn = Callable[[str, SipMessage, "tuple[str, int]"], None]


class SipError(Exception):
    """A SIP request failed or got no answer."""

    def __init__(self, message: str, response: SipMessage | None = None) -> None:
        super().__init__(message)
        self.response = response


@dataclass
class Account:
    username: str
    password: str = ""
    server: str = ""
    port: int = 5060
    domain: str | None = None
    auth_username: str | None = None
    user_agent: str = "ha-vdpconnect/0.1"
    expires: int = 120

    @property
    def sip_domain(self) -> str:
        if self.domain:
            return self.domain
        return self.server if self.port == 5060 else f"{self.server}:{self.port}"

    @property
    def aor(self) -> str:
        return f"sip:{self.username}@{self.sip_domain}"


def resolve(host: str, port: int) -> tuple[str, int]:
    try:
        return socket.gethostbyname(host), port
    except OSError:
        return host, port


def uri_addr(uri: str) -> tuple[str, int]:
    parsed = parse_uri(uri)
    return resolve(parsed.host, parsed.port or 5060)


def local_ip_for(remote_ip: str) -> str:
    """The local address the OS would use to reach remote_ip."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((remote_ip, 9))
            return sock.getsockname()[0]
        except OSError:
            return "127.0.0.1"


class _ClientTransaction:
    def __init__(self, ua: SipUA, request: SipMessage, addr: tuple[str, int], on_provisional) -> None:
        self.ua = ua
        self.request = request
        self.addr = addr
        self.method = request.method or ""
        via = request.top_via
        self.key = ((via.branch if via else "") or "", self.method)
        self.on_provisional = on_provisional
        self.provisional = False
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.future.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        data = self.request.to_bytes()
        interval = T1
        start = time.monotonic()
        self.ua._send(data, self.addr, self.request)
        while True:
            try:
                await asyncio.wait_for(asyncio.shield(self.future), interval)
                return
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - result is consumed by the caller
                return
            if self.method == "INVITE" and self.provisional:
                return
            if time.monotonic() - start >= TIMER_B:
                if not self.future.done():
                    self.future.set_exception(
                        SipError(f"{self.method}: keine Antwort von {self.addr[0]}:{self.addr[1]}")
                    )
                return
            self.ua._send(data, self.addr, None)
            interval = T2 if self.provisional else (interval * 2 if self.method == "INVITE" else min(interval * 2, T2))

    def close(self) -> None:
        self._task.cancel()


class SipUA(asyncio.DatagramProtocol):
    """A SIP user agent on one UDP socket."""

    def __init__(
        self,
        account: Account,
        *,
        local_port: int = 0,
        contact_rewrite: bool = True,
        dialog_route: str = "auto",
        sdp_address: str = "local",
        trace: TraceFn | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.account = account
        self.local_port = local_port
        self.contact_rewrite = contact_rewrite
        self.dialog_route = dialog_route
        self.sdp_address = sdp_address
        self.trace = trace
        self.log = logger or _LOGGER
        self.transport: asyncio.DatagramTransport | None = None
        self.server_addr: tuple[str, int] | None = None
        self.local_ip = "127.0.0.1"
        self.contact_host = ""
        self.contact_port = 0
        self.registered = False
        self.granted_expires = 0
        self.last_register_response: SipMessage | None = None
        self.on_incoming_call: Callable[[Call], None] | None = None
        self.on_registration: Callable[[bool, str], None] | None = None
        self.on_request: Callable[[SipMessage], None] | None = None
        self.calls: dict[str, Call] = {}
        self._tx: dict[tuple[str, str], _ClientTransaction] = {}
        self._server_cache: dict[tuple[str, str], bytes] = {}
        self._reg_call_id = ""
        self._reg_tag = new_tag()
        self._reg_cseq = 0
        self._tasks: list[asyncio.Task] = []

    # --- lifecycle -----------------------------------------------------
    async def start(self, target_host: str | None = None) -> None:
        loop = asyncio.get_running_loop()
        if self.account.server:
            infos = await loop.getaddrinfo(self.account.server, self.account.port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
            self.server_addr = (infos[0][4][0], self.account.port)
        probe = target_host or (self.server_addr[0] if self.server_addr else "192.0.2.1")
        self.local_ip = local_ip_for(probe)
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", self.local_port))
        self.local_port = self.transport.get_extra_info("sockname")[1]
        self.contact_host, self.contact_port = self.local_ip, self.local_port
        self._reg_call_id = new_call_id(self.local_ip)

    def start_registration(self) -> None:
        self._tasks.append(asyncio.create_task(self._registration_loop()))
        self._tasks.append(asyncio.create_task(self._keepalive_loop()))

    async def close(self, unregister: bool = True) -> None:
        for call in list(self.calls.values()):
            try:
                await asyncio.wait_for(call.hangup(), 5)
            except (asyncio.TimeoutError, SipError, OSError):
                pass
        for task in self._tasks:
            task.cancel()
        if unregister and self.registered:
            try:
                await asyncio.wait_for(self._register_once(0), 6)
            except (asyncio.TimeoutError, SipError, OSError):
                pass
            self.registered = False
        for tx in list(self._tx.values()):
            tx.close()
        if self.transport:
            self.transport.close()
            self.transport = None

    @property
    def media_ip(self) -> str:
        """Address written into SDP: local IP, or the public one learned at registration."""
        if self.sdp_address == "public" and self.contact_host:
            return self.contact_host
        if self.sdp_address not in ("local", "public", ""):
            return self.sdp_address
        return self.local_ip

    @property
    def contact_uri(self) -> str:
        return f"sip:{self.account.username}@{self.contact_host}:{self.contact_port}"

    # --- sending -------------------------------------------------------
    def _send(self, data: bytes, addr: tuple[str, int], msg: SipMessage | None) -> None:
        if self.transport is None:
            return
        self.transport.sendto(data, addr)
        if msg is not None and self.trace:
            self.trace(">>", msg, addr)

    def new_request(
        self,
        method: str,
        uri: str,
        *,
        from_: str,
        to: str,
        call_id: str,
        cseq: int,
        contact: bool = True,
        body: bytes = b"",
        content_type: str | None = None,
        routes: list[str] | tuple = (),
        extra: list[tuple[str, str]] | tuple = (),
    ) -> SipMessage:
        req = SipMessage.request(method, uri)
        req.add("Via", f"SIP/2.0/UDP {self.local_ip}:{self.local_port};branch={new_branch()};rport")
        req.add("Max-Forwards", "70")
        for route in routes:
            req.add("Route", route)
        req.add("From", from_)
        req.add("To", to)
        req.add("Call-ID", call_id)
        req.add("CSeq", f"{cseq} {method}")
        if contact:
            req.add("Contact", f"<{self.contact_uri}>")
        req.add("User-Agent", self.account.user_agent)
        if method in ("INVITE", "REGISTER", "OPTIONS"):
            req.add("Allow", ALLOW)
        for key, value in extra:
            req.add(key, value)
        if body:
            req.add("Content-Type", content_type or "application/sdp")
        req.body = body
        return req

    async def request(
        self,
        msg: SipMessage,
        addr: tuple[str, int],
        *,
        on_provisional: Callable[[SipMessage], None] | None = None,
        timeout: float | None = None,
    ) -> SipMessage:
        tx = _ClientTransaction(self, msg, addr, on_provisional)
        self._tx[tx.key] = tx
        try:
            if timeout:
                return await asyncio.wait_for(asyncio.shield(tx.future), timeout)
            return await tx.future
        finally:
            self._tx.pop(tx.key, None)
            tx.close()

    async def request_with_auth(
        self,
        build: Callable[[dict[str, str]], SipMessage],
        addr: tuple[str, int],
        *,
        on_provisional: Callable[[SipMessage], None] | None = None,
        timeout: float | None = None,
    ) -> SipMessage:
        """Send build(auth_headers); answer 401/407 challenges with digest auth."""
        auth: dict[str, str] = {}
        answered: set[str] = set()
        resp: SipMessage | None = None
        for _ in range(4):
            req = build(dict(auth))
            resp = await self.request(req, addr, on_provisional=on_provisional, timeout=timeout)
            if req.method == "INVITE" and (resp.status or 0) >= 300:
                ack = self.ack_failure(req, resp, addr)
                call = self.calls.get(req.call_id)
                if call:
                    call._last_ack = (ack.to_bytes(), addr)
            if resp.status not in (401, 407):
                return resp
            challenge_header = "WWW-Authenticate" if resp.status == 401 else "Proxy-Authenticate"
            auth_header = "Authorization" if resp.status == 401 else "Proxy-Authorization"
            value = resp.get(challenge_header)
            if not value or not self.account.password:
                return resp
            challenge = parse_challenge(value)
            if auth_header in answered and challenge.get("stale", "").lower() != "true":
                return resp  # credentials rejected
            answered.add(auth_header)
            auth[auth_header] = build_authorization(
                challenge,
                req.method or "",
                req.uri or "",
                self.account.auth_username or self.account.username,
                self.account.password,
            )
        assert resp is not None
        return resp

    def ack_failure(self, invite: SipMessage, resp: SipMessage, addr: tuple[str, int]) -> SipMessage:
        """ACK for a non-2xx final response (same transaction)."""
        ack = SipMessage.request("ACK", invite.uri or "")
        ack.add("Via", invite.get("Via", "") or "")
        ack.add("Max-Forwards", "70")
        for route in invite.get_all("Route"):
            ack.add("Route", route)
        ack.add("From", invite.get("From", "") or "")
        ack.add("To", resp.get("To", "") or "")
        ack.add("Call-ID", invite.call_id)
        ack.add("CSeq", f"{invite.cseq[0]} ACK")
        ack.add("User-Agent", self.account.user_agent)
        self._send(ack.to_bytes(), addr, ack)
        return ack

    def respond(
        self,
        req: SipMessage,
        addr: tuple[str, int],
        status: int,
        reason: str,
        *,
        to_tag: str | None = None,
        contact: bool = False,
        body: bytes = b"",
        content_type: str | None = None,
        extra: list[tuple[str, str]] | tuple = (),
    ) -> SipMessage:
        resp = SipMessage.response(status, reason)
        for via in req.get_all("Via"):
            resp.add("Via", via)
        if req.method == "INVITE" and 100 < status < 300:
            for rr in req.get_all("Record-Route"):
                resp.add("Record-Route", rr)
        resp.add("From", req.get("From", "") or "")
        to = req.get("To", "") or ""
        if to_tag and parse_name_addr(to).tag is None:
            to = f"{to};tag={to_tag}"
        resp.add("To", to)
        resp.add("Call-ID", req.call_id)
        resp.add("CSeq", req.get("CSeq", "") or "")
        if contact:
            resp.add("Contact", f"<{self.contact_uri}>")
        resp.add("Server", self.account.user_agent)
        for key, value in extra:
            resp.add(key, value)
        if body:
            resp.add("Content-Type", content_type or "application/sdp")
            resp.body = body
        data = resp.to_bytes()
        self._send(data, addr, resp)
        via = req.top_via
        key = ((via.branch if via else "") or "", req.method or "")
        self._server_cache[key] = data
        asyncio.get_running_loop().call_later(TIMER_B, self._server_cache.pop, key, None)
        return resp

    # --- receiving -----------------------------------------------------
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        if not data.strip(b"\r\n \x00"):
            return  # keep-alive
        try:
            msg = SipMessage.parse(data)
        except (ValueError, IndexError) as err:
            self.log.debug("ignoring non-SIP datagram from %s: %s", addr, err)
            return
        if self.trace:
            self.trace("<<", msg, addr)
        try:
            if msg.is_request:
                self._handle_request(msg, addr)
            else:
                self._handle_response(msg)
        except Exception:  # noqa: BLE001
            self.log.exception("error handling SIP message from %s", addr)

    def error_received(self, exc: Exception) -> None:  # type: ignore[override]
        self.log.debug("UDP error: %s", exc)

    def _handle_response(self, msg: SipMessage) -> None:
        via = msg.top_via
        if via is None:
            return
        key = (via.branch or "", msg.cseq[1])
        tx = self._tx.get(key)
        if tx is None:
            if msg.cseq[1] == "INVITE" and (msg.status or 0) >= 200:
                call = self.calls.get(msg.call_id)
                if call:
                    call._on_late_invite_response(msg)
            return
        if (msg.status or 0) < 200:
            tx.provisional = True
            if tx.on_provisional:
                tx.on_provisional(msg)
        elif not tx.future.done():
            tx.future.set_result(msg)

    def _handle_request(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        method = msg.method or ""
        via = msg.top_via
        key = ((via.branch if via else "") or "", method)
        if method != "ACK" and key in self._server_cache:
            self._send(self._server_cache[key], addr, None)  # retransmission
            return
        call = self.calls.get(msg.call_id)
        if self.on_request:
            self.on_request(msg)
        if method == "INVITE":
            if call is None:
                self._new_incoming_call(msg, addr)
            else:
                call._on_reinvite(msg, addr)
        elif method == "ACK":
            if call:
                call._on_ack(msg)
        elif method == "CANCEL":
            if call and call.direction == "in" and call.state in ("ringing", "early"):
                self.respond(msg, addr, 200, "OK")
                call._on_cancel()
            else:
                self.respond(msg, addr, 481, "Call/Transaction Does Not Exist")
        elif method == "BYE":
            if call:
                self.respond(msg, addr, 200, "OK")
                call._end("Gegenstelle hat aufgelegt (BYE)")
            else:
                self.respond(msg, addr, 481, "Call/Transaction Does Not Exist")
        elif method == "INFO":
            self.respond(msg, addr, 200, "OK")
            if call:
                call._on_info(msg)
        elif method == "OPTIONS":
            self.respond(msg, addr, 200, "OK", extra=[("Allow", ALLOW), ("Accept", "application/sdp")])
        elif method in ("NOTIFY", "MESSAGE", "UPDATE", "PRACK", "SUBSCRIBE"):
            self.respond(msg, addr, 200, "OK")
        else:
            self.respond(msg, addr, 405, "Method Not Allowed", extra=[("Allow", ALLOW)])

    def _new_incoming_call(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        call = Call.from_invite(self, msg, addr)
        self.calls[call.call_id] = call
        self.respond(msg, addr, 100, "Trying")
        call._respond_invite(180, "Ringing")
        if self.on_incoming_call:
            self.on_incoming_call(call)
        else:
            call._respond_invite(486, "Busy Here")
            call._end("kein Empfänger")

    # --- registration --------------------------------------------------
    async def _register_once(self, expires: int, remove_contact: str | None = None) -> SipMessage:
        if self.server_addr is None:
            raise SipError("kein SIP-Server konfiguriert")

        def build(auth: dict[str, str]) -> SipMessage:
            self._reg_cseq += 1
            req = self.new_request(
                "REGISTER",
                f"sip:{self.account.sip_domain}",
                from_=f"<{self.account.aor}>;tag={self._reg_tag}",
                to=f"<{self.account.aor}>",
                call_id=self._reg_call_id,
                cseq=self._reg_cseq,
                contact=False,
            )
            if remove_contact:
                req.add("Contact", f"<{remove_contact}>;expires=0")
            req.add("Contact", f"<{self.contact_uri}>;expires={expires}")
            req.add("Expires", str(expires))
            for name, value in auth.items():
                req.add(name, value)
            return req

        return await self.request_with_auth(build, self.server_addr)

    def _nat_mapping(self, resp: SipMessage) -> tuple[str, int] | None:
        via = resp.top_via
        if via is None:
            return None
        host = via.params.get("received") or self.contact_host
        rport = via.params.get("rport")
        port = int(rport) if rport and rport.isdigit() else self.contact_port
        if (host, port) != (self.contact_host, self.contact_port):
            return host, port
        return None

    def _granted(self, resp: SipMessage, requested: int) -> int:
        for value in resp.get_all("Contact"):
            na = parse_name_addr(value)
            uri = parse_uri(na.uri)
            if uri.host == self.contact_host and (uri.port or 5060) == self.contact_port:
                exp = na.params.get("expires")
                if exp and exp.isdigit():
                    return int(exp)
        exp_header = resp.get("Expires")
        if exp_header and exp_header.strip().isdigit():
            return int(exp_header.strip())
        return requested

    async def register(self, expires: int | None = None) -> SipMessage:
        expires = self.account.expires if expires is None else expires
        resp = await self._register_once(expires)
        if resp.status == 423:
            min_exp = (resp.get("Min-Expires") or "").strip()
            if min_exp.isdigit() and int(min_exp) > expires:
                expires = self.account.expires = int(min_exp)
                resp = await self._register_once(expires)
        if resp.status and 200 <= resp.status < 300 and expires and self.contact_rewrite:
            mapping = self._nat_mapping(resp)
            if mapping:
                old = self.contact_uri
                self.log.info("NAT erkannt: öffentlich %s:%s statt %s:%s", mapping[0], mapping[1], self.contact_host, self.contact_port)
                self.contact_host, self.contact_port = mapping
                resp = await self._register_once(expires, remove_contact=old)
        ok = bool(resp.status and 200 <= resp.status < 300 and expires > 0)
        self.registered = ok
        self.granted_expires = self._granted(resp, expires) if ok else 0
        self.last_register_response = resp
        return resp

    async def unregister(self) -> SipMessage:
        resp = await self._register_once(0)
        self.registered = False
        return resp

    async def _registration_loop(self) -> None:
        while True:
            try:
                resp = await self.register()
                text = f"{resp.status} {resp.reason}"
            except SipError as err:
                self.registered = False
                text = str(err)
            if self.on_registration:
                self.on_registration(self.registered, text)
            wait = max(20, int(self.granted_expires * 0.8)) if self.registered else 30
            await asyncio.sleep(wait)

    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(20)
            if self.server_addr and self.transport:
                self.transport.sendto(b"\r\n\r\n", self.server_addr)

    # --- simple requests -------------------------------------------------
    async def options(self, host: str, port: int, *, user: str | None = None, timeout: float = 6) -> SipMessage:
        addr = resolve(host, port)
        uri = f"sip:{user}@{host}:{port}" if user else f"sip:{host}:{port}"
        req = self.new_request(
            "OPTIONS",
            uri,
            from_=f"<{self.account.aor}>;tag={new_tag()}",
            to=f"<{uri}>",
            call_id=new_call_id(self.local_ip),
            cseq=1,
            extra=[("Accept", "application/sdp")],
        )
        try:
            return await self.request(req, addr, timeout=timeout)
        except asyncio.TimeoutError as err:
            raise SipError(f"OPTIONS: keine Antwort von {host}:{port}") from err

    # --- calls ---------------------------------------------------------
    def create_call(
        self,
        target: str,
        *,
        addr: tuple[str, int] | None = None,
        video_path: Path | None = None,
        audio_path: Path | None = None,
    ) -> Call:
        uri = target if target.startswith("sip:") else f"sip:{target}@{self.account.sip_domain}"
        if addr is None:
            parsed = parse_uri(uri)
            server_hosts = {self.account.server, self.server_addr[0] if self.server_addr else None}
            if self.server_addr and parsed.host in server_hosts:
                addr = self.server_addr
            else:
                addr = resolve(parsed.host, parsed.port or 5060)
        call = Call(self, "out", new_call_id(self.local_ip))
        call.local_tag = new_tag()
        call.target_uri = uri
        call.peer_addr = addr
        call.video_path = video_path
        call.audio_path = audio_path
        self.calls[call.call_id] = call
        return call


class Call:
    """One SIP call (dialog) with its audio and video streams."""

    def __init__(self, ua: SipUA, direction: str, call_id: str) -> None:
        self.ua = ua
        self.direction = direction
        self.call_id = call_id
        self.local_tag = ""
        self.remote_tag: str | None = None
        self.local_header = ""
        self.remote_header = ""
        self.remote_target = ""
        self.target_uri = ""
        self.route_set: list[str] = []
        self.peer_addr: tuple[str, int] | None = None
        self.local_cseq = random.randint(1, 500) if direction == "in" else 0
        self.state = "init"
        self.offer: str | None = None
        self.local_sdp: bytes | None = None
        self.remote_sdp = None
        self.audio = RtpStream("audio", ua.log)
        self.video = RtpStream("video", ua.log)
        self.video_path: Path | None = None
        self.audio_path: Path | None = None
        self.ended = asyncio.Event()
        self.end_reason = ""
        self.started = time.monotonic()
        self.answered_at: float | None = None
        self.on_state: Callable[[Call], None] | None = None
        self.on_dtmf: Callable[[str, str], None] | None = None
        self._invite: SipMessage | None = None
        self._invite_addr: tuple[str, int] | None = None
        self._last_ack: tuple[bytes, tuple[str, int]] | None = None
        self._ok_task: asyncio.Task | None = None
        self._acked = False
        self._media_ready = False
        self.audio.on_dtmf = lambda digit: self.on_dtmf and self.on_dtmf(digit, "rfc2833")

    # --- info ------------------------------------------------------------
    @property
    def remote_party(self) -> str:
        na = parse_name_addr(self.remote_header) if self.remote_header else None
        if na is None:
            return "?"
        user = parse_uri(na.uri).user or na.uri
        return f"{na.display} <{user}>" if na.display else user

    def _set_state(self, state: str) -> None:
        self.state = state
        if self.on_state:
            self.on_state(self)

    def _next_hop(self) -> tuple[str, int]:
        if self.ua.dialog_route == "outbound" and self.peer_addr:
            return self.peer_addr
        if self.route_set:
            return uri_addr(parse_name_addr(self.route_set[0]).uri)
        if self.remote_target:
            return uri_addr(self.remote_target)
        assert self.peer_addr is not None
        return self.peer_addr

    # --- media -----------------------------------------------------------
    async def _prepare_media(self) -> None:
        if not self._media_ready:
            await self.audio.bind()
            await self.video.bind()
            self._media_ready = True

    def _apply_remote_sdp(self, text: str) -> None:
        sd = parse_sdp(text)
        if not sd.media:
            return
        self.remote_sdp = sd
        audio = sd.get("audio")
        if audio and audio.port:
            pt = next((p for p in audio.formats if audio.codec_name(p) in ("PCMU", "PCMA")), None)
            if pt is not None:
                codec = audio.codec_name(pt)
                self.audio.set_remote(sd.address_for(audio) or "", audio.port, pt, codec=codec, event_pt=audio.find("telephone-event"))
                if self.audio_path and self.audio.wav is None:
                    self.audio.wav = G711WavWriter(self.audio_path, codec)
                self.audio.start()
        video = sd.get("video")
        if video and video.port:
            pt = video.find("H264")
            if pt is not None:
                self.video.set_remote(sd.address_for(video) or "", video.port, pt, codec="H264")
                if self.video.writer is None:
                    self.video.writer = H264Writer(self.video_path)
                    self.video.writer.add_sprop(video.fmtp.get(pt))
                self.video.start()

    # --- outgoing ----------------------------------------------------------
    async def dial(self, timeout: float = 60.0) -> None:
        """Send the INVITE and wait until the call is answered."""
        await self._prepare_media()
        self.local_sdp = build_offer(self.ua.media_ip, self.audio.port, self.video.port).encode()
        self.local_header = f"<{self.ua.account.aor}>;tag={self.local_tag}"
        self.remote_header = f"<{self.target_uri}>"
        assert self.peer_addr is not None
        self._set_state("trying")

        def build(auth: dict[str, str]) -> SipMessage:
            self.local_cseq += 1
            req = self.ua.new_request(
                "INVITE",
                self.target_uri,
                from_=self.local_header,
                to=self.remote_header,
                call_id=self.call_id,
                cseq=self.local_cseq,
                body=self.local_sdp or b"",
                content_type="application/sdp",
            )
            for name, value in auth.items():
                req.add(name, value)
            self._invite = req
            return req

        try:
            resp = await self.ua.request_with_auth(build, self.peer_addr, on_provisional=self._on_provisional, timeout=timeout)
        except asyncio.TimeoutError:
            await self._cancel()
            self._end("niemand hat abgenommen (Timeout)")
            raise SipError("keine Annahme innerhalb des Timeouts") from None
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel())
            self._end("abgebrochen")
            raise
        except SipError as err:
            self._end(str(err))
            raise
        if self.state == "ended":
            raise SipError(self.end_reason or "Anruf beendet")
        if resp.status and 200 <= resp.status < 300:
            self._confirm_uac(resp)
            return
        self._end(f"{resp.status} {resp.reason}")
        raise SipError(f"Anruf abgelehnt: {resp.status} {resp.reason}", resp)

    def _on_provisional(self, resp: SipMessage) -> None:
        if resp.status == 100:
            return
        to = resp.get("To", "") or ""
        tag = parse_name_addr(to).tag
        if tag:
            self.remote_tag = tag
            self.remote_header = to
        contact = resp.get("Contact")
        if contact:
            self.remote_target = parse_name_addr(contact).uri
        has_sdp = bool(resp.body) and (resp.get("Content-Type") or "").lower().startswith("application/sdp")
        if has_sdp:
            self._apply_remote_sdp(resp.body.decode("utf-8", errors="replace"))
        self._set_state("early" if has_sdp else "ringing")

    def _confirm_uac(self, resp: SipMessage) -> None:
        to = resp.get("To", "") or ""
        self.remote_header = to
        self.remote_tag = parse_name_addr(to).tag
        contact = resp.get("Contact")
        self.remote_target = parse_name_addr(contact).uri if contact else self.target_uri
        self.route_set = list(reversed(resp.get_all("Record-Route")))
        if resp.body:
            self._apply_remote_sdp(resp.body.decode("utf-8", errors="replace"))
        self._send_ack()
        self.answered_at = time.monotonic()
        self._set_state("confirmed")

    def _send_ack(self) -> None:
        assert self._invite is not None
        ack = self.ua.new_request(
            "ACK",
            self.remote_target,
            from_=self.local_header,
            to=self.remote_header,
            call_id=self.call_id,
            cseq=self._invite.cseq[0],
            contact=False,
            routes=self.route_set,
        )
        addr = self._next_hop()
        data = ack.to_bytes()
        self.ua._send(data, addr, ack)
        self._last_ack = (data, addr)

    def _on_late_invite_response(self, resp: SipMessage) -> None:
        if self._last_ack:
            self.ua._send(self._last_ack[0], self._last_ack[1], None)
        elif self._invite is not None and self.peer_addr and (resp.status or 0) >= 300:
            ack = self.ua.ack_failure(self._invite, resp, self.peer_addr)
            self._last_ack = (ack.to_bytes(), self.peer_addr)

    async def _cancel(self) -> None:
        inv = self._invite
        if inv is None or self.peer_addr is None:
            return
        cancel = SipMessage.request("CANCEL", inv.uri or "")
        cancel.add("Via", inv.get("Via", "") or "")
        cancel.add("Max-Forwards", "70")
        for route in inv.get_all("Route"):
            cancel.add("Route", route)
        cancel.add("From", inv.get("From", "") or "")
        cancel.add("To", inv.get("To", "") or "")
        cancel.add("Call-ID", inv.call_id)
        cancel.add("CSeq", f"{inv.cseq[0]} CANCEL")
        cancel.add("User-Agent", self.ua.account.user_agent)
        try:
            await self.ua.request(cancel, self.peer_addr, timeout=5)
        except (asyncio.TimeoutError, SipError):
            pass

    # --- incoming ----------------------------------------------------------
    @classmethod
    def from_invite(cls, ua: SipUA, msg: SipMessage, addr: tuple[str, int]) -> Call:
        call = cls(ua, "in", msg.call_id)
        frm = msg.get("From", "") or ""
        to = msg.get("To", "") or ""
        call.local_tag = new_tag()
        call.remote_header = frm
        call.remote_tag = parse_name_addr(frm).tag
        call.local_header = f"{to};tag={call.local_tag}"
        contact = msg.get("Contact")
        call.remote_target = parse_name_addr(contact).uri if contact else parse_name_addr(frm).uri
        call.route_set = msg.get_all("Record-Route")
        call.peer_addr = addr
        call._invite = msg
        call._invite_addr = addr
        if msg.body and (msg.get("Content-Type") or "").lower().startswith("application/sdp"):
            call.offer = msg.body.decode("utf-8", errors="replace")
        call.state = "ringing"
        return call

    def _respond_invite(self, status: int, reason: str, body: bytes = b"") -> SipMessage | None:
        if self._invite is None or self._invite_addr is None:
            return None
        return self.ua.respond(
            self._invite,
            self._invite_addr,
            status,
            reason,
            to_tag=self.local_tag,
            contact=status < 300,
            body=body,
            content_type="application/sdp" if body else None,
        )

    async def _build_answer(self) -> None:
        if self.local_sdp is not None:
            return
        await self._prepare_media()
        if self.offer:
            self.local_sdp = build_answer(parse_sdp(self.offer), self.ua.media_ip, self.audio.port, self.video.port).encode()
            self._apply_remote_sdp(self.offer)
        else:
            self.local_sdp = build_offer(self.ua.media_ip, self.audio.port, self.video.port).encode()

    async def early_media(self) -> None:
        """Send 183 with an SDP answer: receive the preview video without answering."""
        if self.direction != "in" or self.state != "ringing" or not self.offer:
            return
        await self._build_answer()
        self._respond_invite(183, "Session Progress", self.local_sdp or b"")
        self._set_state("early")

    async def answer(self) -> None:
        if self.direction != "in" or self.state not in ("ringing", "early"):
            return
        await self._build_answer()
        resp = self._respond_invite(200, "OK", self.local_sdp or b"")
        self.answered_at = time.monotonic()
        self._set_state("confirmed")
        if resp is not None and self._invite_addr:
            self._ok_task = asyncio.create_task(self._retransmit_ok(resp.to_bytes(), self._invite_addr))

    async def _retransmit_ok(self, data: bytes, addr: tuple[str, int]) -> None:
        interval = T1
        start = time.monotonic()
        while not self._acked and self.state == "confirmed":
            await asyncio.sleep(interval)
            if self._acked or self.state != "confirmed":
                return
            if time.monotonic() - start > TIMER_B:
                self.ua.log.warning("kein ACK auf 200 OK erhalten, lege auf")
                await self.hangup()
                return
            self.ua._send(data, addr, None)
            interval = min(interval * 2, T2)

    def reject(self, status: int = 486, reason: str = "Busy Here") -> None:
        if self.direction == "in" and self.state in ("ringing", "early"):
            self._respond_invite(status, reason)
            self._end(f"abgelehnt ({status})")

    def _on_ack(self, msg: SipMessage) -> None:
        self._acked = True
        if self._ok_task:
            self._ok_task.cancel()
        if msg.body and self.offer is None and self.remote_sdp is None:
            self._apply_remote_sdp(msg.body.decode("utf-8", errors="replace"))

    def _on_cancel(self) -> None:
        self._respond_invite(487, "Request Terminated")
        self._end("Anrufer hat abgebrochen (CANCEL)")

    def _on_reinvite(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        if msg.body:
            self._apply_remote_sdp(msg.body.decode("utf-8", errors="replace"))
        body = self.local_sdp or b""
        self.ua.respond(msg, addr, 200, "OK", to_tag=self.local_tag, contact=True, body=body, content_type="application/sdp" if body else None)

    def _on_info(self, msg: SipMessage) -> None:
        body = msg.body.decode("utf-8", errors="replace").strip()
        digit = None
        for line in body.splitlines():
            key, _, value = line.partition("=")
            if key.strip().lower() == "signal":
                digit = value.strip()
        if digit is None and len(body) == 1:
            digit = body
        if digit and self.on_dtmf:
            self.on_dtmf(digit, "info")

    # --- in-dialog ---------------------------------------------------------
    async def _request(self, method: str, body: bytes = b"", content_type: str | None = None, timeout: float | None = 8) -> SipMessage:
        def build(auth: dict[str, str]) -> SipMessage:
            self.local_cseq += 1
            req = self.ua.new_request(
                method,
                self.remote_target or self.target_uri,
                from_=self.local_header,
                to=self.remote_header,
                call_id=self.call_id,
                cseq=self.local_cseq,
                contact=False,
                body=body,
                content_type=content_type,
                routes=self.route_set,
            )
            for name, value in auth.items():
                req.add(name, value)
            return req

        try:
            return await self.ua.request_with_auth(build, self._next_hop(), timeout=timeout)
        except asyncio.TimeoutError as err:
            raise SipError(f"{method}: keine Antwort") from err

    async def send_dtmf(self, digits: str, method: str = "info", duration_ms: int = 250) -> list[str]:
        """Send DTMF digits. method: info, rfc2833 or inband. Returns one result line per digit."""
        if method not in DTMF_METHODS:
            raise ValueError(f"unknown DTMF method {method}")
        results: list[str] = []
        for digit in digits.upper():
            if digit not in DTMF_EVENTS:
                continue
            if method == "info":
                body = f"Signal={digit}\r\nDuration={duration_ms}\r\n".encode()
                try:
                    resp = await self._request("INFO", body, "application/dtmf-relay")
                    results.append(f"{digit}: SIP INFO -> {resp.status} {resp.reason}")
                except SipError as err:
                    results.append(f"{digit}: SIP INFO -> {err}")
            elif method == "rfc2833":
                await self.audio.send_event(digit, duration_ms)
                results.append(f"{digit}: RFC 4733 gesendet (PT {self.audio.event_pt or 101})")
            else:
                await self.audio.send_tone(digit, duration_ms)
                results.append(f"{digit}: Ton im Audio gesendet ({self.audio.codec})")
            await asyncio.sleep(0.2)
        return results

    async def hangup(self) -> None:
        if self.state == "ended":
            return
        try:
            if self.state == "confirmed":
                await self._request("BYE", timeout=6)
            elif self.direction == "out":
                await self._cancel()
            else:
                self._respond_invite(603, "Decline")
        except (SipError, OSError) as err:
            self.ua.log.debug("hangup: %s", err)
        finally:
            self._end("aufgelegt")

    def _end(self, reason: str) -> None:
        if self.state == "ended":
            return
        self.end_reason = reason
        if self._ok_task:
            self._ok_task.cancel()
        self.audio.close()
        self.video.close()
        self.ua.calls.pop(self.call_id, None)
        self._set_state("ended")
        self.ended.set()
