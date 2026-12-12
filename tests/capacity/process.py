"""What a process costs, read from outside it: resident memory, threads, file descriptors, CPU time.

Linux's `/proc` gives each directly; macOS has no `/proc`, so `ps` and `lsof` read them there.
Nothing is asked of the process itself, so a measurement adds no thread or request to it.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

SECONDS = 30
_KB = 1024
_FD = re.compile(r"f\d+")


@dataclass(frozen=True)
class Sample:
    """One reading of a process: `rss` in bytes, `cpu` its user and system time in seconds,
    and `at` when it was read, by `time.monotonic()`."""

    rss: int
    threads: int
    fds: int
    cpu: float
    at: float


def sample(pid: int) -> Sample:
    """The process `pid`'s cost now."""
    reading = _linux if sys.platform == "linux" else _macos
    return reading(pid)


def cpu_share(earlier: Sample, later: Sample) -> float:
    """The share of one core the process used between two samples."""
    return (later.cpu - earlier.cpu) / (later.at - earlier.at)


def _linux(pid: int) -> Sample:
    proc = Path("/proc") / str(pid)
    at = time.monotonic()
    status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines() if ":" in line)
    # The command name, in parentheses, may hold spaces: the fields after it are counted from
    # its closing parenthesis; utime and stime are the 14th and 15th of the whole line.
    fields = (proc / "stat").read_text().rpartition(")")[2].split()
    ticks = int(fields[11]) + int(fields[12])
    return Sample(
        rss=int(status["VmRSS"].split()[0]) * _KB,
        threads=int(status["Threads"]),
        fds=sum(1 for _ in (proc / "fd").iterdir()),
        cpu=ticks / os.sysconf("SC_CLK_TCK"),
        at=at,
    )


def _macos(pid: int) -> Sample:
    at = time.monotonic()
    rss, cputime = _run("ps", "-o", "rss=,time=", "-p", str(pid)).split()
    # One line per thread, after a header.
    threads = len(_run("ps", "-M", "-p", str(pid)).splitlines()) - 1
    # `-F f` prints each descriptor as `f<fd>`, and the cwd, text and mapped files by name.
    fds = sum(1 for line in _run("lsof", "-n", "-P", "-p", str(pid), "-F", "f").splitlines() if _FD.fullmatch(line))
    return Sample(rss=int(rss) * _KB, threads=threads, fds=fds, cpu=_cputime(cputime), at=at)


def _cputime(text: str) -> float:
    """`ps`'s `[[hh:]mm:]ss.cc` in seconds."""
    seconds = 0.0
    for part in text.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def _run(*command: str) -> str:
    return subprocess.run(command, capture_output=True, text=True, check=True, timeout=SECONDS).stdout  # noqa: S603
