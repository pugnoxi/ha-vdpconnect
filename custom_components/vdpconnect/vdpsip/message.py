"""Minimal SIP message model, parser and helpers (subset of RFC 3261)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field

_COMPACT = {
    "v": "Via",
    "f": "From",
    "t": "To",
    "i": "Call-ID",
    "m": "Contact",
    "l": "Content-Length",
    "c": "Content-Type",
    "k": "Supported",
    "s": "Subject",
    "e": "Content-Encoding",
    "o": "Event",
    "u": "Allow-Events",
}
_SPECIAL = {
    "call-id": "Call-ID",
    "cseq": "CSeq",
    "www-authenticate": "WWW-Authenticate",
    "mime-version": "MIME-Version",
    "rack": "RAck",
    "rseq": "RSeq",
}
# Headers whose comma separated values are separate entries.
MULTI_VALUE = {"Via", "Route", "Record-Route", "Contact", "Allow", "Supported"}


def canonical_name(name: str) -> str:
    """Return the canonical spelling of a header name."""
    low = name.strip().lower()
    if len(low) == 1 and low in _COMPACT:
        return _COMPACT[low]
    if low in _SPECIAL:
        return _SPECIAL[low]
    return "-".join(part.capitalize() for part in low.split("-"))


def split_header_values(value: str) -> list[str]:
    """Split a comma separated header value, respecting quotes and <...>."""
    parts: list[str] = []
    buf: list[str] = []
    in_quote = False
    in_angle = False
    prev = ""
    for ch in value:
        if ch == '"' and prev != "\\":
            in_quote = not in_quote
        elif not in_quote and ch == "<":
            in_angle = True
        elif not in_quote and ch == ">":
            in_angle = False
        if ch == "," and not in_quote and not in_angle:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(ch)
        prev = ch
    item = "".join(buf).strip()
    if item:
        parts.append(item)
    return parts


def parse_params(text: str) -> dict[str, str | None]:
    """Parse ';a=b;c' style parameters into a dict (keys lower case)."""
    params: dict[str, str | None] = {}
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        key, sep, val = part.partition("=")
        params[key.strip().lower()] = val.strip().strip('"') if sep else None
    return params


def format_params(params: dict[str, str | None]) -> str:
    return "".join(f";{k}" if v is None else f";{k}={v}" for k, v in params.items())


@dataclass
class NameAddr:
    """A From/To/Contact/Route style value."""

    uri: str
    display: str | None = None
    params: dict[str, str | None] = field(default_factory=dict)

    @property
    def tag(self) -> str | None:
        return self.params.get("tag")

    def __str__(self) -> str:
        disp = f'"{self.display}" ' if self.display else ""
        return f"{disp}<{self.uri}>{format_params(self.params)}"


def parse_name_addr(value: str) -> NameAddr:
    value = value.strip()
    if "<" in value:
        display, _, rest = value.partition("<")
        uri, _, params = rest.partition(">")
        display = display.strip().strip('"') or None
        return NameAddr(uri.strip(), display, parse_params(params))
    uri, _, params = value.partition(";")
    return NameAddr(uri.strip(), None, parse_params(params))


@dataclass
class SipUri:
    scheme: str
    user: str | None
    host: str
    port: int | None
    params: dict[str, str | None] = field(default_factory=dict)


def parse_uri(uri: str) -> SipUri:
    uri = uri.strip()
    scheme, _, rest = uri.partition(":")
    rest, _, params = rest.partition(";")
    rest = rest.split("?", 1)[0]
    user = None
    if "@" in rest:
        user, _, rest = rest.rpartition("@")
        user = user.split(":", 1)[0]  # drop password part
    host, port = rest, None
    if rest.startswith("["):
        host, _, tail = rest[1:].partition("]")
        if tail.startswith(":") and tail[1:].isdigit():
            port = int(tail[1:])
    elif ":" in rest:
        host, _, p = rest.rpartition(":")
        if p.isdigit():
            port = int(p)
    return SipUri(scheme.lower(), user, host, port, parse_params(params))


@dataclass
class Via:
    transport: str
    host: str
    port: int | None
    params: dict[str, str | None] = field(default_factory=dict)

    @property
    def branch(self) -> str | None:
        return self.params.get("branch")


def parse_via(value: str) -> Via:
    proto, _, rest = value.strip().partition(" ")
    transport = proto.rsplit("/", 1)[-1].upper()
    sent_by, _, params = rest.strip().partition(";")
    sent_by = sent_by.strip()
    host, port = sent_by, None
    if ":" in sent_by and not sent_by.startswith("["):
        host, _, p = sent_by.rpartition(":")
        port = int(p) if p.isdigit() else None
    return Via(transport, host, port, parse_params(params))


def new_tag() -> str:
    return secrets.token_hex(5)


def new_branch() -> str:
    return "z9hG4bK" + secrets.token_hex(8)


def new_call_id(host: str) -> str:
    return f"{secrets.token_hex(12)}@{host}"


@dataclass
class SipMessage:
    """A SIP request or response."""

    start_line: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    # --- construction -------------------------------------------------
    @classmethod
    def request(cls, method: str, uri: str) -> SipMessage:
        return cls(f"{method} {uri} SIP/2.0")

    @classmethod
    def response(cls, status: int, reason: str) -> SipMessage:
        return cls(f"SIP/2.0 {status} {reason}")

    @classmethod
    def parse(cls, data: bytes) -> SipMessage:
        head, sep, body = data.partition(b"\r\n\r\n")
        if not sep:
            head, sep, body = data.partition(b"\n\n")
        text = head.decode("utf-8", errors="replace")
        lines = text.replace("\r\n", "\n").split("\n")
        start = lines[0].strip()
        parts = start.split(" ")
        if start.startswith("SIP/2.0"):
            if len(parts) < 2 or not parts[1].isdigit():
                raise ValueError(f"bad status line: {start!r}")
        elif len(parts) < 3 or not parts[2].startswith("SIP/"):
            raise ValueError(f"bad request line: {start!r}")
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if not line.strip():
                continue
            if line[0] in " \t" and headers:
                name, val = headers[-1]
                headers[-1] = (name, f"{val} {line.strip()}")
                continue
            name, _, value = line.partition(":")
            headers.append((canonical_name(name), value.strip()))
        msg = cls(start, headers, b"")
        length = msg.get("Content-Length")
        if length is not None and length.strip().isdigit():
            body = body[: int(length)]
        msg.body = body
        return msg

    def copy(self) -> SipMessage:
        return SipMessage(self.start_line, list(self.headers), self.body)

    # --- start line ---------------------------------------------------
    @property
    def is_request(self) -> bool:
        return not self.start_line.startswith("SIP/2.0")

    @property
    def method(self) -> str | None:
        return self.start_line.split(" ", 1)[0] if self.is_request else None

    @property
    def uri(self) -> str | None:
        return self.start_line.split(" ")[1] if self.is_request else None

    @property
    def status(self) -> int | None:
        return None if self.is_request else int(self.start_line.split(" ")[1])

    @property
    def reason(self) -> str | None:
        return None if self.is_request else self.start_line.split(" ", 2)[-1]

    # --- headers ------------------------------------------------------
    def get(self, name: str, default: str | None = None) -> str | None:
        name = canonical_name(name)
        for key, value in self.headers:
            if key == name:
                return split_header_values(value)[0] if name in MULTI_VALUE and value else value
        return default

    def get_all(self, name: str) -> list[str]:
        name = canonical_name(name)
        values: list[str] = []
        for key, value in self.headers:
            if key == name:
                if name in MULTI_VALUE:
                    values.extend(split_header_values(value))
                else:
                    values.append(value)
        return values

    def add(self, name: str, value: str) -> None:
        self.headers.append((canonical_name(name), value))

    def set(self, name: str, value: str) -> None:
        """Replace the first occurrence in place (keeps order) and drop the rest."""
        name = canonical_name(name)
        new: list[tuple[str, str]] = []
        done = False
        for key, val in self.headers:
            if key == name:
                if not done:
                    new.append((key, value))
                    done = True
                continue
            new.append((key, val))
        if not done:
            new.append((name, value))
        self.headers = new

    def remove(self, name: str) -> None:
        name = canonical_name(name)
        self.headers = [(k, v) for k, v in self.headers if k != name]

    @property
    def call_id(self) -> str:
        return self.get("Call-ID", "") or ""

    @property
    def cseq(self) -> tuple[int, str]:
        num, _, method = (self.get("CSeq", "0 ") or "0 ").partition(" ")
        return int(num), method.strip()

    @property
    def top_via(self) -> Via | None:
        value = self.get("Via")
        return parse_via(value) if value else None

    # --- output -------------------------------------------------------
    def to_bytes(self) -> bytes:
        self.set("Content-Length", str(len(self.body)))
        lines = [self.start_line] + [f"{k}: {v}" for k, v in self.headers]
        return ("\r\n".join(lines) + "\r\n\r\n").encode() + self.body

    def __str__(self) -> str:
        return self.to_bytes().decode("utf-8", errors="replace")
