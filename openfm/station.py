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
"""The running TNC: audio + modem + link layer + TCP host interfaces.

Host interface (compatible with the command set used by Winlink clients
for soundcard ARQ TNCs):

* command port (default 8300): CR-terminated ASCII commands/responses,
* data port (command port + 1): raw connected-mode data,
* KISS port (default 8100): KISS-over-TCP for connectionless AX.25 (APRS).
"""

from __future__ import annotations

import asyncio
import logging
import queue
import random
import threading
import time
from dataclasses import dataclass

import numpy as np

from . import __version__, ofdm
from .audio import AudioBackend
from .link import Callbacks, Link, LinkConfig, State
from .ptt import Ptt

log = logging.getLogger(__name__)

FEND, FESC, TFEND, TFESC = 0xC0, 0xDB, 0xDC, 0xDD


def kiss_escape(b: bytes) -> bytes:
    return b.replace(bytes([FESC]), bytes([FESC, TFESC])).replace(bytes([FEND]), bytes([FESC, TFEND]))


def kiss_unescape(b: bytes) -> bytes:
    out = bytearray()
    esc = False
    for c in b:
        if esc:
            out.append(FEND if c == TFEND else FESC if c == TFESC else c)
            esc = False
        elif c == FESC:
            esc = True
        else:
            out.append(c)
    return bytes(out)


class BusyDetector:
    """Energy-based channel activity detector (in-band power vs noise floor)."""

    def __init__(self):
        self.floor = None
        self.on = False
        self._above = 0
        self._below = 0
        f = np.fft.rfftfreq(960, 1 / ofdm.FS)
        self._band = (f >= 300) & (f <= 3000)

    def update(self, block: np.ndarray) -> bool:
        if len(block) != 960:
            return self.on
        p = float(np.sum(np.abs(np.fft.rfft(block))[self._band] ** 2)) + 1e-12
        if self.floor is None:
            self.floor = p
        self.floor = min(self.floor * 1.003, p) if p < self.floor * 50 else self.floor * 1.003
        if p > 6 * self.floor:
            self._above += 1
            self._below = 0
        else:
            self._below += 1
            self._above = 0
        if not self.on and self._above >= 10:
            self.on = True
        elif self.on and self._below >= 25:
            self.on = False
        return self.on


@dataclass
class StationConfig:
    host: str = "127.0.0.1"
    cmd_port: int = 8300
    kiss_port: int = 8100
    link: LinkConfig = None
    tx_tail: float = 0.03
    rx_holdoff: float = 0.05

    def __post_init__(self):
        if self.link is None:
            self.link = LinkConfig()


class Station:
    def __init__(self, cfg: StationConfig, audio: AudioBackend, ptt: Ptt | None = None):
        self.cfg = cfg
        self.audio = audio
        self.ptt = ptt or Ptt()
        self.demod = ofdm.Demodulator()
        self.busy_det = BusyDetector()
        self.link = Link(Callbacks(send=self._link_send, emit=self._emit, deliver=self._deliver,
                                   busy=self._is_busy, ui=self._ui_rx), cfg.link)
        self._cmd_writers: list[asyncio.StreamWriter] = []
        self._data_writers: list[asyncio.StreamWriter] = []
        self._kiss_writers: list[asyncio.StreamWriter] = []
        self._data_backlog = bytearray()
        self._txq: asyncio.Queue | None = None
        self._uiq: list[bytes] = []
        self._rxq: queue.Queue = queue.Queue()
        self._tx_active = threading.Event()
        self._rx_mute_until = 0.0
        self._busy_reported = False
        self._channel_busy = False
        self._stop = threading.Event()
        self._servers = []
        self.loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------------
    # link callbacks (event loop thread)
    # ------------------------------------------------------------------
    def _now(self) -> float:
        return time.monotonic()

    def _emit(self, line: str):
        log.info("> %s", line)
        data = (line + "\r").encode()
        for w in list(self._cmd_writers):
            try:
                w.write(data)
            except Exception:
                self._cmd_writers.remove(w)

    def _deliver(self, data: bytes):
        if not self._data_writers:
            self._data_backlog += data
            return
        for w in list(self._data_writers):
            try:
                w.write(data)
            except Exception:
                self._data_writers.remove(w)

    def _ui_rx(self, ax25: bytes):
        frame = bytes([FEND, 0x00]) + kiss_escape(ax25) + bytes([FEND])
        for w in list(self._kiss_writers):
            try:
                w.write(frame)
            except Exception:
                self._kiss_writers.remove(w)

    def _is_busy(self) -> bool:
        return self.demod.busy or self._channel_busy

    def _link_send(self, frame: bytes, level: int, bw: int):
        self._txq.put_nowait((frame, level, bw))

    # ------------------------------------------------------------------
    # audio receive thread
    # ------------------------------------------------------------------
    def _on_audio(self, block: np.ndarray):
        self._rxq.put(block)

    def _rx_thread(self):
        while not self._stop.is_set():
            try:
                block = self._rxq.get(timeout=0.2)
            except queue.Empty:
                continue
            if self._tx_active.is_set() or time.monotonic() < self._rx_mute_until:
                if self.demod.busy or self.demod._buf.size:
                    self.demod.reset()
                continue
            try:
                frames = self.demod.feed(block)
            except Exception:
                log.exception("demodulator error")
                self.demod.reset()
                frames = []
            busy = self.busy_det.update(block) or self.demod.busy
            if busy != self._channel_busy:
                self._channel_busy = busy
                self.loop.call_soon_threadsafe(self._busy_changed, busy)
            for f in frames:
                self.loop.call_soon_threadsafe(self._on_frame, f)

    def _busy_changed(self, busy: bool):
        if busy != self._busy_reported and not self.link.connected:
            self._busy_reported = busy
            self._emit("BUSY ON" if busy else "BUSY OFF")
        elif not busy and self._busy_reported:
            self._busy_reported = False
            self._emit("BUSY OFF")

    def _on_frame(self, f: ofdm.RxFrame):
        if f.payload is None:
            log.debug("CRC error (level %d, SNR %.1f dB)", f.level, f.snr_db)
            self.link.on_decode_error(self._now())
            return
        log.debug("rx %d bytes level %d SNR %.1f", len(f.payload), f.level, f.snr_db)
        self.link.rx_frame(f.payload, f.snr_db, self._now())

    # ------------------------------------------------------------------
    # transmitter
    # ------------------------------------------------------------------
    async def _tx_task(self):
        lc = self.cfg.link
        while True:
            frame, level, bw = await self._txq.get()
            await asyncio.sleep(lc.response_delay)
            sig = ofdm.modulate(frame, level, bw)
            lead = np.zeros(int(lc.txdelay * ofdm.FS), np.float32)
            tail = np.zeros(int(self.cfg.tx_tail * ofdm.FS), np.float32)
            self._tx_active.set()
            try:
                self.ptt.set(True)
            except Exception:
                log.exception("PTT on failed")
            self._emit("PTT ON")
            try:
                await self.audio.play(np.concatenate([lead, sig, tail]))
            finally:
                try:
                    self.ptt.set(False)
                except Exception:
                    log.exception("PTT off failed")
                self._emit("PTT OFF")
                self._rx_mute_until = time.monotonic() + self.cfg.rx_holdoff
                self._tx_active.clear()
            if self._txq.empty():
                self.link.tx_done(self._now())

    async def _tick_task(self):
        last_alive = self._now()
        while True:
            await asyncio.sleep(0.05)
            now = self._now()
            self.link.tick(now)
            if self._uiq and self.link.state == State.DISCONNECTED and not self.link.transmitting \
                    and not self._is_busy() and self._txq.empty() and random.random() < 0.25:
                self.link.send_ui(self._uiq.pop(0))
            if now - last_alive > 60:
                last_alive = now
                self._emit("IAMALIVE")

    # ------------------------------------------------------------------
    # command interface
    # ------------------------------------------------------------------
    def handle_command(self, line: str) -> str | None:
        parts = line.strip().split()
        if not parts:
            return None
        cmd = parts[0].upper()
        args = parts[1:]
        now = self._now()
        L = self.link
        if cmd == "MYCALL":
            if not args:
                return "WRONG"
            L.mycalls = [a.upper() for a in args[:5]]
            return "OK"
        if cmd == "LISTEN":
            if args and args[0].upper() in ("ON", "OFF"):
                L.listen = args[0].upper() == "ON"
                return "OK"
            if args and args[0].upper() == "CQ":
                return "OK"
            return "WRONG"
        if cmd == "CONNECT":
            if len(args) < 2 or (len(args) > 2 and args[2].upper() == "VIA"):
                return "WRONG"
            if L.state != State.DISCONNECTED:
                return "WRONG"
            L.host_connect(args[0], args[1], now)
            return "OK"
        if cmd == "DISCONNECT":
            L.host_disconnect(now)
            return "OK"
        if cmd == "ABORT" or cmd == "DIRTYDISCONNECT":
            L.host_abort(now)
            return "OK"
        if cmd == "VERSION":
            return f"VERSION OpenFM-TNC {__version__}"
        if cmd == "CLEANTXBUFFER":
            L.clear_txbuffer()
            return "OK"
        if cmd == "BUFFER":
            return f"BUFFER {len(L.txbuf)}"
        if cmd == "BW" or cmd == "BANDWIDTH":
            if args and args[0].upper() in ("NARROW", "WIDE"):
                self.cfg.link.bw = ofdm.BW_WIDE if args[0].upper() == "WIDE" else ofdm.BW_NARROW
                return "OK"
            return f"BW {ofdm.BW_NAMES[self.cfg.link.bw]}"
        if cmd in ("BW500", "BW2300", "BW2750", "COMPRESSION", "CHAT", "PUBLIC", "CWID",
                   "WINLINK", "P2P", "ENCRYPTION", "TUNE", "MONITOR"):
            return "OK"
        if cmd == "STATUS":
            return (f"STATUS {L.state.value} {L.role.value if L.connected else '-'} "
                    f"level={L.level} bw={ofdm.BW_NAMES[L.bw]} txbuf={len(L.txbuf)} "
                    f"rx_ok={self.demod.frames_ok} rx_bad={self.demod.frames_bad}")
        return "WRONG"

    async def _cmd_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._cmd_writers.append(writer)
        log.info("command client connected")
        buf = b""
        try:
            while True:
                chunk = await reader.read(1024)
                if not chunk:
                    break
                buf += chunk
                while True:
                    i = min((p for p in (buf.find(b"\r"), buf.find(b"\n")) if p >= 0), default=-1)
                    if i < 0:
                        break
                    line, buf = buf[:i].decode("ascii", "replace"), buf[i + 1 :]
                    if not line.strip():
                        continue
                    log.info("< %s", line)
                    resp = self.handle_command(line)
                    if resp:
                        log.info("> %s", resp)
                        writer.write((resp + "\r").encode())
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            if writer in self._cmd_writers:
                self._cmd_writers.remove(writer)
            writer.close()
            log.info("command client disconnected")

    async def _data_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._data_writers.append(writer)
        if self._data_backlog:
            writer.write(bytes(self._data_backlog))
            self._data_backlog.clear()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                self.link.host_data(chunk)
        except ConnectionError:
            pass
        finally:
            if writer in self._data_writers:
                self._data_writers.remove(writer)
            writer.close()

    async def _kiss_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._kiss_writers.append(writer)
        buf = b""
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    s = buf.find(bytes([FEND]))
                    if s < 0:
                        buf = b""
                        break
                    e = buf.find(bytes([FEND]), s + 1)
                    if e < 0:
                        buf = buf[s:]
                        break
                    raw, buf = buf[s + 1 : e], buf[e:]
                    if not raw:
                        continue
                    if raw[0] & 0x0F == 0x00:
                        payload = kiss_unescape(raw[1:])
                        if payload and len(payload) <= 512:
                            self._uiq.append(payload)
        except ConnectionError:
            pass
        finally:
            if writer in self._kiss_writers:
                self._kiss_writers.remove(writer)
            writer.close()

    # ------------------------------------------------------------------
    async def run(self):
        self.loop = asyncio.get_running_loop()
        self._txq = asyncio.Queue()
        c = self.cfg
        self._servers.append(await asyncio.start_server(self._cmd_client, c.host, c.cmd_port))
        self._servers.append(await asyncio.start_server(self._data_client, c.host, c.cmd_port + 1))
        if c.kiss_port:
            self._servers.append(await asyncio.start_server(self._kiss_client, c.host, c.kiss_port))
        log.info("OpenFM-TNC %s: command %s:%d, data %d, KISS %s", __version__, c.host, c.cmd_port,
                 c.cmd_port + 1, c.kiss_port or "off")
        threading.Thread(target=self._rx_thread, name="rx", daemon=True).start()
        self.audio.start(self._on_audio, self.loop)
        tasks = [asyncio.create_task(self._tx_task()), asyncio.create_task(self._tick_task())]
        try:
            await asyncio.gather(*tasks)
        finally:
            self.close()

    def close(self):
        self._stop.set()
        for s in self._servers:
            s.close()
        try:
            self.ptt.set(False)
        except Exception:
            pass
        self.audio.close()
        self.ptt.close()
