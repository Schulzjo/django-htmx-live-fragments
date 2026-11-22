"""Tests that come close to their timeout, listed at the end of the run.

pytest-timeout fails a test after `timeout` seconds (pyproject.toml). A test that waits on
purpose sets its own limit with `@pytest.mark.timeout(n)`. Any other test whose call takes
more than a third of the limit is named in the summary, so it shows long before it fails.
"""

import pytest

SHARE = 1 / 3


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


def pytest_configure(config: pytest.Config) -> None:
    limit = float(config.getini("timeout") or 0)
    if limit:
        config.pluginmanager.register(CloseToTimeout(limit), "close-to-timeout")
