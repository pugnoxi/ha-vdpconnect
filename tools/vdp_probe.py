#!/usr/bin/env python3
"""Test tool for DT/2EASY door intercoms (sold e.g. by Mathfel, app "VDPConnect").

Befehle:
  options   Monitor im Heimnetz direkt per SIP fragen (kein Passwort nötig)
  register  mit dem App-Konto beim Cloud-Server anmelden und wieder abmelden
  listen    angemeldet bleiben und mitschneiden, was beim Klingeln ankommt
  call      den Monitor anrufen, Video mitschneiden und die Türöffner-Taste suchen

Alle Mitschnitte landen in captures/<Zeitstempel>-<befehl>/ (sip.log, summary.txt,
video.h264, audio.wav). Das Passwort steht nie in den Dateien.
"""

from __future__ import annotations

import argparse
import asyncio
import configparser
import getpass
import logging
import os
import re
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

if sys.version_info < (3, 9):
    sys.exit("Bitte Python 3.9 oder neuer verwenden (python3 --version).")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "vdpconnect"))

from vdpsip import Account, Call, SipError, SipMessage, SipUA, parse_sdp  # noqa: E402
from vdpsip.control import ControlChannel, ControlError  # noqa: E402
from vdpsip.local_stream import LocalStream  # noqa: E402
from vdpsip.message import parse_name_addr, parse_uri  # noqa: E402

DEFAULT_CONFIG = ROOT / "probe.ini"
METHODS = {
    "info": "info", "sipinfo": "info",
    "rfc": "rfc2833", "rfc2833": "rfc2833", "rfc4733": "rfc2833",
    "ton": "inband", "tone": "inband", "inband": "inband",
}
METHOD_LABEL = {"info": "SIP INFO", "rfc2833": "RFC 2833", "inband": "Ton im Audio"}
DTMF_CHARS = set("0123456789*#ABCD")
SCAN_ORDER = "#*0123456789"
STATE_LABEL = {
    "trying": "wählt …",
    "ringing": "klingelt",
    "early": "Vorschau (Early Media)",
    "confirmed": "verbunden",
}
_MASK = re.compile(r'(response=)"[^"]*"', re.IGNORECASE)


# --------------------------------------------------------------------------- config
@dataclass
class Config:
    server: str
    port: int
    username: str
    password: str
    token: str
    domain: str | None
    user_agent: str
    expires: int
    monitor_host: str
    monitor_port: int
    home_id: str
    monitor_code: str
    local_port: int
    contact_rewrite: bool
    dialog_route: str
    sdp_address: str
    local_video: bool
    video_port: int
    audio_port: int
    control_port: int
    send_port: int
    monitor_control_port: int
    monitor_video_port: int
    multicast: str
    control_host: str
    control_port_tcp: int
    unlock_code: str

    @property
    def sip_domain(self) -> str:
        if self.domain:
            return self.domain
        return self.server if self.port == 5060 else f"{self.server}:{self.port}"


def load_config(path: Path) -> Config:
    cp = configparser.ConfigParser(interpolation=None)
    if path.exists():
        cp.read(path, encoding="utf-8")
    elif path != DEFAULT_CONFIG:
        sys.exit(f"Konfiguration {path} nicht gefunden.")

    def get(section: str, key: str, default: str = "") -> str:
        return cp.get(section, key, fallback=default).strip()

    return Config(
        server=get("cloud", "server"),
        port=int(get("cloud", "port", "5060") or 5060),
        username=get("cloud", "username"),
        password=os.environ.get("VDP_PASSWORD") or get("cloud", "password"),
        token=get("cloud", "token"),
        domain=get("cloud", "domain") or None,
        user_agent=get("cloud", "user_agent", "ha-vdpconnect-probe/0.1"),
        expires=int(get("cloud", "expires", "120") or 120),
        monitor_host=get("monitor", "host"),
        monitor_port=int(get("monitor", "sip_port", "5069") or 5069),
        home_id=get("monitor", "home_id"),
        monitor_code=get("monitor", "monitor_code", "1000"),
        local_port=int(get("probe", "local_sip_port", "0") or 0),
        contact_rewrite=get("probe", "contact_rewrite", "yes").lower() in ("1", "yes", "ja", "true", "on"),
        dialog_route=get("probe", "dialog_route", "auto") or "auto",
        sdp_address=get("probe", "sdp_address", "local") or "local",
        local_video=get("local", "enabled", "yes").lower() in ("1", "yes", "ja", "true", "on"),
        video_port=int(get("local", "video_port", "28080") or 28080),
        audio_port=int(get("local", "audio_port", "29080") or 29080),
        control_port=int(get("local", "control_port", "25007") or 25007),
        send_port=int(get("local", "send_port", "25008") or 25008),
        monitor_control_port=int(get("local", "monitor_control_port", "25007") or 25007),
        monitor_video_port=int(get("local", "monitor_video_port", "0") or 0),
        multicast=get("local", "multicast", "236.6.6.1"),
        control_host=get("control", "host") or (get("cloud", "server")),
        control_port_tcp=int(get("control", "port", "8850") or 8850),
        unlock_code=get("control", "unlock_code", "0x34#") or "0x34#",
    )


def ensure_password(cfg: Config) -> None:
    if cfg.password:
        return
    if not sys.stdin.isatty():
        sys.exit("Kein Passwort: in probe.ini eintragen oder VDP_PASSWORD setzen.")
    cfg.password = getpass.getpass(f"SIP-Passwort für {cfg.username} (wird nicht angezeigt): ").strip()
    if not cfg.password:
        sys.exit("Ohne Passwort geht die Anmeldung nicht.")


# --------------------------------------------------------------------------- session / output
class Session:
    def __init__(self, name: str, out: Path | None, verbose: bool) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = out or (ROOT / "captures")
        self.dir = base / f"{stamp}-{name}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._log = (self.dir / "sip.log").open("w", encoding="utf-8")
        self._summary = (self.dir / "summary.txt").open("w", encoding="utf-8")
        self.verbose = verbose
        self._agents: set[str] = set()

    def trace(self, direction: str, msg: SipMessage, addr: tuple[str, int]) -> None:
        now = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        text = _MASK.sub(r'\1"***"', str(msg))
        self._log.write(f"===== {now} {direction} {addr[0]}:{addr[1]} =====\n{text}\n")
        self._log.flush()
        towards = "an " if direction == ">>" else "von"
        print(f"[{now[:8]}] {direction} {describe(msg):<58} {towards} {addr[0]}:{addr[1]}", flush=True)
        if self.verbose:
            print(text, flush=True)
        if direction == "<<":
            agent = msg.get("User-Agent") or msg.get("Server")
            if agent and agent not in self._agents:
                self._agents.add(agent)
                self.note(f"   Gegenstelle {addr[0]}:{addr[1]} meldet sich als: {agent}")

    def note(self, text: str) -> None:
        print(text, flush=True)
        self._summary.write(text + "\n")
        self._summary.flush()

    def close(self) -> None:
        self._log.close()
        self._summary.close()
        print(f"\nMitschnitt gespeichert in: {self.dir}", flush=True)


def describe(msg: SipMessage) -> str:
    if msg.is_request:
        text = f"{msg.method} {msg.uri}"
    else:
        text = f"{msg.status} {msg.reason} ({msg.cseq[1]})"
    if msg.body and (msg.get("Content-Type") or "").lower().startswith("application/sdp"):
        text += " +SDP"
    elif msg.body:
        text += f" +{(msg.get('Content-Type') or 'Body')}"
    return text


def make_ua(cfg: Config, s: Session, *, with_server: bool = True) -> SipUA:
    account = Account(
        username=cfg.username or "probe",
        password=cfg.password,
        server=cfg.server if with_server else "",
        port=cfg.port,
        domain=cfg.sip_domain if cfg.server else None,
        user_agent=cfg.user_agent,
        expires=cfg.expires,
    )
    return SipUA(
        account,
        local_port=cfg.local_port,
        contact_rewrite=cfg.contact_rewrite,
        dialog_route=cfg.dialog_route,
        sdp_address=cfg.sdp_address,
        trace=s.trace,
    )


def split_hostport(text: str, default_port: int | None) -> tuple[str, int | None]:
    if ":" in text:
        host, _, port = text.rpartition(":")
        return host, int(port)
    return text, default_port


def report_registration(ua: SipUA, resp: SipMessage, s: Session) -> None:
    if ua.registered:
        s.note(f"Anmeldung OK ({resp.status} {resp.reason}), gültig für {ua.granted_expires} s")
        if (ua.contact_host, ua.contact_port) != (ua.local_ip, ua.local_port):
            s.note(f"   Öffentliche Adresse laut Server: {ua.contact_host}:{ua.contact_port}")
        others = []
        for value in resp.get_all("Contact"):
            na = parse_name_addr(value)
            uri = parse_uri(na.uri)
            mine = uri.host == ua.contact_host and (uri.port or 5060) == ua.contact_port
            others.append(f"   {'(dieses Tool) ' if mine else ''}{na.uri}  expires={na.params.get('expires', '?')}")
        if others:
            s.note("Beim Server angemeldete Geräte für dieses Konto:")
            for line in others:
                s.note(line)
        return
    if resp.status in (401, 403, 407):
        s.note(f"Anmeldung abgelehnt ({resp.status} {resp.reason}): Benutzername oder Passwort stimmt nicht.")
    else:
        s.note(f"Anmeldung fehlgeschlagen: {resp.status} {resp.reason}")


def report_media(call: Call, s: Session) -> None:
    s.note("Medien: " + call.audio.stats())
    s.note("        " + call.video.stats())
    writer = call.video.writer
    if writer and writer.bytes_written:
        names = {1: "P-Frame", 5: "Keyframe", 6: "SEI", 7: "SPS", 8: "PPS"}
        counts = ", ".join(f"{names.get(t, t)}×{n}" for t, n in sorted(writer.nal_counts.items()))
        s.note(f"Video: {writer.bytes_written} Bytes H.264 ({counts})")
        if call.video_path:
            s.note(f"   Datei: {call.video_path.name}  (abspielen z.B. mit VLC oder: ffplay {call.video_path.name})")
    wav = call.audio.wav
    if wav and wav.size:
        s.note(f"Audio: {wav.size / 8000:.1f} s -> {wav.path.name}")


# --------------------------------------------------------------------------- stdin console
class StdinReader:
    """Read lines from stdin in a thread so the event loop keeps running."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.queue: asyncio.Queue = asyncio.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            for line in sys.stdin:
                self.loop.call_soon_threadsafe(self.queue.put_nowait, line.rstrip("\n"))
            self.loop.call_soon_threadsafe(self.queue.put_nowait, None)
        except RuntimeError:
            pass  # loop closed

    async def readline(self, *events: asyncio.Event) -> str | None:
        get = asyncio.ensure_future(self.queue.get())
        waits = [asyncio.ensure_future(event.wait()) for event in events]
        done, pending = await asyncio.wait([get, *waits], return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        return get.result() if get in done else None


HELP = """
Befehle während des Gesprächs (Eingabe + Enter):
  #  *  0-9       Taste(n) mit der aktuellen Methode senden, z.B.  #  oder  *1
  info | rfc | ton  Methode wechseln (aktuell: {method})
  rfc 5           einmal mit einer bestimmten Methode senden
  scan [methode]  # * 0 1 … 9 nacheinander probieren und nach jeder Taste fragen
  stat            Empfangs-Statistik
  q               auflegen
"""


async def run_scan(call: Call, reader: StdinReader, s: Session, method: str, start: int, stop: asyncio.Event) -> None:
    label = METHOD_LABEL[method]
    s.note(f"\nSuche mit {label}: Nach jeder Taste Enter = nichts passiert, j = Tür hat gesummt, q = Abbruch")
    for index in range(start, len(SCAN_ORDER)):
        digit = SCAN_ORDER[index]
        print(f"  [{index + 1}/{len(SCAN_ORDER)}] sende {digit} per {label} …", flush=True)
        for line in await call.send_dtmf(digit, method):
            s.note(f"     {line}")
        answer = await reader.readline(call.ended, stop)
        if answer is None:
            s.note(f"Gespräch beendet. Weitermachen mit neuem Anruf und dann:  scan {method} {index}")
            return
        answer = answer.strip().lower()
        if answer in ("j", "ja", "y", "yes"):
            s.note(f"*** TREFFER: Taste {digit} per {label} öffnet die Tür ***")
            return
        if answer == "q":
            return
    s.note(f"Mit {label} hat keine Taste geöffnet.")


async def console(call: Call, reader: StdinReader, s: Session, method: str, stop: asyncio.Event, on_unlock=None) -> None:
    print(HELP.format(method=METHOD_LABEL[method]), flush=True)
    if on_unlock:
        print("  unlock | u      Türöffner über den Steuerkanal senden", flush=True)
    while not call.ended.is_set() and not stop.is_set():
        line = await reader.readline(call.ended, stop)
        if line is None:
            break
        tokens = line.strip().split()
        if not tokens:
            continue
        cmd = tokens[0].lower()
        if cmd in ("q", "quit", "exit", "bye", "auflegen"):
            break
        if cmd in ("unlock", "u", "tür", "tuer") and on_unlock:
            await on_unlock()
            continue
        if cmd in ("?", "h", "help", "hilfe"):
            print(HELP.format(method=METHOD_LABEL[method]), flush=True)
        elif cmd == "stat":
            print(call.audio.stats() + "\n" + call.video.stats(), flush=True)
        elif cmd == "scan":
            scan_method = METHODS.get(tokens[1].lower(), method) if len(tokens) > 1 else method
            start = int(tokens[2]) if len(tokens) > 2 and tokens[2].isdigit() else 0
            await run_scan(call, reader, s, scan_method, start, stop)
        elif cmd in METHODS and len(tokens) == 1:
            method = METHODS[cmd]
            print(f"Methode: {METHOD_LABEL[method]}", flush=True)
        elif cmd in METHODS and set(tokens[1].upper()) <= DTMF_CHARS:
            for result in await call.send_dtmf(tokens[1], METHODS[cmd]):
                s.note(f"  {result}")
        elif set(tokens[0].upper()) <= DTMF_CHARS:
            for result in await call.send_dtmf(tokens[0], method):
                s.note(f"  {result}")
        else:
            print("Unbekannter Befehl, ? zeigt die Hilfe.", flush=True)


async def wait_any(*events: asyncio.Event, timeout: float | None = None) -> None:
    tasks = [asyncio.ensure_future(event.wait()) for event in events]
    try:
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()


async def media_check(call: Call, s: Session, delay: float = 3.0) -> None:
    await asyncio.sleep(delay)
    if call.state not in ("early", "confirmed"):
        return
    a, v = call.audio.packets_rx, call.video.packets_rx
    if a or v:
        s.note(f"   Medien kommen an: Audio {a} Pakete, Video {v} Pakete (nach {delay:g} s)")
    else:
        s.note(f"   ACHTUNG: nach {delay:g} s noch kein Audio/Video empfangen")


def watch_call(call: Call, s: Session) -> None:
    checked = {"done": False}

    def on_state(c: Call) -> None:
        if c.state in ("early", "confirmed") and not checked["done"]:
            checked["done"] = True
            asyncio.ensure_future(media_check(c, s))
        if c.state == "ended":
            s.note(f"   Gespräch beendet: {c.end_reason}")
        elif c.state in STATE_LABEL:
            s.note(f"   Status: {STATE_LABEL[c.state]}")
        if c.state in ("early", "confirmed") and c.remote_sdp is not None:
            s.note(f"   Medien der Gegenstelle: {c.remote_sdp.summary()}")

    call.on_state = on_state
    call.on_dtmf = lambda digit, how: s.note(f"   DTMF empfangen: {digit} ({how})")


async def open_local_stream(cfg: Config, ua: SipUA, s: Session, name: str) -> LocalStream | None:
    """Do the SWITCH offer like the app does before calling. Returns None if disabled or unavailable."""
    if not (cfg.local_video and cfg.monitor_host and cfg.home_id):
        return None
    stream = LocalStream(
        cfg.monitor_host,
        cfg.home_id,
        local_ip=ua.local_ip,
        video_port=cfg.video_port,
        audio_port=cfg.audio_port,
        control_port=cfg.control_port,
        send_port=cfg.send_port,
        monitor_control_port=cfg.monitor_control_port,
        monitor_video_port=cfg.monitor_video_port or None,
        multicast=cfg.multicast or None,
        video_path=s.dir / name,
    )
    try:
        await stream.open()
    except OSError as err:
        s.note(f"Lokales Video nicht möglich, Port belegt? ({err})")
        stream.close()
        return None
    answer = await stream.offer()
    if answer:
        s.note(f"   SWITCH: Monitor bietet lokales Video an ({', '.join(f'{k}={v}' for k, v in answer.params.items() if v)})")
    else:
        s.note("   SWITCH: keine Antwort auf das Angebot (Code 1)")
    return stream


async def start_local_stream(stream: LocalStream | None, call: Call, s: Session) -> None:
    if stream is None or call.state != "confirmed":
        return
    ok = await stream.start()
    s.note("   SWITCH: Stream gestartet (Code 4)" if ok else "   SWITCH: keine Bestätigung auf Start (Code 3)")
    await asyncio.sleep(3)
    n = stream.video.packets_rx
    s.note(f"   Lokales Video: {n} Pakete nach 3 s" if n else "   ACHTUNG: nach 3 s kein lokales Video")


def report_local(stream: LocalStream | None, s: Session) -> None:
    if stream is None:
        return
    s.note("        " + stream.stats())
    writer = stream.video.writer
    if writer and writer.bytes_written:
        names = {1: "P-Frame", 5: "Keyframe", 6: "SEI", 7: "SPS", 8: "PPS"}
        counts = ", ".join(f"{names.get(t, t)}×{n}" for t, n in sorted(writer.nal_counts.items()))
        s.note(f"Lokales Video: {writer.bytes_written} Bytes H.264 ({counts}) -> {writer.path.name if writer.path else '-'}")


# --------------------------------------------------------------------------- commands
async def cmd_options(cfg: Config, args, s: Session, stop: asyncio.Event) -> int:
    target = args.target or cfg.monitor_host
    if not target:
        s.note("Keine Monitor-Adresse: in probe.ini unter [monitor] host eintragen oder angeben.")
        return 2
    host, port = split_hostport(target, None)
    ports = [port] if port else list(dict.fromkeys([cfg.monitor_port, 5060, 5068]))
    ua = make_ua(cfg, s, with_server=False)
    await ua.start(target_host=host)
    s.note(f"Eigene Adresse: {ua.local_ip}:{ua.local_port}")
    answered = False
    for p in ports:
        try:
            resp = await ua.options(host, p)
        except SipError:
            s.note(f"{host}:{p}: keine Antwort")
            continue
        answered = True
        s.note(f"{host}:{p} antwortet: {resp.status} {resp.reason}")
        for name in ("Server", "User-Agent", "Allow", "Accept", "Supported", "Contact", "To"):
            value = ", ".join(resp.get_all(name))
            if value:
                s.note(f"   {name}: {value}")
    await ua.close(unregister=False)
    if answered:
        s.note("\n=> Der Monitor spricht im Heimnetz direkt SIP. Nächster Test:  call local")
    else:
        s.note("\n=> Keine direkte Antwort im Heimnetz. Dann geht es über die Cloud weiter (register).")
    return 0 if answered else 1


async def cmd_register(cfg: Config, args, s: Session, stop: asyncio.Event) -> int:
    ensure_password(cfg)
    ua = make_ua(cfg, s)
    await ua.start()
    s.note(f"Eigene Adresse: {ua.local_ip}:{ua.local_port}, Server: {ua.server_addr[0]}:{ua.server_addr[1]}")
    try:
        resp = await ua.register()
    except SipError as err:
        s.note(f"Keine Antwort vom Server: {err}")
        await ua.close(unregister=False)
        return 1
    report_registration(ua, resp, s)
    ok = ua.registered
    if ok and args.hold:
        s.note(f"Bleibe {args.hold} s angemeldet (Strg+C beendet) …")
        await wait_any(stop, timeout=args.hold)
    await ua.close()
    if ok:
        s.note("Wieder abgemeldet (nur dieses Tool; die App ist davon nicht betroffen).")
    return 0 if ok else 1


async def handle_incoming(call: Call, number: int, args, s: Session, reader: StdinReader | None, stop: asyncio.Event) -> None:
    s.note(f"\n*** Klingeln! Anruf #{number} von {call.remote_party} ***")
    s.note("   Angebot: " + (parse_sdp(call.offer).summary() if call.offer else "ohne SDP"))
    call.video_path = s.dir / f"klingeln{number}-video.h264"
    call.audio_path = s.dir / f"klingeln{number}-audio.wav"
    watch_call(call, s)
    if args.early_media:
        await call.early_media()
    if args.answer is not None:
        await wait_any(call.ended, stop, timeout=args.answer)
        if call.state in ("ringing", "early"):
            await call.answer()
        if call.state == "confirmed":
            method = METHODS[args.method]
            if args.dtmf:
                await asyncio.sleep(1)
                for line in await call.send_dtmf(args.dtmf, method):
                    s.note(f"  {line}")
                await wait_any(call.ended, stop, timeout=args.duration)
            elif reader:
                await console(call, reader, s, method, stop)
            else:
                await wait_any(call.ended, stop, timeout=args.duration)
            await call.hangup()
    await wait_any(call.ended, stop)
    if not call.ended.is_set():
        await call.hangup()
    report_media(call, s)


async def cmd_listen(cfg: Config, args, s: Session, stop: asyncio.Event) -> int:
    ensure_password(cfg)
    ua = make_ua(cfg, s)
    await ua.start()
    reader = StdinReader(asyncio.get_running_loop()) if sys.stdin.isatty() and args.answer is not None else None
    registered = asyncio.Event()
    counter = {"n": 0}
    tasks: list[asyncio.Task] = []

    def on_registration(ok: bool, text: str) -> None:
        if ok and not registered.is_set():
            report_registration(ua, ua.last_register_response, s)
            registered.set()
        elif not ok:
            s.note(f"Anmeldung fehlgeschlagen: {text}")

    def on_incoming(call: Call) -> None:
        counter["n"] += 1
        tasks.append(asyncio.ensure_future(handle_incoming(call, counter["n"], args, s, reader, stop)))

    ua.on_registration = on_registration
    ua.on_incoming_call = on_incoming
    ua.start_registration()
    await wait_any(registered, stop, timeout=40)
    if not registered.is_set():
        s.note("Anmeldung hat nicht geklappt, Details in sip.log.")
        await ua.close(unregister=False)
        return 1
    s.note(f"\nBereit. Jetzt an der Haustür klingeln. (Läuft {args.minutes:g} min, Strg+C beendet)")
    await wait_any(stop, timeout=args.minutes * 60)
    await ua.close()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    s.note(f"Anrufe empfangen: {counter['n']}")
    return 0


async def cmd_call(cfg: Config, args, s: Session, stop: asyncio.Event) -> int:
    target = args.target or cfg.home_id
    if not target:
        s.note("Kein Ziel: Rufnummer angeben oder home_id in probe.ini eintragen.")
        return 2
    if args.as_user:
        cfg.username = args.as_user
    if target == "local":
        target = f"sip:{cfg.home_id or cfg.monitor_code}@{cfg.monitor_host}:{cfg.monitor_port}"
    addr = None
    if args.direct:
        host, port = split_hostport(args.direct, cfg.monitor_port)
        addr = (host, port or 5060)
        if not target.startswith("sip:"):
            target = f"sip:{target}@{host}:{port}"
    if args.target == "local" or addr is not None:
        use_cloud = False
    else:
        use_cloud = not target.startswith("sip:") or (bool(cfg.server) and parse_uri(target).host == cfg.server)
    if use_cloud:
        if not (cfg.server and cfg.username):
            s.note("Für Anrufe über die Cloud fehlen in probe.ini [cloud] server/username.")
            return 2
        ensure_password(cfg)
    ua = make_ua(cfg, s, with_server=bool(use_cloud))
    target_host = None if use_cloud else (addr[0] if addr else parse_uri(target).host)
    await ua.start(target_host=target_host)
    s.note(f"Eigene Adresse: {ua.local_ip}:{ua.local_port}  ->  Ziel: {target} ({'über Cloud' if use_cloud else 'direkt im Heimnetz'})")
    if use_cloud:
        try:
            resp = await ua.register()
        except SipError as err:
            s.note(f"Keine Antwort vom Server: {err}")
            await ua.close(unregister=False)
            return 1
        report_registration(ua, resp, s)
        if not ua.registered:
            await ua.close(unregister=False)
            return 1
    if not use_cloud and addr is None:
        parsed = parse_uri(target)
        addr = (parsed.host, parsed.port or 5060)
    local = None if args.no_local else await open_local_stream(cfg, ua, s, "video-lokal.h264")
    call = ua.create_call(target, addr=addr, video_path=s.dir / "video.h264", audio_path=s.dir / "audio.wav")
    watch_call(call, s)
    dial = asyncio.ensure_future(call.dial(timeout=args.ring_timeout))
    await asyncio.wait([dial, asyncio.ensure_future(stop.wait())], return_when=asyncio.FIRST_COMPLETED)
    if not dial.done():
        await call.hangup()
    try:
        await dial
    except (SipError, asyncio.CancelledError) as err:
        s.note(f"Anruf nicht zustande gekommen: {err or 'abgebrochen'}")
        report_media(call, s)
        if local:
            local.close()
        await ua.close()
        return 1
    await start_local_stream(local, call, s)
    chost = cfg.control_host or cfg.server
    cport = cfg.control_port_tcp
    unlock_code = cfg.unlock_code
    if getattr(args, "unlock", False) and call.state == "confirmed":
        await asyncio.sleep(1)
        await send_unlock(cfg, s, chost, cport, unlock_code)
        await wait_any(call.ended, stop, timeout=args.duration)
    method = METHODS[args.method]
    if args.dtmf:
        await wait_any(call.ended, stop, timeout=args.dtmf_delay)
        if call.state == "confirmed":
            for line in await call.send_dtmf(args.dtmf, method):
                s.note(f"  {line}")
        await wait_any(call.ended, stop, timeout=args.duration)
    elif sys.stdin.isatty() and not getattr(args, "unlock", False):
        async def do_unlock() -> None:
            await send_unlock(cfg, s, chost, cport, unlock_code)
        await console(call, StdinReader(asyncio.get_running_loop()), s, method, stop, on_unlock=do_unlock)
    elif not getattr(args, "unlock", False):
        await wait_any(call.ended, stop, timeout=args.duration)
    await call.hangup()
    report_media(call, s)
    if local:
        report_local(local, s)
        local.close()
    await ua.close()
    return 0


async def send_unlock(cfg: Config, s: Session, host: str, port: int, _code: str = "") -> bool:
    """Open the cleartext control channel, log in and send the door unlock. Returns True on ack."""
    channel = ControlChannel(host, port, cfg.username, cfg.token, cfg.home_id)
    channel.on_message = lambda data: s.note(f"   <- {data[:6].hex()} {data[6:28].decode('ascii', 'replace')!r}")
    try:
        await channel.connect()
        await channel.login()
    except (ControlError, OSError, asyncio.TimeoutError) as err:
        s.note(f"   Steuerkanal: kein Login ({err})")
        await channel.close()
        return False
    s.note("   Steuerkanal: angemeldet, sende Türöffner (Setup 0x34#, dann 10 10 01 00 01 00)")
    try:
        ack = await channel.unlock()
    except ControlError as err:
        s.note(f"   Steuerkanal: {err}")
        await channel.close()
        return False
    await channel.close()
    if ack is not None:
        s.note(f"   Steuerkanal: Server bestätigt ({ack.hex()}) -> Tür sollte aufgehen")
        return True
    s.note("   Steuerkanal: keine Bestätigung auf den Öffner")
    return False


async def cmd_unlock(cfg: Config, args, s: Session, stop: asyncio.Event) -> int:
    host = args.host or cfg.control_host
    if not (host and cfg.username and cfg.home_id):
        s.note("Für unlock braucht es in probe.ini [cloud] server/username/home_id (und token).")
        return 2
    if not cfg.token:
        s.note("Hinweis: [cloud] token ist leer. Falls die Anmeldung scheitert, Token aus dem Mitschnitt eintragen.")
    s.note(f"Verbinde mit Steuerkanal {host}:{args.port or cfg.control_port_tcp} als {cfg.username} …")
    s.note("Hinweis: ohne aktiven Anruf nimmt der Monitor den Öffner meist nicht an. Besser: call --unlock")
    ok = await send_unlock(cfg, s, host, args.port or cfg.control_port_tcp)
    s.note("=> Hat die Tür aufgemacht?" if ok else "Kein Erfolg. Mit laufendem Anruf probieren: call --unlock")
    return 0 if ok else 1


# --------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Testwerkzeug für DT/2EASY-Sprechanlagen (Mathfel, App VDPConnect).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("\n\n", 1)[1],
    )
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG, help="INI-Datei (Standard: probe.ini)")
    parser.add_argument("-o", "--out", type=Path, default=None, help="Ordner für Mitschnitte (Standard: captures/)")
    parser.add_argument("-v", "--verbose", action="store_true", help="komplette SIP-Nachrichten anzeigen")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("options", help="Monitor im Heimnetz direkt per SIP fragen")
    p.add_argument("target", nargs="?", help="IP[:Port], Standard aus probe.ini")

    p = sub.add_parser("register", help="mit dem App-Konto anmelden und wieder abmelden")
    p.add_argument("--hold", type=int, default=0, help="so viele Sekunden angemeldet bleiben")

    def call_options(p: argparse.ArgumentParser, duration: int) -> None:
        p.add_argument("--dtmf", help="Taste(n) automatisch senden, z.B. '#'")
        p.add_argument("--method", choices=sorted(METHODS), default="rfc", help="DTMF-Methode (Standard: rfc)")
        p.add_argument("--sdp", choices=("local", "public"), help="Adresse im SDP: Heimnetz-IP oder öffentliche IP")
        p.add_argument("--duration", type=float, default=duration, help="Sekunden im Gespräch ohne Konsole")

    p = sub.add_parser("listen", help="angemeldet bleiben und Klingeln mitschneiden")
    p.add_argument("--minutes", type=float, default=10, help="Laufzeit in Minuten (Standard 10)")
    p.add_argument("--early-media", action="store_true", help="Vorschau-Video vor dem Annehmen anfordern (183)")
    p.add_argument("--answer", type=float, metavar="SEK", help="nach SEK Sekunden annehmen (sonst nur zuhören)")
    call_options(p, 20)

    p = sub.add_parser("unlock", help="Türöffner-Befehl über den Steuerkanal senden (eigenes Konto)")
    p.add_argument("--host", help="Steuerkanal-Host (Standard: [control] host oder Cloud-Server)")
    p.add_argument("--port", type=int, help="Steuerkanal-Port (Standard 8850)")

    p = sub.add_parser("call", help="Monitor anrufen, Video ansehen, Türöffner-Taste suchen")
    p.add_argument("target", nargs="?", help="Rufnummer/Benutzer, 'local' oder sip:URI (Standard: home_id)")
    p.add_argument("--direct", metavar="IP:PORT", help="direkt an diese Adresse schicken statt über die Cloud")
    p.add_argument("--as", dest="as_user", metavar="USER", help="mit diesem Benutzernamen anrufen (From)")
    p.add_argument("--no-local", action="store_true", help="ohne lokales Video (SWITCH-Protokoll)")
    p.add_argument("--unlock", action="store_true", help="nach dem Verbinden einmal den Türöffner senden")
    p.add_argument("--ring-timeout", type=float, default=45, help="so lange auf Annahme warten (Standard 45 s)")
    p.add_argument("--dtmf-delay", type=float, default=2, help="Wartezeit vor --dtmf (Standard 2 s)")
    call_options(p, 30)
    return parser


async def run(cfg: Config, args) -> int:
    if getattr(args, "sdp", None):
        cfg.sdp_address = args.sdp
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    s = Session(args.cmd, args.out, args.verbose)
    command = {"options": cmd_options, "register": cmd_register, "listen": cmd_listen, "call": cmd_call, "unlock": cmd_unlock}[args.cmd]
    try:
        return await command(cfg, args, s, stop)
    finally:
        s.close()


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config(args.config)
    if args.cmd in ("register", "listen") and not (cfg.server and cfg.username):
        sys.exit("In probe.ini fehlen [cloud] server/username (Vorlage: probe.example.ini).")
    try:
        code = asyncio.run(run(cfg, args))
    except KeyboardInterrupt:
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
