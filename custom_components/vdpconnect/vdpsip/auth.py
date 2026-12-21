"""HTTP digest authentication for SIP (RFC 2617 / RFC 3261 section 22)."""

from __future__ import annotations

import hashlib
import secrets

from .message import split_header_values


def parse_challenge(value: str) -> dict[str, str]:
    """Parse a WWW-Authenticate / Proxy-Authenticate value."""
    scheme, _, rest = value.strip().partition(" ")
    params: dict[str, str] = {"scheme": scheme}
    for part in split_header_values(rest):
        key, _, val = part.partition("=")
        params[key.strip().lower()] = val.strip().strip('"')
    return params


def _hash(algorithm: str, data: str) -> str:
    alg = algorithm.upper().removesuffix("-SESS")
    if alg in ("", "MD5"):
        return hashlib.md5(data.encode()).hexdigest()  # noqa: S324 - required by the protocol
    if alg == "SHA-256":
        return hashlib.sha256(data.encode()).hexdigest()
    raise ValueError(f"unsupported digest algorithm {algorithm}")


def build_authorization(
    challenge: dict[str, str],
    method: str,
    uri: str,
    username: str,
    password: str,
    *,
    nc: int = 1,
    cnonce: str | None = None,
) -> str:
    """Build the value of an Authorization / Proxy-Authorization header."""
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    algorithm = challenge.get("algorithm", "MD5")
    qop_options = [q.strip() for q in challenge.get("qop", "").split(",") if q.strip()]

    ha1 = _hash(algorithm, f"{username}:{realm}:{password}")
    if algorithm.upper().endswith("-SESS"):
        cnonce = cnonce or secrets.token_hex(8)
        ha1 = _hash(algorithm, f"{ha1}:{nonce}:{cnonce}")
    ha2 = _hash(algorithm, f"{method}:{uri}")

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
    ]
    if "auth" in qop_options:
        cnonce = cnonce or secrets.token_hex(8)
        nc_value = f"{nc:08x}"
        response = _hash(algorithm, f"{ha1}:{nonce}:{nc_value}:{cnonce}:auth:{ha2}")
        parts += [f'response="{response}"', "qop=auth", f"nc={nc_value}", f'cnonce="{cnonce}"']
    else:
        response = _hash(algorithm, f"{ha1}:{nonce}:{ha2}")
        parts.append(f'response="{response}"')
    if "algorithm" in challenge:
        parts.append(f"algorithm={algorithm}")
    if "opaque" in challenge:
        parts.append(f'opaque="{challenge["opaque"]}"')
    return "Digest " + ", ".join(parts)
