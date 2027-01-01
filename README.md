# 🔒 TT-Lock

A device locking system for TT hardware that prevents concurrent access to devices by multiple processes.

## Overview

Python, C++ and the reset command coordinate access to devices 0–3 through
[flock](https://man7.org/linux/man-pages/man2/flock.2.html) on a shared local
Linux `/tmp`. All clients must agree on which physical device each ID denotes.
Use one locking layer per program. Wrapping a binary that already calls
`tt_lock_init()` would make it wait for its own reservation.

**Upgrading a shared host** — Drain existing jobs and update each Python
installation and C++ library together. Updated clients wait for existing PID
markers, but legacy clients can still race during startup. All clients must
use the new protocol for mutual exclusion.

## Features

- ✅ **File-based locking**: One permanent guard per device and one PID marker per owner
- ✅ **Device validation**: Ensures `TT_VISIBLE_DEVICES` is set and valid
- ✅ **Lock monitoring**: View which processes hold locks and for how long
- ✅ **Automatic cleanup**: Locks released on program exit or signal (SIGTERM/SIGINT)
- ✅ **Garbage collection**: Automatic cleanup of stale locks from dead processes
- ✅ **Automatic reset**: Optional device reset before program execution with all devices locked
- ✅ **Python & C++ support**: Works with both languages
- ✅ **Race condition handling**: Robust lock acquisition with retry logic
- ✅ **Signal handling**: Proper cleanup on Ctrl+C or normal termination
- ✅ **System service**: Can run garbage collector as systemd daemon

---

## Installation

### Python Package

```bash
cd tt-lock
pip install .
```

This installs:
- Python module for `python -m tt_lock`
- Command-line tool `tt-lock`
- Garbage collector `tt-lock-gc`

**Optional: Install Garbage Collector as System Service**
```bash
# Copy and enable systemd service
sudo cp tt-lock-gc.service /etc/systemd/system/
sudo systemctl enable tt-lock-gc
sudo systemctl start tt-lock-gc
```

### C++ Library

```bash
cd tt-lock
make
```

This creates:
- `libtt_lock.so` - Shared library
- `test_program` - Example executable

---

## Usage

### Python

Wrap your Python program with lock management:

```bash
# Set which devices to lock (comma-separated: 0,1,2,3)
export TT_VISIBLE_DEVICES=0,2

# Run your program through tt-lock
python -m tt_lock python your_script.py [args...]
```

**Example:**
```bash
TT_VISIBLE_DEVICES=0,1 python -m tt_lock python train.py --epochs 100
```

### C++

1. **Include the library in your code:**

```cpp
#include <iostream>

// Declare tt_lock functions
extern "C" void tt_lock_init();
extern "C" void tt_lock_cleanup();

int main() {
    // Initialize and acquire locks
    tt_lock_init();
    
    // Your program logic here
    std::cout << "Running with device locks..." << std::endl;
    
    // Clean up and release locks
    tt_lock_cleanup();
    return 0;
}
```

2. **Compile and link:**

```bash
g++ -std=c++17 your_program.cpp -L. -ltt_lock -o your_program
```

3. **Run:**

```bash
export TT_VISIBLE_DEVICES=1,3
LD_LIBRARY_PATH=. ./your_program
```

---

## Environment Variables

### `TT_VISIBLE_DEVICES` (Required)

Comma-separated list of device IDs to lock. Must be subset of {0, 1, 2, 3}.

```bash
export TT_VISIBLE_DEVICES=0,2    # Lock devices 0 and 2
export TT_VISIBLE_DEVICES=1      # Lock only device 1
export TT_VISIBLE_DEVICES=0,1,2,3  # Lock all devices
```

❌ **Error if not set:**
```
Error: TT_VISIBLE_DEVICES environment variable is NOT set.
```

### `TT_RESET` (Optional)

If set to `1`, waits for all devices to be free, runs `tt-smi -r`, then starts the program.

```bash
export TT_RESET=1
TT_VISIBLE_DEVICES=0,1 python -m tt_lock python train.py
```

**Behavior:**
1. Acquires locks on **all** devices (0, 1, 2, 3)
2. Executes `tt-smi -r` to reset devices while holding all locks
3. Releases reset locks
4. Acquires locks for requested devices (from `TT_VISIBLE_DEVICES`)
5. Runs the program

---

## Command-Line Tools

### `tt-lock-gc` (Garbage Collector)

Automatic cleanup of stale lock files from dead processes. Can run as:
- **System daemon** (recommended for production)
- **Foreground process** (for testing/debugging)
- **One-time cleanup** (manual cleanup)

#### Usage

```bash
# Run once and exit (manual cleanup)
tt-lock-gc --once

# Run in foreground with logging (testing)
tt-lock-gc --foreground

# Run with custom interval (default: 30 seconds)
tt-lock-gc --interval 60 --foreground

# Run as background daemon (production)
tt-lock-gc  # Silent background mode
```

#### Example Output

```bash
$ tt-lock-gc --once
🔒 TT-Lock Garbage Collector - Single Run
  🧹 Cleaning stale lock: tt_lock_0_12345.lock (PID 12345 not found)
  🧹 Cleaning stale lock: tt_lock_2_12345.lock (PID 12345 not found)

Results:
  Total locks found: 4
  Active locks: 2
  Stale locks: 2
  Cleaned: 2
```

#### System Service Installation (Linux)

Install as a systemd service for automatic startup:

```bash
# Copy service file
sudo cp tt-lock-gc.service /etc/systemd/system/

# Install the Python script
sudo pip install -e .
# OR manually copy:
# sudo cp tt_lock_gc.py /usr/local/bin/

# Enable and start the service
sudo systemctl enable tt-lock-gc
sudo systemctl start tt-lock-gc

# Check status
sudo systemctl status tt-lock-gc

# View logs
sudo journalctl -u tt-lock-gc -f
```

**Service Configuration:**
- Runs as: `root` (required to clean locks from all users)
- Check interval: 30 seconds (configurable)
- Auto-restart on failure
- Limited permissions (ProtectSystem, ProtectHome)

### `tt-lock show`

Display current lock status for all devices:

```bash
$ tt-lock show
## 🔒 Device Lock Status
--------------------------------------------------
Device  PID     User        Held For    
--------------------------------------------------
0       FREE    -           -           
1       12345   jongwon     0:02:34     
2       FREE    -           -           
3       12345   jongwon     0:02:34     

🔒 2 device(s) locked
--------------------------------------------------
```

**Output columns:**
- **Device**: Device ID (0-3)
- **PID**: Process ID from the marker, "BUSY" for a held guard without a marker, or "FREE"
- **User**: Username of lock holder
- **Held For**: Duration lock has been held (HH:MM:SS)

### `tt-lock reset`

Acquire locks on all devices, then reset them:

```bash
$ tt-lock reset
Waiting for lock on device 1...
Acquired locks on devices [0, 1, 2, 3]
Device reset successful.
```

**Use cases:**
- Safely reset all devices (prevents conflicts during reset)
- Clear stuck devices between runs
- Ensure clean state before critical operations

---

## Lock File Format

Lock files are created in `/tmp` with the naming convention:

```
tt_lock_[device]_[PID].lock
```

**Examples:**
- `tt_lock_0_12345.lock` - Device 0 locked by process 12345
- `tt_lock_2_98765.lock` - Device 2 locked by process 98765

**File contents:**
```
[PID],[timestamp],[username]
```

Example: `12345,1700400000.123,jongwon`

---

## How It Works

### Lock Acquisition

1. Validate `TT_VISIBLE_DEVICES` and visit the requested devices in sorted order.
2. Open `/tmp/tt_lock_[device].guard` read-only and try an exclusive, nonblocking
   `flock`. Each device has one stable file shared by all users.
3. While holding that guard, check for an existing PID marker. If clear, create
   the usual `tt_lock_[device]_[PID].lock` status file for `tt-lock show` and GC.
4. If any device is busy, release the partial set before the five-second wait.
   Start the workload only after acquiring the entire set. Both automatic
   resets and `tt-lock reset` reserve all four devices for the reset command.

### Lock Release

On release, remove the PID marker before closing the guard. **Never unlink or
replace a guard file.** Doing so could let two clients lock different inodes.
The zero-length guard files persist between runs. Their presence says nothing
about ownership, and the garbage collector only scans PID markers.

The Python wrapper also passes the guard descriptors to the child. A child
that keeps its descriptors open retains the reservation if the wrapper dies.
`tt-lock show` reports `BUSY` when a guard is locked without a visible marker.
A snapshot is advisory. Always acquire locks before using hardware.

---

## Examples

### Example 1: Training Script (Python)

```bash
#!/bin/bash
export TT_VISIBLE_DEVICES=0,1
export TT_RESET=1

python -m tt_lock python train.py \
    --model resnet50 \
    --batch-size 32 \
    --epochs 100
```

### Example 2: Inference Server (C++)

```cpp
#include <iostream>
#include <unistd.h>

extern "C" void tt_lock_init();
extern "C" void tt_lock_cleanup();

int main() {
    tt_lock_init();
    
    std::cout << "Starting inference server..." << std::endl;
    // Run server logic
    sleep(3600);
    
    tt_lock_cleanup();
    return 0;
}
```

```bash
# Compile
g++ -std=c++17 server.cpp -L. -ltt_lock -o server

# Run on devices 2,3
TT_VISIBLE_DEVICES=2,3 LD_LIBRARY_PATH=. ./server
```

### Example 3: Monitoring Locks

Terminal 1:
```bash
$ TT_VISIBLE_DEVICES=0,1 python -m tt_lock python long_running.py
Acquired locks on devices [0, 1]
```

Terminal 2:
```bash
$ tt-lock show
## 🔒 Device Lock Status
--------------------------------------------------
Device  PID     User        Held For    
--------------------------------------------------
0       45678   jongwon     0:01:23     
1       45678   jongwon     0:01:23     
2       FREE    -           -           
3       FREE    -           -           

🔒 2 device(s) locked
--------------------------------------------------
```

---

## Troubleshooting

### Stale PID markers

After an abrupt exit, `tt-lock-gc --once` can remove markers whose PID no
longer exists. Use the service for cleanup across users. Do not delete
active markers or guards, and do not reset hardware to clear a marker.

### Permission Denied

Ensure `/tmp` is writable:
```bash
ls -ld /tmp
# Should show: drwxrwxrwt
```

### "TT_VISIBLE_DEVICES is NOT set"

Always set the environment variable before running:
```bash
export TT_VISIBLE_DEVICES=0,1
python -m tt_lock python your_script.py
```

### C++ Library Not Found

Add library path to `LD_LIBRARY_PATH`:
```bash
export LD_LIBRARY_PATH=/path/to/tt-lock:$LD_LIBRARY_PATH
./your_program
```

---

## Building from Source

```bash
# Clone repository
git clone <repository-url>
cd tt-lock

# Install Python package
pip install -e .

# Build C++ library
make

# Run the isolated test suite (requires Python 3.10+ and a C++17 compiler)
python -m unittest discover -s tests -v

# Optional example using the shared host locks
TT_VISIBLE_DEVICES=0,1 LD_LIBRARY_PATH=. ./test_program
```

---

## API Reference

### Python

```python
# In __init__.py (internal use)
check_tt_visible_devices() -> set[int]
acquire_lock(device_id: int) -> tuple[Path, object]
acquire_locks(devices) -> list[tuple[Path, object]]
release_locks(acquired_locks: list)
perform_reset(devices: set[int])
```

### C++

```cpp
extern "C" void tt_lock_init();      // Initialize and acquire locks
extern "C" void tt_lock_cleanup();   // Release locks
```

---

## License

See `LICENSE` file for details.

---

## Support

For issues or questions, please contact the TT infrastructure team or file an issue in the repository.
