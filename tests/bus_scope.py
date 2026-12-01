"""Whether a change can reach the bus tier, so CI's `bus` job runs, or skips its 26 minutes.

Reads the changed paths, one per line, from stdin and prints `true` or `false`. CI's `changes`
job runs it with the system Python, so it imports nothing beyond the standard library.

A path needs the bus tier unless it is one of `SKIP_SAFE` or a module right under `tests/`,
and neither is skip-safe while the bus tier loads it: `tests/bus/`, the root `conftest.py`
and its plugins, and what those name in turn, by import or by a dotted string such as
`DJANGO_SETTINGS_MODULE`'s. No path at all (a diff that couldn't be read) needs the tier too.
"""

import re
import sys
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# `*` crosses `/` here, as fnmatch has it.
SKIP_SAFE = (
    "*.md",
    "docs/*",
    ".claude/*",
    ".github/dependabot.yml",
    ".github/workflows/nightly.yml",
    # The client's JavaScript and the vendored htmx: no bus test runs a browser.
    "src/django_live_fragments/static/*",
    "tests/project/testapp/static/*",
    "tests/browser/*",
)
# A module right under `tests/`, never one of `tests/bus/` or `tests/project/`.
_TEST_MODULE = re.compile(r"tests/[^/]+\.py")

_MODULE = re.compile(r"\btests(?:\.\w+)+")
_FROM_TESTS = re.compile(r"^\s*from tests import ([\w, ()]+)", re.MULTILINE)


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


@cache
def bus_modules() -> frozenset[str]:
    """Every Python file under `tests/` that a run of `pytest -m bus` loads."""
    roots = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests" / "bus").rglob("*.py"))
    todo = [*roots, "tests/__init__.py", "tests/conftest.py"]
    seen: set[str] = set()
    while todo:
        path = todo.pop()
        if path in seen or not (ROOT / path).is_file():
            continue
        seen.add(path)
        text = (ROOT / path).read_text(encoding="utf-8")
        names = set(_MODULE.findall(text))
        for group in _FROM_TESTS.findall(text):
            names.update(f"tests.{name.strip()}" for name in group.strip("()").split(",") if name.strip())
        todo.extend(found for name in names if (found := _module_path(name)))
    return frozenset(seen)


def _skip_safe(path: str) -> bool:
    if path in bus_modules():
        return False
    return bool(_TEST_MODULE.fullmatch(path)) or any(fnmatchcase(path, pattern) for pattern in SKIP_SAFE)


def needs_bus(paths: list[str]) -> bool:
    """Whether any of `paths` can change what the bus tier runs or how it ends."""
    return not paths or not all(_skip_safe(path) for path in paths)


if __name__ == "__main__":
    changed = [line.strip() for line in sys.stdin if line.strip()]
    print("true" if needs_bus(changed) else "false")  # noqa: T201
