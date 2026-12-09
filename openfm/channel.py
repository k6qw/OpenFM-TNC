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
"""Simple audio channel models used for testing and calibration."""

from __future__ import annotations

import numpy as np
from scipy.signal import butter, lfilter, resample_poly

from .ofdm import FS, TARGET_RMS


class FMAudioChannel:
    """Approximation of a voice FM radio audio path (mic -> speaker).

    * band-pass filter (default 300-3000 Hz, the narrow-band voice path),
    * optional pre-/de-emphasis mismatch tilt,
    * sound-card sample-clock offset (ppm),
    * polarity inversion,
    * additive white noise at a given SNR referred to the signal power,
    * FM threshold "clicks": impulses (Poisson, ``clicks_per_s``) shaped by the
      audio filter, with peak ``click_amp`` times the signal RMS.
    """

    def __init__(self, snr_db=30.0, low=300.0, high=3000.0, ppm=0.0, invert=False,
                 tilt=False, seed=None, clicks_per_s=0.0, click_amp=8.0):
        self.snr_db = snr_db
        self.clicks_per_s = clicks_per_s
        self.click_amp = click_amp
        self.ppm = ppm
        self.invert = invert
        self.tilt = tilt
        self.rng = np.random.default_rng(seed)
        self.b, self.a = butter(4, [low / (FS / 2), min(high, FS / 2 - 100) / (FS / 2)], btype="band")

    def __call__(self, x: np.ndarray) -> np.ndarray:
        y = lfilter(self.b, self.a, x)
        if self.tilt:
            # one pole de-emphasis without matching pre-emphasis (750 us)
            alpha = np.exp(-1.0 / (FS * 750e-6))
            y = lfilter([1 - alpha], [1, -alpha], y) * 4.0
        if self.ppm:
            up = 1_000_000
            down = int(round(up * (1 + self.ppm * 1e-6)))
            from math import gcd
            g = gcd(up, down)
            y = resample_poly(y, up // g, down // g)
        if self.invert:
            y = -y
        if self.clicks_per_s > 0:
            imp = np.zeros(256)
            imp[0] = 1.0
            shape = lfilter(self.b, self.a, imp)
            shape /= np.max(np.abs(shape))
            n = self.rng.poisson(self.clicks_per_s * len(y) / FS)
            for t in self.rng.integers(0, max(1, len(y) - len(shape)), n):
                amp = self.click_amp * TARGET_RMS * self.rng.uniform(0.5, 1.5) * self.rng.choice([-1, 1])
                y[t : t + len(shape)] += amp * shape
        sig_p = TARGET_RMS**2
        noise = self.rng.normal(0.0, np.sqrt(sig_p / 10 ** (self.snr_db / 10)), len(y))
        return (y + noise).astype(np.float32)
