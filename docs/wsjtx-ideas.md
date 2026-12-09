# Ideas from WSJT-X for OpenFM-TNC

These notes come from reading the WSJT-X source (github.com/WSJTX/wsjtx, commit
967c85a, Sept 2026). WSJT-X is GPLv3, so its code is licence-compatible with
this project. Its codes are small, though, so mostly the *techniques*
transfer, not the code.

## Context: what does and doesn't carry over

WSJT-X decodes at −21 dB (FT8) to −43 dB (FST4-1800) in 2500 Hz. Most of that
comes from very low bit rates (tens of bits/s), long integration and tiny,
source-compressed 77-bit messages. OpenFM-TNC moves kilobits per second over
an FM audio path. FM also has a hard demodulator threshold: below roughly
10–12 dB RF carrier-to-noise, the audio fills with impulsive "click" noise
rather than smoothly getting noisier. So decoder gains here mostly buy:

1. **Speed**: a higher level works at the same SNR.
2. **Robustness near FM threshold**: decoding through clicks and partial
   frames.
3. **Fewer retransmissions**: each lost DATA or ACK costs a full timeout of
   about 2–3 s.

Gains below are rough estimates from coding theory. They have not been
measured on this codebase yet.

## Status

| idea | status |
|---|---|
| #1 Soft combining of retransmissions | **done** (Chase combining of identical copies) |
| #3 Per-symbol noise estimation and erasures | **done** (impulse blanker + noise model per symbol and per carrier) |
| #2, #4–#8 | open |

Measured with `tools/bench_clicks.py` on the simulated narrow channel at
20 dB, 1000-byte frames, with clicks at 8× signal RMS:

| clicks/s | level 4 FER before → after | level 6 FER before → after |
|---|---|---|
| 1 | 0.70 → 0.00 | 0.80 → 0.00 |
| 2 | 0.95 → 0.00 | 0.95 → 0.05 |
| 4 | 1.00 → 0.00 | 1.00 → 0.05 |
| 8 | 1.00 → 0.00 | 1.00 → 0.45 |

* **Combining**: level 6 at 7 dB, where single copies never decode, is
  delivered 100 % within two transmissions; at 6 dB, 68 % within two and
  100 % within three. Without combining, the retries never succeed.
* **Noise profile**: about 0.5 dB gain with FM-like coloured (f²) noise, at
  a cost under 0.5 dB with white noise.
* **Link layer**: it now keeps the speed level for two retries (dropping on
  the third failure) so that up to three copies can be combined.

## Recommendations, ranked by expected payoff vs effort

### 1. Soft combining of retransmissions (HARQ). High payoff, low-medium effort

* **In WSJT-X**:
  * Q65 averages symbol spectra across transmissions
    (`lib/qra/q65/q65.f90`, `q65_symspec`: `s1a = u*s1 + (1-u)*s1a`, up to 4
    sequences).
  * MSK144 coherently averages 2–7 frames with several masks
    (`lib/mskrtd.f90`, `NPATTERNS`, `msk144spd.f90`).
* **Today**: a DATA frame that fails its CRC is discarded, and the retry
  starts from scratch.
* **Proposal**: keep the soft bits (LLRs) of a failed frame. They are keyed
  by session, sequence number, level and length. On the retransmission, add
  them to the new LLRs before Viterbi/LDPC decoding (Chase combining).
  * The link layer already keeps the retransmitted chunk byte-identical,
    which is the prerequisite.
  * Only drop the level after a combined decode also fails.
* **Expected gain**: about 3 dB effective SNR on the second attempt, and
  about 4.8 dB on the third.
* **Better still**: incremental redundancy. Send a different puncturing
  pattern (or extra parity) on the retry, which gives more than Chase
  combining at the same airtime.

### 2. Short LDPC + OSD + a-priori/list decoding for control frames. High payoff, medium effort

* **In WSJT-X**:
  * `lib/ft8/decode174_91.f90` is a hybrid decoder. It runs belief
    propagation (30 iterations with early stopping), then ordered-statistics
    decoding (`osd174_91.f90`) seeded with the accumulated belief-propagation
    soft values.
  * The decoder takes an `apmask`, so bits already known *a priori* are
    pinned to large LLRs (`ft8b.f90`: `apmag=maxval(abs(llrz))*1.1`; the AP
    passes use mycall/hiscall/CQ).
  * Q65 goes further with **list decoding**: it scores a list of up to 206
    candidate messages built from known calls (`q65_set_list.f90`,
    `q65_dec_fullaplist`, `PLOG_MIN`).
* **Today**: control frames are 2–10 bytes sent at level 0 with a K=7
  convolutional code. They set the link's SNR floor, because every DATA
  frame needs an ACK back.
* **What is already known about control frames**:
  * The receiver knows the frame type it expects, the session ID, the
    sequence number it expects, and both callsigns.
  * A `CONNECT_ACK` has only 3 + 1 unknown bits (level and bandwidth): a
    16-candidate list.
  * An `ACK` has about 12 unknown bits once the SNR byte is dropped or
    quantised.
* **Proposal**:
  * Use a (174,91)-class code with OSD for control frames and the PHY
    header. OSD gets near-maximum-likelihood on short blocks, where belief
    propagation alone is weak.
  * Add AP/list decoding passes for the frames the link layer expects next.
* **Expected gain**:
  * About 1.5–2 dB from LDPC+OSD over the K=7 code at this block length.
  * Several more dB from AP/list decoding, since most of the frame's bits
    are known.
  * Up to 2–3 dB from removing the separate header: it can be folded into
    the frame, or decoded with its length/level fields constrained to the
    expected values.

### 3. Per-symbol noise estimation and erasures for FM clicks. High payoff near threshold, low effort

* **In WSJT-X**:
  * `normalizebmet` normalises the bit metrics by their measured standard
    deviation.
  * The `bmetd` metric (`ft8b.f90`) normalises each bit by its local
    magnitude and zeroes (erases) it when it is undefined.
  * `lib/blanker.f90` blanks the loudest fraction of samples (from a
    histogram) before decoding.
* **Today**: the demodulator uses one noise level for the whole frame,
  measured on the 3 header symbols. An FM click spreads across *every*
  carrier of the one OFDM symbol it lands in, so those bits look as
  confident as clean ones and they poison the decoder.
* **Proposal**:
  * Estimate the noise *per OFDM symbol* from the pilot residuals (the
    pilots against the smoothed channel estimate), plus the empty bins
    outside the carrier set.
  * Scale each symbol's LLRs by its own noise level, and erase (LLR = 0)
    symbols whose noise is far above the frame median.
  * Optionally blank time-domain impulses before the FFT.
* **Expected gain**: close to zero on clean Gaussian noise. Large on
  click-limited links: a frame with a few hit symbols becomes decodable
  rather than lost.

### 4. LDPC for DATA frames. High payoff for speed, high effort

* **Today**: punctured rate-5/6 and 3/4 convolutional codes are about 2–3 dB
  from what a good LDPC achieves at the same rate.
* **The code**: WSJT-X's codes are too short for 1–3 kB frames (174/240
  bits). Use a long quasi-cyclic LDPC instead (e.g. the IEEE 802.11n 1944-bit
  rate 1/2, 2/3, 3/4 and 5/6 family, or a DVB-S2-like construction).
* **The decoder**: copy WSJT-X's structure, which is belief propagation with
  early stopping on a stalled parity count (`ncheck` not falling for 5
  iterations), then CRC.
* **Expected gain**: 2–3 dB at high rates. In practice that means level 7
  works where level 5 or 6 works today, about +15–25 % throughput on good
  links.
* **Cost**:
  * Belief propagation over thousands of bits needs vectorised NumPy or a
    small C extension to keep turnaround under 0.3 s.
  * The level SNR thresholds must be recalibrated with `tools/simulate.py`.

### 5. Multi-pass decoding on failure. Medium payoff, low effort

* **In WSJT-X**: `ft8b.f90` tries up to 5 different bit-metric variants
  (single-symbol, 2- and 3-symbol non-coherent, bit-normalised, best-of)
  before giving up, plus the AP passes.
* **Proposal**: the coherent-OFDM equivalent, when the CRC fails, is to retry
  with:
  * different channel-estimate smoothing (1-, 3- or 5-symbol),
  * FFT timing shifted by ±16 samples,
  * decision-directed re-estimation: decode, re-encode, re-estimate the
    channel from all the carriers, then decode again.
* **Expected gain**: about 0.5–1 dB. The cost is CPU time only on frames
  that would otherwise be lost.

### 6. Constant-envelope awareness: PAPR control. Medium payoff, medium effort

* **In WSJT-X**: every mode uses GFSK, which is immune to clipping in
  radios and amplifiers.
* **The problem**: OFDM has about 10 dB peak-to-average power ratio. Radio
  mic paths have limiters and deviation clippers, which clip the peaks and
  cap the usable SNR.
  * This is invisible in the current simulator, which has no limiter.
  * The SNR estimate already saturates around 36 dB even without clipping.
* **Proposal**:
  * Add a limiter to `FMAudioChannel`.
  * Add PAPR reduction: iterative clipping-and-filtering, or tone
    reservation using the unused bins.
* **Payoff**: this sets the ceiling for 64QAM 5/6. It is also a prerequisite
  before any 256-QAM level is worth adding.

### 7. Ultra-robust bottom level. Low-medium payoff, low effort

* **In WSJT-X**: FST4 and Q65 trade time for SNR. Each doubling of the
  symbol duration gains about 3 dB (`FST4-15` −20.7 dB through `FST4-1800`
  −43.2 dB).
* **Proposal**: an equivalent "level −1" would be BPSK rate 1/2 with 2× or 4×
  repetition across frequency/time, for 3–6 dB at 1/2 or 1/4 of the speed.
* **Limitation**: the FM threshold caps how much of that is usable. Its main
  value is surviving marginal links instead of dropping them.

### 8. Sync quality gating. Small payoff, trivial effort

* **In WSJT-X**: `get_fst4_bitmetrics.f90` counts hard-decision sync symbol
  matches (`nsync`) and bails out early on bad sync.
* **Proposal**: use the same idea to reject false sync triggers before
  spending CPU on the header and payload decode. Also add a mid-frame
  timing re-check for long frames.

## Not applicable

* Fixed 15 s / 7.5 s transmit/receive periods and UTC-locked timing.
  OpenFM-TNC is an asynchronous ARQ.
* Multi-signal subtraction (`subtractft8.f90`): it decodes many stations in
  one passband, which this point-to-point link does not need.
* 77-bit source compression of message text: control frames are already
  only a few bytes.

## Suggested order

1. ~~Per-symbol noise estimation and erasures (#3).~~ Done.
2. ~~HARQ soft combining (#1).~~ Done.
3. Multi-pass retries (#5).
4. Control-frame LDPC+OSD with AP/list decoding (#2).
5. Data LDPC (#4) and PAPR control (#6), after adding a limiter to the
   channel model.
