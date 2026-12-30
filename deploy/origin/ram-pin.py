#!/usr/bin/env python3
"""Keep the hosted servers' databases in RAM (ram-pin.service).

Reads each database into the kernel's page cache and mlock()s it there, so every read the
servers make is answered from memory and the pages are never dropped for something else.
The page cache is shared, so the containers get this without any change of their own, and
their restarts lose nothing. Files are only read, never written.

Every CHECK_SECONDS it looks again: a grown file is locked to its new end, a replaced file
(new inode) is released and the new one locked. A file is skipped, and tried again later,
while locking it would leave less than RESERVE_BYTES available. It exits when this script
changes, so systemd starts the new version (the pages stay cached meanwhile).
"""
import ctypes
import os
import sys
import time

# In order of priority: when memory is short, the ones at the end go without.
FILES = (
    "/var/lib/sam-history/db/sam-notices.sqlite",
    "/var/lib/sam-history/db/sam-history.sqlite",
    "/var/lib/sam-entities/db/sam-entities.sqlite",
    "/var/lib/sam-history/db/sam-attachments.sqlite",
    "/var/lib/ecfr-copy/db/ecfr.sqlite",
    "/var/lib/acquisition-gov-copy/db/acquisition-gov.sqlite",
    "/var/lib/grants-gov-copy/db/grants-gov.sqlite",
    "/var/lib/grants-gov-copy/db/grants-gov-attachments.sqlite",
)
RESERVE_BYTES = 12 * 1024 ** 3  # for the servers themselves, the syncs (6 GB each) and the system
CHECK_SECONDS = 60
CHUNK = 8 * 1024 * 1024

libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long)
libc.munmap.argtypes = libc.mlock.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
PROT_READ, MAP_SHARED, MAP_FAILED = 1, 1, ctypes.c_void_p(-1).value


def available_bytes():
    with open("/proc/meminfo") as f:
        return next(int(line.split()[1]) * 1024 for line in f if line.startswith("MemAvailable:"))


def lock_file(path):
    """(inode, size, address) with every page of path resident and locked. Raises OSError."""
    with open(path, "rb", buffering=0) as f:
        st = os.fstat(f.fileno())
        buf = bytearray(CHUNK)
        while f.readinto(buf):  # in order: much faster than faulting pages in one by one
            pass
        addr = libc.mmap(None, st.st_size, PROT_READ, MAP_SHARED, f.fileno(), 0)
        if addr == MAP_FAILED:
            raise OSError(ctypes.get_errno(), "mmap failed")
    if libc.mlock(addr, st.st_size):
        err = ctypes.get_errno()
        libc.munmap(addr, st.st_size)
        raise OSError(err, f"mlock failed: {os.strerror(err)}")
    return st.st_ino, st.st_size, addr


def release(held):
    libc.munmap(held[2], held[1])


def sync(path, held, available=available_bytes):
    """What is held for path after one check: unchanged, relocked, or None. Raises OSError."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        if held:
            release(held)
        return None
    if held and held[:2] == (st.st_ino, st.st_size):
        return held
    if held and held[0] != st.st_ino:  # replaced: the old file's pages are no use to anyone
        release(held)
        held = None
    if st.st_size == 0:
        return held
    needed = st.st_size - (held[1] if held else 0)
    if available() - needed < RESERVE_BYTES:
        raise MemoryError(f"{needed / 1e9:.1f} GB would leave too little memory; not locked")
    new = lock_file(path)
    if held:
        release(held)
    return new


def main():
    script = os.stat(__file__).st_mtime_ns
    held, said = {}, {}
    while True:
        for path in FILES:
            before, started = held.get(path), time.monotonic()
            try:
                held[path] = sync(path, before)
                message = f"locked {held[path][1] / 1e9:.2f} GB" if held[path] else "no file"
            except (OSError, MemoryError) as exc:
                # A replaced file was already released; a grown one keeps its old lock.
                if before and not (os.path.exists(path) and os.stat(path).st_ino == before[0]):
                    held[path] = None
                message = f"{exc}"
            if said.get(path) != message:
                said[path] = message
                print(f"{os.path.basename(path)}: {message} ({time.monotonic() - started:.0f} s)", flush=True)
        time.sleep(CHECK_SECONDS)
        if os.stat(__file__).st_mtime_ns != script:
            print("this script changed; restarting", flush=True)
            return 0


if __name__ == "__main__":
    sys.exit(main())
