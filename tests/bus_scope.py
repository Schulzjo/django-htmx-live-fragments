"""How much of the bus tier a change needs: `full`, `workers` or `none`.

The whole tier runs every test on three servers through both client libraries, about 28
minutes in CI. Reads the changed paths, one per line, from stdin and prints the tier. CI's
`changes` job runs it with the system Python, so it imports nothing beyond the standard
library. `--tests <tier>` prints the test files that tier runs instead (none for `full`:
the whole tier), and `--code` whether the other test jobs run at all (`needs_tests`).

- **full:** a path the bus tests import, directly or through another module: `tests/bus/`,
  the root `conftest.py` and its plugins, the settings module `--ds` names, and what those
  import in turn. Also any path this module doesn't know (the package's code, CI,
  dependencies), and no path at all (a diff that couldn't be read).
- **workers:** a path only the workers load: the rest of `tests/project/`, and the modules
  the bus tier names only by a dotted string, such as `tests.browser.serve`. `WORKER_TESTS`
  serve the test project from real workers against every server, in about 3 minutes.
- **none:** a path in `SKIP_SAFE`, or a module right under `tests/`, that the bus tier
  doesn't load at all.

The largest tier any path needs is the change's.
"""

import re
import sys
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TIERS = ("none", "workers", "full")

# `*` crosses `/` here, as fnmatch has it.
SKIP_SAFE = (
    "*.md",
    "docs/*",
    ".claude/*",
    ".github/dependabot.yml",
    ".github/workflows/nightly.yml",
    ".github/workflows/pr-text.yml",
    # Builds, checks and publishes the release candidate with `tests/quickstart.py`, which the bus
    # tier never loads.
    ".github/workflows/release-candidate.yml",
    # The capacity tier, which a workflow of its own runs; its tests import the bus's fixtures,
    # never the other way round.
    ".github/workflows/capacity.yml",
    "tests/capacity/*",
    # The client's JavaScript and the vendored htmx: no bus test runs a browser.
    "src/django_live_fragments/static/*",
    "tests/project/testapp/static/*",
    "tests/browser/*",
    # The proxies' configurations, which only the browser tests run behind.
    "tests/proxies/*",
)
# A module right under `tests/`, never one of `tests/bus/` or `tests/project/`.
_TEST_MODULE = re.compile(r"tests/[^/]+\.py")

# The bus tests that start workers serving the test project: a change only the workers load
# shows there, on each server and library.
WORKER_TESTS = (
    "tests/bus/test_harness.py",
    "tests/bus/test_workers.py",
    "tests/bus/test_bus_faults.py",
)

_FROM = re.compile(r"^\s*from\s+(tests(?:\.\w+)*)\s+import\s+\(?([\w,\s]+?)\)?\s*$", re.MULTILINE)
_IMPORT = re.compile(r"^\s*import\s+(tests(?:\.\w+)+)", re.MULTILINE)
_PLUGINS = re.compile(r"^pytest_plugins\s*=\s*\[([^\]]*)\]", re.MULTILINE)
_DOTTED = re.compile(r"[\"'](tests(?:\.\w+)+)")
_SETTINGS = re.compile(r"--ds=(tests(?:\.\w+)+)")


def _module_path(name: str) -> str | None:
    """The file of `tests.<…>`, or of its longest prefix that is one."""
    parts = name.split(".")
    while parts:
        base = ROOT.joinpath(*parts)
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate.relative_to(ROOT).as_posix()
        parts.pop()
    return None


def _imports(text: str) -> set[str]:
    names = set(_IMPORT.findall(text))
    for package, members in _FROM.findall(text):
        names.add(package)
        names.update(f"{package}.{member.strip()}" for member in members.split(",") if member.strip())
    for plugins in _PLUGINS.findall(text):
        names.update(_DOTTED.findall(plugins))
    return names


def _closure(roots: list[str], *, strings: bool) -> frozenset[str]:
    todo = list(roots)
    seen: set[str] = set()
    while todo:
        path = todo.pop()
        if path in seen or not (ROOT / path).is_file():
            continue
        seen.add(path)
        text = (ROOT / path).read_text(encoding="utf-8")
        names = _imports(text) | (set(_DOTTED.findall(text)) if strings else set())
        todo.extend(found for name in names if (found := _module_path(name)))
    return frozenset(seen)


def _roots() -> list[str]:
    roots = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests" / "bus").rglob("*.py"))
    return [*roots, "tests/__init__.py", "tests/conftest.py"]


def _settings() -> str:
    match = _SETTINGS.search((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert match, "pyproject.toml's addopts name no --ds settings module"
    path = _module_path(match.group(1))
    assert path, f"no file for the settings module {match.group(1)}"
    return path


@cache
def bus_imports() -> frozenset[str]:
    """The Python files under `tests/` the bus tests import, directly or not, and the settings
    module every one of them runs under (not what it imports: its values are what they see)."""
    return _closure(_roots(), strings=False) | {_settings()}


@cache
def bus_modules() -> frozenset[str]:
    """Every Python file under `tests/` a run of `pytest -m bus` loads, the workers' too."""
    return _closure([*_roots(), _settings()], strings=True)


def tier_of(path: str) -> str:
    if path in bus_imports():
        return "full"
    if path in bus_modules() or path.startswith("tests/project/"):
        return "none" if fnmatchcase(path, "tests/project/testapp/static/*") else "workers"
    if _TEST_MODULE.fullmatch(path) or any(fnmatchcase(path, pattern) for pattern in SKIP_SAFE):
        return "none"
    return "full"


def tier(paths: list[str]) -> str:
    """The bus tier a change of `paths` needs."""
    if not paths:
        return "full"
    return max((tier_of(path) for path in paths), key=TIERS.index)


def needs_tests(paths: list[str]) -> bool:
    """Whether CI's server, browser and package jobs run: no test reads `.claude/` (the agents'
    skills and the auto run's driver), so a change to nothing else skips them. Lint runs."""
    return not paths or not all(path.startswith(".claude/") for path in paths)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--code"]:
        print("true" if needs_tests([line.strip() for line in sys.stdin if line.strip()]) else "false")  # noqa: T201
    elif sys.argv[1:2] == ["--tests"]:
        print(" ".join(WORKER_TESTS) if sys.argv[2:] == ["workers"] else "")  # noqa: T201
    else:
        print(tier([line.strip() for line in sys.stdin if line.strip()]))  # noqa: T201
