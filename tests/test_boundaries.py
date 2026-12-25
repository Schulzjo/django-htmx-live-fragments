"""The package imports Django, the standard library and itself — nothing else.

Every dependency is one more thing each user must install and keep compatible. `asgiref`
counts as Django: Django depends on it, pins it, and documents `sync_to_async` there. The
optional client libraries (valkey, redis) are allowed in `backends/pubsub.py` and no other
module.

`LIVE_FRAGMENTS` is read in `conf.py` and nowhere else, so its defaults and checks apply to
every reader (docs/spec/settings.md#settings).
"""

import ast
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import django_live_fragments

PACKAGE_ROOT = Path(django_live_fragments.__file__).parent
ALLOWED_TOP_LEVEL = {"django", "asgiref", "django_live_fragments", *sys.stdlib_module_names}
CLIENT_LIBRARIES = {"valkey", "redis"}
CLIENT_LIBRARY_MODULE = Path("backends", "pubsub.py")


def _absolute_imports(path: Path) -> Iterator[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module


def _a_client_library_in_its_module(path: Path, module: str) -> bool:
    return module.partition(".")[0] in CLIENT_LIBRARIES and path.relative_to(PACKAGE_ROOT) == CLIENT_LIBRARY_MODULE


def test_the_package_imports_only_django_and_the_standard_library() -> None:
    offenders = [
        f"{path.relative_to(PACKAGE_ROOT.parent)}:{lineno} imports {module}"
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for lineno, module in _absolute_imports(path)
        if module.partition(".")[0] not in ALLOWED_TOP_LEVEL and not _a_client_library_in_its_module(path, module)
    ]

    assert offenders == []


def test_the_client_libraries_are_imported_by_pubsub_only() -> None:
    # The allowance above is for the one module that needs them; that module does use it.
    importers = {
        str(path.relative_to(PACKAGE_ROOT))
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for _, module in _absolute_imports(path)
        if module.partition(".")[0] in CLIENT_LIBRARIES
    }

    assert importers == {str(CLIENT_LIBRARY_MODULE)}


def _live_fragments_reads(path: Path) -> Iterator[str]:
    """The function around each read of `LIVE_FRAGMENTS`, by attribute or by `getattr`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr == "LIVE_FRAGMENTS") or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and any(isinstance(arg, ast.Constant) and arg.value == "LIVE_FRAGMENTS" for arg in node.args)
        ):
            yield _enclosing(functions, node)


@pytest.mark.spec("settings.md#settings")
def test_live_fragments_is_read_in_conf_only() -> None:
    # Two readers: the one that checks the known keys, and the one W002 asks for the others.
    readers = {
        (str(path.relative_to(PACKAGE_ROOT)), function)
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for function in _live_fragments_reads(path)
    }

    assert readers == {("conf.py", "_read_settings"), ("conf.py", "unknown_keys")}


# Each renders a template, or makes something that does; render_fragment is their only user.
RENDERING_NAMES = {
    "render_to_string",
    "get_template",
    "select_template",
    "Template",
    "Engine",
    "engines",
    "TemplateResponse",
    "SimpleTemplateResponse",
    "render",
    "from_string",
    "inclusion_tag",
}


def _rendering_uses(path: Path) -> Iterator[tuple[int, str, str | None]]:
    """Each import of a rendering name, as `None`, and each call, with the function it is in."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            # The imported name, not its alias: `render_to_string as _render` still counts.
            for alias in node.names:
                if alias.name in RENDERING_NAMES:
                    yield node.lineno, alias.name, None
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if name in RENDERING_NAMES:
                inside = [f.name for f in functions if f.lineno <= node.lineno <= (f.end_lineno or f.lineno)]
                yield node.lineno, name, inside[-1] if inside else "<module>"


# Where a rendering name may appear outside render_fragment: E001 loads each fragment's
# template, which compiles it and renders nothing (settings.md#system-checks).
LOADERS = {("checks.py", "get_template"): {None, "_template_problem"}}


@pytest.mark.spec("fragments.md#one-render-path")
def test_render_fragment_is_the_only_render_path() -> None:
    offenders = [
        f"{path.relative_to(PACKAGE_ROOT)}:{lineno} {'imports' if function is None else 'calls'} {name}"
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for lineno, name, function in _rendering_uses(path)
        # rendering.py imports them, and calls them only inside render_fragment.
        if (path.name != "rendering.py" or function not in (None, "render_fragment"))
        and function not in LOADERS.get((str(path.relative_to(PACKAGE_ROOT)), name), set())
    ]

    assert offenders == []


# Where a request holds what the client sent, or what is derived from it. The refresh view
# reads none of them: `name` and `key` reach it as arguments, from the path. The stream view
# reads `f` and `since` from the query and `Last-Event-ID` from the headers.
# `rendering.py` reaches `META` or the scope only in `_store`, for its own stamp.
CLIENT_DATA = {
    "GET",
    "POST",
    "COOKIES",
    "FILES",
    "headers",
    "body",
    "META",
    "environ",
    "scope",
    "read",
    "readline",
    "readlines",
    "path",
    "path_info",
    "get_full_path",
    "build_absolute_uri",
    "get_host",
    "get_port",
    "get_signed_cookie",
    "resolver_match",
    "content_type",
    "content_params",
    "encoding",
    "method",
    "scheme",
    "is_secure",
    "accepts",
    "accepted_types",
    "upload_handlers",
}
CLIENT_DATA_READERS: dict[tuple[str, str], set[str]] = {
    ("rendering.py", "_store"): {"META", "scope"},
    ("views.py", "stream_view"): {"GET", "headers"},
}


def _enclosing(functions: list[ast.FunctionDef | ast.AsyncFunctionDef], node: ast.AST) -> str:
    lineno = getattr(node, "lineno", 0)
    inside = [f.name for f in functions if f.lineno <= lineno <= (f.end_lineno or f.lineno)]
    return inside[-1] if inside else "<module>"


def _client_data_reads(path: Path) -> Iterator[tuple[int, str, str]]:
    """Each attribute of `CLIENT_DATA` read, by name or by `getattr`, with its function."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    for node in ast.walk(tree):
        attr = None
        if isinstance(node, ast.Attribute):
            attr = node.attr
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "hasattr"}
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
        ):
            attr = str(node.args[1].value)
        if attr in CLIENT_DATA:
            yield getattr(node, "lineno", 0), attr, _enclosing(functions, node)


@pytest.mark.spec("security.md#trust-model")
def test_client_data_is_read_only_in_the_views() -> None:
    offenders = [
        f"{path.relative_to(PACKAGE_ROOT)}:{lineno} reads .{attr} in {function}"
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for lineno, attr, function in _client_data_reads(path)
        if attr not in CLIENT_DATA_READERS.get((str(path.relative_to(PACKAGE_ROOT)), function), set())
    ]

    assert offenders == []


@pytest.mark.spec("security.md#trust-model")
def test_rendering_reads_only_its_stamp_from_the_request() -> None:
    # `_store` returns all of META or the scope; only `request_start` may look into it, by STARTED_AT.
    path = PACKAGE_ROOT / "rendering.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    callers = {
        _enclosing(functions, node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_store"
    }
    (request_start,) = (f for f in functions if f.name == "request_start")
    store_uses = [
        node
        for node in ast.walk(request_start)
        if isinstance(node, ast.Name) and node.id == "store" and isinstance(node.ctx, ast.Load)
    ]
    looked_up = [
        ast.unparse(node.slice)
        for node in ast.walk(request_start)
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "store"
    ]
    lookups_in = [
        ast.unparse(node.left)
        for node in ast.walk(request_start)
        if isinstance(node, ast.Compare) and any(ast.unparse(c) == "store" for c in node.comparators)
    ]

    assert callers == {"request_start"}
    assert set(looked_up) == {"STARTED_AT"}
    assert set(lookups_in) == {"STARTED_AT"}
    # Each use of `store` is one of those subscripts or that `in` test: no `.get()`, no iteration.
    assert len(store_uses) == len(looked_up) + len(lookups_in)


def _allowed_calls(path: Path) -> Iterator[tuple[int, str]]:
    """Each call of a method named `allowed`, with its function."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "allowed":
            yield node.lineno, _enclosing(functions, node)


@pytest.mark.spec("fragments.md#livefragment")
def test_allowed_is_called_in_is_allowed_only() -> None:
    calls = [
        (str(path.relative_to(PACKAGE_ROOT)), function)
        for path in sorted(PACKAGE_ROOT.rglob("*.py"))
        for _, function in _allowed_calls(path)
    ]

    assert calls == [("fragments.py", "is_allowed")]
