"""The soak row's judgement (tests/capacity/test_soak.py), on measures made up here.

docs/spec/acceptance.md#capacity-and-endurance: "no growth in file descriptors or memory
after warm-up; zero oracle failures". A 24 h run doesn't fit CI, so the judgement that
only such a run makes, on growth, is tested here, with each other target the row asserts.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.capacity.process import Sample
from tests.capacity.results import Results
from tests.capacity.tabs import Check
from tests.capacity.test_soak import judge

DAY = 24 * 3600
SHORT = 600
REFS = ["testapp.note:1", "testapp.note:2"]
MB = 1024**2
# Where `time.monotonic()` starts the run: far from 0, as a real run's clock is.
STARTED = 1e6


def _samples(seconds: float, memory: float = 0.0, fds: float = 0.0, *, warming: bool = False) -> list[Sample]:
    """100 samples over a run that started at `STARTED`, from the end of its warm-up (its first
    quarter and at most an hour): memory and descriptors flat, then grown by `memory` and
    `fds` over the last tenth. `warming` puts 100 samples before them, with half the memory
    and descriptors, as a worker that is still warming up has."""
    start = min(3600, seconds / 4)
    samples = [
        Sample(
            rss=int(100 * MB * (1 + memory * (i >= 90))),  # noqa: PLR2004
            threads=10,
            fds=round(200 * (1 + fds * (i >= 90))),  # noqa: PLR2004
            cpu=i * 0.1,
            at=STARTED + start + i * (seconds - start) / 100,
        )
        for i in range(100)
    ]
    if warming:
        warming_up = [Sample(rss=50 * MB, threads=10, fds=100, cpu=0, at=STARTED + start * i / 100) for i in range(100)]
        samples[:0] = warming_up
    return samples


def _judge(seconds: float = SHORT, **changed: Any) -> Results:
    results = Results()
    arguments: dict[str, Any] = {
        "started": STARTED,
        "samples": _samples(seconds),
        "checks": [Check(ref, "fresh", "v1", "v1", ("v1", "v1")) for ref in REFS],
        "writes": [i / 5 for i in range(int(seconds) * 5)],
        "current": dict.fromkeys(REFS, "v1"),
        "shown": dict.fromkeys(REFS, "v1"),
        "measured": {},
        "compared_after": 15.2,
    }
    arguments.update(changed)
    judge(**arguments, results=results, seconds=seconds)
    return results


def _met(results: Results, measure: str) -> bool | None:
    (row,) = [row for row in results.rows if row.measure == measure]
    return row.met


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.parametrize("seconds", [DAY, SHORT])
def test_a_soak_with_nothing_wrong_meets_every_target(seconds: float) -> None:
    results = _judge(seconds)

    assert [row.measure for row in results.rows if row.met is False] == []


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.parametrize(("grown", "measure"), [("memory", "memory growth"), ("fds", "file descriptor growth")])
def test_growth_after_warm_up_over_ten_percent_fails_a_24_hour_soak(grown: str, measure: str) -> None:
    def grown_by(share: float) -> list[Sample]:
        return _samples(DAY, memory=share) if grown == "memory" else _samples(DAY, fds=share)

    with pytest.raises(AssertionError, match=f"targets not met: \\['{grown}'\\]"):
        _judge(DAY, samples=grown_by(0.11))

    results = _judge(DAY, samples=grown_by(0.09))
    assert _met(results, f"{measure} after warm-up") is True


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
def test_growth_before_warm_up_ends_is_left_out() -> None:
    results = _judge(DAY, samples=_samples(DAY, warming=True))

    assert _met(results, "memory growth after warm-up") is True
    assert _met(results, "file descriptor growth after warm-up") is True


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
def test_growth_is_recorded_not_judged_on_a_soak_shorter_than_24_hours() -> None:
    results = _judge(DAY - 1, samples=_samples(DAY - 1, memory=0.5, fds=0.5))

    assert _met(results, "memory growth after warm-up") is None
    assert _met(results, "file descriptor growth after warm-up") is None


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.parametrize(
    ("failed", "changed"),
    [
        ("reported", {"checks": [Check(REFS[0], "reported", "v1", "v2"), Check(REFS[1], "fresh", "v1", "v1")]}),
        ("differing", {"checks": [Check(REFS[0], "fresh", "v1", "v1", ("v0", "v0")), Check(REFS[1], "fresh")]}),
        ("stale", {"shown": {REFS[0]: "v1", REFS[1]: "v0"}}),
        ("checked", {"checks": [Check(REFS[0], "fresh", "v1", "v1"), Check(REFS[1], "discarded", "v1", "v2")]}),
        ("rate", {"writes": [i / 4.8 for i in range(SHORT * 5)]}),
        ("compared", {"compared_after": 18.0}),
    ],
)
def test_each_oracle_failure_and_a_low_write_rate_fail_the_soak(failed: str, changed: dict[str, Any]) -> None:
    with pytest.raises(AssertionError, match=f"targets not met: \\['{failed}'\\]"):
        _judge(SHORT, **changed)
