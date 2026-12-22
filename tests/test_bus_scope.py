"""CI's `bus` job runs as much of the bus tier as the change needs (tests/bus_scope.py)."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests import bus_scope

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _job(name: str) -> str:
    """The text of `ci.yml`'s job `name`, up to the next job."""
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", CI.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    assert match, f"{CI} has no `{name}` job"
    return match.group(1)


@pytest.mark.parametrize(
    "paths",
    [
        [".claude/skills/impl-pr/SKILL.md", ".claude/auto-run.sh"],
        ["docs/spec/client.md", "AGENTS.md"],
        ["tests/browser/test_htmx_event_order.py", "tests/browser/probes.py"],
        ["tests/project/testapp/static/testapp/htmx-2.0.11.js"],
        ["src/django_live_fragments/static/django_live_fragments/client.js"],
        ["tests/test_compatibility.py", "tests/test_template_tag.py"],
        [".github/workflows/nightly.yml"],
        [".github/workflows/pr-text.yml"],
        [".github/workflows/release-candidate.yml"],
        # The capacity tier runs in a workflow of its own (docs/spec/acceptance.md#capacity-and-endurance).
        ["tests/capacity/test_idle_streams.py", "tests/capacity/driver.py", ".github/workflows/capacity.yml"],
    ],
)
def test_a_change_the_bus_tier_never_loads_needs_none_of_it(paths: list[str]) -> None:
    assert bus_scope.tier(paths) == "none"


@pytest.mark.parametrize(
    "path",
    [
        # The test project, which only the workers serve.
        "tests/project/testapp/probes.py",
        "tests/project/testapp/views.py",
        "tests/project/urls.py",
        "tests/project/testapp/templates/testapp/_probe.html",
        # Named by a dotted string only: the module the workers run.
        "tests/browser/serve.py",
        # Imported by the settings module, whose values every bus test runs under, not by a test.
        "tests/htmx.py",
    ],
)
def test_a_path_only_the_workers_load_needs_the_worker_tests(path: str) -> None:
    assert bus_scope.tier([".claude/auto-run.sh", "docs/spec/client.md", path]) == "workers"


@pytest.mark.parametrize(
    "path",
    [
        "src/django_live_fragments/backends/pubsub.py",
        "src/django_live_fragments/templatetags/live_fragments.py",
        "src/django_live_fragments/templates/django_live_fragments/wrapper.html",
        "tests/bus/test_bus_faults.py",
        # Imported by tests/bus/, directly or through another module.
        "tests/sse.py",
        "tests/workers.py",
        "tests/test_state_machine.py",
        "tests/project/testapp/topics.py",
        "tests/project/testapp/models.py",
        # The settings module every bus test runs under (pyproject.toml's --ds).
        "tests/project/settings.py",
        # Loaded by the root conftest.py as a plugin.
        "tests/conformance.py",
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "uv.lock",
        "compose.yaml",
        "a/path/added/later.py",
    ],
)
def test_any_other_path_needs_the_whole_tier(path: str) -> None:
    assert bus_scope.tier(["tests/project/urls.py", path]) == "full"


def test_no_path_needs_the_whole_tier() -> None:
    # A diff CI couldn't read: run the tier rather than skip it.
    assert bus_scope.tier([]) == "full"


def test_the_worker_tests_serve_the_test_project_from_workers() -> None:
    for path in bus_scope.WORKER_TESTS:
        text = (ROOT / path).read_text(encoding="utf-8")
        assert "tests.workers" in text or "tests.bus_fixtures" in text, path
    faults = (ROOT / "tests/bus/test_bus_faults.py").read_text(encoding="utf-8")
    assert '"DJANGO_SETTINGS_MODULE": "tests.project.settings"' in faults


@pytest.mark.parametrize(
    ("args", "out"), [([], "workers\n"), (["--tests", "workers"], None), (["--tests", "full"], "\n")]
)
def test_it_runs_on_the_standard_library_alone(args: list[str], out: str | None) -> None:
    # CI's `changes` job runs it with the runner's Python, before any `uv sync`.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", "tests/bus_scope.py", *args],
        input="docs/spec/client.md\ntests/project/urls.py\n",
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=True,
    )

    assert result.stdout == (out if out is not None else " ".join(bus_scope.WORKER_TESTS) + "\n")


def test_ci_runs_the_bus_job_for_the_scope_s_tier_only() -> None:
    changes = _job("changes")
    assert "fetch-depth: 0" in changes
    assert "python3 tests/bus_scope.py" in changes
    # A pull request's checkout is its merge commit: its first parent is the base.
    assert "git diff --name-only HEAD^1 HEAD" in changes
    assert "github.event.before" in changes

    # A push runs CI only on main, the base branch; a PR's branch is tested by its pull_request run.
    push = re.search(r"^  push:\n(?:\s+#.*\n)*\s+branches: \[(.*)\]$", CI.read_text(encoding="utf-8"), re.MULTILINE)
    assert push, "ci.yml's push trigger names no branches"
    assert push.group(1) == "main"

    bus = _job("bus")
    assert "needs: changes" in bus
    assert "if: needs.changes.outputs.bus != 'none'" in bus
    assert 'pytest -m bus --durations=10 $(python3 tests/bus_scope.py --tests "$TIER")' in bus
    assert "TIER: ${{ needs.changes.outputs.bus }}" in bus
    assert "python3 tests/bus_scope.py --code" in changes
    for job in ("test", "browser", "package"):
        assert "if: needs.changes.outputs.code == 'true'" in _job(job), job
    assert "needs.changes" not in _job("lint")


def test_a_change_to_claude_alone_runs_no_test_job() -> None:
    assert not bus_scope.needs_tests([".claude/skills/impl-pr/SKILL.md", ".claude/auto-run.sh"])


@pytest.mark.parametrize(
    "path", ["AGENTS.md", "docs/decisions/2026-11-07-x.md", ".github/workflows/ci.yml", "tests/bus_scope.py"]
)
def test_anything_beside_claude_runs_them(path: str) -> None:
    # Tests read the spec and the decisions, and test CI and this module.
    assert bus_scope.needs_tests([".claude/auto-run.sh", path])
    assert bus_scope.needs_tests([])
