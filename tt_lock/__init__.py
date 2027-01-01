from __future__ import annotations

from contextlib import ExitStack
import fcntl
import getpass
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

# --- Configuration ---
LOCK_DIR = Path("/tmp")
DEVICE_IDS = {0, 1, 2, 3}
LOCK_WAIT_SECONDS = 5
RESET_COMMAND = "tt-smi -r"


def get_lock_file_path(device_id: int, pid: int | None = None) -> Path:
    """Generates the path for the lock file."""
    if pid is None:
        pid = os.getpid()
    return LOCK_DIR / f"tt_lock_{device_id}_{pid}.lock"


def check_tt_visible_devices() -> set[int]:
    """Validates and parses the TT_VISIBLE_DEVICES environment variable."""
    devices_str = os.getenv("TT_VISIBLE_DEVICES")
    if not devices_str:
        raise RuntimeError("TT_VISIBLE_DEVICES environment variable is NOT set.")

    try:
        requested_devices = {int(d.strip()) for d in devices_str.split(',') if d.strip()}
    except ValueError:
        raise RuntimeError(f"TT_VISIBLE_DEVICES value '{devices_str}' must contain comma-separated integers.")

    if not requested_devices:
        raise RuntimeError("TT_VISIBLE_DEVICES must contain at least one device.")
    if not requested_devices.issubset(DEVICE_IDS):
        invalid_devices = requested_devices - DEVICE_IDS
        raise RuntimeError(f"Invalid device IDs in TT_VISIBLE_DEVICES: {invalid_devices}. Must be among {DEVICE_IDS}.")

    return requested_devices


def _open_guard(device_id: int, *, create: bool):
    """Use the same permanent inode and flock protocol as libtt_lock.so."""
    path = LOCK_DIR / f"tt_lock_{device_id}.guard"
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    created = False
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            raise
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o444)
            created = True
        except FileExistsError:
            # Another client won creation. Avoid O_CREAT on its file in sticky /tmp.
            fd = os.open(path, flags)

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError(f"Invalid device guard: {path}")
        if created:
            # Allow other users to open the guard even under umask 077.
            os.fchmod(fd, 0o444)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def guard_busy(device_id: int) -> bool:
    """For tt-lock show when a running child has outlived its PID marker."""
    try:
        guard = _open_guard(device_id, create=False)
    except FileNotFoundError:
        return False
    with guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def _try_lock(device_id: int):
    with ExitStack() as cleanup:
        guard = cleanup.enter_context(_open_guard(device_id, create=True))
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        # Existing clients use only PID files. Honor markers already present.
        if any(LOCK_DIR.glob(f"tt_lock_{device_id}_*.lock")):
            return None

        marker = get_lock_file_path(device_id)
        with marker.open("x") as status:
            cleanup.callback(marker.unlink, missing_ok=True)
            status.write(f"{os.getpid()},{time.time()},{getpass.getuser()}")
        cleanup.pop_all()
        return marker, guard


def release_locks(acquired_locks):
    for marker, guard in acquired_locks:
        if guard.closed:
            continue
        try:
            if marker.name.endswith(f"_{os.getpid()}.lock"):
                marker.unlink(missing_ok=True)
        except OSError as exc:
            print(f"Warning: could not remove {marker}: {exc}", file=sys.stderr)
        finally:
            # Never unlink the guard. A waiter may already have it open.
            guard.close()


def acquire_locks(devices):
    """Retry the entire request without holding idle devices while waiting."""
    requested = sorted(set(devices))
    if not requested or not DEVICE_IDS.issuperset(requested):
        raise ValueError(f"Invalid device set: {requested}")
    while True:
        acquired = []
        with ExitStack() as attempt:
            attempt.callback(release_locks, acquired)
            for device_id in requested:
                lock = _try_lock(device_id)
                if lock is None:
                    break
                acquired.append(lock)
            else:
                attempt.pop_all()
                return acquired
        print(f"Waiting for lock on device {device_id}...", flush=True)
        time.sleep(LOCK_WAIT_SECONDS)


def acquire_lock(device_id: int) -> tuple[Path, object]:
    return acquire_locks([device_id])[0]


def _run_locked(devices, command, **kwargs):
    locks = acquire_locks(devices)
    try:
        print(f"Acquired locks on devices {sorted(devices)}", flush=True)
        # If the wrapper is killed, the child still holds the same flock.
        fds = tuple(guard.fileno() for _, guard in locks)
        return subprocess.run(command, pass_fds=fds, **kwargs)
    finally:
        release_locks(locks)


def perform_reset(devices=DEVICE_IDS):
    if set(devices) != DEVICE_IDS:
        raise ValueError("Reset requires all devices")
    _run_locked(DEVICE_IDS, RESET_COMMAND.split(), timeout=30, check=True)


def main():
    """Entry point for python -m tt_lock."""
    def signal_handler(signum, frame):
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)
    try:
        devices = check_tt_visible_devices()
        if os.getenv("TT_RESET") == "1":
            perform_reset()
        if sys.argv[1:]:
            sys.exit(_run_locked(devices, sys.argv[1:]).returncode)
        release_locks(acquire_locks(devices))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
