# OpenFM-TNC

A free-software (GPLv3) high-speed soundcard modem and ARQ TNC for VHF/UHF FM
radios. It fills the same role as proprietary FM soundcard modems. You run it
next to a Winlink or other messaging client, it connects to the radio through
a sound card, and it gives the client a TCP host interface for error-free,
connected-mode data transfer at up to ~13 kbit/s.

It is an independent design written from first principles. No code,
binaries or protocol details of any proprietary modem were used. **The air
interface is its own**, so it talks to other OpenFM-TNC stations only. It is
not over-the-air compatible with proprietary modems. Its *host* interface
follows the widely used text command set of soundcard ARQ TNCs (command port +
data port), so existing client software can drive it.

## Status

* Working with Winlink Express version 1.8.6.0.
* Local communication tested and verified: Winlink P2P message transfer between two TNCs on one computer.
* Pending: radio (on-air) test.

## Features

* **OFDM physical layer** for the FM audio channel, at 48 kHz with 46.875 Hz
  carrier spacing and a 4 ms cyclic prefix.
  * *Narrow* (0.5 to 2.7 kHz, 47 carriers) works through any voice FM radio's
    mic/speaker path.
  * *Wide* (0.5 to 4.7 kHz, 90 carriers) is for radios with a flat 9600-baud
    data port.
* **8 speed levels**, from BPSK rate 1/2 up to 64-QAM rate 5/6:

  | level | modulation | narrow | wide |
  |---|---|---|---|
  | 0 | BPSK 1/2  |   671 bps |  1303 bps |
  | 1 | QPSK 1/2  |  1342 bps |  2605 bps |
  | 2 | QPSK 3/4  |  2013 bps |  3908 bps |
  | 3 | 16QAM 1/2 |  2684 bps |  5211 bps |
  | 4 | 16QAM 3/4 |  4026 bps |  7816 bps |
  | 5 | 64QAM 2/3 |  5368 bps | 10421 bps |
  | 6 | 64QAM 3/4 |  6039 bps | 11724 bps |
  | 7 | 64QAM 5/6 |  6711 bps | 13026 bps |

* K=7 convolutional code with soft-decision Viterbi decoding, puncturing,
  bit interleaving, CRC-16 frame headers and CRC-32 payloads.
* Pilot-aided channel estimation. It copes with de-emphasis tilt, inverted
  audio polarity and sound-card clock offsets of ±100 ppm or more.
* **FM click robustness**: an impulse blanker, plus a noise model per OFDM
  symbol and per carrier built from the pilots. Symbols hit by FM threshold
  clicks are de-weighted instead of corrupting the whole frame.
* **Soft combining of retransmissions** (Chase combining). The soft bits of
  a frame that fails its CRC are kept and added to the next copy of the
  same frame, so two or three marginal copies still decode.
* **Half-duplex ARQ** with automatic rate adaptation. The receiving station
  measures SNR and recommends the speed, and the sender backs off after
  failures. Data flows both ways with automatic turnover, idle polling,
  graceful disconnect and link-failure detection.
* **Host interfaces**:
  * Command port, 8300 by default: `MYCALL`, `LISTEN ON|OFF`,
    `CONNECT <src> <dst>`, `DISCONNECT`, `ABORT`, `VERSION`,
    `CLEANTXBUFFER`, `BW NARROW|WIDE`, `STATUS`. The common session/option
    commands (`COMPRESSION`, `CHAT`, `PUBLIC`, `WINLINK SESSION`, `P2P SESSION`
    and so on) are accepted. The TNC reports `CONNECTED <caller> <callee>`,
    `DISCONNECTED`, `PENDING`, `CANCELPENDING`, `BUFFER n`, `PTT ON|OFF`,
    `BUSY ON|OFF`, `SN x.x`, `BITRATE (n) x bps`, `IAMALIVE`, and replies `OK`
    or `WRONG`.
  * Data port, command port + 1: raw connected-mode data.
  * KISS-over-TCP, port 8100: connectionless AX.25 frames such as APRS, sent
    with the robust level.
* PTT keying through serial RTS/DTR, Hamlib `rigctld`, CM108/CM119 USB GPIO,
  or VOX. The host can also key from the `PTT ON/OFF` notifications.
* A UDP "virtual audio cable" backend, for testing two TNCs on one computer
  without radios.

## Install

**Windows:** download `OpenFM-TNC-<version>-windows-x64-setup.exe` from the
[Releases](https://github.com/K6QW/OpenFM-TNC/releases) page and run it. It
includes Python and every dependency. The Start menu gets a **OpenFM-TNC**
shortcut, which runs the TNC with default settings in a console window, and
a **OpenFM-TNC command prompt** for running `openfm-tnc` with options. A portable
zip of the same build is on the Releases page too. (CM108 GPIO PTT works on
Linux only.)

**Other systems, or from source:**

```bash
pip install .[audio,serial]
```

Requires Python ≥ 3.10, NumPy and SciPy. Sound-card I/O uses
`python-sounddevice` (PortAudio) and serial PTT uses `pyserial`.

## Usage

```bash
openfm-tnc --list-devices
openfm-tnc --input-device 3 --output-device 3 --ptt serial:/dev/ttyUSB0:rts -v
openfm-tnc --bw wide --ptt rigctld --txdelay 150
```

Then point your client at TCP port 8300 on localhost, in the same way as for
any soundcard ARQ TNC.

Main options (see `openfm-tnc --help`):

| option | default | meaning |
|---|---|---|
| `--cmd-port` | 8300 | command port (data port = +1) |
| `--kiss-port` | 8100 | KISS TCP port, 0 disables |
| `--bw` | narrow | narrow or wide carrier set (both ends negotiate the lower) |
| `--txdelay` | 200 ms | keyed silence before audio (radio TX settle time) |
| `--response-delay` | 150 ms | pause before replying (lets the other radio unkey) |
| `--drive` | 1.0 | output level scaling |
| `--max-level` | 7 | cap the speed level |
| `--snr-margin` | 0 | extra dB margin for speed selection |

### Setting audio levels

Set the transmit audio so that the radio does **not** clip. OFDM
needs a linear path. Start low and raise the level until the receiving
station's `SN` reports stop improving. For the wide mode, use the radio's
flat (9600) data port in both directions.

### Trying it without radios

```bash
openfm-tnc --audio udp:7001:127.0.0.1:7002 --cmd-port 8300 --kiss-port 8100 -v
openfm-tnc --audio udp:7002:127.0.0.1:7001 --cmd-port 8310 --kiss-port 8110 -v
```

## Using it with Winlink Express or Pat

OpenFM-TNC is only the modem. The Winlink client does the message exchange,
logins and compression, and drives the TNC over the command port (8300)
and data port (8301). The client sees the same command set as other
soundcard ARQ TNCs, so you configure it as a **VARA FM** connection.

Both ends of a link must run OpenFM-TNC. That means you can use it for
peer-to-peer (P2P) Winlink between OpenFM-TNC stations, or reach a gateway
that someone runs with OpenFM-TNC. Existing Winlink RMS gateways use a different
air interface, and OpenFM-TNC cannot connect to them.

Start the TNC before the client. Neither client starts it for you.

### Pat

Open the config with `pat configure` and set:

```json
"varafm": { "addr": "localhost:8300", "rig": "", "ptt_ctrl": false }
```

Pat takes the data port from `addr` (command port + 1). Leave
`ptt_ctrl` false when the TNC keys the radio itself (`--ptt`). Set it to
true, with a Hamlib `rig`, only if Pat should key the radio through Hamlib
instead (then start the TNC with `--ptt none`).

* Connect to another station: `pat connect varafm:///N0CALL`
* Accept incoming P2P connections: add `"varafm"` to the `"listen"` list
  in the config, or type `listen varafm` in `pat interactive`. With
  `pat http`, the web page shows "Listening on" once it is active.
* Mark messages **P2P only** so they are not sent on to the Winlink CMS.

### Winlink Express

Winlink Express runs on Windows (or under Wine on Linux). OpenFM-TNC takes the
place of the Vara FM program, so you use Winlink Express's **Vara FM** sessions:

| Session | Use it for |
|---|---|
| **Vara FM P2P** | Direct station-to-station messages with another OpenFM-TNC station |
| **Vara FM Winlink** | A gateway that runs OpenFM-TNC (not existing RMS gateways) |
| **Vara FM Radio-only**, **Vara FM RMS Post Office** | The same, for radio-only or post-office use with a gateway that runs OpenFM-TNC |

#### Placeholder program file (needed when no VARA is installed)

Winlink Express will not save its Vara FM TNC setup without a program file,
and complains that the VARA program file was not found. It only runs that
file when automatic launch is on, so with automatic launch off you can give
it any small program that exits at once:

* **Windows:** `C:\Windows\System32\hostname.exe` is on every Windows
  system. If you prefer a clearly named file, copy it, for example to
  `C:\OpenTNC\tnc-placeholder.exe`, and select the copy.
* **Wine:** the same file is in the Wine drive, at
  `~/.wine/drive_c/windows/system32/hostname.exe`, which Winlink Express
  sees as `C:\windows\system32\hostname.exe`. To make a clearly named
  copy:

  ```bash
  mkdir -p ~/.wine/drive_c/OpenTNC
  cp ~/.wine/drive_c/windows/system32/hostname.exe ~/.wine/drive_c/OpenTNC/tnc-placeholder.exe
  ```

If VARA is installed on the same computer, still point the program file at
the placeholder, so Winlink Express can never start VARA by mistake while
OpenFM-TNC is using the same ports.

#### Setting up the session

1. Start OpenFM-TNC first. Winlink Express will not start it for you.
2. Open the **Vara FM P2P** session (or one of the others above).
3. Open the session's **Settings → TNC setup** dialog.
4. Set the TNC address to `127.0.0.1` (or the address of the computer
   running OpenFM-TNC) and the command port to `8300`, or whatever you
   gave `--cmd-port`. The data port is always the command port + 1.
5. Set the program file to the placeholder.
6. Untick **Automatically launch Vara FM TNC when session is opened**. Leave the "show TNC screen" option off too: there is
   no window to show.
7. Save, then close and reopen the session. The log should say it
   connected to the TNC, and the session shows the TNC's `SN` and
   `BITRATE` reports while connected.
8. On the receiving station, open the P2P session and start listening;
   an incoming connection to a station that is not listening will sit
   idle.

#### Common errors

| Message | Cause |
|---|---|
| "The VARA TNC program file was not found", "Cannot find the VARAFM.exe TNC program", "Missing program path" | No program file selected, or automatic launch is still on. Select the placeholder and untick automatic launch. |
| "Cannot open connection to the VARA FM TNC command port", "Unable to open Vara data port" | OpenFM-TNC is not running, or the address or port does not match `--cmd-port`. |
| The connection never completes | The other station is not listening, or is not running OpenFM-TNC. |

If Winlink Express runs on another computer, start the TNC with
`--host 0.0.0.0` so it accepts connections from the network. The host
ports have no password, so only do this on a trusted network.

These steps were written against Winlink Express 1.8.6.0. Dialog and option
names can differ in other versions.

### Testing P2P on one computer

Start two TNCs joined by the virtual audio cable (see *Trying it without
radios*). Point client A at port 8300 and client B at port 8310. Each
client needs its own callsign and mailbox. For two Pat instances, give
each one its own config file and mailbox directory; `pat help` lists the
options that select them.

## Development

```bash
python3 -m pytest              # unit, modem, ARQ-simulation and end-to-end tests
OPENFM_SKIP_E2E=1 python3 -m pytest   # skip the ~20 s real-time test
python3 tools/simulate.py --bw narrow --frames 20   # FER vs SNR per level
python3 tools/bench_clicks.py clicks --level 4        # FER vs FM click rate
python3 tools/bench_clicks.py harq --level 6 --snr 6  # retransmission combining
```

Code layout:

* `openfm/fec.py`: convolutional code, Viterbi decoder, interleaver, CRCs
* `openfm/ofdm.py`: modulator, streaming demodulator, speed levels
* `openfm/link.py`: ARQ link layer (sans-IO state machine)
* `openfm/station.py`: audio/PTT/TCP glue and host command interpreter
* `openfm/audio.py`, `openfm/ptt.py`: hardware back-ends
* `openfm/channel.py`, `openfm/sim.py`: channel and protocol simulators

## License

Copyright (C) 2026 The OpenFM-TNC contributors.

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. See [LICENSE](LICENSE).
