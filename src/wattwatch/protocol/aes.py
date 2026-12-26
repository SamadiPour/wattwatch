"""AES-128-CBC without padding, for the frames of the Bluetooth link (protocol/ble.py).

The vendor's app encrypts every frame with one fixed key, the same for every unit, so this is part of the wire
format and protects nothing. Frames are at most a few hundred bytes, which plain Python handles in well under a
millisecond per block; that keeps the core free of a crypto package. Not for protecting anything.
"""

from __future__ import annotations


def _make_sbox() -> bytes:
    box = bytearray(256)
    p = q = 1
    while True:
        p = (p ^ (p << 1) ^ (0x11B if p & 0x80 else 0)) & 0xFF  # p * 3
        q ^= q << 1  # q / 3, so q stays the inverse of p
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        rot = q | q << 8
        box[p] = (q ^ rot >> 7 ^ rot >> 6 ^ rot >> 5 ^ rot >> 4) & 0xFF ^ 0x63
        if p == 1:
            break
    box[0] = 0x63
    return bytes(box)


def _times(a: int, b: int) -> int:
    """a * b in AES's field."""
    out = 0
    while b:
        if b & 1:
            out ^= a
        a = a << 1 ^ (0x11B if a & 0x80 else 0)
        b >>= 1
    return out


_SBOX = _make_sbox()
_UNSBOX = bytes(_SBOX.index(i) for i in range(256))
# The byte that lands on position i when the rows shift (positions run down the columns).
_SHIFT = tuple((i + 4 * (i % 4)) % 16 for i in range(16))
_UNSHIFT = tuple(_SHIFT.index(i) for i in range(16))
_MUL = {k: bytes(_times(a, k) for a in range(256)) for k in (2, 3, 9, 11, 13, 14)}


def _round_keys(key: bytes) -> list[bytes]:
    if len(key) != 16:
        raise ValueError("AES-128 needs a 16-byte key")
    words = [key[i:i + 4] for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        w = words[-1]
        if i % 4 == 0:
            w = bytes(_SBOX[b] for b in w[1:] + w[:1])
            w = bytes([w[0] ^ rcon]) + w[1:]
            rcon = _times(rcon, 2)
        words.append(_xor(w, words[-4]))
    return [b"".join(words[i:i + 4]) for i in range(0, 44, 4)]


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def _encrypt_block(block: bytes, keys: list[bytes]) -> bytes:
    m2, m3 = _MUL[2], _MUL[3]
    s = _xor(block, keys[0])
    for key in keys[1:-1]:
        s = bytes(_SBOX[s[i]] for i in _SHIFT)
        mixed = bytearray()
        for c in range(0, 16, 4):
            a, b, d, e = s[c:c + 4]
            mixed += bytes((m2[a] ^ m3[b] ^ d ^ e, a ^ m2[b] ^ m3[d] ^ e, a ^ b ^ m2[d] ^ m3[e], m3[a] ^ b ^ d ^ m2[e]))
        s = _xor(mixed, key)
    return _xor(bytes(_SBOX[s[i]] for i in _SHIFT), keys[-1])


def _decrypt_block(block: bytes, keys: list[bytes]) -> bytes:
    m9, m11, m13, m14 = _MUL[9], _MUL[11], _MUL[13], _MUL[14]
    s = bytes(_UNSBOX[b] for b in _xor(block, keys[-1]))
    s = bytes(s[i] for i in _UNSHIFT)
    for key in keys[-2:0:-1]:
        s = _xor(s, key)
        mixed = bytearray()
        for c in range(0, 16, 4):
            a, b, d, e = s[c:c + 4]
            mixed += bytes((m14[a] ^ m11[b] ^ m13[d] ^ m9[e], m9[a] ^ m14[b] ^ m11[d] ^ m13[e],
                            m13[a] ^ m9[b] ^ m14[d] ^ m11[e], m11[a] ^ m13[b] ^ m9[d] ^ m14[e]))
        s = bytes(_UNSBOX[mixed[i]] for i in _UNSHIFT)
    return _xor(s, keys[0])


def cbc_encrypt(plain: bytes, key: bytes, iv: bytes) -> bytes:
    if len(plain) % 16:
        raise ValueError("the length must be a multiple of 16")
    keys, out, last = _round_keys(key), bytearray(), iv
    for i in range(0, len(plain), 16):
        last = _encrypt_block(_xor(plain[i:i + 16], last), keys)
        out += last
    return bytes(out)


def cbc_decrypt(cipher: bytes, key: bytes, iv: bytes) -> bytes:
    if len(cipher) % 16:
        raise ValueError("the length must be a multiple of 16")
    keys, out, last = _round_keys(key), bytearray(), iv
    for i in range(0, len(cipher), 16):
        block = cipher[i:i + 16]
        out += _xor(_decrypt_block(block, keys), last)
        last = block
    return bytes(out)
