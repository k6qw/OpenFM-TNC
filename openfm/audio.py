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
"""Audio back-ends.

Every back-end delivers 48 kHz mono float32 input blocks to a callback (from
its own thread) and plays complete transmissions through ``play()``, an
awaitable that resolves once the audio has left the output.
"""

from __future__ import annotations

import asyncio
import collections
import socket
import threading
import time
from typing import Callable

import numpy as np

from .ofdm import FS

BLOCK = 960  # 20 ms
_PREFILL = 3  # UDP cable jitter buffer, in blocks


class AudioBackend:
    def start(self, on_input: Callable[[np.ndarray], None], loop: asyncio.AbstractEventLoop):
        raise NotImplementedError

    async def play(self, samples: np.ndarray) -> None:
        raise NotImplementedError

    def close(self):
        pass


class _TxBuffer:
    """Thread-safe FIFO of samples with completion notification."""

    def __init__(self):
        self._lock = threading.Lock()
        self._chunks: collections.deque = collections.deque()
        self._waiters: list = []  # (remaining_samples_until_done, future, loop)
        self._queued = 0

    def push(self, samples: np.ndarray, fut: asyncio.Future, loop):
        with self._lock:
            self._chunks.append(np.asarray(samples, dtype=np.float32))
            self._queued += len(samples)
            self._waiters.append([self._queued, fut, loop])

    def pull(self, n: int) -> np.ndarray:
        out = np.zeros(n, dtype=np.float32)
        got = 0
        done = []
        with self._lock:
            while got < n and self._chunks:
                c = self._chunks[0]
                take = min(n - got, len(c))
                out[got : got + take] = c[:take]
                got += take
                if take == len(c):
                    self._chunks.popleft()
                else:
                    self._chunks[0] = c[take:]
            self._queued -= got
            for w in self._waiters:
                w[0] -= got
            while self._waiters and self._waiters[0][0] <= 0:
                done.append(self._waiters.pop(0))
        for _, fut, loop in done:
            loop.call_soon_threadsafe(lambda f=fut: f.done() or f.set_result(None))
        return out

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._chunks)


class SoundDeviceAudio(AudioBackend):
    """Sound card I/O through PortAudio (python-sounddevice)."""

    def __init__(self, input_device=None, output_device=None, drive: float = 1.0):
        import sounddevice as sd  # optional dependency

        self.sd = sd
        self.input_device = input_device
        self.output_device = output_device
        self.drive = drive
        self.tx = _TxBuffer()
        self._in = None
        self._out = None
        self._latency = 0.0

    def start(self, on_input, loop):
        sd = self.sd

        def icb(indata, frames, t, status):
            on_input(indata[:, 0].copy())

        def ocb(outdata, frames, t, status):
            outdata[:, 0] = self.tx.pull(frames) * self.drive

        self._in = sd.InputStream(samplerate=FS, channels=1, dtype="float32", blocksize=BLOCK,
                                  device=self.input_device, callback=icb)
        self._out = sd.OutputStream(samplerate=FS, channels=1, dtype="float32", blocksize=BLOCK,
                                    device=self.output_device, callback=ocb)
        self._latency = float(self._out.latency)
        self._in.start()
        self._out.start()

    async def play(self, samples):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.tx.push(samples, fut, loop)
        await fut
        await asyncio.sleep(self._latency)

    def close(self):
        for s in (self._in, self._out):
            if s is not None:
                s.stop()
                s.close()


class UdpAudio(AudioBackend):
    """Virtual audio cable over UDP for testing two TNCs without radios.

    Each instance sends its transmitted audio, in real time, as raw float32
    blocks to ``peer`` and mixes whatever arrives on ``local_port`` into its
    receive stream (plus a little noise).
    """

    def __init__(self, local_port: int, peer_host: str, peer_port: int, noise: float = 1e-3,
                 bind: str = "127.0.0.1"):
        self.peer = (peer_host, peer_port)
        self.noise = noise
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind, local_port))
        self.sock.setblocking(False)
        self.tx = _TxBuffer()
        self._stop = threading.Event()
        self._thread = None
        self._rng = np.random.default_rng()

    def start(self, on_input, loop):
        def run():
            period = BLOCK / FS
            fifo = collections.deque()  # received blocks, in arrival order
            queued = 0                  # samples waiting in fifo
            playing = False
            waited = 0
            t_next = time.monotonic()
            while not self._stop.is_set():
                t_next += period
                if self.tx.active:
                    out = self.tx.pull(BLOCK)
                    try:
                        self.sock.sendto(out.tobytes(), self.peer)
                    except OSError:
                        pass
                while True:
                    try:
                        pkt = self.sock.recv(65536)
                    except (BlockingIOError, OSError):
                        break
                    blk = np.frombuffer(pkt, dtype=np.float32)
                    fifo.append(blk)
                    queued += len(blk)
                # Jitter buffer: after a gap, hold the stream back by
                # _PREFILL blocks so late wakeups (coarse OS timers) do not
                # starve it in the middle of a transmission.
                if not playing and fifo:
                    waited += 1
                    if queued >= _PREFILL * BLOCK or waited > _PREFILL:
                        playing = True
                rx = self._rng.normal(0, self.noise, BLOCK).astype(np.float32)
                if playing:
                    pos = 0
                    while pos < BLOCK and fifo:
                        blk = fifo[0]
                        n = min(BLOCK - pos, len(blk))
                        rx[pos:pos + n] += blk[:n]
                        pos += n
                        queued -= n
                        if n == len(blk):
                            fifo.popleft()
                        else:
                            fifo[0] = blk[n:]
                    if not fifo:
                        playing, waited = False, 0
                on_input(rx)
                # Keep real time on average: when a wakeup is late, run the
                # missed blocks straight away instead of dropping them.
                delay = t_next - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                elif delay < -1.0:
                    t_next = time.monotonic()

        self._thread = threading.Thread(target=run, name="udp-audio", daemon=True)
        self._thread.start()

    async def play(self, samples):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.tx.push(samples, fut, loop)
        await fut

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        self.sock.close()


def list_devices() -> str:
    try:
        import sounddevice as sd
    except ImportError:
        return "python-sounddevice is not installed (pip install sounddevice)"
    return str(sd.query_devices())
