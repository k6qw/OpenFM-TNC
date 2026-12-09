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
"""Push-to-talk control.

Specs accepted by :func:`make_ptt`::

    none | vox                     no keying (VOX, or the host keys on "PTT ON")
    serial:/dev/ttyUSB0[:rts|dtr][:invert]
    rigctld[:host[:port]]          Hamlib network daemon (default localhost:4532)
    cm108:/dev/hidrawN[:gpio]      CM108/CM119 USB sound fob GPIO (default 3)
"""

from __future__ import annotations

import logging
import socket

log = logging.getLogger(__name__)


class Ptt:
    def set(self, on: bool) -> None:
        pass

    def close(self) -> None:
        pass


class SerialPtt(Ptt):
    def __init__(self, port: str, line: str = "rts", invert: bool = False):
        import serial

        self.s = serial.Serial()
        self.s.port = port
        self.s.rts = False
        self.s.dtr = False
        self.s.open()
        self.line = line
        self.invert = invert
        self.set(False)

    def set(self, on):
        v = on != self.invert
        if self.line == "dtr":
            self.s.dtr = v
        else:
            self.s.rts = v

    def close(self):
        self.set(False)
        self.s.close()


class RigctldPtt(Ptt):
    def __init__(self, host: str = "127.0.0.1", port: int = 4532):
        self.addr = (host, port)
        self.sock = socket.create_connection(self.addr, timeout=2)

    def set(self, on):
        try:
            self.sock.sendall(b"T 1\n" if on else b"T 0\n")
            self.sock.recv(64)
        except OSError as e:
            log.warning("rigctld PTT error: %s", e)
            try:
                self.sock = socket.create_connection(self.addr, timeout=2)
            except OSError:
                pass

    def close(self):
        self.set(False)
        self.sock.close()


class Cm108Ptt(Ptt):
    def __init__(self, dev: str, gpio: int = 3):
        self.f = open(dev, "wb", buffering=0)
        self.mask = 1 << (gpio - 1)

    def set(self, on):
        # HID output report: [report id, 0, gpio data, gpio direction, 0]
        self.f.write(bytes([0, 0, self.mask if on else 0, self.mask, 0]))

    def close(self):
        self.set(False)
        self.f.close()


def make_ptt(spec: str | None) -> Ptt:
    if not spec or spec in ("none", "vox"):
        return Ptt()
    parts = spec.split(":")
    kind = parts[0]
    if kind == "serial":
        line = "rts"
        invert = False
        for p in parts[2:]:
            if p in ("rts", "dtr"):
                line = p
            elif p == "invert":
                invert = True
        return SerialPtt(parts[1], line, invert)
    if kind == "rigctld":
        host = parts[1] if len(parts) > 1 and parts[1] else "127.0.0.1"
        port = int(parts[2]) if len(parts) > 2 else 4532
        return RigctldPtt(host, port)
    if kind == "cm108":
        return Cm108Ptt(parts[1], int(parts[2]) if len(parts) > 2 else 3)
    raise ValueError(f"unknown PTT spec {spec!r}")
