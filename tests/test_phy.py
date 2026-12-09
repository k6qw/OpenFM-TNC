# OpenFM-TNC - a free software OFDM/ARQ soundcard modem for FM radios
# Copyright (C) 2026 The OpenFM-TNC contributors
# SPDX-License-Identifier: GPL-3.0-or-later

import numpy as np
import pytest

from openfm import fec, ofdm
from openfm.channel import FMAudioChannel


@pytest.mark.parametrize("rate", list(fec.PUNCTURE))
def test_fec_roundtrip_with_errors(rate):
    rng = np.random.default_rng(7)
    bits = rng.integers(0, 2, 2000).astype(np.uint8)
    coded = fec.encode_bits(bits, rate)
    llr = (1 - 2 * coded.astype(float)) * 2 + rng.normal(0, 0.7, len(coded))
    assert (fec.decode_bits(llr, len(bits), rate) == bits).all()


def test_crc16_known_value():
    assert fec.crc16(b"123456789") == 0x29B1


@pytest.mark.parametrize("bps", [1, 2, 4, 6])
def test_qam_map_demap(bps):
    rng = np.random.default_rng(bps)
    bits = rng.integers(0, 2, bps * 500)
    pts = ofdm.qam_map(bits, bps)
    assert abs(np.mean(np.abs(pts) ** 2) - 1) < 0.15
    llr = ofdm.qam_demap(pts, np.ones(len(pts)), bps)
    assert ((llr < 0).astype(int) == bits).all()


def _through(sig, ch, lead=3000):
    audio = np.concatenate([np.zeros(lead, np.float32), sig, np.zeros(3000, np.float32)])
    return ch(audio)


@pytest.mark.parametrize("bw", [ofdm.BW_NARROW, ofdm.BW_WIDE])
@pytest.mark.parametrize("level", range(ofdm.NLEVELS))
def test_modem_levels_good_channel(level, bw):
    rng = np.random.default_rng(level + 10 * bw)
    data = rng.bytes(500)
    ch = FMAudioChannel(snr_db=30, high=3000 if bw == ofdm.BW_NARROW else 5000, ppm=100,
                        invert=bool(level & 1), seed=level)
    audio = _through(ofdm.modulate(data, level, bw), ch)
    d = ofdm.Demodulator()
    frames = []
    for i in range(0, len(audio), 960):  # streaming, 20 ms blocks
        frames += d.feed(audio[i : i + 960])
    assert len(frames) == 1
    assert frames[0].payload == data
    assert frames[0].level == level and frames[0].bw == bw


def test_back_to_back_frames_and_noise_only():
    rng = np.random.default_rng(3)
    ch = FMAudioChannel(snr_db=20, ppm=-60, seed=3)
    datas = [rng.bytes(n) for n in (5, 100, 1000)]
    parts = [np.zeros(2000, np.float32)]
    for i, dd in enumerate(datas):
        parts += [ofdm.modulate(dd, i, ofdm.BW_NARROW), np.zeros(500, np.float32)]
    parts.append(np.zeros(48000, np.float32))
    audio = ch(np.concatenate(parts))
    frames = ofdm.Demodulator().feed(audio)
    assert [f.payload for f in frames] == datas


def test_no_false_detections_in_noise():
    rng = np.random.default_rng(9)
    d = ofdm.Demodulator()
    for _ in range(10):
        assert d.feed(rng.normal(0, 0.1, 48000).astype(np.float32)) == []


def test_snr_estimate_tracks_channel():
    data = b"x" * 200
    est = []
    for snr in (5, 15, 25):
        audio = _through(ofdm.modulate(data, 0), FMAudioChannel(snr_db=snr, seed=snr))
        est.append(ofdm.Demodulator().feed(audio)[0].snr_db)
    assert est[0] < est[1] < est[2]


def _decode(audio, **kw):
    return ofdm.Demodulator(**kw).feed(audio)


@pytest.mark.parametrize("amp", [3.0, 8.0])
def test_survives_fm_clicks(amp):
    """16QAM 3/4 at 4 clicks/s: blanker + per-symbol noise weighting."""
    lost = 0
    for i in range(6):
        data = np.random.default_rng(i).bytes(1000)
        ch = FMAudioChannel(snr_db=20, clicks_per_s=4, click_amp=amp, ppm=50, seed=40 + i)
        got = _decode(_through(ofdm.modulate(data, 4), ch))
        lost += not (got and got[0].payload == data)
    assert lost <= 1


def test_clicks_break_frames_without_mitigation():
    """Guards the test above against a click model too weak to matter."""
    data = np.random.default_rng(1).bytes(1000)
    ch = FMAudioChannel(snr_db=20, clicks_per_s=4, click_amp=8.0, ppm=50, seed=41)
    got = _decode(_through(ofdm.modulate(data, 4), ch), noise_model=False, blanker=False)
    assert not (got and got[0].payload == data)


def test_soft_combining_recovers_failed_copies():
    data = np.random.default_rng(5).bytes(1000)
    sig = ofdm.modulate(data, 6)
    d = ofdm.Demodulator()
    plain = ofdm.Demodulator(combine=False)
    results = []
    for n in range(3):
        audio = _through(sig, FMAudioChannel(snr_db=6.5, ppm=50, seed=70 + n))
        results.append(d.feed(audio)[0].payload)
        assert plain.feed(audio)[0].payload is None  # each copy alone fails
    assert data in results
    assert d.frames_combined == 1


def test_combining_rejects_unrelated_frame_of_same_shape():
    rng = np.random.default_rng(6)
    a, b = rng.bytes(1000), rng.bytes(1000)
    d = ofdm.Demodulator()
    out = []
    for data, seed in ((a, 80), (b, 81)):
        out += d.feed(_through(ofdm.modulate(data, 6), FMAudioChannel(snr_db=6.5, ppm=50, seed=seed)))
    assert all(f.payload is None for f in out)  # no false "recovery"
    # a good copy of `b` still decodes, and clears the store for that shape
    got = d.feed(_through(ofdm.modulate(b, 6), FMAudioChannel(snr_db=30, seed=82)))
    assert got[0].payload == b
    assert d._soft == {}
