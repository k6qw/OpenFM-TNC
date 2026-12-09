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
"""OFDM physical layer for the FM audio channel.

Frame structure (all at 48 kHz, real-valued audio)::

    | SYNC | HDR0 | HDR1 | HDR2 | PAYLOAD 0 .. n-1 |

Every OFDM symbol is a 1024-point IFFT (46.875 Hz carrier spacing) with a
192-sample cyclic prefix (25.3 ms per symbol).

* SYNC: known BPSK pseudo-noise on the narrow carrier set, used for frame
  detection and timing (normalised cross-correlation).
* HDR: three BPSK rate-1/2 symbols on the narrow carrier set carrying the
  payload length, speed level, bandwidth and a CRC-16.
* PAYLOAD: speed-level dependent QAM, convolutionally coded, carrying the
  link-layer frame plus a CRC-32.

Every header and payload symbol carries comb pilots on every 4th carrier
(plus the top carrier) from which the channel is estimated per symbol and
smoothed over neighbouring symbols. This tracks sound-card clock offset and
the arbitrary amplitude/phase response (and polarity) of the radio audio path.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from scipy.signal import correlate

from . import fec

FS = 48000
NFFT = 1024
NCP = 192
SYMLEN = NFFT + NCP
BACKOFF = 48  # samples the FFT window is moved into the cyclic prefix
HDR_SYMS = 3
PILOT_SPACING = 4
TARGET_RMS = 0.18
MAX_PAYLOAD = 8192
PHY_VERSION = 1

BW_NARROW = 0
BW_WIDE = 1
BW_NAMES = {BW_NARROW: "NARROW", BW_WIDE: "WIDE"}

# Carrier bins: narrow ~515..2672 Hz, wide ~515..4687 Hz
_BINS = {
    BW_NARROW: np.arange(11, 58),
    BW_WIDE: np.arange(11, 101),
}


@dataclass(frozen=True)
class Level:
    name: str
    bps: int  # coded bits per carrier
    rate: tuple[int, int]


LEVELS: tuple[Level, ...] = (
    Level("BPSK 1/2", 1, (1, 2)),
    Level("QPSK 1/2", 2, (1, 2)),
    Level("QPSK 3/4", 2, (3, 4)),
    Level("16QAM 1/2", 4, (1, 2)),
    Level("16QAM 3/4", 4, (3, 4)),
    Level("64QAM 2/3", 6, (2, 3)),
    Level("64QAM 3/4", 6, (3, 4)),
    Level("64QAM 5/6", 6, (5, 6)),
)
NLEVELS = len(LEVELS)


class CarrierSet:
    def __init__(self, bins: np.ndarray, seed: int):
        self.bins = bins
        n = len(bins)
        pil = list(range(0, n, PILOT_SPACING))
        if pil[-1] != n - 1:
            pil.append(n - 1)
        self.pilot_pos = np.array(pil)
        mask = np.ones(n, dtype=bool)
        mask[self.pilot_pos] = False
        self.data_pos = np.nonzero(mask)[0]
        self.ndata = len(self.data_pos)
        rng = fec._xorshift32(seed)
        self.pilot_vals = np.array([1.0 if next(rng) & 1 else -1.0 for _ in pil])


CARRIERS = {
    BW_NARROW: CarrierSet(_BINS[BW_NARROW], 0x1234),
    BW_WIDE: CarrierSet(_BINS[BW_WIDE], 0x5678),
}


@lru_cache(maxsize=1)
def _sync_freq() -> np.ndarray:
    bins = _BINS[BW_NARROW]
    rng = fec._xorshift32(0xC0FFEE)
    return np.array([1.0 if next(rng) & 1 else -1.0 for _ in bins], dtype=complex)


def _ifft_symbol(bins: np.ndarray, values: np.ndarray) -> np.ndarray:
    spec = np.zeros(NFFT // 2 + 1, dtype=complex)
    spec[bins] = values
    body = np.fft.irfft(spec, NFFT) * NFFT / np.sqrt(len(bins))
    return np.concatenate([body[-NCP:], body])


@lru_cache(maxsize=1)
def sync_template() -> np.ndarray:
    """The SYNC symbol body (without cyclic prefix) used for correlation."""
    return _ifft_symbol(_BINS[BW_NARROW], _sync_freq())[NCP:]


# ---------------------------------------------------------------------------
# Constellations (Gray-coded square QAM, unit average energy)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=8)
def _pam(m: int):
    """Return (levels in natural order, gray label of each level)."""
    n = 1 << m
    levels = np.arange(-(n - 1), n, 2, dtype=float)
    labels = np.array([i ^ (i >> 1) for i in range(n)])
    lut = np.empty(n)
    lut[labels] = levels
    return levels, labels, lut


def _qam_scale(bps: int) -> float:
    if bps == 1:
        return 1.0
    m = bps // 2
    n = 1 << m
    return np.sqrt(2.0 * (n * n - 1) / 3.0)


def _bits_to_int(bits: np.ndarray) -> np.ndarray:
    m = bits.shape[1]
    w = 1 << np.arange(m - 1, -1, -1)
    return bits @ w


def qam_map(bits: np.ndarray, bps: int) -> np.ndarray:
    bits = np.asarray(bits, dtype=np.int64).reshape(-1, bps)
    if bps == 1:
        return (1.0 - 2.0 * bits[:, 0]).astype(complex)
    m = bps // 2
    _, _, lut = _pam(m)
    i = lut[_bits_to_int(bits[:, :m])]
    q = lut[_bits_to_int(bits[:, m:])]
    return (i + 1j * q) / _qam_scale(bps)


def _pam_llr(z: np.ndarray, m: int, weight: np.ndarray) -> np.ndarray:
    levels, labels, _ = _pam(m)
    d = (z[:, None] - levels[None, :]) ** 2
    out = np.empty((len(z), m))
    for j in range(m):
        bit = (labels >> (m - 1 - j)) & 1
        d0 = d[:, bit == 0].min(axis=1)
        d1 = d[:, bit == 1].min(axis=1)
        out[:, j] = (d1 - d0) * weight
    return out


def qam_demap(z: np.ndarray, weight: np.ndarray, bps: int) -> np.ndarray:
    """Max-log soft demapper. ``z`` equalised symbols, ``weight`` = |H|^2/sigma^2."""
    if bps == 1:
        return 4.0 * z.real * weight
    m = bps // 2
    s = _qam_scale(bps)
    w = weight / (s * s)
    li = _pam_llr(z.real * s, m, w)
    lq = _pam_llr(z.imag * s, m, w)
    return np.concatenate([li, lq], axis=1).reshape(-1)


def qam_hard(z: np.ndarray, bps: int) -> np.ndarray:
    if bps == 1:
        return np.where(z.real >= 0, 1.0, -1.0).astype(complex)
    m = bps // 2
    s = _qam_scale(bps)
    n = 1 << m

    def q(v):
        return np.clip(2 * np.floor(v * s / 2) + 1, -(n - 1), n - 1)

    return (q(z.real) + 1j * q(z.imag)) / s


# ---------------------------------------------------------------------------
# Frame layout helpers
# ---------------------------------------------------------------------------


def payload_info_bits(nbytes: int) -> int:
    return 8 * (nbytes + 4)


def payload_symbols(nbytes: int, level: int, bw: int) -> int:
    lv = LEVELS[level]
    ncoded = fec.coded_length(payload_info_bits(nbytes), lv.rate)
    per_sym = CARRIERS[bw].ndata * lv.bps
    return -(-ncoded // per_sym)


def frame_samples(nbytes: int, level: int, bw: int) -> int:
    return SYMLEN * (1 + HDR_SYMS + payload_symbols(nbytes, level, bw))


def airtime(nbytes: int, level: int, bw: int) -> float:
    return frame_samples(nbytes, level, bw) / FS


def net_bitrate(level: int, bw: int) -> float:
    lv = LEVELS[level]
    return CARRIERS[bw].ndata * lv.bps * lv.rate[0] / lv.rate[1] * FS / SYMLEN


def max_payload_for_airtime(level: int, bw: int, seconds: float) -> int:
    n = int(net_bitrate(level, bw) * seconds / 8) - 4
    return int(max(16, min(MAX_PAYLOAD, n)))


HDR_BYTES = 5  # ver/bw/level, len hi, len lo, crc16
HDR_INFO_BITS = HDR_BYTES * 8


def _header_bytes(nbytes: int, level: int, bw: int) -> bytes:
    b = bytes([(PHY_VERSION << 4) | (bw << 3) | level, nbytes >> 8, nbytes & 0xFF])
    c = fec.crc16(b)
    return b + bytes([c >> 8, c & 0xFF])


def _parse_header(b: bytes):
    if fec.crc16(b[:3]) != (b[3] << 8 | b[4]):
        return None
    ver = b[0] >> 4
    if ver != PHY_VERSION:
        return None
    bw = (b[0] >> 3) & 1
    level = b[0] & 7
    n = b[1] << 8 | b[2]
    if n > MAX_PAYLOAD or level >= NLEVELS:
        return None
    return n, level, bw


# ---------------------------------------------------------------------------
# Transmitter
# ---------------------------------------------------------------------------


def _symbols_from_bits(coded: np.ndarray, bps: int, cs: CarrierSet, nsym: int) -> np.ndarray:
    per_sym = cs.ndata * bps
    total = nsym * per_sym
    pad = total - len(coded)
    if pad:
        rng = fec._xorshift32(0xABCDEF ^ pad)
        filler = np.array([next(rng) & 1 for _ in range(pad)], dtype=np.uint8)
        coded = np.concatenate([coded, filler])
    pts = qam_map(coded, bps).reshape(nsym, cs.ndata)
    out = []
    for k in range(nsym):
        vals = np.empty(len(cs.bins), dtype=complex)
        vals[cs.pilot_pos] = cs.pilot_vals
        vals[cs.data_pos] = pts[k]
        out.append(_ifft_symbol(cs.bins, vals))
    return np.concatenate(out) if out else np.zeros(0)


def modulate(payload: bytes, level: int, bw: int = BW_NARROW) -> np.ndarray:
    """Build the complete audio waveform (float32, 48 kHz) for one frame."""
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload too long")
    lv = LEVELS[level]
    hdr = fec.encode_bits(fec.bytes_to_bits(_header_bytes(len(payload), level, bw)), (1, 2))
    hdr_sig = _symbols_from_bits(hdr, 1, CARRIERS[BW_NARROW], HDR_SYMS)
    body = payload + fec.crc32(payload).to_bytes(4, "big")
    coded = fec.encode_bits(fec.bytes_to_bits(body), lv.rate)
    nsym = payload_symbols(len(payload), level, bw)
    pay_sig = _symbols_from_bits(coded, lv.bps, CARRIERS[bw], nsym)
    sync = _ifft_symbol(_BINS[BW_NARROW], _sync_freq())
    sig = np.concatenate([sync, hdr_sig, pay_sig])
    sig *= TARGET_RMS / np.sqrt(np.mean(sig**2))
    # gentle 1 ms ramps to avoid clicks
    r = 48
    ramp = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, r))
    sig[:r] *= ramp
    sig[-r:] *= ramp[::-1]
    return np.clip(sig, -0.98, 0.98).astype(np.float32)


# ---------------------------------------------------------------------------
# Receiver
# ---------------------------------------------------------------------------


@dataclass
class RxFrame:
    payload: bytes | None  # None when the payload CRC failed
    level: int
    bw: int
    snr_db: float
    start: int  # absolute sample index of the SYNC body


def _estimate_channel(Y: np.ndarray, cs: CarrierSet):
    """Per-symbol channel estimate on all carriers from the comb pilots.

    Returns ``(H, raw)`` where ``raw`` holds the per-symbol pilot estimates
    with the common phase slope removed (used for noise estimation).
    """
    raw = Y[:, cs.pilot_pos] / cs.pilot_vals[None, :]
    # Remove the common linear phase across frequency (timing offset, the
    # FFT window back-off and the radio's group delay) so that linear
    # interpolation between pilots stays accurate; it is restored below.
    reg = PILOT_SPACING * (len(cs.pilot_pos) - 1) == cs.pilot_pos[-1]
    last = len(cs.pilot_pos) if reg else len(cs.pilot_pos) - 1
    acc = np.sum(raw[:, 1:last] * np.conj(raw[:, : last - 1]))
    slope = np.angle(acc) / PILOT_SPACING  # radians per bin
    raw = raw * np.exp(-1j * slope * cs.pilot_pos)[None, :]
    n = raw.shape[0]
    if n >= 3:
        sm = raw.copy()
        sm[1:-1] = (raw[:-2] + raw[1:-1] + raw[2:]) / 3.0
        sm[0] = (2 * raw[0] + raw[1]) / 3.0
        sm[-1] = (2 * raw[-1] + raw[-2]) / 3.0
    elif n == 2:
        sm = np.repeat(raw.mean(axis=0, keepdims=True), 2, axis=0)
    else:
        sm = raw
    x = np.arange(len(cs.bins))
    H = np.empty((n, len(cs.bins)), dtype=complex)
    for k in range(n):
        H[k] = np.interp(x, cs.pilot_pos, sm[k].real) + 1j * np.interp(x, cs.pilot_pos, sm[k].imag)
    return H * np.exp(1j * slope * x)[None, :], raw


LN2 = np.log(2.0)
IMPULSE_FACTOR = 2.0  # per-symbol noise above this x median is treated as impulsive


def _smooth(v: np.ndarray, taps: int) -> np.ndarray:
    """Moving average with shrinking windows at the edges."""
    h = taps // 2
    c = np.concatenate([[0.0], np.cumsum(v)])
    idx = np.arange(len(v))
    lo = np.maximum(idx - h, 0)
    hi = np.minimum(idx + h + 1, len(v))
    return (c[hi] - c[lo]) / (hi - lo)


def _noise_model(raw: np.ndarray, cs: CarrierSet):
    """Noise variance per (symbol, data carrier) from pilot residuals.

    1. Per-symbol factor from the frequency-direction residual inside each
       symbol, relative to the frame median. An FM click lands in one or two
       OFDM symbols and lifts the noise on every carrier of those symbols;
       such symbols are de-weighted in proportion.
    2. Per-carrier profile (FM audio noise is often far from white) from the
       time-direction residual ``raw[k] - (raw[k-1] + raw[k+1]) / 2``,
       averaged over clean symbols only and smoothed across frequency.

    Returns ``None`` when the frame is too short (< 3 symbols).
    """
    n, npil = raw.shape
    if n < 3:
        return None
    reg = PILOT_SPACING * (npil - 1) == cs.pilot_pos[-1]
    last = npil if reg else npil - 1
    if last >= 3:
        rf = raw[:, 1 : last - 1] - 0.5 * (raw[:, : last - 2] + raw[:, 2:last])
        a = np.mean(np.abs(rf) ** 2, axis=1)
        r = a / max(float(np.median(a)), 1e-30)
        r = np.where(r > IMPULSE_FACTOR, r, 1.0)
    else:
        r = np.ones(n)
    clean = r == 1.0
    rt = np.abs(raw[1:-1] - 0.5 * (raw[:-2] + raw[2:])) ** 2 / 1.5
    rows = clean[1:-1] & clean[:-2] & clean[2:]
    if rows.sum() >= 2:
        b = rt[rows].mean(axis=0)
    else:
        b = np.median(rt, axis=0) / LN2
    b = _smooth(b, 7)
    b = np.maximum(b, 0.1 * float(np.median(b)) + 1e-30)
    bd = np.interp(cs.data_pos, cs.pilot_pos, b)
    return r[:, None] * bd[None, :]


def blank_impulses(x: np.ndarray, factor: float = 6.0, guard: int = 24) -> np.ndarray:
    """Zero samples (plus a guard) whose magnitude exceeds ``factor`` times
    the robust RMS of the block. OFDM audio is close to Gaussian and is
    transmitted clipped at ~5.4x RMS, so only impulses exceed the limit."""
    rms = 1.4826 * float(np.median(np.abs(x))) + 1e-12
    hits = np.nonzero(np.abs(x) > factor * rms)[0]
    if len(hits) == 0:
        return x
    y = x.copy()
    for h in hits:
        y[max(0, h - guard) : h + guard + 1] = 0.0
    return y


class Demodulator:
    """Streaming frame receiver. Feed audio with :meth:`feed`."""

    def __init__(self, threshold: float = 0.30, noise_model: bool = True, blanker: bool = True,
                 combine: bool = True):
        self.threshold = threshold
        self.noise_model = noise_model
        self.blanker = blanker
        self.combine = combine
        self.frames_ok = 0
        self.frames_bad = 0
        self.frames_combined = 0
        # soft-combining store: (nbytes, level, bw) -> list of (start, llr)
        self._soft: dict[tuple, list] = {}
        self.reset()

    # -- public ------------------------------------------------------------
    def reset(self):
        # Sample indices stay monotonic across resets (the soft-combining
        # store ages entries by them).
        end = getattr(self, "_base", 0) + len(getattr(self, "_buf", ()))
        self._buf = np.zeros(0, dtype=np.float32)
        self._base = end  # absolute index of _buf[0]
        self._search = end  # absolute index where the next search begins
        self._state = "search"
        self._sync = 0
        self._hdr = None
        self._hdr_snr = 0.0
        self._hdr_noise = 1e-12

    @property
    def busy(self) -> bool:
        """True while a frame is being received."""
        return self._state != "search"

    def feed(self, samples: np.ndarray) -> list[RxFrame]:
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        self._buf = np.concatenate([self._buf, x])
        out: list[RxFrame] = []
        while True:
            if self._state == "search":
                pos = self._find_sync()
                if pos is None:
                    break
                self._sync = pos
                self._state = "header"
            if self._state == "header":
                end = self._sync + NFFT + HDR_SYMS * SYMLEN
                if self._end() < end:
                    break
                hdr = self._decode_header()
                if hdr is None:
                    self._search = self._sync + NFFT // 2
                    self._state = "search"
                    continue
                self._hdr = hdr
                self._state = "payload"
            if self._state == "payload":
                nbytes, level, bw = self._hdr
                nsym = payload_symbols(nbytes, level, bw)
                end = self._sync + NFFT + (HDR_SYMS + nsym) * SYMLEN
                if self._end() < end:
                    break
                frame = self._decode_payload(nbytes, level, bw, nsym)
                if frame.payload is None:
                    self.frames_bad += 1
                else:
                    self.frames_ok += 1
                out.append(frame)
                self._search = end - NCP
                self._state = "search"
        self._trim()
        return out

    # -- internals ---------------------------------------------------------
    def _end(self) -> int:
        return self._base + len(self._buf)

    def _trim(self):
        keep_from = (self._sync if self._state != "search" else self._search) - SYMLEN
        cut = keep_from - self._base
        if cut > 4 * FS:
            self._buf = self._buf[cut:]
            self._base += cut

    def _slice(self, start: int, n: int) -> np.ndarray:
        i = start - self._base
        return self._buf[i : i + n]

    def _find_sync(self):
        tmpl = sync_template()
        start = max(self._search, self._base)
        seg = self._slice(start, self._end() - start)
        nvalid = len(seg) - NFFT + 1
        if nvalid <= 0:
            return None
        c = correlate(seg, tmpl, mode="valid", method="fft")
        e = np.concatenate([[0.0], np.cumsum(seg.astype(np.float64) ** 2)])
        win = e[NFFT:] - e[:-NFFT]
        nc = np.abs(c) / (np.linalg.norm(tmpl) * np.sqrt(np.maximum(win, 1e-12)))
        hits = np.nonzero(nc > self.threshold)[0]
        if len(hits) == 0:
            self._search = start + nvalid
            return None
        first = hits[0]
        if first + NFFT > nvalid:
            # need more samples to see the full peak neighbourhood
            self._search = start + first
            return None
        k = first + int(np.argmax(nc[first : first + NFFT]))
        return start + k

    def _fft_symbols(self, first_body: int, nsym: int, bins: np.ndarray) -> np.ndarray:
        start = first_body - BACKOFF
        span = np.asarray(self._slice(start, (nsym - 1) * SYMLEN + NFFT), dtype=np.float64)
        if self.blanker:
            span = blank_impulses(span)
        Y = np.empty((nsym, len(bins)), dtype=complex)
        for k in range(nsym):
            Y[k] = np.fft.rfft(span[k * SYMLEN : k * SYMLEN + NFFT])[bins]
        return Y

    def _demod(self, Y: np.ndarray, cs: CarrierSet, bps: int):
        H, raw = _estimate_channel(Y, cs)
        Hd = H[:, cs.data_pos]
        Yd = Y[:, cs.data_pos]
        p = np.abs(Hd) ** 2
        p = np.maximum(p, 1e-12)
        z = Yd * np.conj(Hd) / p
        return z, p, raw

    def _decode_header(self):
        cs = CARRIERS[BW_NARROW]
        first = self._sync + NFFT + NCP
        Y = self._fft_symbols(first, HDR_SYMS, cs.bins)
        z, p, _ = self._demod(Y, cs, 1)
        # Noise from BPSK decisions, per header symbol (absolute units).
        err = np.abs(z - qam_hard(z, 1)) ** 2
        nk = np.maximum(np.mean(p * err, axis=1), 1e-20)
        noise = float(np.median(nk))
        self._hdr_noise = noise
        self._hdr_snr = float(10 * np.log10(np.mean(p) / noise))
        if self.noise_model:
            r = nk / noise
            sig2 = noise * np.where(r > IMPULSE_FACTOR, r, 1.0)
        else:
            sig2 = np.full(HDR_SYMS, float(np.mean(nk)))
        llr = qam_demap(z.reshape(-1), (p / sig2[:, None]).reshape(-1), 1)
        bits = fec.decode_bits(llr, HDR_INFO_BITS, (1, 2))
        return _parse_header(fec.bits_to_bytes(bits))

    def _decode_payload(self, nbytes: int, level: int, bw: int, nsym: int) -> RxFrame:
        lv = LEVELS[level]
        cs = CARRIERS[bw]
        first = self._sync + NFFT + NCP + HDR_SYMS * SYMLEN
        Y = self._fft_symbols(first, nsym, cs.bins)
        z, p, raw = self._demod(Y, cs, lv.bps)
        sig2 = _noise_model(raw, cs) if self.noise_model else None
        if sig2 is None:
            sig2 = self._hdr_noise
        llr = qam_demap(z.reshape(-1), (p / sig2).reshape(-1), lv.bps)
        nbits = payload_info_bits(nbytes)
        data = self._try_decode(llr, nbits, lv.rate)
        key = (nbytes, level, bw)
        if data is None and self.combine:
            data = self._combine(key, llr, nbits, lv.rate)
        elif data is not None:
            self._soft.pop(key, None)
        return RxFrame(data, level, bw, self._hdr_snr, self._sync)

    @staticmethod
    def _try_decode(llr, nbits, rate):
        bits = fec.decode_bits(llr, nbits, rate)
        body = fec.bits_to_bytes(bits)
        data, crc = body[:-4], int.from_bytes(body[-4:], "big")
        return data if fec.crc32(data) == crc else None

    COMBINE_MAX_AGE = 30 * FS  # samples
    COMBINE_DEPTH = 3

    def _combine(self, key, llr, nbits, rate):
        """Chase combining: add the LLRs of earlier failed copies of the same
        frame (same length, level and bandwidth) and decode again. The CRC-32
        rejects combinations with an unrelated frame of the same shape."""
        now = self._sync
        llr = llr.astype(np.float32)
        old = [(t, l) for t, l in self._soft.get(key, []) if now - t < self.COMBINE_MAX_AGE]
        # newest first: all copies together, then pairs with each copy
        tries = []
        if len(old) > 1:
            tries.append([l for _, l in old])
        tries += [[l] for _, l in reversed(old)]
        for parts in tries:
            data = self._try_decode(llr + sum(parts), nbits, rate)
            if data is not None:
                self.frames_combined += 1
                self._soft.pop(key, None)
                return data
        old.append((now, llr))
        self._soft[key] = old[-self.COMBINE_DEPTH :]
        # keep the store small
        for k in [k for k, v in self._soft.items() if now - v[-1][0] > self.COMBINE_MAX_AGE]:
            del self._soft[k]
        return None
