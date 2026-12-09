# OpenFM-TNC - a free software OFDM/ARQ soundcard modem for FM radios
# Copyright (C) 2026 The OpenFM-TNC contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Two complete TNCs talking through the UDP virtual audio cable, driven
through their TCP host interfaces (real time, takes ~20-40 s)."""

import asyncio
import os

import pytest

from openfm.audio import UdpAudio
from openfm.link import LinkConfig
from openfm.station import Station, StationConfig, kiss_escape

pytestmark = pytest.mark.skipif(os.environ.get("OPENFM_SKIP_E2E") == "1", reason="slow")


class Host:
    def __init__(self, port):
        self.port = port
        self.lines: list[str] = []

    async def open(self):
        self.cr, self.cw = await asyncio.open_connection("127.0.0.1", self.port)
        self.dr, self.dw = await asyncio.open_connection("127.0.0.1", self.port + 1)
        self.data = bytearray()
        self._tasks = [asyncio.create_task(self._read_cmd()), asyncio.create_task(self._read_data())]

    async def _read_cmd(self):
        buf = b""
        while True:
            c = await self.cr.read(1024)
            if not c:
                return
            buf += c
            while b"\r" in buf:
                line, buf = buf.split(b"\r", 1)
                self.lines.append(line.decode())

    async def _read_data(self):
        while True:
            c = await self.dr.read(65536)
            if not c:
                return
            self.data += c

    async def cmd(self, s):
        n = len(self.lines)
        self.cw.write((s + "\r").encode())
        await self.cw.drain()
        for _ in range(100):
            if len(self.lines) > n:
                return
            await asyncio.sleep(0.01)

    async def wait_line(self, prefix, timeout):
        for _ in range(int(timeout * 20)):
            if any(l.startswith(prefix) for l in self.lines):
                return True
            await asyncio.sleep(0.05)
        return False

    def close(self):
        for t in self._tasks:
            t.cancel()
        self.cw.close()
        self.dw.close()


async def _scenario():
    lc = dict(txdelay=0.05, response_delay=0.05)
    sa = Station(StationConfig(cmd_port=18300, kiss_port=18100, link=LinkConfig(**lc)),
                 UdpAudio(17001, "127.0.0.1", 17002))
    sb = Station(StationConfig(cmd_port=18310, kiss_port=18110, link=LinkConfig(**lc)),
                 UdpAudio(17002, "127.0.0.1", 17001))
    ta = asyncio.create_task(sa.run())
    tb = asyncio.create_task(sb.run())
    await asyncio.sleep(0.5)
    a, b = Host(18300), Host(18310)
    await a.open()
    await b.open()
    try:
        await a.cmd("MYCALL N0CALL")
        await b.cmd("MYCALL N0BBS N0BBS-1")
        await b.cmd("LISTEN ON")
        await a.cmd("VERSION")
        assert a.lines[-1].startswith("VERSION")
        await a.cmd("BOGUS")
        assert a.lines[-1] == "WRONG"

        await a.cmd("CONNECT N0CALL N0BBS-1")
        assert await a.wait_line("CONNECTED", 20), a.lines
        assert await b.wait_line("CONNECTED", 10), b.lines
        assert "CONNECTED N0CALL N0BBS-1" in a.lines
        assert "CONNECTED N0CALL N0BBS-1" in b.lines
        assert "PTT ON" in a.lines

        msg_a = os.urandom(6000)
        msg_b = os.urandom(3000)
        a.dw.write(msg_a)
        b.dw.write(msg_b)
        for _ in range(1200):
            if len(b.data) >= len(msg_a) and len(a.data) >= len(msg_b):
                break
            await asyncio.sleep(0.05)
        assert bytes(b.data) == msg_a, (len(b.data), a.lines[-10:])
        assert bytes(a.data) == msg_b, (len(a.data), b.lines[-10:])
        assert any(l.startswith("SN ") for l in b.lines)

        await a.cmd("DISCONNECT")
        assert await a.wait_line("DISCONNECTED", 30), a.lines[-10:]
        assert await b.wait_line("DISCONNECTED", 30), b.lines[-10:]

        # connectionless KISS frame
        kr, kw = await asyncio.open_connection("127.0.0.1", 18110)
        ka_r, ka_w = await asyncio.open_connection("127.0.0.1", 18100)
        ax = b"\x82\xa0\xa4\xa6@@`\x9c`\x86\x82\x98\x98a\x03\xf0>test \xc0\xdb"
        ka_w.write(b"\xc0\x00" + kiss_escape(ax) + b"\xc0")
        await ka_w.drain()
        got = await asyncio.wait_for(kr.read(1024), 15)
        assert got == b"\xc0\x00" + kiss_escape(ax) + b"\xc0"
        kw.close()
        ka_w.close()
    finally:
        a.close()
        b.close()
        ta.cancel()
        tb.cancel()
        await asyncio.gather(ta, tb, return_exceptions=True)


def test_two_tncs_over_virtual_cable():
    asyncio.run(asyncio.wait_for(_scenario(), 180))
