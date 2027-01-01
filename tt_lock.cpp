#include <cerrno>
#include <csignal>
#include <cstdlib>
#include <ctime>
#include <fcntl.h>
#include <glob.h>
#include <iostream>
#include <limits.h>
#include <pwd.h>
#include <set>
#include <sstream>
#include <string>
#include <system_error>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef TT_LOCK_DIR
#define TT_LOCK_DIR "/tmp"
#endif

static const std::set<int> DEVICE_IDS = {0, 1, 2, 3};
static constexpr int LOCK_WAIT_SECONDS = 5;
static const char* RESET_COMMAND = "tt-smi -r";

static std::string get_username();

[[noreturn]] static void fail(const std::string& operation) {
    throw std::system_error(errno, std::generic_category(), operation);
}

// flock is on the permanent guard, never on the per-PID status file.
// Open read-only so users sharing a sticky /tmp need no write access.
static int open_guard(const std::string& path) {
    constexpr int flags = O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK;
    int fd = open(path.c_str(), flags);
    if (fd < 0 && errno == ENOENT) {
        fd = open(path.c_str(), flags | O_CREAT | O_EXCL, 0444);
        if (fd < 0 && errno == EEXIST) {
            fd = open(path.c_str(), flags);
        } else if (fd >= 0 && fchmod(fd, 0444) < 0) {
            int error = errno;
            close(fd);
            throw std::system_error(error, std::generic_category(), path);
        }
    }
    if (fd < 0) fail(path);
    struct stat st {};
    if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode)) {
        close(fd);
        throw std::runtime_error("Invalid device guard: " + path);
    }
    return fd;
}

static bool has_marker(const std::string& pattern) {
    glob_t files {};
    int status = glob(pattern.c_str(), GLOB_ERR, nullptr, &files);
    globfree(&files);
    if (status != 0 && status != GLOB_NOMATCH) {
        throw std::runtime_error("Cannot check device markers: " + pattern);
    }
    return status == 0;
}

struct DeviceLock {
    int fd = -1;
    char marker[PATH_MAX] {};
    volatile std::sig_atomic_t owner = 0;

    bool try_acquire(int device_id) {
        std::string prefix = TT_LOCK_DIR "/tt_lock_" + std::to_string(device_id);
        fd = open_guard(prefix + ".guard");
        if (flock(fd, LOCK_EX | LOCK_NB) < 0) {
            if (errno == EWOULDBLOCK) return false;
            fail("flock");
        }
        // Also wait for active markers from legacy clients during rollout.
        if (has_marker(prefix + "_*.lock")) return false;

        const auto pid = getpid();
        std::string path = prefix + "_" + std::to_string(pid) + ".lock";
        if (path.size() >= sizeof(marker)) throw std::runtime_error("Marker path too long");
        path.copy(marker, path.size());
        marker[path.size()] = '\0';
        std::string content = std::to_string(pid) + "," +
                              std::to_string(time(nullptr)) + "," + get_username();
        int status_fd = open(marker, O_CREAT | O_WRONLY | O_EXCL | O_CLOEXEC, 0644);
        if (status_fd < 0) fail(path);
        owner = pid;
        ssize_t written = write(status_fd, content.data(), content.size());
        if (close(status_fd) < 0 || written != static_cast<ssize_t>(content.size())) {
            throw std::runtime_error("Cannot write device marker: " + path);
        }
        return true;
    }

    void release() {
        if (owner == getpid()) {
            unlink(marker);
            owner = 0;
        }
        if (fd >= 0) {
            close(fd);
            fd = -1;
        }
    }

    ~DeviceLock() { release(); }
};

static DeviceLock locks[4];

static void release_locks() {
    for (auto& lock : locks) lock.release();
}

static void signal_handler(int signum) {
    // No streams, heap operations or destructors in the signal handler.
    for (auto& lock : locks) {
        if (lock.owner == getpid()) unlink(lock.marker);
    }
    _exit(128 + signum);
}

static void acquire_locks(const std::set<int>& devices) {
    while (true) {
        int busy = -1;
        for (int id : devices) {
            if (!locks[id].try_acquire(id)) {
                busy = id;
                break;
            }
        }
        if (busy == -1) return;
        release_locks();
        std::cout << "Waiting for lock on device " << busy << "..." << std::endl;
        sleep(LOCK_WAIT_SECONDS);
    }
}

class TTLockGuard {
public:
    TTLockGuard() {
        signal(SIGTERM, signal_handler);
        signal(SIGINT, signal_handler);
        const auto devices = check_tt_visible_devices();
        const char* reset = getenv("TT_RESET");
        if (reset && std::string(reset) == "1") {
            acquire_locks(DEVICE_IDS);
            // Let the reset process retain the guards if its parent exits.
            for (const auto& lock : locks) {
                if (fcntl(lock.fd, F_SETFD, 0) < 0) fail("inherit reset guard");
            }
            if (system(RESET_COMMAND) != 0) {
                throw std::runtime_error("Device reset failed");
            }
            release_locks();
        }
        acquire_locks(devices);
    }

    ~TTLockGuard() { release_locks(); }

private:
    std::set<int> check_tt_visible_devices() {
        const char* devices_env = getenv("TT_VISIBLE_DEVICES");
        if (!devices_env) {
            throw std::runtime_error("TT_VISIBLE_DEVICES environment variable is NOT set.");
        }

        std::set<int> requested_devices;
        std::string devices_str(devices_env);
        std::stringstream ss(devices_str);
        std::string token;

        while (std::getline(ss, token, ',')) {
            // Trim whitespace
            token.erase(0, token.find_first_not_of(" \t\n\r"));
            token.erase(token.find_last_not_of(" \t\n\r") + 1);

            if (token.empty()) continue;

            try {
                std::size_t used = 0;
                int device_id = std::stoi(token, &used);
                if (used != token.size()) throw std::runtime_error("Invalid device ID: " + token);
                if (DEVICE_IDS.find(device_id) == DEVICE_IDS.end()) {
                    throw std::runtime_error("Invalid device ID: " + token + ". Must be among {0, 1, 2, 3}.");
                }
                requested_devices.insert(device_id);
            } catch (const std::invalid_argument&) {
                throw std::runtime_error("TT_VISIBLE_DEVICES must contain comma-separated integers.");
            }
        }

        if (requested_devices.empty()) {
            throw std::runtime_error("TT_VISIBLE_DEVICES is empty or invalid.");
        }

        return requested_devices;
    }
};

// For explicit initialization - user must call tt_lock_init() at the start of main()
static TTLockGuard* global_lock_guard = nullptr;

extern "C" {
    void tt_lock_init() {
        if (!global_lock_guard) {
            try {
                global_lock_guard = new TTLockGuard();
            } catch (const std::exception& error) {
                release_locks();
                std::cerr << "Error: " << error.what() << std::endl;
                std::exit(1);
            }
        }
    }

    void tt_lock_cleanup() {
        if (global_lock_guard) {
            delete global_lock_guard;
            global_lock_guard = nullptr;
        }
    }
}

// Helper function to get the current username
std::string get_username() {
    const char* user = getenv("USER");
    if (user) {
        return std::string(user);
    }

    // Fallback to getpwuid if USER env var is not set
    struct passwd* pw = getpwuid(getuid());
    if (pw) {
        return std::string(pw->pw_name);
    }

    return "unknown";
}
