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
"""Half-duplex ARQ link layer.

The link layer is "sans-IO": it never touches audio or sockets. The station
feeds it received frames, transmit-complete notifications and clock ticks,
and it calls back to send frames, emit host status lines and deliver data.

Protocol summary
----------------
* Exactly one station is the ISS (information sending station) at a time;
  the other is the IRS. Only the ISS transmits on its own initiative; the
  IRS only replies. Spontaneous (timer-driven) transmissions are deferred
  while the channel is busy.
* The ISS sends DATA frames (stop-and-wait, 8-bit sequence number), the
  IRS answers each with an ACK carrying the SNR it measured, the speed level
  it recommends and a WANT_TURN flag when it has data of its own.
* An ISS with nothing to send polls with IDLE frames (with back-off) so the
  IRS can request the turn.
* Turnover: ISS sends TURN; the peer becomes ISS and starts transmitting.
  The old ISS repeats TURN until it hears the new ISS.
* Disconnect: DISC / DISC_ACK. An IRS that wants to disconnect answers the
  next frame with DISC instead of ACK.
* Control frames always go out at speed level 0 on the narrow carrier set;
  DATA uses the adaptive level and the negotiated bandwidth.
"""

from __future__ import annotations

import enum
import random
from dataclasses import dataclass, field
from typing import Callable

from . import ofdm

# Frame types
CONNECT_REQ = 0x01
CONNECT_ACK = 0x02
DATA = 0x03
ACK = 0x04
IDLE = 0x05
TURN = 0x06
DISC = 0x07
DISC_ACK = 0x08
UI = 0x09  # connectionless (KISS / APRS)

F_WANT_TURN = 0x01

LINK_VERSION = 1

# Minimum receiver SNR estimate (dB) for each speed level (see tools/simulate.py)
SNR_THRESHOLDS = (-99.0, 6.0, 9.0, 12.5, 17.0, 20.5, 23.5, 26.0)


def recommend_level(snr_db: float, max_level: int = ofdm.NLEVELS - 1) -> int:
    lvl = 0
    for i, th in enumerate(SNR_THRESHOLDS):
        if snr_db >= th:
            lvl = i
    return min(lvl, max_level)


class State(enum.Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"  # we called, waiting for CONNECT_ACK
    ACCEPTING = "accepting"  # we answered a call, waiting for first frame
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"


class Role(enum.Enum):
    ISS = "iss"
    IRS = "irs"
    TURNING = "turning"  # we sent TURN and wait to hear the new ISS


@dataclass
class LinkConfig:
    bw: int = ofdm.BW_NARROW
    txdelay: float = 0.20  # s of keyed silence before audio
    response_delay: float = 0.15  # s pause before answering a frame
    connect_retries: int = 6
    data_retries: int = 10
    data_airtime: float = 2.5  # target seconds of airtime per DATA frame
    idle_poll_min: float = 1.0
    idle_poll_max: float = 8.0
    link_timeout: float = 60.0
    max_level: int = ofdm.NLEVELS - 1
    snr_margin: float = 0.0


@dataclass
class Callbacks:
    send: Callable[[bytes, int, int], None]  # frame, level, bw
    emit: Callable[[str], None]  # host status line (without CR)
    deliver: Callable[[bytes], None]  # connected-mode data to host
    busy: Callable[[], bool] = lambda: False  # channel busy (receiving)
    ui: Callable[[bytes], None] = lambda b: None  # connectionless frames


def _calls(*calls: str) -> bytes:
    return b"\0".join(c.upper().encode("ascii", "replace") for c in calls)


def _parse_calls(b: bytes) -> list[str]:
    return [p.decode("ascii", "replace") for p in b.split(b"\0")]


@dataclass
class _Outstanding:
    frame: bytes
    level: int
    bw: int
    is_data: bool = False
    chunk_len: int = 0


@dataclass
class Link:
    cb: Callbacks
    cfg: LinkConfig = field(default_factory=LinkConfig)

    def __post_init__(self):
        self.mycalls: list[str] = []
        self.listen = True
        self.txbuf = bytearray()
        self._reset()
        self.bytes_sent = 0
        self.bytes_received = 0

    # ------------------------------------------------------------------
    # state helpers
    # ------------------------------------------------------------------
    def _reset(self):
        self.state = State.DISCONNECTED
        self.role = Role.IRS
        self.sid = 0
        self.local = ""
        self.remote = ""
        self.caller = ""
        self.callee = ""
        self.bw = ofdm.BW_NARROW
        self.level = 0
        self.tx_seq = 0
        self.rx_expected = 0
        self.out: _Outstanding | None = None
        self.waiting = False
        self.deadline: float | None = None
        self.retries = 0
        self.fails = 0
        self.confirmed = True
        self.remote_wants_turn = False
        self.frames_since_turn_req = 0
        self.disc_requested = False
        self.next_poll = 0.0
        self.poll_interval = self.cfg.idle_poll_min
        self.last_heard = 0.0
        self.transmitting = False
        self.last_snr = 0.0
        self._announced_level = -1

    @property
    def connected(self) -> bool:
        return self.state in (State.CONNECTED, State.DISCONNECTING)

    def _response_timeout(self) -> float:
        ack_air = ofdm.airtime(8, 0, ofdm.BW_NARROW)
        return self.cfg.response_delay + self.cfg.txdelay + ack_air + 1.5

    def _turn_timeout(self) -> float:
        data_air = self.cfg.data_airtime + 0.5
        return self.cfg.response_delay + self.cfg.txdelay + data_air + 2.0

    def _send(self, frame: bytes, level: int = 0, bw: int = ofdm.BW_NARROW, *, expect_reply: bool):
        self.waiting = expect_reply
        self.deadline = None  # armed when the transmission completes
        self.transmitting = True
        self.cb.send(frame, level, bw)

    def _arm(self, now: float, timeout: float):
        self.deadline = now + timeout

    # ------------------------------------------------------------------
    # host interface
    # ------------------------------------------------------------------
    def host_connect(self, src: str, dst: str, now: float) -> bool:
        if self.state != State.DISCONNECTED:
            return False
        self._reset()
        self.state = State.CONNECTING
        self.sid = random.randint(1, 255)
        self.local, self.remote = src.upper(), dst.upper()
        self.caller, self.callee = self.local, self.remote
        self.retries = 0
        self._send_connect_req()
        return True

    def _send_connect_req(self):
        f = bytes([CONNECT_REQ, self.sid, LINK_VERSION, self.cfg.bw]) + _calls(self.local, self.remote)
        self.out = _Outstanding(f, 0, ofdm.BW_NARROW)
        self._send(f, expect_reply=True)

    def host_disconnect(self, now: float):
        if self.state == State.CONNECTING:
            self._finish("DISCONNECTED")
        elif self.state == State.ACCEPTING:
            self._finish("CANCELPENDING")
        elif self.connected:
            self.disc_requested = True
        else:
            self.cb.emit("DISCONNECTED")

    def host_abort(self, now: float):
        was = self.state
        self._finish("DISCONNECTED" if was != State.ACCEPTING else "CANCELPENDING")
        self.txbuf.clear()
        self.cb.emit("BUFFER 0")

    def host_data(self, data: bytes):
        self.txbuf += data
        self.cb.emit(f"BUFFER {len(self.txbuf)}")

    def clear_txbuffer(self):
        self.txbuf.clear()
        self.cb.emit("BUFFER 0")

    def send_ui(self, payload: bytes):
        """Connectionless frame (KISS); sent immediately at level 0."""
        self.cb.send(bytes([UI]) + payload, 0, ofdm.BW_NARROW)

    def _finish(self, msg: str | None):
        if msg:
            self.cb.emit(msg)
        mycalls, listen = self.mycalls, self.listen
        keep = self.transmitting
        self._reset()
        self.transmitting = keep
        self.mycalls, self.listen = mycalls, listen

    # ------------------------------------------------------------------
    # events from the station
    # ------------------------------------------------------------------
    def tx_done(self, now: float):
        self.transmitting = False
        if self.waiting:
            if self.state in (State.CONNECTING,):
                self._arm(now, self._response_timeout())
            elif self.role == Role.TURNING:
                self._arm(now, self._turn_timeout())
            elif self.state == State.DISCONNECTING:
                self._arm(now, self._response_timeout())
            elif self.role == Role.ISS and not self.confirmed:
                self._arm(now, 2 * self._turn_timeout())
            else:
                self._arm(now, self._response_timeout())
        elif self.state == State.ACCEPTING:
            self._arm(now, self._turn_timeout() + self._response_timeout())

    def tick(self, now: float):
        if self.transmitting:
            return
        if self.deadline is not None and now >= self.deadline:
            if self.cb.busy():
                self.deadline = now + 0.2
                return
            self.deadline = None
            self._timeout(now)
            return
        if self.connected and not self.waiting:
            if self.role == Role.ISS:
                self._iss_pump(now)
            elif now - self.last_heard > self.cfg.link_timeout:
                self._finish("DISCONNECTED")

    def _timeout(self, now: float):
        st = self.state
        if st == State.CONNECTING:
            self.retries += 1
            if self.retries >= self.cfg.connect_retries:
                self._finish("DISCONNECTED")
                return
            self._send_connect_req()
        elif st == State.ACCEPTING:
            self._finish("CANCELPENDING")
        elif st == State.DISCONNECTING:
            self.retries += 1
            if self.retries >= 3:
                self._finish("DISCONNECTED")
                return
            self._send(bytes([DISC, self.sid]), expect_reply=True)
        elif self.role == Role.TURNING:
            self.retries += 1
            if self.retries >= self.cfg.data_retries:
                self._finish("DISCONNECTED")
                return
            self._send(bytes([TURN, self.sid, 0]), expect_reply=True)
        elif self.role == Role.ISS:
            self.retries += 1
            self.fails += 1
            if self.retries >= self.cfg.data_retries:
                self._finish("DISCONNECTED")
                return
            # Keep the level for two retries: the receiver soft-combines
            # identical copies, so a third copy at the same level is usually
            # worth more than a fresh copy at a slower level.
            if self.fails >= 3 and self.level > 0:
                self.level -= 1
                self.fails = 0
                self._announce_level()
            o = self.out
            if o is None:
                self.waiting = False
                return
            lvl = min(o.level, self.level) if o.is_data else 0
            self.out = _Outstanding(o.frame, lvl, o.bw, o.is_data, o.chunk_len)
            self._send(o.frame, lvl, o.bw, expect_reply=True)

    # ------------------------------------------------------------------
    # ISS behaviour
    # ------------------------------------------------------------------
    def _announce_level(self):
        if self.level != self._announced_level:
            self._announced_level = self.level
            rate = int(ofdm.net_bitrate(self.level, self.bw))
            self.cb.emit(f"BITRATE ({self.level}) {rate} bps")

    def _iss_pump(self, now: float):
        if self.transmitting:
            return
        if self.disc_requested and not self.txbuf:
            self.state = State.DISCONNECTING
            self.retries = 0
            self._send(bytes([DISC, self.sid]), expect_reply=True)
            return
        if self.remote_wants_turn and (not self.txbuf or self.frames_since_turn_req >= 4):
            self.role = Role.TURNING
            self.retries = 0
            self.remote_wants_turn = False
            self._send(bytes([TURN, self.sid, 0]), expect_reply=True)
            return
        if self.txbuf:
            maxlen = ofdm.max_payload_for_airtime(self.level, self.bw, self.cfg.data_airtime) - 4
            chunk = bytes(self.txbuf[:maxlen])
            f = bytes([DATA, self.sid, self.tx_seq, 0]) + chunk
            self.out = _Outstanding(f, self.level, self.bw, True, len(chunk))
            self.retries = 0
            if self.remote_wants_turn:
                self.frames_since_turn_req += 1
            self._send(f, self.level, self.bw, expect_reply=True)
            self.poll_interval = self.cfg.idle_poll_min
            return
        if now >= self.next_poll:
            f = bytes([IDLE, self.sid, self.tx_seq, 0])
            self.out = _Outstanding(f, 0, ofdm.BW_NARROW)
            self.retries = 0
            self._send(f, expect_reply=True)

    def _on_ack(self, f: bytes, snr: float, now: float):
        if len(f) < 6 or not self.waiting:
            return
        ackseq, flags, rec, rsnr = f[2], f[3], f[4], f[5]
        self.waiting = False
        self.deadline = None
        self.retries = 0
        self.fails = 0
        self.confirmed = True
        o = self.out
        if o is not None and o.is_data and ackseq == self.tx_seq:
            del self.txbuf[: o.chunk_len]
            self.bytes_sent += o.chunk_len
            self.tx_seq = (self.tx_seq + 1) & 0xFF
            self.cb.emit(f"BUFFER {len(self.txbuf)}")
            self.poll_interval = self.cfg.idle_poll_min
            self.next_poll = now + self.poll_interval
        elif o is not None and not o.is_data:
            self.next_poll = now + self.poll_interval
            self.poll_interval = min(self.cfg.idle_poll_max, self.poll_interval * 2)
        self.out = None
        want = bool(flags & F_WANT_TURN)
        if want and not self.remote_wants_turn:
            self.frames_since_turn_req = 0
            self.poll_interval = self.cfg.idle_poll_min
            self.next_poll = now
        self.remote_wants_turn = want
        new_level = min(rec, self.level + 1, self.cfg.max_level)
        if new_level != self.level:
            self.level = new_level
        self._announce_level()

    # ------------------------------------------------------------------
    # IRS behaviour
    # ------------------------------------------------------------------
    def _ack(self, ackseq: int):
        rec = recommend_level(self.last_snr - self.cfg.snr_margin, self.cfg.max_level)
        snr_q = max(0, min(255, int(round(self.last_snr * 2)) + 40))
        if self.disc_requested:
            self.state = State.DISCONNECTING
            self.retries = 0
            self._send(bytes([DISC, self.sid]), expect_reply=True)
            return
        flags = F_WANT_TURN if self.txbuf else 0
        self._send(bytes([ACK, self.sid, ackseq, flags, rec, snr_q]), expect_reply=False)

    def _become_irs(self):
        if self.role != Role.IRS:
            self.role = Role.IRS
            self.waiting = False
            self.deadline = None
            self.retries = 0

    # ------------------------------------------------------------------
    # receive path
    # ------------------------------------------------------------------
    def rx_frame(self, f: bytes, snr: float, now: float):
        if not f:
            return
        t = f[0]
        if t == UI:
            self.cb.ui(f[1:])
            return
        if len(f) < 2:
            return
        sid = f[1]
        if t == CONNECT_REQ:
            self._on_connect_req(f, snr, now)
            return
        if self.state == State.DISCONNECTED or sid != self.sid:
            return
        self.last_heard = now
        self.last_snr = snr
        if self.connected or self.state == State.ACCEPTING:
            self.cb.emit(f"SN {snr:.1f}")

        if t == CONNECT_ACK and self.state == State.CONNECTING:
            self.bw = min(f[3], self.cfg.bw)
            self.state = State.CONNECTED
            self.role = Role.ISS
            self.waiting = False
            self.deadline = None
            self.level = min(f[2], self.cfg.max_level)
            self.next_poll = now
            self.cb.emit(f"CONNECTED {self.caller} {self.callee}")
            self._announce_level()
            return

        if self.state == State.ACCEPTING and t in (DATA, IDLE, TURN, DISC):
            self.state = State.CONNECTED
            self.deadline = None
            self.cb.emit(f"CONNECTED {self.caller} {self.callee}")
            self._announce_level()

        if t == DISC:
            self._send(bytes([DISC_ACK, self.sid]), expect_reply=False)
            self._finish("DISCONNECTED")
            return
        if t == DISC_ACK:
            if self.state == State.DISCONNECTING:
                self._finish("DISCONNECTED")
            return

        if t in (DATA, IDLE):
            if self.role == Role.ISS:
                if self.confirmed:
                    return  # stray / out-of-turn frame
                # should not happen: both ISS; yield to the peer
            self._become_irs()
            if t == DATA and len(f) >= 4:
                seq = f[2]
                if seq == self.rx_expected:
                    data = f[4:]
                    self.rx_expected = (self.rx_expected + 1) & 0xFF
                    self.bytes_received += len(data)
                    if data:
                        self.cb.deliver(data)
                self._ack(seq)
            else:
                self._ack((self.rx_expected - 1) & 0xFF)
            return

        if t == ACK:
            if self.role == Role.ISS:
                self._on_ack(f, snr, now)
            return

        if t == TURN:
            if self.role == Role.ISS and not self.confirmed and self.waiting and self.out is not None:
                # the peer did not hear us: repeat immediately
                self._send(self.out.frame, self.out.level, self.out.bw, expect_reply=True)
                return
            if self.role == Role.IRS or self.role == Role.ISS:
                self.role = Role.ISS
                self.confirmed = False
                self.waiting = False
                self.deadline = None
                self.out = None
                self.retries = 0
                self.fails = 0
                self.remote_wants_turn = False
                self.level = recommend_level(snr - self.cfg.snr_margin, self.cfg.max_level)
                self._announce_level()
                self.next_poll = now
                self._iss_pump(now)
            return

    def _on_connect_req(self, f: bytes, snr: float, now: float):
        if len(f) < 5:
            return
        sid, ver, bw = f[1], f[2], f[3]
        if ver != LINK_VERSION:
            return
        calls = _parse_calls(f[4:])
        if len(calls) < 2:
            return
        src, dst = calls[0], calls[1]
        if self.state == State.ACCEPTING and sid == self.sid:
            self._send_connect_ack(snr)
            return
        if self.state == State.CONNECTED and sid == self.sid and self.role == Role.IRS and self.rx_expected == 0:
            self._send_connect_ack(snr)
            return
        if self.state != State.DISCONNECTED or not self.listen:
            return
        if dst.upper() not in (c.upper() for c in self.mycalls):
            return
        self._reset()
        self.state = State.ACCEPTING
        self.role = Role.IRS
        self.sid = sid
        self.local, self.remote = dst.upper(), src.upper()
        self.caller, self.callee = self.remote, self.local
        self.bw = min(bw, self.cfg.bw)
        self.last_heard = now
        self.last_snr = snr
        self.cb.emit("PENDING")
        self._send_connect_ack(snr)

    def _send_connect_ack(self, snr: float):
        rec = recommend_level(snr - self.cfg.snr_margin, self.cfg.max_level)
        f = bytes([CONNECT_ACK, self.sid, rec, self.bw]) + _calls(self.remote, self.local)
        self._send(f, expect_reply=False)

    # ------------------------------------------------------------------
    def on_decode_error(self, now: float):
        """A frame was detected but failed its CRC (no action needed)."""
        pass
