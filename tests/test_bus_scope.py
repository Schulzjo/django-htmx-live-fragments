"""CI's `bus` job skips only a change that can't reach the bus tier (tests/bus_scope.py)."""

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
    ],
)
def test_a_change_the_bus_tier_never_loads_skips_it(paths: list[str]) -> None:
    assert not bus_scope.needs_bus(paths)


@pytest.mark.parametrize(
    "path",
    [
        "src/django_live_fragments/backends/pubsub.py",
        "src/django_live_fragments/templates/django_live_fragments/wrapper.html",
        "tests/bus/test_bus_faults.py",
        "tests/project/testapp/templates/testapp/_probe.html",
        "tests/project/testapp/probes.py",
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "uv.lock",
        "compose.yaml",
        "a/path/added/later.py",
    ],
)
def test_any_other_path_needs_it(path: str) -> None:
    assert bus_scope.needs_bus([".claude/auto-run.sh", path])


@pytest.mark.parametrize(
    "path",
    [
        # Imported by tests/bus/, directly or through another module.
        "tests/sse.py",
        "tests/workers.py",
        "tests/test_state_machine.py",
        # Named by a dotted string: DJANGO_SETTINGS_MODULE, and the module the workers serve.
        "tests/project/settings.py",
        "tests/browser/serve.py",
        # Loaded by the root conftest.py as a plugin.
        "tests/conformance.py",
    ],
)
def test_a_module_the_bus_tier_loads_needs_it_wherever_it_lives(path: str) -> None:
    assert path in bus_scope.bus_modules()
    assert bus_scope.needs_bus([path])


def test_no_path_needs_it() -> None:
    # A diff CI couldn't read: run the tier rather than skip it.
    assert bus_scope.needs_bus([])


def test_it_runs_on_the_standard_library_alone() -> None:
    # CI's `changes` job runs it with the runner's Python, before any `uv sync`.
    result = subprocess.run(
        [sys.executable, "-I", "-S", "tests/bus_scope.py"],
        input="docs/spec/client.md\ntests/sse.py\n",
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=True,
    )

    assert result.stdout == "true\n"


def test_ci_skips_only_the_bus_job_and_only_on_the_scope_s_answer() -> None:
    changes = _job("changes")
    assert "fetch-depth: 0" in changes
    assert "python3 tests/bus_scope.py" in changes
    # A pull request's checkout is its merge commit: its first parent is the base.
    assert "git diff --name-only HEAD^1 HEAD" in changes
    assert "github.event.before" in changes

    # A merge into initial-implementation runs no second CI: the PR's run tested its tree.
    push = re.search(r"^  push:\n(?:\s+#.*\n)*\s+branches: \[(.*)\]$", CI.read_text(encoding="utf-8"), re.MULTILINE)
    assert push, "ci.yml's push trigger names no branches"
    assert push.group(1) == "main"

    bus = _job("bus")
    assert "needs: changes" in bus
    assert "if: needs.changes.outputs.bus == 'true'" in bus
    for other in ("lint", "test", "browser", "package"):
        assert "needs.changes" not in _job(other)
