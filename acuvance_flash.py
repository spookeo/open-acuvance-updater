#!/usr/bin/env python3
"""
acuvance_flash.py - unofficial macOS/Linux flasher CLI for Acuvance ESCs and S.BUS adapters

Uses the shared protocol module acuvance_core.py.
PERSONAL USE, NO WARRANTY. A failed or interrupted flash may leave the device unusable.
Bootloader recovery after an aborted flash has NOT been verified yet.
TAOIII is NOT supported (never captured).

Usage:
  python3 acuvance_flash.py /dev/cu.usbserial-10 --check-kit   (kit only, no device needed)
  python3 acuvance_flash.py /dev/cu.usbserial-10 --probe
  python3 acuvance_flash.py /dev/cu.usbserial-10 --dry-run firmware.kyc
  python3 acuvance_flash.py /dev/cu.usbserial-10 --flash firmware.kyc   (or .upd)

Requires: pip install pyserial
"""
import argparse
import os
import sys
import time

from acuvance_core import (
    FlashError,
    Link,
    SessionLog,
    check_compatibility,
    check_kit,
    describe_id,
    flash,
    open_serial,
    prepare_firmware,
    wait_for_device,
)


def _prompt_wait(link, timeout=60.0):
    print("Waiting for a device on the update kit...")
    print("Connect the device and power it ON now while this program is running.")
    kind = wait_for_device(
        link,
        timeout=timeout,
        on_tick=lambda: print(".", end="", flush=True),
    )
    print()
    return kind


def _cli_progress(i, total):
    if i % 25 == 0 or i == total:
        print(f"\r  {i}/{total} blocks", end="", flush=True)
    if i == total:
        print()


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

        ser = open_serial(args.port)
        link = Link(ser, log=log)

        if args.check_kit:
            seen = check_kit(link)
            print("Kit OK: it echoed the probe byte back (serial link works, 19200 8N1).")
            print(f"Device on the other end: {seen if seen else 'none detected (fine for this test)'}")
            return

        kind = _prompt_wait(link)
        ident = link.identify()
        print(f"Found {kind}:", describe_id(ident))
        log.write(f"DEVICE kind={kind} {describe_id(ident)}")
        if args.probe:
            return

        ok, msg = check_compatibility(fw, kind, ident, force=args.force)
        if not ok:
            raise FlashError(msg)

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
        flash(link, fw["frames"], on_progress=_cli_progress)
        log.write("FLASH TRANSFER COMPLETE")
        print("Transfer complete, waiting for the device to restart...")
        time.sleep(1.5)
        _prompt_wait(link, timeout=20)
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
