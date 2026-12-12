"""The capacity harness reads a process's cost in the units its targets use (tests/capacity/process.py).

A sampler that read pages for bytes, or one thread for all, would pass every capacity target
with nothing measured: each measure is checked here against a cost made on purpose.
"""

import os
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.capacity import process

ALLOCATED = 64 * 1024 * 1024
PAGE = 4096
# A loop that only spins uses nearly a whole core, and a sleep nearly none.
BUSY_AT_LEAST = 0.7
IDLE_AT_MOST = 0.3
pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="reads /proc, or ps and lsof")


def test_the_resident_memory_grows_by_what_is_allocated_and_touched() -> None:
    before = process.sample(os.getpid())
    block = bytearray(ALLOCATED)
    # Zeroed pages become resident only once written: one byte in each.
    block[::PAGE] = b"\x01" * (ALLOCATED // PAGE)
    after = process.sample(os.getpid())

    assert 0.9 * ALLOCATED < after.rss - before.rss < 1.1 * ALLOCATED
    del block


def test_each_started_thread_is_counted() -> None:
    stop = threading.Event()
    started = [threading.Thread(target=stop.wait) for _ in range(5)]
    before = process.sample(os.getpid())
    for thread in started:
        thread.start()
    try:
        after = process.sample(os.getpid())
    finally:
        stop.set()
        for thread in started:
            thread.join()

    assert after.threads - before.threads == len(started)


def test_each_opened_file_is_counted(tmp_path: Path) -> None:
    before = process.sample(os.getpid())
    opened = [(tmp_path / str(n)).open("w") for n in range(7)]
    try:
        after = process.sample(os.getpid())
    finally:
        for file in opened:
            file.close()

    assert after.fds - before.fds == len(opened)


def test_the_cpu_share_counts_the_time_spent_in_the_kernel() -> None:
    zeros = os.open("/dev/zero", os.O_RDONLY)
    try:
        before = process.sample(os.getpid())
        deadline = time.monotonic() + 0.5
        # Most of a large read of zeros is the kernel's, on Linux and on macOS.
        while time.monotonic() < deadline:
            os.read(zeros, 1 << 16)
        busy = process.sample(os.getpid())
    finally:
        os.close(zeros)

    assert process.cpu_share(before, busy) > BUSY_AT_LEAST


def test_the_cpu_share_is_the_cpu_time_spent_over_the_time_passed() -> None:
    before = process.sample(os.getpid())
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        pass
    busy = process.sample(os.getpid())
    time.sleep(0.5)
    idle = process.sample(os.getpid())

    assert process.cpu_share(before, busy) > BUSY_AT_LEAST
    assert process.cpu_share(busy, idle) < IDLE_AT_MOST
