#!/usr/bin/env python3
"""Show SIP messages, SWITCH messages and RTP flows from a pcap/pcapng file.

Works with captures from tcpdump on macOS (also iPhone captures via rvictl/rvi0).
Digest responses are masked. With --h264 PORT the H.264 RTP sent to that UDP port is
written to an Annex-B file that VLC or ffmpeg can play.

    python3 tools/analyze_capture.py captures/app.pcap
    python3 tools/analyze_capture.py captures/app.pcap --h264 28080 -o tuer.h264
"""

from __future__ import annotations

import argparse
import collections
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "vdpconnect"))

from vdpsip.local_stream import parse_message  # noqa: E402
from vdpsip.rtp import H264Writer  # noqa: E402


def packets(path: Path):
    data = path.read_bytes()
    if data[:4] == b"\x0a\x0d\x0d\x0a":  # pcapng
        pos, linktypes, end = 0, [], "<"
        while pos + 12 <= len(data):
            btype, blen = struct.unpack(end + "II", data[pos : pos + 8])
            if btype == 0x0A0D0D0A:
                end = "<" if data[pos + 8 : pos + 12] == b"\x4d\x3c\x2b\x1a" else ">"
                btype, blen = struct.unpack(end + "II", data[pos : pos + 8])
                linktypes = []
            if blen < 12:
                break
            body = data[pos + 8 : pos + blen - 4]
            if btype == 1:
                linktypes.append(struct.unpack(end + "H", body[:2])[0])
            elif btype == 6:
                iface, high, low, caplen, _ = struct.unpack(end + "IIIII", body[:20])
                yield ((high << 32) | low) / 1e6, linktypes[iface] if iface < len(linktypes) else None, body[20 : 20 + caplen]
            pos += blen
    else:  # classic pcap
        end = "<" if data[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
        linktype = struct.unpack(end + "I", data[20:24])[0]
        pos = 24
        while pos + 16 <= len(data):
            sec, usec, incl, _ = struct.unpack(end + "IIII", data[pos : pos + 16])
            yield sec + usec / 1e6, linktype, data[pos + 16 : pos + 16 + incl]
            pos += 16 + incl


def ip_offset(linktype, pkt: bytes):
    if linktype in (101, 12, 14, 228):
        return 0
    if linktype == 1:
        return 14
    if linktype in (0, 108):
        return 4
    if linktype in (149, 258) and len(pkt) >= 8:  # Apple PKTAP
        hdr_len, inner = struct.unpack("<II", pkt[:8])
        return hdr_len + (14 if inner == 1 else 4 if inner in (0, 108) else 0)
    return None


def udp_packets(path: Path):
    for ts, linktype, pkt in packets(path):
        off = ip_offset(linktype, pkt)
        if off is None or off + 20 > len(pkt) or pkt[off] >> 4 != 4 or pkt[off + 9] != 17:
            continue
        ihl = (pkt[off] & 15) * 4
        src = ".".join(map(str, pkt[off + 12 : off + 16]))
        dst = ".".join(map(str, pkt[off + 16 : off + 20]))
        u = off + ihl
        sport, dport, ulen = struct.unpack(">HHH", pkt[u : u + 6])
        yield ts, (src, sport), (dst, dport), pkt[u + 8 : u + ulen]


def rtp_payload(pl: bytes) -> bytes:
    off = 12 + 4 * (pl[0] & 15)
    if pl[0] & 0x10 and len(pl) >= off + 4:
        off += 4 + 4 * int.from_bytes(pl[off + 2 : off + 4], "big")
    end = len(pl) - (pl[-1] if pl[0] & 0x20 else 0)
    return pl[off:end]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--h264", type=int, metavar="PORT", help="H.264-RTP an diesen Port als Datei speichern")
    parser.add_argument("-o", "--output", type=Path, default=Path("video.h264"))
    parser.add_argument("--full", action="store_true", help="SIP-Nachrichten komplett ausgeben")
    args = parser.parse_args()

    t0 = None
    flows: collections.Counter = collections.Counter()
    writer = H264Writer(args.output) if args.h264 else None
    for ts, src, dst, pl in udp_packets(args.capture):
        t0 = t0 or ts
        t = ts - t0
        where = f"{src[0]}:{src[1]} -> {dst[0]}:{dst[1]}"
        if re.match(rb"^(SIP/2\.0 |[A-Z]+ sip:)", pl[:40]):
            text = re.sub(r'(response=)"[^"]*"', r'\1"***"', pl.decode("utf-8", "replace"))
            print(f"{t:8.3f}  SIP     {where}  {text.splitlines()[0]}")
            if args.full:
                print("          " + text.rstrip().replace("\n", "\n          "))
            continue
        msg = parse_message(pl)
        if msg is not None:
            params = " ".join(f"{k}={v}" for k, v in msg.params.items() if v)
            print(f"{t:8.3f}  SWITCH  {where}  code={msg.code} {'App->Monitor' if msg.to_monitor else 'Monitor->App'} {params}")
            continue
        flows[(src, dst)] += 1
        if writer and dst[1] == args.h264 and len(pl) > 12 and pl[0] >> 6 == 2:
            writer.feed(rtp_payload(pl))
    print("\nweitere UDP-Ströme (Pakete):")
    for (src, dst), count in flows.most_common(15):
        print(f"  {src[0]}:{src[1]} -> {dst[0]}:{dst[1]}  {count}")
    if writer:
        writer.close()
        print(f"\nH.264: {writer.bytes_written} Bytes -> {args.output}  NAL-Typen {dict(sorted(writer.nal_counts.items()))}")


if __name__ == "__main__":
    main()
