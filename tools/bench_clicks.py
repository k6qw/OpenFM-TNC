#!/usr/bin/env python3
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
"""Frame error rate under FM click noise, and the effect of soft-combining
retransmissions.

    python3 tools/bench_clicks.py clicks --level 4 --frames 30
    python3 tools/bench_clicks.py harq --level 6 --snr 14 --frames 30
"""

import argparse
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from openfm import ofdm  # noqa: E402
from openfm.channel import FMAudioChannel  # noqa: E402


def _frame_audio(data, level, ch):
    sig = ofdm.modulate(data, level, ofdm.BW_NARROW)
    pad = np.zeros(3000, np.float32)
    return ch(np.concatenate([pad, sig, pad]))


def clicks(a):
    print(f"level {a.level} ({ofdm.LEVELS[a.level].name}), SNR {a.snr} dB, {a.bytes} bytes")
    print("clicks/s   FER")
    for rate in (0, 1, 2, 4, 8, 16):
        ok = 0
        for i in range(a.frames):
            rng = np.random.default_rng(100 * i + 7)
            data = rng.bytes(a.bytes)
            ch = FMAudioChannel(snr_db=a.snr, clicks_per_s=rate, click_amp=a.amp, ppm=50, seed=i)
            got = ofdm.Demodulator().feed(_frame_audio(data, a.level, ch))
            ok += bool(got) and got[0].payload == data
        print(f"{rate:8d}   {1 - ok / a.frames:.2f}")


def harq(a):
    """Probability that a frame is delivered within N transmissions."""
    print(f"level {a.level} ({ofdm.LEVELS[a.level].name}), SNR {a.snr} dB, {a.bytes} bytes")
    res = {1: 0, 2: 0, 3: 0}
    for i in range(a.frames):
        rng = np.random.default_rng(100 * i + 3)
        data = rng.bytes(a.bytes)
        d = ofdm.Demodulator(combine=not a.no_combine)
        for n in (1, 2, 3):
            ch = FMAudioChannel(snr_db=a.snr, ppm=50, seed=1000 * i + n)
            got = d.feed(_frame_audio(data, a.level, ch))
            if got and got[0].payload == data:
                for m in range(n, 4):
                    res[m] += 1
                break
    for n in (1, 2, 3):
        print(f"delivered within {n} transmission(s): {res[n] / a.frames:.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["clicks", "harq"])
    ap.add_argument("--level", type=int, default=4)
    ap.add_argument("--snr", type=float, default=20.0)
    ap.add_argument("--amp", type=float, default=8.0, help="click peak / signal RMS")
    ap.add_argument("--bytes", type=int, default=1000)
    ap.add_argument("--frames", type=int, default=20)
    ap.add_argument("--no-combine", action="store_true")
    a = ap.parse_args()
    clicks(a) if a.mode == "clicks" else harq(a)


if __name__ == "__main__":
    main()
