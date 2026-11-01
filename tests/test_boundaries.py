"""The package imports Django, the standard library and itself — nothing else.

The extraction value of this package is inversely proportional to its dependency count.
When a backend gains an optional client library (valkey, redis), it is allowed here for
that one module and no other.
"""

import ast
import sys
from collections.abc import Iterator
from pathlib import Path

import django_live_fragments

PACKAGE_ROOT = Path(django_live_fragments.__file__).parent
ALLOWED_TOP_LEVEL = {"django", "django_live_fragments", *sys.stdlib_module_names}


def _absolute_imports(path: Path) -> Iterator[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module


def test_the_package_imports_only_django_and_the_standard_library() -> None:
    offenders = [
        f"{path.relative_to(PACKAGE_ROOT.parent)}:{lineno} imports {module}"
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for lineno, module in _absolute_imports(path)
        if module.partition(".")[0] not in ALLOWED_TOP_LEVEL
    ]

    assert offenders == []
