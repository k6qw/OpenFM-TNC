# OpenFM-TNC - a free software OFDM/ARQ soundcard modem for FM radios
# Copyright (C) 2026 The OpenFM-TNC contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Forward error correction building blocks.

* Rate 1/2, constraint length 7 convolutional code (generators 171/133
  octal) with puncturing to 2/3, 3/4 and 5/6.
* Soft-decision Viterbi decoder (max-sum, vectorised over the 64 states).
* Data whitening scrambler, pseudo-random bit interleaver, CRC helpers.

LLR convention used throughout the package: ``llr = log(P(b=0) / P(b=1))``,
i.e. positive values favour a zero bit.
"""

from __future__ import annotations

import zlib
from functools import lru_cache

import numpy as np

G0 = 0o171
G1 = 0o133
CONSTRAINT = 7
MEMORY = CONSTRAINT - 1
NSTATES = 1 << MEMORY

# Puncturing masks applied to the serialised mother-code stream
# [a0, b0, a1, b1, ...] where a/b are the two generator outputs.
PUNCTURE = {
    (1, 2): np.array([1, 1], dtype=bool),
    (2, 3): np.array([1, 1, 1, 0], dtype=bool),
    (3, 4): np.array([1, 1, 1, 0, 0, 1], dtype=bool),
    (5, 6): np.array([1, 1, 1, 0, 0, 1, 1, 0, 0, 1], dtype=bool),
}


def _parity(x: int) -> int:
    return bin(x).count("1") & 1


def _taps(gen: int) -> np.ndarray:
    # Register bit 6 holds the newest input bit (delay 0), bit 0 the oldest.
    return np.array([(gen >> (MEMORY - j)) & 1 for j in range(CONSTRAINT)], dtype=np.int64)


_TAPS0 = _taps(G0)
_TAPS1 = _taps(G1)


def _build_trellis():
    """For every next state, its two predecessor states and branch signs."""
    prev = np.zeros((2, NSTATES), dtype=np.int64)
    sign = np.zeros((2, 2, NSTATES), dtype=np.float32)  # [pred, output, state]
    for ns in range(NSTATES):
        b = ns >> (MEMORY - 1)
        for x in range(2):
            p = ((ns & ((1 << (MEMORY - 1)) - 1)) << 1) | x
            reg = (b << MEMORY) | p
            assert reg >> 1 == ns
            prev[x, ns] = p
            sign[x, 0, ns] = 1.0 - 2.0 * _parity(reg & G0)
            sign[x, 1, ns] = 1.0 - 2.0 * _parity(reg & G1)
    return prev, sign


_PREV, _SIGN = _build_trellis()


def conv_encode(bits: np.ndarray) -> np.ndarray:
    """Encode ``bits`` (terminated with MEMORY zero tail bits appended here).

    Returns the serialised mother-code stream of length 2*(len(bits)+6).
    """
    u = np.concatenate([np.asarray(bits, dtype=np.int64), np.zeros(MEMORY, dtype=np.int64)])
    a = np.convolve(u, _TAPS0)[: len(u)] & 1
    b = np.convolve(u, _TAPS1)[: len(u)] & 1
    out = np.empty(2 * len(u), dtype=np.uint8)
    out[0::2] = a
    out[1::2] = b
    return out


def puncture(stream: np.ndarray, rate: tuple[int, int]) -> np.ndarray:
    mask = PUNCTURE[rate]
    reps = -(-len(stream) // len(mask))
    full = np.tile(mask, reps)[: len(stream)]
    return stream[full]


def punctured_length(mother_len: int, rate: tuple[int, int]) -> int:
    mask = PUNCTURE[rate]
    reps = -(-mother_len // len(mask))
    return int(np.tile(mask, reps)[:mother_len].sum())


def depuncture(llr: np.ndarray, rate: tuple[int, int], mother_len: int) -> np.ndarray:
    mask = PUNCTURE[rate]
    reps = -(-mother_len // len(mask))
    full = np.tile(mask, reps)[:mother_len]
    out = np.zeros(mother_len, dtype=np.float32)
    out[full] = llr[: int(full.sum())]
    return out


def viterbi_decode(mother_llr: np.ndarray, ninfo: int) -> np.ndarray:
    """Decode a terminated mother-code LLR stream; returns ``ninfo`` bits."""
    nsteps = ninfo + MEMORY
    llr = np.asarray(mother_llr, dtype=np.float32)[: 2 * nsteps].reshape(nsteps, 2)
    l0 = llr[:, 0:1]
    l1 = llr[:, 1:2]
    bm_a = l0 * _SIGN[0, 0][None, :] + l1 * _SIGN[0, 1][None, :]
    bm_b = l0 * _SIGN[1, 0][None, :] + l1 * _SIGN[1, 1][None, :]
    p0 = _PREV[0]
    p1 = _PREV[1]
    pm = np.full(NSTATES, -1e30, dtype=np.float32)
    pm[0] = 0.0
    decisions = np.empty((nsteps, NSTATES), dtype=bool)
    for t in range(nsteps):
        ma = pm[p0] + bm_a[t]
        mb = pm[p1] + bm_b[t]
        d = mb > ma
        decisions[t] = d
        pm = np.where(d, mb, ma)
        if (t & 127) == 127:
            pm -= pm.max()
    # Trace back from the all-zero termination state.
    state = 0
    bits = np.empty(nsteps, dtype=np.uint8)
    hi_mask = (1 << (MEMORY - 1)) - 1
    for t in range(nsteps - 1, -1, -1):
        bits[t] = state >> (MEMORY - 1)
        x = 1 if decisions[t, state] else 0
        state = ((state & hi_mask) << 1) | x
    return bits[:ninfo]


# ---------------------------------------------------------------------------
# Scrambler / interleaver / CRC
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _pn127() -> np.ndarray:
    """Maximal length sequence from x^7 + x^4 + 1."""
    state = 0x5D
    seq = np.empty(127, dtype=np.uint8)
    for i in range(127):
        bit = ((state >> 6) ^ (state >> 3)) & 1
        seq[i] = bit
        state = ((state << 1) | bit) & 0x7F
    return seq


def scramble(bits: np.ndarray) -> np.ndarray:
    """Whitening (self-inverse)."""
    pn = _pn127()
    reps = -(-len(bits) // len(pn))
    return (np.asarray(bits, dtype=np.uint8) ^ np.tile(pn, reps)[: len(bits)]).astype(np.uint8)


def _xorshift32(seed: int):
    x = seed & 0xFFFFFFFF or 0x9E3779B9
    while True:
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        yield x


@lru_cache(maxsize=64)
def interleaver(n: int) -> np.ndarray:
    """Deterministic pseudo-random permutation of ``n`` positions."""
    perm = np.arange(n)
    rng = _xorshift32(0x4F464D00 ^ n)
    for i in range(n - 1, 0, -1):
        j = next(rng) % (i + 1)
        perm[i], perm[j] = perm[j], perm[i]
    perm.setflags(write=False)
    return perm


def interleave(x: np.ndarray) -> np.ndarray:
    return x[interleaver(len(x))]


def deinterleave(x: np.ndarray) -> np.ndarray:
    out = np.empty_like(x)
    out[interleaver(len(x))] = x
    return out


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def bytes_to_bits(data: bytes) -> np.ndarray:
    return np.unpackbits(np.frombuffer(data, dtype=np.uint8))


def bits_to_bytes(bits: np.ndarray) -> bytes:
    return np.packbits(np.asarray(bits, dtype=np.uint8)).tobytes()


# ---------------------------------------------------------------------------
# Complete codeword helpers
# ---------------------------------------------------------------------------


def coded_length(nbits: int, rate: tuple[int, int]) -> int:
    return punctured_length(2 * (nbits + MEMORY), rate)


def encode_bits(bits: np.ndarray, rate: tuple[int, int]) -> np.ndarray:
    """scramble -> convolutional encode -> puncture -> interleave."""
    coded = puncture(conv_encode(scramble(bits)), rate)
    return interleave(coded)


def decode_bits(llr: np.ndarray, nbits: int, rate: tuple[int, int]) -> np.ndarray:
    n = coded_length(nbits, rate)
    mother = depuncture(deinterleave(np.asarray(llr[:n], dtype=np.float32)), rate, 2 * (nbits + MEMORY))
    return scramble(viterbi_decode(mother, nbits))
