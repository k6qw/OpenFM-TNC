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
"""Frame error rate vs. SNR simulation for every speed level.

Prints, for each level, the frame error rate and the receiver's own SNR
estimate at each channel SNR. Use it to tune ``SNR_THRESHOLDS`` in
``openfm/link.py``.

    python3 tools/simulate.py --bw narrow --frames 20
"""

import argparse
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from openfm import ofdm  # noqa: E402
from openfm.channel import FMAudioChannel  # noqa: E402


def run(level, bw, snr, frames, nbytes, ppm, seed):
    rng = np.random.default_rng(seed)
    high = 3000.0 if bw == ofdm.BW_NARROW else 5000.0
    ch = FMAudioChannel(snr_db=snr, high=high, ppm=ppm, invert=bool(seed & 1), seed=seed)
    ok = 0
    est = []
    for _ in range(frames):
        data = rng.bytes(nbytes)
        sig = ofdm.modulate(data, level, bw)
        audio = ch(np.concatenate([np.zeros(4000, np.float32), sig, np.zeros(4000, np.float32)]))
        d = ofdm.Demodulator()
        got = d.feed(audio)
        if got:
            est.append(got[0].snr_db)
            if got[0].payload == data:
                ok += 1
    return 1 - ok / frames, (np.mean(est) if est else float("nan"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bw", choices=["narrow", "wide"], default="narrow")
    ap.add_argument("--frames", type=int, default=10)
    ap.add_argument("--bytes", type=int, default=400)
    ap.add_argument("--ppm", type=float, default=80.0)
    ap.add_argument("--snr", default="0:36:3", help="start:stop:step in dB")
    a = ap.parse_args()
    bw = ofdm.BW_NARROW if a.bw == "narrow" else ofdm.BW_WIDE
    s0, s1, st = (float(v) for v in a.snr.split(":"))
    snrs = np.arange(s0, s1 + 1e-9, st)
    print("level          " + " ".join(f"{s:6.0f}" for s in snrs) + "   (FER / est. SNR)")
    for lv in range(ofdm.NLEVELS):
        fers, ests = [], []
        for i, s in enumerate(snrs):
            fer, est = run(lv, bw, s, a.frames, a.bytes, a.ppm, seed=1000 * lv + i)
            fers.append(fer)
            ests.append(est)
        print(f"{ofdm.LEVELS[lv].name:<14} " + " ".join(f"{f:6.2f}" for f in fers))
        print(f"{'':<14} " + " ".join(f"{e:6.1f}" for e in ests))


if __name__ == "__main__":
    main()
