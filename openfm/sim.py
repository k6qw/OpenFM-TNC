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
"""Discrete-event simulation of two link layers sharing a half-duplex
channel (frame level, no audio). Used by the test-suite and handy for
experimenting with protocol timing."""

from __future__ import annotations

import heapq
import random

from . import ofdm
from .link import Callbacks, Link, LinkConfig


class SimStation:
    def __init__(self, medium: "Medium", name: str, cfg: LinkConfig):
        self.medium = medium
        self.name = name
        self.events: list[str] = []
        self.received = bytearray()
        self.ui: list[bytes] = []
        self.link = Link(
            Callbacks(send=self._send, emit=self.events.append, deliver=self.received.extend,
                      busy=self._busy, ui=self.ui.append),
            cfg,
        )
        self.tx_until = 0.0

    def _busy(self):
        return self.medium.busy_for(self)

    def _send(self, frame: bytes, level: int, bw: int):
        self.medium.transmit(self, frame, level, bw)


class Medium:
    def __init__(self, loss: float = 0.0, snr: float = 30.0, seed: int = 1):
        self.now = 0.0
        self.q: list = []
        self.n = 0
        self.stations: list[SimStation] = []
        self.loss = loss
        self.snr = snr
        self.rng = random.Random(seed)
        self.tx: list[tuple[SimStation, float, float]] = []  # (station, start, end)
        self.collisions = 0

    def add(self, name: str, cfg: LinkConfig | None = None) -> SimStation:
        s = SimStation(self, name, cfg or LinkConfig())
        self.stations.append(s)
        return s

    def at(self, t: float, fn):
        self.n += 1
        heapq.heappush(self.q, (t, self.n, fn))

    def busy_for(self, st: SimStation) -> bool:
        return any(s is not st and a <= self.now < b for s, a, b in self.tx)

    def transmit(self, st: SimStation, frame: bytes, level: int, bw: int):
        cfg = st.link.cfg
        start = self.now + cfg.response_delay
        end = start + cfg.txdelay + ofdm.airtime(len(frame), level, bw)
        self.tx.append((st, start, end))

        def done():
            st.link.tx_done(self.now)
            collided = any(s is not st and a < end and b > start for s, a, b in self.tx)
            if collided:
                self.collisions += 1
            for other in self.stations:
                if other is st:
                    continue
                if collided or self.rng.random() < self.loss:
                    continue
                other.link.rx_frame(frame, self.snr + self.rng.gauss(0, 1), self.now)

        self.at(end + 0.05, done)

    def run(self, until: float, stop=None, tick: float = 0.05):
        t = self.now
        while t < until:
            t += tick
            while self.q and self.q[0][0] <= t:
                tt, _, fn = heapq.heappop(self.q)
                self.now = tt
                fn()
            self.now = t
            self.tx = [x for x in self.tx if x[2] > t - 10]
            for s in self.stations:
                s.link.tick(t)
            if stop and stop():
                return True
        return False
