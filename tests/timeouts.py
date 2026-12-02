"""Tests that come close to their timeout, listed at the end of the run, and a test that hangs
past it, which ends the run.

pytest-timeout fails a test after `timeout` seconds (pyproject.toml). A test that waits on
purpose sets its own limit with `@pytest.mark.timeout(n)`. Any other test whose call takes
more than a third of the limit is named in the summary, so it shows long before it fails.

pytest-timeout's alarm fires once per test. When a teardown then hangs as well, such as a
Playwright call that waits on a page that never answers, nothing would end the run: a test
still running `hang_grace` seconds after its limit makes faulthandler print every thread's
stack and exit.
"""

import faulthandler
import os
import time
from collections.abc import Generator

import pytest

SHARE = 1 / 3
HANG_GRACE = 60


class CloseToTimeout:
    def __init__(self, limit: float) -> None:
        self.limit = limit
        self.slow: list[tuple[float, str]] = []

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call" and "timeout" not in report.keywords and report.duration > self.limit * SHARE:
            self.slow.append((report.duration, report.nodeid))

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        if not self.slow:
            return
        terminalreporter.write_sep("=", "close to the timeout", yellow=True)
        for duration, nodeid in sorted(self.slow, reverse=True):
            terminalreporter.write_line(f"{duration:.1f}s of {self.limit:g}s  {nodeid}")
        terminalreporter.write_line(
            "Make it faster, or give it its own limit with @pytest.mark.timeout(n) if it waits on purpose.",
        )


class HangBackstop:
    def __init__(self, limit: float, grace: float) -> None:
        self.limit = limit
        self.grace = grace
        self.deadline: float | None = None
        # The terminal's stderr, taken while no capture holds it: inside a test descriptor 2 is
        # the capture's file, which the exit discards.
        self.stderr = os.dup(2)

    def _limit_of(self, item: pytest.Item) -> float:
        marker = item.get_closest_marker("timeout")
        if marker is None:
            return self.limit
        return float(marker.args[0] if marker.args else marker.kwargs.get("timeout", self.limit) or 0)

    def _arm(self) -> None:
        if self.deadline is not None:
            left = max(self.deadline - time.monotonic(), 0.1)
            faulthandler.dump_traceback_later(left, exit=True, file=self.stderr)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, object, object]:
        limit = self._limit_of(item)
        if not limit:
            return (yield)
        self.deadline = time.monotonic() + limit + self.grace
        self._arm()
        try:
            return (yield)
        finally:
            self.deadline = None
            faulthandler.cancel_dump_traceback_later()

    @pytest.hookimpl(trylast=True)
    def pytest_exception_interact(self) -> None:
        # pytest's faulthandler plugin cancels the timer at every failure, the timeout's too,
        # and the teardown that hangs comes after it.
        self._arm()

    def pytest_unconfigure(self) -> None:
        os.close(self.stderr)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini(
        "hang_grace",
        "Seconds past a test's timeout after which the run ends with every thread's stack",
        default=str(HANG_GRACE),
    )


def pytest_configure(config: pytest.Config) -> None:
    limit = float(config.getini("timeout") or 0)
    if limit:
        config.pluginmanager.register(CloseToTimeout(limit), "close-to-timeout")
    # A debugger session waits on purpose.
    if not (config.getoption("usepdb", default=False) or config.getoption("trace", default=False)):
        config.pluginmanager.register(HangBackstop(limit, float(config.getini("hang_grace"))), "hang-backstop")
