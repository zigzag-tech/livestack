"""Pure-stdlib RFC 8032 Ed25519 signature verification (Python 3.9+).

Workers on stock macOS /usr/bin/python3 do not carry `cryptography`, so verification of a
pinned authority release key must not import it. Signing stays on the authority, which
uses `cryptography` (worker_releases.py imports it lazily). Points in arithmetic are
extended twisted-Edwards coordinates (X, Y, Z, T) so the scalar-multiplication loop does
no modular inversions (add-2008-hwcd-3, complete for a=-1).
"""
import hashlib
import hmac

Q = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = (-121665 * pow(121666, Q - 2, Q)) % Q
I = pow(2, (Q - 1) // 4, Q)
IDENTITY = (0, 1, 1, 0)


def _inv(x):
    return pow(x, Q - 2, Q)


def _decode_point(data):
    if len(data) != 32:
        raise ValueError('point encoding must be 32 bytes')
    y = int.from_bytes(data, 'little')
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= Q:
        raise ValueError('non-canonical point y')
    x2 = ((y * y - 1) * _inv((D * y * y + 1) % Q)) % Q
    x = pow(x2, (Q + 3) // 8, Q)
    if (x * x - x2) % Q != 0:
        x = (x * I) % Q
    if (x * x - x2) % Q != 0:
        raise ValueError('point is not on the curve')
    if (x & 1) != sign:
        x = Q - x
    if x == 0 and sign == 1:
        raise ValueError('invalid x sign bit')
    return (x, y, 1, (x * y) % Q)


def _to_affine(point):
    x, y, z, _ = point
    zi = _inv(z % Q)
    return (x * zi) % Q, (y * zi) % Q


def _add(p1, p2):
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % Q
    b = ((y1 + x1) * (y2 + x2)) % Q
    c = (t1 * 2 * D % Q) * t2 % Q
    d = (z1 * 2) % Q * z2 % Q
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return ((e * f) % Q, (g * h) % Q, (f * g) % Q, (e * h) % Q)


def _scalarmult(point, scalar):
    result = IDENTITY
    addend = point
    while scalar > 0:
        if scalar & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        scalar >>= 1
    return result


def _is_identity(point):
    return point[0] % Q == 0 and (point[1] - point[2]) % Q == 0


def _encode_affine(point):
    x, y = point
    return (y | ((x & 1) << 255)).to_bytes(32, 'little')


_B = _decode_point(bytes.fromhex('5866666666666666666666666666666666666666666666666666666666666666'))


def verify(public_key, message, signature):
    """True iff `signature` (64 bytes) is a canonical Ed25519 signature of `message` under `public_key` (32 bytes)."""
    if not isinstance(public_key, (bytes, bytearray)) or not isinstance(signature, (bytes, bytearray)):
        return False
    if len(public_key) != 32 or len(signature) != 64:
        return False
    s = int.from_bytes(signature[32:], 'little')
    if s >= L:
        return False
    try:
        a = _decode_point(bytes(public_key))
        r = _decode_point(bytes(signature[:32]))
    except ValueError:
        return False
    if _is_identity(a) or not _is_identity(_scalarmult(a, L)):
        return False
    h = int.from_bytes(hashlib.sha512(bytes(signature[:32]) + bytes(public_key) + bytes(message)).digest(), 'little') % L
    left = _scalarmult(_B, s)
    right = _add(r, _scalarmult(a, h))
    return hmac.compare_digest(_encode_affine(_to_affine(left)), _encode_affine(_to_affine(right)))
