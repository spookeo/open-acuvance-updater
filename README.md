# open-acuvance-updater

Unofficial, open-source utility for inspecting and updating Acuvance ESCs and S.BUS adapters via the Acuvance Update Device Kit (CP2102 USB-UART). Provides both a **CLI** and a native **PySide6 desktop UI** for macOS and Linux (with an Android USB OTG companion planned later).

> **⚠️ Warning — Do NOT flash firmware yet:** Flashing is currently **UNTESTED** and may brick your hardware. Right now, only read-only features (kit check, device detection, firmware validation, and dry-run) have been tested on macOS.
>
> **Tested hardware:** Only the **Acuvance Update Device Kit III (`OP-15087`)** has been tested so far.
>
> **Disclaimer:** This is an independent, personal open-source project and is **not affiliated with or endorsed by Acuvance**. Use at your own risk—no warranty is provided.

## Current Status

| Feature | Status | Notes |
| --- | --- | --- |
| Update Device Kit echo check (`--check-kit`) | 🟢 Working | Verified on macOS (CLI & GUI) |
| Device detection & ID (`--probe`) | 🟢 Working | Verified on macOS with XARVIS XX (`0A.0C.C1`) and S.BUS adapter (`0B.00.B3`); RAD read-only probe planned |
| Firmware validation & match (`--dry-run`) | 🟢 Working | Verified on macOS (CLI & GUI) with XARVIS XX `Ver.C140` (`0A.0C.C1.40`) |
| Desktop UI (`acuvance_gui.py`) | 🟢 Verified (read-only) | Native PySide6 with fixed-size `Basic` (wizard) & `Advanced` modes; Flash gated behind `Experimental` toggle |
| Firmware flashing (`--flash`) | 🟡 Do NOT use yet | **UNTESTED** — based on USB captures of Windows Update Tool 1.0.9; awaiting spare XARVIS / S.BUS Link unit to verify flashing & abort recovery |
| TAOIII | 🔴 Unsupported | Not captured |

## Firmware Notice

**No Acuvance firmware files or proprietary software are included in this repository.** Download the official firmware files directly from Acuvance and pass them to the tool locally.

## Requirements

- Python 3.8+
- `pyserial` (`pip install pyserial`)
- `PySide6` for the desktop UI (`pip install PySide6`)
- **Acuvance Update Device Kit III (`OP-15087`)** (CP2102 USB-UART — the only kit tested so far), connected directly to your computer (avoid unpowered USB hubs)

## Usage

### Desktop UI (macOS / Linux)

```bash
pip install -r requirements.txt
python3 acuvance_gui.py
```

Includes a top-bar toggle between **Basic** (4-step guided wizard) and **Advanced** (single-window utility with a separate **Log** tab) inside the same fixed window size.

### CLI

Start the script first so it is actively probing (`.....`), then connect and **power on** the device (catching its power-on bootloader window):

```bash
# 1. Test the USB update kit alone (no ESC/adapter needed)
python3 acuvance_flash.py /dev/cu.usbserial-10 --check-kit

# 2. Detect the connected device and print its model & firmware version
python3 acuvance_flash.py /dev/cu.usbserial-10 --probe

# 3. Validate a firmware file and verify it matches the connected device (read-only)
python3 acuvance_flash.py /dev/cu.usbserial-10 --dry-run "XARVIS_XX_0A.0C.C1.40 (Ver.C140).kyc" --log session.log

# 4. Flash (EXPERIMENTAL — keep a spare unit or the official Windows updater handy)
python3 acuvance_flash.py /dev/cu.usbserial-10 --flash "XARVIS_XX_0A.0C.C1.40 (Ver.C140).kyc" --log session.log
```

On Linux, replace `/dev/cu.usbserial-10` with your CP2102 port (typically `/dev/ttyUSB0`).

## Architecture

- `acuvance_core.py` — Shared serial protocol, Intel HEX / `.upd` validation, SHA-256, logging, and sleep/`SIGINT` safety guards.
- `acuvance_flash.py` — Headless CLI wrapper.
- `acuvance_gui.py` — Native PySide6 GUI wrapper.

## Safety Checks Included

- Fails closed if the model/version cannot be parsed from the firmware filename (override only with `--force` in CLI).
- Restricts flashing to observed models (`0A.0C.C1`, `0B.00.B3`) unless `--force` is passed in CLI.
- Auto-detects ESC vs S.BUS adapter via `0xD6` instead of manual radio selection.
- Validates `.kyc` (Intel HEX checksums, lengths, record types, single EOF, non-empty data) and prints SHA-256 before connecting hardware.
- Holds a macOS `caffeinate -i` sleep assertion, ignores `SIGINT` (Ctrl+C) in CLI, and blocks closing the GUI window during the erase/write window.
- Optional `--log FILE` (CLI) / **Log** tab & **Save Log…** (GUI) for timestamped UTC diagnostics.

## License

Licensed under the [PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0/) — see [LICENSE](LICENSE). Free to use, copy, modify/fork, and publish for **noncommercial purposes only** (no selling or commercial use).
