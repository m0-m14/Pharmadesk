"""Minimal pure-Python RFC 8032 Ed25519 signature verification and signing.

Used for offline, machine-bound licensing (OD-25) with zero external
dependencies.  Only the public key ships inside the packaged application; the
private seed remains strictly in the owner's offline keygen tool.
"""

from __future__ import annotations

import hashlib
import secrets

_Q = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _Q - 2, _Q)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)

Point = tuple[int, int, int, int]


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _inv(x: int) -> int:
    return pow(x, _Q - 2, _Q)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _Q:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1) % _Q
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_Q + 3) // 8, _Q)
    if (x * x - x2) % _Q != 0:
        x = (x * _I) % _Q
    if (x * x - x2) % _Q != 0:
        return None
    if (x & 1) != sign:
        x = _Q - x
    return x


_BY = (4 * _inv(5)) % _Q
_BX = _recover_x(_BY, 0)
assert _BX is not None
_B: Point = (_BX, _BY, 1, (_BX * _BY) % _Q)
_NEUTRAL: Point = (0, 1, 1, 0)


def _point_add(p: Point, q: Point) -> Point:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _Q
    b = ((y1 + x1) * (y2 + x2)) % _Q
    c = (2 * t1 * t2 * _D) % _Q
    d = (2 * z1 * z2) % _Q
    e = (b - a) % _Q
    f = (d - c) % _Q
    g = (d + c) % _Q
    h = (b + a) % _Q
    return ((e * f) % _Q, (g * h) % _Q, (f * g) % _Q, (e * h) % _Q)


def _point_mul(s: int, p: Point) -> Point:
    result = _NEUTRAL
    addend = p
    k = s
    while k > 0:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def _point_encode(p: Point) -> bytes:
    x, y, z, _t = p
    zi = _inv(z)
    xp = (x * zi) % _Q
    yp = (y * zi) % _Q
    return (yp | ((xp & 1) << 255)).to_bytes(32, "little")


def _point_decode(data: bytes) -> Point | None:
    if len(data) != 32:
        return None
    raw = int.from_bytes(data, "little")
    y = raw & ((1 << 255) - 1)
    sign = (raw >> 255) & 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _Q)


def _clamp_scalar(digest: bytes) -> int:
    buf = bytearray(digest[:32])
    buf[0] &= 248
    buf[31] &= 127
    buf[31] |= 64
    return int.from_bytes(buf, "little")


def generate_seed() -> bytes:
    """Return a cryptographically random 32-byte Ed25519 private seed."""
    return secrets.token_bytes(32)


def public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte private seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    scalar = _clamp_scalar(_sha512(seed))
    return _point_encode(_point_mul(scalar, _B))


def sign(seed: bytes, message: bytes) -> bytes:
    """Sign ``message`` with a 32-byte Ed25519 private seed (RFC 8032)."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    h = _sha512(seed)
    a = _clamp_scalar(h)
    prefix = h[32:]
    pub = _point_encode(_point_mul(a, _B))
    r = int.from_bytes(_sha512(prefix + message), "little") % _L
    r_enc = _point_encode(_point_mul(r, _B))
    k = int.from_bytes(_sha512(r_enc + pub + message), "little") % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, "little")


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify an Ed25519 signature per RFC 8032; returns False on any error."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_point = _point_decode(public_key)
    r_point = _point_decode(signature[:32])
    if a_point is None or r_point is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(_sha512(signature[:32] + public_key + message), "little") % _L
    lhs = _point_mul(s, _B)
    rhs = _point_add(r_point, _point_mul(k, a_point))
    return _point_encode(lhs) == _point_encode(rhs)


__all__ = ["generate_seed", "public_key_from_seed", "sign", "verify"]
