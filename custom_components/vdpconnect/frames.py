"""Helpers for the raw door-bus frames (no Home Assistant imports)."""

from __future__ import annotations


def parse_hex_frame(text: str) -> bytes:
    """Turn '02 07 ..', '0207..' or '0x02,0x07' into bytes.

    Raises ValueError if the text is not valid hex.
    """
    cleaned = text.replace(",", " ").replace("0x", " ").strip()
    if " " in cleaned:
        return bytes(int(p, 16) for p in cleaned.split() if p)
    return bytes.fromhex(cleaned)
