#!/usr/bin/env python3
"""Scan the intercom monitor for open local services (run on a machine in the same LAN).

    python3 tools/scan_monitor.py 192.168.1.126

Checks a broad set of TCP ports, grabs an HTTP title/banner where it can, and
probes a few UDP services (SIP, the SWITCH control port). Read-only: it only
opens connections and reads banners, it changes nothing on the device.
"""

from __future__ import annotations

import socket
import sys
from concurrent.futures import ThreadPoolExecutor

TCP_PORTS = [
    21, 22, 23, 25, 53, 80, 81, 88, 443, 515, 554, 631, 843, 873, 1883, 2020, 2049,
    3000, 3702, 5000, 5060, 5069, 5080, 5357, 6000, 6060, 7000, 7080, 8000, 8008,
    8080, 8081, 8089, 8181, 8200, 8443, 8554, 8600, 8888, 8899, 9000, 9001, 9080,
    9090, 9100, 9999, 10000, 10080, 20000, 23456, 34567, 37777, 49152, 50000, 55000,
]
UDP_PORTS = [5060, 5069, 25007, 3702]


def grab_http(host: str, port: int) -> str:
    scheme = "https" if port in (443, 8443) else "http"
    try:
        s = socket.socket()
        s.settimeout(2.0)
        s.connect((host, port))
        if port in (443, 8443):
            import ssl
            ctx = ssl._create_unverified_context()
            s = ctx.wrap_socket(s, server_hostname=host)
        s.sendall(f"GET / HTTP/1.0\r\nHost: {host}\r\nUser-Agent: scan\r\n\r\n".encode())
        data = b""
        while len(data) < 2048:
            chunk = s.recv(2048)
            if not chunk:
                break
            data += chunk
        s.close()
        text = data.decode("latin-1", "replace")
        status = text.split("\r\n", 1)[0]
        server = next((l.split(":", 1)[1].strip() for l in text.split("\r\n") if l.lower().startswith("server:")), "")
        title = ""
        low = text.lower()
        if "<title>" in low:
            i = low.index("<title>") + 7
            title = text[i:low.index("</title>", i)].strip()[:80]
        return f"{scheme}: {status}" + (f" | Server: {server}" if server else "") + (f" | Title: {title}" if title else "")
    except Exception as err:  # noqa: BLE001
        return f"{scheme}: (verbunden, aber keine HTTP-Antwort: {type(err).__name__})"


def check_tcp(host: str, port: int) -> tuple[int, str] | None:
    s = socket.socket()
    s.settimeout(1.2)
    try:
        s.connect((host, port))
    except Exception:  # noqa: BLE001
        return None
    finally:
        s.close()
    banner = ""
    if port in (80, 81, 443, 8000, 8008, 8080, 8081, 8443, 8888, 9080, 9090, 10000):
        banner = grab_http(host, port)
    else:
        try:
            s2 = socket.socket()
            s2.settimeout(1.5)
            s2.connect((host, port))
            s2.settimeout(1.5)
            data = s2.recv(128)
            s2.close()
            if data:
                banner = "Banner: " + data[:60].decode("latin-1", "replace").strip()
        except Exception:  # noqa: BLE001
            pass
    return port, banner


def check_udp_sip(host: str, port: int) -> str | None:
    msg = (
        f"OPTIONS sip:{host}:{port} SIP/2.0\r\nVia: SIP/2.0/UDP scan;branch=z9hG4bKx\r\n"
        f"Max-Forwards: 70\r\nFrom: <sip:s@scan>;tag=1\r\nTo: <sip:{host}:{port}>\r\n"
        f"Call-ID: scan\r\nCSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n"
    ).encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2.0)
    try:
        s.sendto(msg, (host, port))
        data, _ = s.recvfrom(2048)
        return data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    except Exception:  # noqa: BLE001
        return None
    finally:
        s.close()


def main() -> None:
    host = sys.argv[1] if len(sys.argv) > 1 else "192.168.1.126"
    print(f"Scanne {host} … (nur lesen, nichts wird verändert)\n")
    found = []
    with ThreadPoolExecutor(max_workers=40) as pool:
        for res in pool.map(lambda p: check_tcp(host, p), TCP_PORTS):
            if res:
                found.append(res)
    if found:
        print("Offene TCP-Ports:")
        for port, banner in sorted(found):
            print(f"  {port:5}  {banner}")
    else:
        print("Keine offenen TCP-Ports aus der Liste gefunden.")
    print("\nUDP:")
    for p in UDP_PORTS:
        if p in (5060, 5069):
            r = check_udp_sip(host, p)
            print(f"  {p:5}  SIP: {r}" if r else f"  {p:5}  (keine SIP-Antwort)")
    print("\nFertig. Schick mir die Ausgabe.")


if __name__ == "__main__":
    main()
