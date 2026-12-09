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
"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from . import __version__, ofdm
from .audio import SoundDeviceAudio, UdpAudio, list_devices
from .link import LinkConfig
from .ptt import make_ptt
from .station import Station, StationConfig


def _device(v):
    if v is None:
        return None
    try:
        return int(v)
    except ValueError:
        return v


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="openfm-tnc",
        description="OFDM/ARQ soundcard modem and TNC for FM radios (GPLv3).",
    )
    ap.add_argument("--version", action="version", version=f"OpenFM-TNC {__version__}")
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    ap.add_argument("--cmd-port", type=int, default=8300, help="command port; data port is +1 (default 8300)")
    ap.add_argument("--kiss-port", type=int, default=8100, help="KISS TCP port, 0 to disable (default 8100)")
    ap.add_argument("--audio", default="sd",
                    help="'sd' for the sound card, or udp:LOCALPORT:PEERHOST:PEERPORT virtual cable")
    ap.add_argument("--input-device", help="sound card input device (index or name)")
    ap.add_argument("--output-device", help="sound card output device (index or name)")
    ap.add_argument("--list-devices", action="store_true", help="list sound devices and exit")
    ap.add_argument("--drive", type=float, default=1.0, help="output level multiplier 0..1 (default 1.0)")
    ap.add_argument("--ptt", default="none",
                    help="none | serial:/dev/ttyUSB0[:rts|dtr][:invert] | rigctld[:host[:port]] | cm108:/dev/hidrawN[:gpio]")
    ap.add_argument("--bw", choices=["narrow", "wide"], default="narrow",
                    help="narrow: 0.5-2.7 kHz (any FM radio); wide: 0.5-4.7 kHz (flat 9600 data port)")
    ap.add_argument("--txdelay", type=int, default=200, help="ms between PTT and audio (default 200)")
    ap.add_argument("--response-delay", type=int, default=150, help="ms to wait before answering (default 150)")
    ap.add_argument("--max-level", type=int, default=ofdm.NLEVELS - 1, choices=range(ofdm.NLEVELS),
                    help="highest speed level allowed")
    ap.add_argument("--snr-margin", type=float, default=0.0, help="extra dB margin for speed selection")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.list_devices:
        print(list_devices())
        return
    logging.basicConfig(level=logging.WARNING - 10 * min(a.verbose, 2),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    lc = LinkConfig(bw=ofdm.BW_WIDE if a.bw == "wide" else ofdm.BW_NARROW,
                    txdelay=a.txdelay / 1000, response_delay=a.response_delay / 1000,
                    max_level=a.max_level, snr_margin=a.snr_margin)
    cfg = StationConfig(host=a.host, cmd_port=a.cmd_port, kiss_port=a.kiss_port, link=lc)
    if a.audio == "sd":
        try:
            audio = SoundDeviceAudio(_device(a.input_device), _device(a.output_device), a.drive)
        except ImportError:
            sys.exit("python-sounddevice is required for sound card audio: pip install sounddevice")
    elif a.audio.startswith("udp:"):
        _, lport, phost, pport = a.audio.split(":")
        audio = UdpAudio(int(lport), phost, int(pport))
    else:
        sys.exit(f"unknown audio backend {a.audio!r}")
    ptt = make_ptt(a.ptt)
    station = Station(cfg, audio, ptt)
    try:
        asyncio.run(station.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
