#!/usr/bin/env python3
"""
acuvance_flash.py - unofficial macOS/Linux flasher for Acuvance ESCs and S.BUS adapters

Reimplements the serial protocol of "Acuvance Update Tool" 1.0.9, reverse-engineered
from USB captures of one successful XARVIS XX (ESC) update and one S.BUS adapter update.
PERSONAL USE, NO WARRANTY. A failed or interrupted flash may leave the device unusable.
Bootloader recovery after an aborted flash has NOT been verified yet.
TAOIII is NOT supported (never captured).

Link: CP2102 USB-UART (Update Device Kit), 19200 baud, 8N1, no flow control,
      DTR and RTS held low. The kit is half-duplex: every byte you send is echoed back.

Protocol (observed):
  probe      TX d6      -> echo d6, plus a presence byte:  d7 = ESC,  02 = S.BUS adapter
  identify   TX d7      -> echo d7, then 8 bytes: MM MM MM VV xx xx xx xx
                           MM MM MM = model (ESC 0A 0C C1, S.BUS 0B 00 B3),
                           VV = firmware version (decimal when displayed: 0x28 -> "40")
  start      TX 39      -> echo 39, then 61
             TX 31      -> echo 31, then 01 (0.3-0.9 s later: flash erase)
  data       ESC (.kyc, Intel HEX): per record  TX 3A + LEN ADDR_H ADDR_L TYPE DATA.. CHK
                                    (raw binary record bytes) -> 01 ack
             S.BUS (.upd): file is a run of chunks, each starting with its own total
                           length byte; each chunk is sent verbatim -> 01 ack
  finish     wait ~1.5 s, probe + identify again; VV should be the new version

NOTE: the device only answers after it is connected (or reconnected) while this program is
already running and probing - same as the Windows tool. Start the script first, then connect.

Usage:
  python3 acuvance_flash.py /dev/cu.usbserial-10 --check-kit   (kit only, no device needed)
  python3 acuvance_flash.py /dev/cu.usbserial-10 --probe
  python3 acuvance_flash.py /dev/cu.usbserial-10 --dry-run firmware.kyc
  python3 acuvance_flash.py /dev/cu.usbserial-10 --flash firmware.kyc   (or .upd)

Requires: pip install pyserial
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import os
import re
import signal
import subprocess
import sys
import time

BAUD = 19200
PROBE, IDENT = 0xD6, 0xD7
START_A, START_B = 0x39, 0x31
ACK = 0x01
START_A_REPLY = 0x61
PRESENCE = {0xD7: "ESC", 0x02: "S.BUS adapter"}

# Models observed in USB captures so far.
KNOWN_MODELS = {
    bytes([0x0A, 0x0C, 0xC1]): ("XARVIS XX", "ESC"),
    bytes([0x0B, 0x00, 0xB3]): ("S.BUS adapter", "S.BUS adapter"),
}

# Standard Intel HEX record types.
VALID_IHEX_TYPES = {0x00, 0x01, 0x02, 0x03, 0x04, 0x05}


class FlashError(Exception):
    pass


# ----------------------------------------------------------------------------- logging
class SessionLog:
    """Optional timestamped diagnostic log for troubleshooting and beta testing."""

    def __init__(self, path=None):
        self.path = path
        self._fp = open(path, "a", encoding="utf-8") if path else None

    def write(self, message):
        if self._fp is None:
            return
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self._fp.write(f"[{ts}] {message}\n")
        self._fp.flush()

    def close(self):
        if self._fp is not None:
            self._fp.close()
            self._fp = None


# ----------------------------------------------------------------------------- safety guards
@contextmanager
def prevent_sleep():
    """Hold a macOS idle-sleep assertion for the duration of a flash."""
    proc = None
    if sys.platform == "darwin":
        try:
            proc = subprocess.Popen(
                ["caffeinate", "-i", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            proc = None
    try:
        yield
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()


@contextmanager
def ignore_sigint_during_flash():
    """Prevent accidental Ctrl+C from aborting mid-erase or mid-write."""
    prev = signal.getsignal(signal.SIGINT)

    def _warn(_signum, _frame):
        print(
            "\n[!] Interrupt ignored during flashing to avoid bricking the device. "
            "Wait for completion.",
            file=sys.stderr,
            flush=True,
        )

    signal.signal(signal.SIGINT, _warn)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev)


# ----------------------------------------------------------------------------- files
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_kyc(path):
    """ESC firmware: Intel HEX text. Returns the frames to transmit (':' + raw record)."""
    frames = []
    eof_seen = False
    data_records = 0
    with open(path, "rb") as f:
        lines = f.read().splitlines()
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        if eof_seen:
            raise FlashError(f"line {n}: unexpected record after EOF record")
        if not line.startswith(b":"):
            raise FlashError(f"line {n}: not an Intel HEX record")
        try:
            raw = bytes.fromhex(line[1:].decode("ascii"))
        except ValueError:
            raise FlashError(f"line {n}: bad hex")
        if len(raw) < 5 or raw[0] != len(raw) - 5:
            raise FlashError(f"line {n}: length field does not match record")
        if sum(raw) & 0xFF:
            raise FlashError(f"line {n}: bad checksum")
        rec_type = raw[3]
        if rec_type not in VALID_IHEX_TYPES:
            raise FlashError(f"line {n}: unexpected Intel HEX record type 0x{rec_type:02X}")
        if rec_type == 0x00:
            data_records += 1
        elif rec_type == 0x01:
            eof_seen = True
        frames.append(b":" + raw)
    if not frames or not eof_seen:
        raise FlashError("file does not end with an EOF record")
    if data_records == 0:
        raise FlashError("file contains no Intel HEX data records")
    return frames


def load_upd(path):
    """S.BUS firmware: run of length-prefixed chunks that are sent exactly as stored."""
    with open(path, "rb") as f:
        data = f.read()
    frames, i = [], 0
    while i < len(data):
        n = data[i]
        if n < 2 or i + n > len(data):
            raise FlashError(f"bad chunk length {n} at offset {i}: file is not a valid .upd")
        frames.append(data[i:i + n])
        i += n
    if not frames:
        raise FlashError("empty file")
    return frames


def load_firmware(path):
    p = path.lower()
    if p.endswith(".kyc"):
        return load_kyc(path), "ESC"
    if p.endswith(".upd"):
        return load_upd(path), "S.BUS adapter"
    raise FlashError("unknown firmware type (expected .kyc or .upd)")


def expected_from_filename(path):
    """e.g. 'XARVIS_XX_0A.0C.C1.40__Ver.C140_.kyc' or 'S BUS Ver.3.13(0B.00.B3.13) .upd'
    -> (model bytes, decimal version)."""
    name = os.path.basename(path)
    m = re.search(r"([0-9A-Fa-f]{2})\.([0-9A-Fa-f]{2})\.([0-9A-Fa-f]{2})\.(\d+)", name)
    if not m:
        return None, None
    return bytes(int(m.group(i), 16) for i in (1, 2, 3)), int(m.group(4))


# ----------------------------------------------------------------------------- link
class Link:
    """Half-duplex helper: writes, strips the local echo, returns the device's reply."""

    def __init__(self, ser, log=None):
        self.ser = ser
        self.log = log  # optional SessionLog

    def _read(self, n, timeout):
        end = time.monotonic() + timeout
        buf = b""
        while len(buf) < n and time.monotonic() < end:
            buf += self.ser.read(n - len(buf))
        return buf

    def txrx(self, tx, reply_len, timeout=1.0, allow_short=False, log_tx=True):
        self.ser.reset_input_buffer()
        self.ser.write(tx)
        self.ser.flush()
        data = self._read(len(tx) + reply_len, timeout)
        if data[: len(tx)] != tx:
            if self.log:
                self.log.write(f"ECHO MISMATCH tx={tx.hex()} rx={data.hex()}")
            raise FlashError(
                f"echo mismatch: sent {tx[:6].hex()} got {data[:len(tx)][:6].hex() or 'nothing'}"
                " (is the update kit connected?)"
            )
        reply = data[len(tx):]
        if self.log and log_tx:
            self.log.write(f"TX {tx.hex()} -> RX {reply.hex() or '(none)'}")
        if len(reply) < reply_len and not allow_short:
            raise FlashError(
                f"short reply to {tx[:4].hex()}...: wanted {reply_len} byte(s), "
                f"got {reply.hex() or 'none'}"
            )
        return reply

    def probe(self):
        """Returns the device kind ('ESC' / 'S.BUS adapter') or None if nothing answered."""
        r = self.txrx(bytes([PROBE]), 1, timeout=0.3, allow_short=True, log_tx=False)
        kind = PRESENCE.get(r[0]) if r else None
        if r and self.log:
            self.log.write(f"PROBE reply={r.hex()} -> {kind or 'unknown'}")
        return kind

    def identify(self):
        return self.txrx(bytes([IDENT]), 8, timeout=0.5)  # MM MM MM VV xx xx xx xx


def describe_id(r):
    model = r[:3]
    known = KNOWN_MODELS.get(model)
    label = f" ({known[0]})" if known else " (UNRECOGNIZED MODEL)"
    return (
        f"model {r[0]:02X}.{r[1]:02X}.{r[2]:02X}{label}  "
        f"version {r[3]} (0x{r[3]:02X})  raw {r.hex()}"
    )


def wait_for_device(link, timeout=60.0):
    print("Waiting for a device on the update kit...")
    print("Connect the device NOW (as in Acuvance's guide). If it is already connected, unplug it")
    print("from the kit's cable and plug it back in: devices only answer after a fresh connection")
    print("made while this program is running. Repeat if nothing happens.")
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        kind = link.probe()
        if kind:
            print()
            return kind
        print(".", end="", flush=True)
        time.sleep(0.5)
    print()
    raise FlashError("no device answered within the timeout (kit echo was fine; check the "
                     "device connection/power, or run --check-kit)")


def check_kit(link, tries=5):
    """Kit-only test: the kit echoes every byte, so an echo proves the CP2102 link works."""
    seen = None
    data = b""
    for _ in range(tries):
        link.ser.reset_input_buffer()
        link.ser.write(bytes([PROBE]))
        link.ser.flush()
        data = link._read(2, 0.3)
        if data[:1] == bytes([PROBE]):
            seen = PRESENCE.get(data[1]) if len(data) > 1 else None
            if seen:
                break
        elif data:
            raise FlashError(f"unexpected bytes from the kit: {data.hex()}")
        time.sleep(0.2)
    if not data:
        raise FlashError("no echo from the kit: wrong port, or the kit is not wired/connected")
    print("Kit OK: it echoed the probe byte back (serial link works, 19200 8N1).")
    print(f"Device on the other end: {seen if seen else 'none detected (fine for this test)'}")


# ----------------------------------------------------------------------------- flash
def flash(link, frames, progress=True):
    r = link.txrx(bytes([START_A]), 1, timeout=1.0)
    if r != bytes([START_A_REPLY]):
        raise FlashError(f"unexpected reply to 0x39: {r.hex()} (wanted 61)")
    with prevent_sleep(), ignore_sigint_during_flash():
        r = link.txrx(bytes([START_B]), 1, timeout=5.0)  # device erases flash here
        if r != bytes([ACK]):
            raise FlashError(f"unexpected reply to 0x31: {r.hex()} (wanted 01)")
        total = len(frames)
        for i, fr in enumerate(frames, 1):
            r = link.txrx(fr, 1, timeout=1.0, log_tx=False)
            if r != bytes([ACK]):
                if link.log:
                    link.log.write(f"BLOCK {i}/{total} FAIL tx={fr.hex()} rx={r.hex() or '(none)'}")
                raise FlashError(
                    f"block {i}/{total} not acknowledged (got {r.hex() or 'nothing'}). "
                    "Flash was erased and transfer is incomplete. Save any --log output, "
                    "do not disconnect blindly until ready, and check whether the device "
                    "still responds to --probe on reconnect (or recover using the official "
                    "Acuvance Windows Update Tool)."
                )
            if progress and (i % 25 == 0 or i == total):
                print(f"\r  {i}/{total} blocks", end="", flush=True)
        if progress:
            print()


def prepare_firmware(path, expected_sha256=None):
    """Load, validate, and summarize a firmware file before touching any hardware."""
    if not os.path.isfile(path):
        raise FlashError(f"firmware file not found: {path}")
    digest = sha256_file(path)
    if expected_sha256 and digest.lower() != expected_sha256.lower():
        raise FlashError(
            f"SHA-256 mismatch: file has {digest}, expected {expected_sha256.lower()}"
        )
    frames, expected_kind = load_firmware(path)
    model, ver = expected_from_filename(path)
    return {
        "path": path,
        "sha256": digest,
        "frames": frames,
        "expected_kind": expected_kind,
        "model": model,
        "ver": ver,
        "size": os.path.getsize(path),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port", help="e.g. /dev/cu.usbserial-10")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check-kit", action="store_true", help="test the update kit only (no device needed)")
    g.add_argument("--probe", action="store_true", help="only detect the device and print its ID")
    g.add_argument("--dry-run", metavar="FILE", help="validate FILE and match against connected device without flashing")
    g.add_argument("--flash", metavar="FILE", help="flash this .kyc (ESC) or .upd (S.BUS) file")
    ap.add_argument("--expected-sha256", metavar="HEX", help="verify firmware file matches this SHA-256 before flashing")
    ap.add_argument("--log", metavar="FILE", help="append timestamped session diagnostics to FILE")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    ap.add_argument("--force", action="store_true", help="override model/filename/recognition safety checks")
    args = ap.parse_args()

    log = SessionLog(args.log)
    ser = None
    try:
        fw_path = args.dry_run or args.flash
        fw = None
        if fw_path:
            # Fail fast on bad files before asking the user to plug anything in.
            fw = prepare_firmware(fw_path, expected_sha256=args.expected_sha256)
            model_str = fw["model"].hex().upper() if fw["model"] else "UNKNOWN"
            ver_str = str(fw["ver"]) if fw["ver"] is not None else "UNKNOWN"
            print(
                f"Firmware: {os.path.basename(fw['path'])} ({fw['size']} bytes, "
                f"{len(fw['frames'])} blocks, type={fw['expected_kind']})"
            )
            print(f"SHA-256:  {fw['sha256']}")
            print(f"Filename: model {model_str}, version {ver_str}")
            log.write(
                f"FIRMWARE path={fw['path']} size={fw['size']} blocks={len(fw['frames'])} "
                f"sha256={fw['sha256']} model={model_str} ver={ver_str}"
            )
            if fw["model"] is None and not args.force:
                raise FlashError(
                    "could not determine model/version from firmware filename (renamed file?). "
                    "Use the original Acuvance filename, or pass --force only if you are certain."
                )

        import serial  # pyserial

        ser = serial.Serial(args.port, BAUD, bytesize=8, parity="N", stopbits=1,
                            timeout=0.05, xonxoff=False, rtscts=False, dsrdtr=False)
        ser.dtr = False
        ser.rts = False
        link = Link(ser, log=log)

        if args.check_kit:
            check_kit(link)
            return

        kind = wait_for_device(link)
        ident = link.identify()
        print(f"Found {kind}:", describe_id(ident))
        log.write(f"DEVICE kind={kind} {describe_id(ident)}")
        if args.probe:
            return

        # Pre-flight compatibility checks (all before any erase/write command).
        if fw["expected_kind"] != kind:
            raise FlashError(
                f"firmware file type ({fw['expected_kind']}) does not match connected {kind}"
            )
        if ident[:3] not in KNOWN_MODELS and not args.force:
            raise FlashError(
                f"device model {ident[:3].hex().upper()} is not in the tested model list "
                f"({', '.join(m.hex().upper() for m in KNOWN_MODELS)}). "
                "Refusing to flash without --force."
            )
        if fw["model"] and ident[:3] != fw["model"] and not args.force:
            raise FlashError(
                "device model does not match the firmware filename. Use --force only if sure."
            )

        if args.dry_run:
            print("Dry run OK: firmware validated and matches the connected device. Nothing was written.")
            return

        print("NOTE: connect the update kit directly to your computer (no unpowered USB hubs).")
        if not args.yes:
            if input("Type 'flash' to continue: ").strip() != "flash":
                print("aborted")
                log.write("ABORTED by user")
                return

        print("Flashing - do not unplug or power off...")
        log.write("FLASH START")
        flash(link, fw["frames"])
        log.write("FLASH TRANSFER COMPLETE")
        print("Transfer complete, waiting for the device to restart...")
        time.sleep(1.5)
        wait_for_device(link, timeout=20)
        new = link.identify()
        print("Device now reports:", describe_id(new))
        log.write(f"POST-FLASH {describe_id(new)}")
        if fw["ver"] is not None and new[3] != fw["ver"]:
            print(f"WARNING: expected version {fw['ver']}, device reports {new[3]}")
        else:
            print("Update complete. Disconnect the device from the kit.")
    except FlashError as e:
        log.write(f"ERROR: {e}")
        print("ERROR:", e, file=sys.stderr)
        sys.exit(1)
    finally:
        if ser is not None:
            ser.close()
        log.close()


if __name__ == "__main__":
    main()
