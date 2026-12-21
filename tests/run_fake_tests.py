#!/usr/bin/env python3
"""End-to-end tests of the SIP stack and the probe CLI against tests/fake_cloud.py.

Run:  python3 tests/run_fake_tests.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "vdpconnect"))
sys.path.insert(0, str(ROOT / "tests"))

from fake_cloud import FakeCloud, FakeControlServer, FakeSwitchMonitor  # noqa: E402
from vdpsip import Account, SipError, SipUA  # noqa: E402
from vdpsip.control import UNLOCK_FRAME, ControlChannel, build_command, build_login  # noqa: E402
from vdpsip.local_stream import LocalStream, build_message, offer_body, parse_message  # noqa: E402
from vdpsip.message import parse_name_addr  # noqa: E402

USER, PASSWORD = "6e000002d7ff", "geheim-123"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  -- ' + detail) if detail and not ok else ''}", flush=True)


async def make_ua(cloud: FakeCloud, password: str = PASSWORD) -> SipUA:
    ua = SipUA(Account(USER, password, "127.0.0.1", cloud.port, expires=120))
    await ua.start()
    return ua


async def test_register_nat(cloud: FakeCloud) -> None:
    cloud.nat_ip = "203.0.113.7"
    ua = await make_ua(cloud)
    resp = await ua.register()
    check("register: 401 challenge answered, 200 OK", ua.registered, f"{resp.status}")
    check("register: NAT address taken from Via received/rport", ua.contact_host == "203.0.113.7", ua.contact_host)
    last = cloud.register_requests[-1]
    contacts = [parse_name_addr(c) for c in last.get_all("Contact")]
    check(
        "register: old contact removed, new one added in one REGISTER",
        len(contacts) == 2 and contacts[0].params.get("expires") == "0" and "203.0.113.7" in contacts[1].uri,
        str(last.get_all("Contact")),
    )
    check("register: granted expiry read from our Contact", ua.granted_expires == 60, str(ua.granted_expires))
    ua.sdp_address = "public"
    check("sdp: public address used when sdp_address=public", ua.media_ip == "203.0.113.7", ua.media_ip)
    ua.sdp_address = "local"
    await ua.close()
    check("close: own binding removed (other bindings untouched)", not any("203.0.113.7" in u for u in cloud.bindings), str(cloud.bindings))
    unreg = cloud.register_requests[-1]
    check("close: never sends 'Contact: *'", all("*" not in c for c in unreg.get_all("Contact")))
    cloud.nat_ip = None


async def test_wrong_password(cloud: FakeCloud) -> None:
    ua = await make_ua(cloud, "falsch")
    resp = await ua.register()
    check("wrong password: not registered, stops after one retry", not ua.registered and resp.status == 401, f"{resp.status}")
    await ua.close()


async def test_outgoing_call(cloud: FakeCloud, tmp: Path) -> None:
    ua = await make_ua(cloud)
    await ua.register()
    states: list[str] = []
    call = ua.create_call("64000002d7ff", video_path=tmp / "out.h264", audio_path=tmp / "out.wav")
    call.on_state = lambda c: states.append(c.state)
    await call.dial(timeout=10)
    check("call: 407 proxy auth answered and call connected", call.state == "confirmed", call.state)
    check("call: early media (183) seen before answer", "early" in states, str(states))
    check("call: route set from Record-Route", call.route_set and "127.0.0.1" in call.route_set[0], str(call.route_set))
    await asyncio.sleep(0.6)
    writer = call.video.writer
    nal = writer.nal_counts if writer else {}
    check("call: H.264 depacketized (SPS, PPS, IDR via FU-A, P-frames)", all(nal.get(t) for t in (7, 8, 5, 1)), str(nal))
    res_info = await call.send_dtmf("#", "info")
    await call.send_dtmf("5", "rfc2833")
    await call.send_dtmf("9", "inband")
    await asyncio.sleep(0.3)
    check("dtmf: SIP INFO delivered and answered 200", cloud.info_digits == ["#"] and "200" in res_info[0], f"{cloud.info_digits} {res_info}")
    check("dtmf: RFC 4733 event delivered", cloud.rfc_digits == ["5"], str(cloud.rfc_digits))
    check("dtmf: in-band tone detected by Goertzel", "9" in cloud.tone_digits, str(cloud.tone_digits))
    await call.hangup()
    check("call: BYE sent, call ended", call.state == "ended" and call.ended.is_set(), call.end_reason)
    wav = tmp / "out.wav"
    check("call: audio written as G.711 WAV", wav.exists() and wav.stat().st_size > 58 + 160, str(wav.stat().st_size if wav.exists() else 0))
    await ua.close()


async def test_call_not_found(cloud: FakeCloud) -> None:
    ua = await make_ua(cloud)
    await ua.register()
    call = ua.create_call("nobody")
    try:
        await call.dial(timeout=5)
        check("call to unknown user raises SipError(404)", False, "no error")
    except SipError as err:
        check("call to unknown user raises SipError(404)", "404" in str(err), str(err))
    await ua.close()


async def test_cancel_outgoing(cloud: FakeCloud) -> None:
    cloud.no_answer = True
    ua = await make_ua(cloud)
    await ua.register()
    call = ua.create_call("64000002d7ff")
    dial = asyncio.ensure_future(call.dial(timeout=10))
    await asyncio.sleep(0.5)
    await call.hangup()
    try:
        await asyncio.wait_for(dial, 5)
        ok = False
    except SipError:
        ok = True
    check("call: hangup while ringing sends CANCEL, dial ends", ok and call.state == "ended", call.end_reason)
    await asyncio.sleep(0.2)
    check("call: 487 after CANCEL acknowledged", any(line.startswith("<< ACK") for line in cloud.log[-3:]), str(cloud.log[-6:]))
    cloud.no_answer = False
    await ua.close()


async def test_incoming(cloud: FakeCloud, tmp: Path) -> None:
    ua = await make_ua(cloud)
    await ua.register()
    calls = []

    def on_incoming(call):
        calls.append(call)
        call.video_path = tmp / "ring.h264"

        async def handle():
            await call.early_media()
            await asyncio.sleep(0.3)
            await call.answer()

        asyncio.ensure_future(handle())

    ua.on_incoming_call = on_incoming
    statuses = await cloud.ring(bye_after=0.8)
    check("ring: 100, 180, 183 (early media), 200 sent", statuses[:4] == [100, 180, 183, 200], str(statuses))
    check("ring: BYE from monitor answered 200", statuses[-1] == 200 and len(statuses) >= 5, str(statuses))
    call = calls[0] if calls else None
    check("ring: call ended by remote BYE", bool(call) and call.ended.is_set() and "BYE" in call.end_reason, call.end_reason if call else "")
    check("ring: caller name parsed", bool(call) and "DT-DS1" in call.remote_party, call.remote_party if call else "")
    nal = call.video.writer.nal_counts if call and call.video.writer else {}
    check("ring: video received and written", (tmp / "ring.h264").exists() and nal.get(5), str(nal))

    calls.clear()
    ua.on_incoming_call = lambda c: calls.append(c)
    statuses = await cloud.ring(cancel_after=0.4)
    check("ring+cancel: 487 sent after CANCEL", 487 in statuses, str(statuses))
    check("ring+cancel: call ended with CANCEL reason", bool(calls) and "CANCEL" in calls[0].end_reason, calls[0].end_reason if calls else "")
    await ua.close()


def test_control_format() -> None:
    login = build_login("6e000002d7ff", "57164", "64000002d7ff")
    expected = bytes.fromhex("021001003665303030303032643766660000000000000000000000000000000000000000"
                             "353731363400000000000000000000003634303030303032643766660000000000000000000000000000000000000000")
    check("control: login bytes match the captured app login", login == expected and len(login) == 84, login.hex())
    check("control: setup command matches captured bytes", build_command(0x02, b"0x34#") == bytes.fromhex("1010010002003078333423"))
    check("control: unlock frame matches the two-press capture", UNLOCK_FRAME == bytes.fromhex("101001000100"), UNLOCK_FRAME.hex())


async def test_control_unlock() -> None:
    srv = FakeControlServer("6e000002d7ff", "57164", "64000002d7ff")
    await srv.start()
    ch = ControlChannel("127.0.0.1", srv.port, "6e000002d7ff", "57164", "64000002d7ff")
    await ch.connect()
    await ch.login()
    check("control: login accepted by server", srv.logins == 1)
    ack = await ch.unlock()
    check("control: setup+unlock delivered, unlock acked", srv.commands == ["setup", "unlock"] and srv.unlocks == 1 and ack is not None and ack[0] == 0x11, f"{srv.commands} {ack}")
    await ch.close()
    srv.close()


def test_switch_format() -> None:
    offer = build_message("6400000abcde", 1, offer_body(28080, 29080))
    expected = (b"SWITCH\x88\x88" + b"6400000abcde".ljust(20, b"\0") + b"\x01\x00\x00\x1e"
                + b"vi-u:\0vp:28080\0ai-u:\0ap:29080\0")
    check("switch: offer bytes match the VDPConnect layout (62 bytes)", offer == expected and len(offer) == 62, offer.hex())
    start = build_message("6400000abcde", 3)
    check("switch: start message is 32 bytes with code 3", len(start) == 32 and start[0x1C:] == b"\x03\0\0\0", start.hex())
    msg = parse_message(offer)
    check("switch: parser reads code, home id and ports", msg.code == 1 and msg.home_id == "6400000abcde" and msg.params["vp"] == "28080", str(msg))


async def test_local_stream(tmp: Path) -> None:
    monitor = FakeSwitchMonitor("6400000abcde", reply_port=35107)
    await monitor.start()
    stream = LocalStream("127.0.0.1", "6400000abcde", local_ip="127.0.0.1", video_port=38180, control_port=35107,
                         send_port=35108, monitor_control_port=monitor.port, multicast=None, video_path=tmp / "lokal.h264")
    await stream.open()
    answer = await stream.offer()
    check("switch: offer answered with code 2 and ports", answer is not None and answer.params.get("vp") == "38180", str(answer))
    stream.monitor_ip, stream.video_port = "127.0.0.1", 38180
    ok = await stream.start()
    await asyncio.sleep(0.8)
    nal = stream.video.writer.nal_counts
    check("switch: start answered with code 4", ok, str(monitor.codes))
    check("switch: H.264 received on the local video port", all(nal.get(t) for t in (7, 8, 5, 1)), str(nal))
    stream.close()
    monitor.close()


async def run_cli(args: list[str], ini: Path, out: Path) -> tuple[int, str]:
    env = dict(os.environ, VDP_PASSWORD=PASSWORD)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "tools" / "vdp_probe.py"), "-c", str(ini), "-o", str(out), *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
    )
    output, _ = await asyncio.wait_for(proc.communicate(), 60)
    return proc.returncode, output.decode()


async def test_cli(cloud: FakeCloud, tmp: Path) -> None:
    ini = tmp / "probe.ini"
    ini.write_text(
        f"[cloud]\nserver = 127.0.0.1\nport = {cloud.port}\nusername = {USER}\npassword =\n\n"
        f"[monitor]\nhost = 127.0.0.1\nsip_port = {cloud.port}\nhome_id = 64000002d7ff\nmonitor_code = 1000\n",
        encoding="utf-8",
    )
    out = tmp / "captures"
    code, text = await run_cli(["options"], ini, out)
    check("cli options: monitor answers", code == 0 and "FakeMonitor" in text, text[-400:])
    code, text = await run_cli(["register"], ini, out)
    check("cli register: OK and lists bindings", code == 0 and "Anmeldung OK" in text and "100.64.1.2" in text, text[-600:])
    code, text = await run_cli(["call", "--dtmf", "#", "--method", "info", "--duration", "1"], ini, out)
    check("cli call: connects, sends INFO #, writes video", code == 0 and "verbunden" in text and "Keyframe" in text, text[-900:])

    code, text = await run_cli(["call", "local", "--no-local", "--dtmf", "5", "--duration", "1"], ini, out)
    check("cli call local: direct call, media check, RFC 4733 default", code == 0 and "direkt im Heimnetz" in text
          and "Medien kommen an" in text and "RFC 4733" in text, text[-900:])

    monitor = FakeSwitchMonitor("64000002d7ff", reply_port=35207)
    await monitor.start()
    ini2 = tmp / "probe-local.ini"
    ini2.write_text(ini.read_text() + f"\n[local]\nenabled = yes\nvideo_port = 38280\ncontrol_port = 35207\n"
                    f"send_port = 35208\nmonitor_control_port = {monitor.port}\nmonitor_video_port = {monitor.video_port}\nmulticast =\n", encoding="utf-8")
    code, text = await run_cli(["call", "local", "--dtmf", "5", "--duration", "1"], ini2, out)
    check("cli call local: SWITCH offer/start and local video received", code == 0 and "Stream gestartet" in text
          and "Lokales Video:" in text and "Keyframe" in text.split("Lokales Video:")[-1], text[-1200:])
    check("cli call local: keep-alives sent to the monitor video port", monitor.keepalives > 0, str(monitor.keepalives))
    monitor.close()

    cloud.client_addr = None
    task = asyncio.ensure_future(run_cli(["listen", "--minutes", "0.12", "--early-media", "--answer", "0.3", "--duration", "1"], ini, out))
    for _ in range(100):
        await asyncio.sleep(0.1)
        if cloud.client_addr:
            break
    await asyncio.sleep(0.3)
    statuses = await cloud.ring(bye_after=0.6)
    code, text = await task
    check("cli listen: ring answered with early media", statuses[:4] == [100, 180, 183, 200], str(statuses))
    check("cli listen: reports ring and video", code == 0 and "Klingeln!" in text and "Keyframe" in text, text[-900:])
    control = FakeControlServer(USER, "57164", "64000002d7ff")
    await control.start()
    ini3 = tmp / "probe-control.ini"
    ini3.write_text(ini.read_text().replace("password =", "password =\ntoken = 57164")
                    + f"\n[control]\nhost = 127.0.0.1\nport = {control.port}\nunlock_code = 0x34#\n", encoding="utf-8")
    code, text = await run_cli(["unlock"], ini3, out)
    check("cli unlock: login + unlock + server ack", code == 0 and "Türöffner" in text
          and control.unlocks == 1, text[-700:])
    control.commands.clear()
    control.unlocks = 0
    code, text = await run_cli(["call", "local", "--no-local", "--unlock", "--duration", "1"], ini3, out)
    check("cli call --unlock: real unlock sent during the active call", code == 0 and "Tür sollte aufgehen" in text
          and control.unlocks == 1 and "unlock" in control.commands, text[-700:])
    control.close()

    files = sorted(p.name for p in out.rglob("*") if p.is_file())
    check("cli: capture files written", any(f.endswith("video.h264") for f in files) and "sip.log" in files, str(files))
    logs = "".join(p.read_text() for p in out.rglob("sip.log"))
    check("cli: password and digest response never logged", PASSWORD not in logs and 'response="***"' in logs)


async def main() -> int:
    cloud = FakeCloud(USER, PASSWORD)
    await cloud.start()
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        test_control_format()
        await asyncio.wait_for(test_control_unlock(), 20)
        test_switch_format()
        await asyncio.wait_for(test_local_stream(tmp), 30)
        for test in (test_register_nat, test_wrong_password, test_outgoing_call, test_call_not_found,
                     test_cancel_outgoing, test_incoming, test_cli):
            try:
                if test in (test_outgoing_call, test_incoming, test_cli):
                    await asyncio.wait_for(test(cloud, tmp), 90)
                else:
                    await asyncio.wait_for(test(cloud), 60)
            except Exception:  # noqa: BLE001
                check(test.__name__, False, traceback.format_exc())
    cloud.close()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
