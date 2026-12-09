# OpenFM-TNC - a free software OFDM/ARQ soundcard modem for FM radios
# Copyright (C) 2026 The OpenFM-TNC contributors
# SPDX-License-Identifier: GPL-3.0-or-later

import os

import pytest

from openfm.link import State
from openfm.sim import Medium


def _pair(loss=0.0, snr=30.0, seed=1):
    m = Medium(loss=loss, snr=snr, seed=seed)
    a = m.add("A")
    b = m.add("B")
    a.link.mycalls = ["N0CALL"]
    b.link.mycalls = ["N0BBS"]
    return m, a, b


def _connect(m, a, b):
    assert a.link.host_connect("N0CALL", "N0BBS", m.now)
    ok = m.run(60, stop=lambda: a.link.state == State.CONNECTED and b.link.state == State.CONNECTED)
    assert ok
    assert "CONNECTED N0CALL N0BBS" in a.events
    assert "CONNECTED N0CALL N0BBS" in b.events
    assert "PENDING" in b.events


def test_connect_disconnect():
    m, a, b = _pair()
    _connect(m, a, b)
    a.link.host_disconnect(m.now)
    assert m.run(m.now + 30, stop=lambda: a.link.state == State.DISCONNECTED and b.link.state == State.DISCONNECTED)
    assert a.events[-1] == "DISCONNECTED"
    assert b.events[-1] == "DISCONNECTED"


def test_connect_wrong_call_fails():
    m, a, b = _pair()
    a.link.host_connect("N0CALL", "N0OTHER", m.now)
    m.run(200, stop=lambda: a.link.state == State.DISCONNECTED)
    assert a.events[-1] == "DISCONNECTED"
    assert b.link.state == State.DISCONNECTED


@pytest.mark.parametrize("loss,seed", [(0.0, 1), (0.2, 2), (0.35, 3)])
def test_bidirectional_transfer(loss, seed):
    m, a, b = _pair(loss=loss, seed=seed)
    _connect(m, a, b)
    da = os.urandom(20000)
    db = os.urandom(15000)
    a.link.host_data(da)
    b.link.host_data(db)
    done = m.run(m.now + 3000, stop=lambda: len(b.received) == len(da) and len(a.received) == len(db))
    assert done, (len(b.received), len(a.received), a.events[-5:], b.events[-5:])
    assert bytes(b.received) == da
    assert bytes(a.received) == db
    # graceful disconnect from the side that is currently IRS or ISS
    b.link.host_disconnect(m.now)
    assert m.run(m.now + 300, stop=lambda: a.link.state == State.DISCONNECTED and b.link.state == State.DISCONNECTED)


def test_speed_adapts_to_snr():
    m, a, b = _pair(snr=14.0)
    _connect(m, a, b)
    a.link.host_data(os.urandom(5000))
    m.run(m.now + 200, stop=lambda: len(b.received) == 5000)
    assert len(b.received) == 5000
    assert a.link.level == 3  # 16QAM 1/2 at ~14 dB
    assert any(e.startswith("BITRATE") for e in a.events)


def test_link_failure_detected():
    m, a, b = _pair()
    _connect(m, a, b)
    a.link.host_data(b"x" * 1000)
    m.loss = 1.0
    assert m.run(m.now + 600, stop=lambda: a.link.state == State.DISCONNECTED and b.link.state == State.DISCONNECTED)
