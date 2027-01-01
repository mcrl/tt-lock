#!/usr/bin/env python3
"""
Standalone CLI entry point script for tt-lock commands.
"""
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import tt_lock


def get_lock_info(lock_file: Path):
    """Reads PID, timestamp, and user from a lock file."""
    try:
        with open(lock_file, 'r') as f:
            content = f.read().split(',')
            pid = int(content[0])
            timestamp = float(content[1])
            user = content[2].strip()
            return pid, timestamp, user
    except Exception:
        return None

def tt_lock_show():
    """Displays lock holder and duration for each device."""
    print("## 🔒 Device Lock Status")
    print("-" * 50)
    print(f"{'Device':<8}{'PID':<8}{'User':<12}{'Held For':<12}")
    print("-" * 50)

    current_time = time.time()
    busy = 0

    for device_id in sorted(tt_lock.DEVICE_IDS):
        lock_files = list(tt_lock.LOCK_DIR.glob(f"tt_lock_{device_id}_*.lock"))

        if lock_files:
            lock_file = lock_files[0]
            info = get_lock_info(lock_file)
            busy += 1

            if info:
                pid, start_time, user = info
                duration = timedelta(seconds=int(current_time - start_time))
                print(f"{device_id:<8}{pid:<8}{user:<12}{str(duration):<12}")
            else:
                print(f"{device_id:<8}{'ERROR':<8}{'N/A':<12}{'N/A':<12}")
        elif tt_lock.guard_busy(device_id):
            busy += 1
            print(f"{device_id:<8}{'BUSY':<8}{'-':<12}{'-':<12}")
        else:
            print(f"{device_id:<8}{'FREE':<8}{'-':<12}{'-':<12}")

    if not busy:
        print("\n✅ All devices are currently FREE.")
    else:
        print(f"🔒 {busy} device(s) locked")

    print("-" * 50)

def tt_lock_reset():
    """Use the same all-device reservation as python -m tt_lock."""
    try:
        tt_lock.perform_reset()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Reset failed: {exc}")
    print("Device reset successful.")


def main_cli():
    """Entry point for the tt-lock command-line tool."""
    if len(sys.argv) < 2:
        print("Usage: tt-lock <show|reset>")
        sys.exit(1)

    command = sys.argv[1].lower()

    if command == "show":
        tt_lock_show()
    elif command == "reset":
        tt_lock_reset()
    else:
        print(f"Unknown command: {command}. Use 'show' or 'reset'.")
        sys.exit(1)

if __name__ == "__main__":
    main_cli()
