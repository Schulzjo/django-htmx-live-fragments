"""The capacity run's measures, each next to its target and the machine it ran on.

docs/spec/acceptance.md#capacity-and-endurance measures on one reference machine described
next to the numbers. At the end of the run the measures are printed as a Markdown table,
appended to `GITHUB_STEP_SUMMARY` in CI, and written as JSON to the file
`LF_TEST_CAPACITY_RESULTS` names, which CI keeps as an artifact.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Protocol

VARIABLE = "LF_TEST_CAPACITY_RESULTS"


@dataclass(frozen=True)
class Row:
    scenario: str
    measure: str
    value: float
    unit: str
    target: str | None
    met: bool | None


class Recorder(Protocol):
    def __call__(
        self, measure: str, value: float, unit: str, target: str | None = None, *, met: bool | None = None
    ) -> None: ...


@dataclass
class Results:
    rows: list[Row] = field(default_factory=list)

    def recorder(self, scenario: str) -> Recorder:
        """Records a measure of `scenario`: its name, value, unit, target and whether it met
        it; neither, for a measure that is recorded only."""

        def record(
            measure: str, value: float, unit: str, target: str | None = None, *, met: bool | None = None
        ) -> None:
            self.rows.append(Row(scenario, measure, value, unit, target, met))

        return record


def machine() -> dict[str, str]:
    """The machine the run measures: its system, CPU, cores, memory and Python."""
    return {
        "system": platform.platform(),
        "cpu": _cpu(),
        "cores": str(os.cpu_count()),
        "memory": f"{_memory() / 1024**3:.1f} GB",
        "python": sys.version.split()[0],
        "runner": os.environ.get("RUNNER_NAME", "") or platform.node(),
    }


def markdown(results: Results, described: dict[str, str]) -> str:
    lines = [
        "| Scenario | Measure | Value | Target | Met |",
        "|---|---|---|---|---|",
        *(
            f"| {row.scenario} | {row.measure} | {_number(row.value)} {row.unit} | {row.target or 'recorded'} "
            f"| {_MET[row.met]} |"
            for row in results.rows
        ),
        "",
        "Measured on: " + ", ".join(f"{key} {value}" for key, value in described.items()),
    ]
    return "\n".join(lines)


_MET = {True: "yes", False: "**no**", None: ""}


def _number(value: float) -> str:
    return f"{value:,.0f}" if abs(value) >= 100 else f"{value:.3g}"  # noqa: PLR2004


def save(results: Results) -> str:
    """Writes the results where the environment asks, and returns them as Markdown."""
    described = machine()
    text = markdown(results, described)
    if path := os.environ.get(VARIABLE):
        document = {
            "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "machine": described,
            "rows": [asdict(row) for row in results.rows],
        }
        Path(path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as file:
            file.write(f"## Capacity\n\n{text}\n")
    return text


# Read where they exist, so that neither system's branch is unreachable to mypy on the other.
CPUINFO = Path("/proc/cpuinfo")
MEMINFO = Path("/proc/meminfo")


def _cpu() -> str:
    if CPUINFO.is_file():
        for line in CPUINFO.read_text().splitlines():
            if line.startswith("model name"):
                return line.partition(":")[2].strip()
        return platform.machine()
    return _sysctl("machdep.cpu.brand_string") or platform.machine()


def _memory() -> int:
    if MEMINFO.is_file():
        for line in MEMINFO.read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
        return 0
    return int(_sysctl("hw.memsize") or 0)


def _sysctl(name: str) -> str:
    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603, S607
    except (OSError, subprocess.CalledProcessError):
        return ""
