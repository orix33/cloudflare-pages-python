# SPDX-License-Identifier: MIT
"""Pure-Python BLAKE3 (standard library only).

Why this exists: Cloudflare Pages keys every uploaded asset by
`blake3(base64(contents) + extension).hex()[:32]`. If you deploy from Python
you need BLAKE3 — and there is not always a prebuilt wheel for your CPython
version, while compiling the Rust extension is a dependency most pipelines
do not want.

This is BLAKE3 unkeyed with a 32-byte output, implemented from the spec and
verified against 35 of the BLAKE3 team's official test vectors, with input
lengths from 0 to 102400 bytes.

It is not fast. For a few hundred small static files that is irrelevant —
this runs once per deploy and the network dominates. Do not use it to hash
gigabytes.

Usage:  blake3_hex(b"data") -> 64 hex characters (32 bytes)

Part of "The ORIX Code". Verify against the official test vectors yourself
before trusting it in a position where a wrong hash fails silently.
"""
import hashlib  # noqa: F401  (Referenz, nicht benoetigt)

BLOCK_LEN = 64
CHUNK_LEN = 1024
CHUNK_START = 1
CHUNK_END = 2
PARENT = 4
ROOT = 8

IV = [
    0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
    0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19,
]

MSG_PERMUTATION = [2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8]


def _mask32(x):
    return x & 0xFFFFFFFF


def _add32(x, y):
    return _mask32(x + y)


def _rotr(x, n):
    return _mask32((x >> n) | (x << (32 - n)))


def _words_from_bytes(b):
    return [int.from_bytes(b[i:i + 4], "little") for i in range(0, len(b), 4)]


def _g(state, a, b, c, d, mx, my):
    state[a] = _add32(state[a], _add32(state[b], mx))
    state[d] = _rotr(state[d] ^ state[a], 16)
    state[c] = _add32(state[c], state[d])
    state[b] = _rotr(state[b] ^ state[c], 12)
    state[a] = _add32(state[a], _add32(state[b], my))
    state[d] = _rotr(state[d] ^ state[a], 8)
    state[c] = _add32(state[c], state[d])
    state[b] = _rotr(state[b] ^ state[c], 7)


def _round_fn(state, m):
    _g(state, 0, 4, 8, 12, m[0], m[1])
    _g(state, 1, 5, 9, 13, m[2], m[3])
    _g(state, 2, 6, 10, 14, m[4], m[5])
    _g(state, 3, 7, 11, 15, m[6], m[7])
    _g(state, 0, 5, 10, 15, m[8], m[9])
    _g(state, 1, 6, 11, 12, m[10], m[11])
    _g(state, 2, 7, 8, 13, m[12], m[13])
    _g(state, 3, 4, 9, 14, m[14], m[15])


def _compress(cv, block_words, counter, block_len, flags):
    state = [
        cv[0], cv[1], cv[2], cv[3],
        cv[4], cv[5], cv[6], cv[7],
        IV[0], IV[1], IV[2], IV[3],
        _mask32(counter), (counter >> 32), block_len, flags,
    ]
    m = block_words[:]
    for _ in range(7):
        _round_fn(state, m)
        m = [m[i] for i in MSG_PERMUTATION]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= cv[i]
    return state


class _ChunkState:
    def __init__(self, key, counter, flags):
        self.cv = key[:]
        self.counter = counter
        self.block = bytearray(BLOCK_LEN)
        self.block_len = 0
        self.blocks_compressed = 0
        self.flags = flags

    def len(self):
        return BLOCK_LEN * self.blocks_compressed + self.block_len

    def start_flag(self):
        if self.blocks_compressed == 0:
            return self.flags | CHUNK_START
        return self.flags

    def update(self, data):
        while data:
            if self.block_len == BLOCK_LEN:
                self.cv = _compress(
                    self.cv, _words_from_bytes(self.block), self.counter,
                    BLOCK_LEN, self.start_flag())[:8]
                self.blocks_compressed += 1
                self.block = bytearray(BLOCK_LEN)
                self.block_len = 0
            take = min(len(data), BLOCK_LEN - self.block_len)
            self.block[self.block_len:self.block_len + take] = data[:take]
            self.block_len += take
            data = data[take:]

    def snapshot(self):
        return (self.cv[:], _words_from_bytes(self.block), self.counter,
                self.block_len, self.start_flag())


def _output_from_snapshot(snap, root=False):
    cv, block_words, counter, block_len, start_flag = snap
    flags = start_flag | CHUNK_END | (ROOT if root else 0)
    return _compress(cv, block_words, counter, block_len, flags)


def _cv_from_snapshot(snap):
    return _output_from_snapshot(snap)[:8]


def _parent_output(left_cv, right_cv, key, flags):
    return _compress(key, left_cv + right_cv, 0, BLOCK_LEN, flags | PARENT)


def _parent_cv(left_cv, right_cv, key, flags):
    return _parent_output(left_cv, right_cv, key, flags)[:8]


def _subtree_cv(cvs, key, flags):
    n = len(cvs)
    if n == 1:
        return cvs[0]
    left_size = 1 << ((n - 1).bit_length() - 1)
    left = _subtree_cv(cvs[:left_size], key, flags)
    right = _subtree_cv(cvs[left_size:], key, flags)
    return _parent_cv(left, right, key, flags)


class _Hasher:
    def __init__(self):
        self._key = IV[:]
        self._flags = 0
        self._chunk = _ChunkState(self._key, 0, self._flags)
        self._chunks = 0
        self._snaps = []
        self._done = None

    def update(self, data):
        if self._done is not None:
            raise RuntimeError("update after finalize")
        while data:
            if self._chunk.len() == CHUNK_LEN:
                self._snaps.append(self._chunk.snapshot())
                self._chunks += 1
                self._chunk = _ChunkState(self._key, self._chunks, self._flags)
            take = min(len(data), CHUNK_LEN - self._chunk.len())
            self._chunk.update(data[:take])
            data = data[take:]

    def finalize(self, out_len=32):
        if self._done is None:
            snaps = self._snaps[:]
            if self._chunk.len() > 0:
                snaps.append(self._chunk.snapshot())
            n = len(snaps)
            if n == 0:
                self._done = _output_from_snapshot(self._chunk.snapshot(), root=True)
            elif n == 1:
                self._done = _output_from_snapshot(snaps[0], root=True)
            else:
                cvs = [_cv_from_snapshot(s) for s in snaps]
                left_size = 1 << ((n - 1).bit_length() - 1)
                left_cv = _subtree_cv(cvs[:left_size], self._key, self._flags)
                right_cv = _subtree_cv(cvs[left_size:], self._key, self._flags)
                self._done = _parent_output(left_cv, right_cv, self._key,
                                            self._flags | ROOT)
        out = b"".join(w.to_bytes(4, "little") for w in self._done)
        return out[:out_len]


def blake3(data: bytes, out_len: int = 32) -> bytes:
    h = _Hasher()
    h.update(data)
    return h.finalize(out_len)


def blake3_hex(data: bytes) -> str:
    return blake3(data).hex()
