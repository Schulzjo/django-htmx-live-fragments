"""Every test has a timeout, and a test close to it is named in the run's summary."""

from pathlib import Path

import pytest

PLUGINS = ("-p", "pytest_timeout", "-p", "tests.timeouts", "-p", "no:cacheprovider")
ROOT = Path(__file__).parent.parent
# AGENTS.md's *Writing tests* names this limit.
SUITE_TIMEOUT = 30
# Seconds the teardown in the inner run hangs for: far past its limit and grace.
HELD = 60


@pytest.fixture(autouse=True)
def _only_the_plugins_under_test(monkeypatch: pytest.MonkeyPatch) -> None:
    # The inner run loads no installed plugin: pytest-django would set the test environment
    # up a second time. It runs in a subprocess, so its alarm doesn't replace this one's.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(ROOT))


def _run(pytester: pytest.Pytester, body: str) -> pytest.RunResult:
    pytester.makeini("[pytest]\ntimeout = 0.6\nhang_grace = 1\n")
    pytester.makepyfile(f"import time\n\nimport pytest\n\n\n{body}")
    return pytester.runpytest_subprocess(*PLUGINS, timeout=30)


def test_the_suite_has_a_timeout(pytestconfig: pytest.Config) -> None:
    assert float(pytestconfig.getini("timeout")) == SUITE_TIMEOUT


def test_a_test_past_its_timeout_fails(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "def test_hangs():\n    time.sleep(5)\n")

    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Timeout*"])


def test_a_test_past_a_third_of_its_timeout_is_named(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "def test_slow():\n    time.sleep(0.3)\n\n\ndef test_fast():\n    pass\n")

    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["*close to the timeout*", "*s of 0.6s  test_a_test_past_a_third*::test_slow"])
    assert "::test_fast" not in result.stdout.str()


def test_a_teardown_that_hangs_past_the_timeout_ends_the_run(pytester: pytest.Pytester) -> None:
    # The alarm fires once, in the test: the teardown that hangs after it would hold the run
    # for good, as a Playwright call on a page that never answers does.
    body = (
        f"@pytest.fixture\ndef held():\n    yield\n    time.sleep({HELD})\n\n\n"
        "def test_hangs(held):\n    time.sleep(5)\n\n\n"
        "def test_after():\n    pass\n"
    )

    result = _run(pytester, body)

    assert result.ret != 0
    assert result.duration < HELD / 4
    result.stderr.fnmatch_lines(["Timeout (*)!", "Thread 0x* (most recent call first):", "*File *, line * in held"])
    assert "test_after" not in result.stdout.str()


def test_the_backstop_is_off_once_a_test_is_done(pytester: pytest.Pytester) -> None:
    # Each test sets it again: a run of tests that pass, longer than one limit and its grace.
    body = "\n\n".join(f"def test_{n}():\n    time.sleep(0.3)\n" for n in range(8))

    result = _run(pytester, body)

    result.assert_outcomes(passed=8)


def test_a_test_with_its_own_limit_is_not_named(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "@pytest.mark.timeout(5)\ndef test_waits():\n    time.sleep(0.3)\n")

    result.assert_outcomes(passed=1)
    assert "close to the timeout" not in result.stdout.str()
