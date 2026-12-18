# open-acuvance-updater

Unofficial, open-source utility for inspecting and updating Acuvance ESCs and S.BUS adapters via the Acuvance Update Device Kit (CP2102 USB-UART). Currently a Python CLI targeting **macOS and Linux**, with an Android (USB OTG) companion planned later.

> **Disclaimer:** This is an independent, personal open-source project and is **not affiliated with or endorsed by Acuvance**. Use at your own risk—no warranty is provided. An interrupted or failed firmware flash may leave your hardware unusable.

## Current Status

| Feature | Status | Notes |
| --- | --- | --- |
| Update Device Kit echo check (`--check-kit`) | Working | Verified on macOS |
| Device detection & ID (`--probe`) | Working | Verified on macOS with XARVIS XX (`0A.0C.C1`) and S.BUS adapter (`0B.00.B3`) |
| Firmware validation & match (`--dry-run`) | Working | Verified on macOS with XARVIS XX `Ver.C140` (`0A.0C.C1.40`) |
| Firmware flashing (`--flash`) | **Experimental / Untested on macOS** | Based on USB captures of Windows Update Tool 1.0.9; aborted-flash recovery has **not** yet been verified |
| TAOIII | Unsupported | Not captured |

## Firmware Notice

**No Acuvance firmware files or proprietary software are included in this repository.** Download the official firmware files directly from Acuvance and pass them to the tool locally.

## Requirements

- Python 3.8+
- `pyserial` (`pip install pyserial`)
- Acuvance Update Device Kit (CP2102 USB-UART) connected directly to your computer (avoid unpowered USB hubs)

## Usage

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

## Safety Checks Included

- Fails closed if the model/version cannot be parsed from the firmware filename (override only with `--force`).
- Restricts flashing to observed models (`0A.0C.C1`, `0B.00.B3`) unless `--force` is passed.
- Validates `.kyc` (Intel HEX checksums, lengths, record types, single EOF, non-empty data) and prints SHA-256 before connecting hardware.
- Optional `--expected-sha256` flag to pin exact firmware file hashes.
- Holds a macOS `caffeinate -i` sleep assertion and ignores `SIGINT` (Ctrl+C) during the erase/write window.
- Optional `--log FILE` for timestamped UTC diagnostics.

## License

MIT — see [LICENSE](LICENSE).
