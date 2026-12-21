#!/usr/bin/env python3
"""Minimal Telnet client for your own LAN devices (macOS ships no telnet).

Two modes:

  Interactive (type/read as usual):
      python3 tools/telnet_monitor.py 192.168.1.126

  One-shot (log in, run ONE command, print its output, exit) -- robust,
  nothing stays connected that could drop mid-session:
      python3 tools/telnet_monitor.py --cmd "cat /mnt/nand1-2/temp/uart.log"

Login defaults to root / anyka (override with --user / --pass or the
TELNET_USER / TELNET_PASS env vars). Passwords go straight to the device
over your LAN; busybox does not echo them back, so they never appear here.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240

# Captured door frames for this intercom (STX len type payload cksum ETX).
UART_DEV = "/dev/ttySAK2"
FRAME_ENGAGE = bytes([0x02, 0x07, 0x02, 0x07, 0x00, 0x84, 0x34, 0x86, 0x3e, 0x85, 0x03])
FRAME_UNLOCK = bytes([0x02, 0x07, 0x02, 0x07, 0x00, 0x84, 0x34, 0x81, 0x39, 0x7b, 0x03])


def _printf_octal(data: bytes) -> str:
    """busybox printf argument that emits exactly these bytes (POSIX \\ooo)."""
    return "".join("\\%03o" % b for b in data)


def build_open_command(dev: str = UART_DEV) -> str:
    """Shell one-liner: engage the door station, then send unlock twice."""
    eng = _printf_octal(FRAME_ENGAGE)
    unl = _printf_octal(FRAME_UNLOCK)
    return (
        f"printf '{eng}' > {dev}; sleep 2; "
        f"printf '{unl}' > {dev}; sleep 1; "
        f"printf '{unl}' > {dev}; echo DOOR_TRIGGERED"
    )


def _filter_iac(sock: socket.socket, data: bytes, buf: bytes) -> tuple[bytes, bytes]:
    """Strip/answer Telnet option bytes; return (clean_text, leftover_buf)."""
    out = bytearray()
    i = 0
    data = buf + data
    buf = b""
    while i < len(data):
        b = data[i]
        if b == IAC:
            if i + 1 >= len(data):
                buf = data[i:]
                break
            cmd = data[i + 1]
            if cmd in (DO, DONT, WILL, WONT):
                if i + 2 >= len(data):
                    buf = data[i:]
                    break
                opt = data[i + 2]
                resp = WONT if cmd == DO else DONT if cmd == WILL else None
                if resp is not None:
                    try:
                        sock.sendall(bytes([IAC, resp, opt]))
                    except OSError:
                        pass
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
    return bytes(out), buf


def _keepalive(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, val in (("TCP_KEEPIDLE", 15), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 4)):
            opt = getattr(socket, name, None)
            if opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, opt, val)
    except OSError:
        pass


def run_once(host: str, port: int, user: str, password: str,
             command: str, settle: float, timeout: float) -> int:
    """Log in, send one command, print what the device returns, then exit."""
    try:
        sock = socket.create_connection((host, port), timeout=8)
    except OSError as err:
        print(f"Keine Verbindung: {err}", file=sys.stderr)
        return 1
    _keepalive(sock)
    sock.settimeout(0.5)
    buf = b""
    acc = ""          # everything the device has sent (filtered)
    sent_user = sent_pass = sent_cmd = False
    out_start = 0
    start = last = time.time()

    while True:
        now = time.time()
        if now - start > timeout:
            break
        try:
            data = sock.recv(4096)
            if data == b"":
                break
        except socket.timeout:
            data = b""
        except OSError:
            break
        if data:
            text, buf = _filter_iac(sock, data, buf)
            acc += text.decode("latin-1", "replace")
            last = time.time()
        idle = time.time() - last
        low = acc.lower()

        if not sent_user:
            if ("login:" in low or "username:" in low) and idle > 0.3:
                sock.sendall(user.encode("latin-1", "replace") + b"\r\n")
                sent_user = True
                time.sleep(0.2)
            continue
        if not sent_pass and "assword" in low and idle > 0.3:
            sock.sendall(password.encode("latin-1", "replace") + b"\r\n")
            sent_pass = True
            time.sleep(0.2)
            continue
        if not sent_cmd:
            tail = acc.rstrip()
            prompt_ready = tail.endswith("#") or tail.endswith("$")
            # wait until the prompt line is stable before firing
            if prompt_ready and idle > 0.5:
                sock.sendall(command.encode("latin-1", "replace") + b"\r\n")
                sent_cmd = True
                out_start = len(acc)
                last = time.time()
            continue
        # command fired: finish once output goes quiet
        if idle > settle:
            break

    try:
        sock.sendall(b"exit\r\n")
        time.sleep(0.1)
    except OSError:
        pass
    sock.close()

    body = acc[out_start:] if sent_cmd else acc
    # drop the echoed command line and the trailing prompt for cleaner output
    lines = body.splitlines()
    if lines and command.strip() and command.strip() in lines[0]:
        lines = lines[1:]
    sys.stdout.write("\n".join(lines).rstrip() + "\n")
    if not sent_cmd:
        print("[Hinweis: Login/Prompt nicht erkannt - Rohausgabe oben]", file=sys.stderr)
        return 2
    return 0


def interactive(host: str, port: int) -> int:
    print(f"Verbinde mit {host}:{port} … (Strg-C beendet)\n")
    try:
        sock = socket.create_connection((host, port), timeout=8)
    except OSError as err:
        print(f"Keine Verbindung: {err}", file=sys.stderr)
        return 1
    _keepalive(sock)

    def reader() -> None:
        buf = b""
        while True:
            try:
                data = sock.recv(4096)
            except OSError:
                break
            if not data:
                print("\n[Verbindung geschlossen]", flush=True)
                break
            text, buf = _filter_iac(sock, data, buf)
            sys.stdout.write(text.decode("latin-1", "replace"))
            sys.stdout.flush()

    threading.Thread(target=reader, daemon=True).start()
    try:
        for line in sys.stdin:
            sock.sendall(line.rstrip("\n").encode("latin-1", "replace") + b"\r\n")
    except (KeyboardInterrupt, BrokenPipeError, OSError):
        pass
    finally:
        sock.close()
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Telnet to a LAN device (interactive or one-shot).")
    ap.add_argument("host", nargs="?", default="192.168.1.126")
    ap.add_argument("port", nargs="?", type=int, default=23)
    ap.add_argument("--cmd", help="Run this one command, print its output, then exit.")
    ap.add_argument("--open", action="store_true",
                    help="Trigger the door opener (engage + unlock) via printf, no files needed.")
    ap.add_argument("--user", default=os.environ.get("TELNET_USER", "root"))
    ap.add_argument("--pass", dest="password", default=os.environ.get("TELNET_PASS", ""))
    ap.add_argument("--settle", type=float, default=2.5,
                    help="Seconds of quiet after output before finishing (one-shot).")
    ap.add_argument("--timeout", type=float, default=30.0,
                    help="Overall seconds before giving up (one-shot).")
    args = ap.parse_args()

    command = build_open_command() if args.open else args.cmd
    if command is not None:
        # The opener has ~3s of internal sleeps; keep the link open well past
        # them so the shell is never hung up mid-sequence.
        settle = max(args.settle, 6.0) if args.open else args.settle
        timeout = max(args.timeout, 25.0) if args.open else args.timeout
        sys.exit(run_once(args.host, args.port, args.user, args.password,
                          command, settle, timeout))
    sys.exit(interactive(args.host, args.port))


if __name__ == "__main__":
    main()
