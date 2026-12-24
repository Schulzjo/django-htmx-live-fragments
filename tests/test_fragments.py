"""`LiveFragment`, the registry, and the key check (docs/spec/fragments.md, wire-format.md)."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import os
import subprocess
import sys
import textwrap
import uuid
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import cast

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.exceptions import ValidationError
from django.test import RequestFactory

import django_live_fragments
from django_live_fragments import fragments
from django_live_fragments import testing

if TYPE_CHECKING:
    from collections.abc import Iterator

LIVE_FRAGMENT = "fragments.md#livefragment"
REGISTRY = "fragments.md#registry-and-discovery"
REFS_AND_KEYS = "wire-format.md#refs-and-keys"

PACKAGE_ROOT = Path(django_live_fragments.__file__).parent
REPO_ROOT = PACKAGE_ROOT.parent.parent

pytestmark = pytest.mark.usefixtures("registry")


def define(name: str = "probe.fragment", **attrs: Any) -> type[fragments.LiveFragment]:
    """Define a public fragment class named `name`, the way a class statement does."""
    namespace = {"name": name, "template": "probe.html", "allowed": lambda self: True, **attrs}
    return cast("type[fragments.LiveFragment]", type("Probe", (fragments.LiveFragment,), namespace))


@pytest.fixture
def request_() -> Any:
    return RequestFactory().get("/")


@pytest.fixture
def importable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on `sys.path`; the modules imported from it are forgotten afterwards."""
    monkeypatch.syspath_prepend(str(tmp_path))
    before = set(sys.modules)
    yield tmp_path
    for module in set(sys.modules) - before:
        del sys.modules[module]


FRAGMENT_MODULE = """
from django_live_fragments import LiveFragment


class {cls}(LiveFragment):
    name = "{name}"
    template = "probe.html"

    def allowed(self) -> bool:
        return True
"""


# LiveFragment


@pytest.mark.spec(LIVE_FRAGMENT)
def test_init_stores_request_and_key_and_nothing_else(request_: Any) -> None:
    calls: list[str] = []

    def record_key_type(key: str) -> object:
        calls.append("key_type")
        return key

    class Watched(fragments.LiveFragment):
        name = "probe.watched"
        template = "probe.html"

        def allowed(self) -> bool:
            calls.append("allowed")
            return True

        def refresh_on(self) -> list[str]:
            calls.append("refresh_on")
            return []

        def context(self) -> dict[str, Any]:
            calls.append("context")
            return {}

        def version(self) -> str | None:
            calls.append("version")
            return None

        key_type = record_key_type

        @cached_property
        def obj(self) -> object:
            calls.append("obj")
            return object()

    keyed, unkeyed = Watched(request_, "2"), Watched(request_)

    assert vars(keyed) == {"request": request_, "key": "2"}
    assert vars(unkeyed) == {"request": request_, "key": None}
    assert calls == []


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_subclass_that_sets_name_registers_when_defined() -> None:
    assert fragments.fragment_class("probe.defined") is None

    class Defined(fragments.LiveFragment):
        name = "probe.defined"
        template = "probe.html"

        def allowed(self) -> bool:
            return True

    assert fragments.fragment_class("probe.defined") is Defined


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_subclass_without_its_own_name_is_abstract() -> None:
    class Base(fragments.LiveFragment):
        template = "probe.html"

    class Registered(Base):
        name = "probe.registered"

        def allowed(self) -> bool:
            return True

    class Reused(Registered):
        template = "other.html"

    assert fragments.fragment_class("probe.registered") is Registered
    assert Reused.name == "probe.registered"
    assert set(fragments.registry.values()) == {Registered}


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("name", ["chat", "chat.messages", "a_1.b2.c_", "0", "x" * 200])
def test_a_name_in_the_format_registers(name: str) -> None:
    cls = define(name)

    assert fragments.fragment_class(name) is cls


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize(
    "name", ["Chat", "chat.", ".chat", "a..b", "chat-x", "chat:x", "chat x", "", "chat\n", "é", "٣", "a.٣", 1]
)
def test_a_name_outside_the_format_raises(name: object) -> None:
    with pytest.raises(ImproperlyConfigured, match="name"):
        define(cast("str", name))

    assert fragments.registry == {}


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_registered_subclass_must_override_allowed() -> None:
    with pytest.raises(ImproperlyConfigured, match=r"allowed\(\)"):

        class Forgotten(fragments.LiveFragment):
            name = "probe.forgotten"
            template = "probe.html"

    assert fragments.fragment_class("probe.forgotten") is None


@pytest.mark.spec(LIVE_FRAGMENT)
def test_allowed_anywhere_in_the_mro_counts() -> None:
    class MembersOnly(fragments.LiveFragment):
        def allowed(self) -> bool:
            return True

    class Room(MembersOnly):
        name = "probe.room"
        template = "probe.html"

    class Public:
        def allowed(self) -> bool:
            return True

    class Mixed(Public, fragments.LiveFragment):
        name = "probe.mixed"
        template = "probe.html"

    assert fragments.fragment_class("probe.room") is Room
    assert fragments.fragment_class("probe.mixed") is Mixed


@pytest.mark.spec(LIVE_FRAGMENT)
def test_two_classes_under_one_name_raise_naming_both_modules() -> None:
    class First(fragments.LiveFragment):
        name = "probe.taken"
        template = "probe.html"

        def allowed(self) -> bool:
            return True

    with pytest.raises(ImproperlyConfigured) as raised:

        class Second(fragments.LiveFragment):
            __module__ = "elsewhere.fragments"
            name = "probe.taken"
            template = "probe.html"

            def allowed(self) -> bool:
                return True

    assert First.__module__ in str(raised.value)
    assert "elsewhere.fragments" in str(raised.value)
    assert fragments.fragment_class("probe.taken") is First


@pytest.mark.spec(LIVE_FRAGMENT)
def test_two_classes_in_one_module_under_one_name_raise() -> None:
    first = define("probe.copied")

    with pytest.raises(ImproperlyConfigured, match=r"probe\.copied"):
        type("Pasted", (fragments.LiveFragment,), {"name": "probe.copied", "allowed": lambda self: True})

    assert fragments.fragment_class("probe.copied") is first


@pytest.mark.spec(LIVE_FRAGMENT)
def test_module_and_qualname_are_compared_each_on_its_own() -> None:
    # `chat.views` + `C` and `chat` + `views.C` join to the same dotted path.
    body = {"name": "probe.split", "allowed": lambda self: True}
    first = type("C", (fragments.LiveFragment,), {**body, "__module__": "chat.views", "__qualname__": "C"})

    with pytest.raises(ImproperlyConfigured) as raised:
        type("C", (fragments.LiveFragment,), {**body, "__module__": "chat", "__qualname__": "views.C"})

    assert "`C` in module `chat.views`" in str(raised.value)
    assert "`views.C` in module `chat`" in str(raised.value)
    assert fragments.fragment_class("probe.split") is first


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_nested_class_of_the_same_name_is_a_different_class() -> None:
    body = {"name": "probe.nested", "allowed": lambda self: True}
    first = type("Room", (fragments.LiveFragment,), {**body, "__qualname__": "Room"})

    with pytest.raises(ImproperlyConfigured):
        type("Room", (fragments.LiveFragment,), {**body, "__qualname__": "Admin.Room"})

    assert fragments.fragment_class("probe.nested") is first


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.required("re-registration")
def test_the_same_class_reloaded_replaces_its_entry(importable: Path) -> None:
    (importable / "lf_reloaded.py").write_text(FRAGMENT_MODULE.format(cls="Reloaded", name="probe.reloaded"))
    importlib.invalidate_caches()

    module = importlib.import_module("lf_reloaded")
    first = module.Reloaded
    assert fragments.fragment_class("probe.reloaded") is first

    module = importlib.reload(module)

    assert module.Reloaded is not first
    assert fragments.fragment_class("probe.reloaded") is module.Reloaded


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_module_imported_under_two_paths_raises(importable: Path) -> None:
    package = importable / "lf_project"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "lf_twice.py").write_text(FRAGMENT_MODULE.format(cls="Twice", name="probe.twice"))
    sys.path.insert(0, str(package))  # undone by `importable`'s syspath_prepend
    importlib.invalidate_caches()

    first = importlib.import_module("lf_project.lf_twice").Twice
    with pytest.raises(ImproperlyConfigured) as raised:
        importlib.import_module("lf_twice")

    assert "`Twice` in module `lf_project.lf_twice`" in str(raised.value)
    assert "`Twice` in module `lf_twice`" in str(raised.value)
    assert fragments.fragment_class("probe.twice") is first


@pytest.mark.spec(LIVE_FRAGMENT)
def test_the_defaults(request_: Any) -> None:
    fragment = define()(request_)

    assert fragment.refresh_on() == []
    assert fragment.context() == {}
    assert fragment.version() is None
    assert type(fragment).key_type is str
    assert fragment.tag == "div"


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.parametrize("tag", ["div", "tr", "li", "h1", "p", "my-widget"])
def test_a_tag_in_the_format_is_accepted(tag: str) -> None:
    assert define(tag=tag).tag == tag


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.parametrize("tag", ["TR", "Div", "1a", "-a", "my_el", "tr\n", "t r", "h٣", "", None])
def test_a_tag_outside_the_format_raises(tag: object) -> None:
    with pytest.raises(ImproperlyConfigured, match="tag"):
        define(tag=tag)
    with pytest.raises(ImproperlyConfigured, match="tag"):
        type("AbstractBase", (fragments.LiveFragment,), {"tag": tag})

    assert fragments.registry == {}


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.required("wrapper tag")
def test_a_tag_of_words_raises_when_the_class_is_defined() -> None:
    with pytest.raises(ImproperlyConfigured, match=r"\.tag must match .*, not 'Not A Tag'"):
        define(tag="Not A Tag")

    assert fragments.registry == {}


# Keys


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("key", ["2", "a", "a-b_C", "Z" * 64, "-", "_"])
def test_a_key_in_the_format_is_well_formed(key: str) -> None:
    assert fragments.ref_is_well_formed(define(), key)


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("key", ["", "Z" * 65, "a:b", "a/b", "a.b", "a b", "2\n", "é", "٣", "a%2Fb"])
def test_a_key_outside_the_format_is_malformed(key: str) -> None:
    assert not fragments.ref_is_well_formed(define(), key)


UUID = "3f2b1c9e-8d4a-4f6b-9c2e-1a2b3c4d5e6f"


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize(("key_type", "key"), [(int, "2"), (int, "-1"), (int, "9" * 64), (uuid.UUID, UUID)])
def test_a_key_that_round_trips_through_key_type_is_well_formed(key_type: Any, key: str) -> None:
    assert fragments.ref_is_well_formed(define(key_type=key_type), key)


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize(
    ("key_type", "key"),
    [
        (int, "abc"),
        (int, "007"),
        (int, "1_000"),
        (int, "-0"),
        (uuid.UUID, UUID.upper()),
        (uuid.UUID, UUID.replace("-", "")),
        (uuid.UUID, "abc"),
    ],
)
def test_a_key_that_doesnt_round_trip_through_key_type_is_malformed(key_type: Any, key: str) -> None:
    assert not fragments.ref_is_well_formed(define(key_type=key_type), key)


def _raising(exception: Exception) -> Any:
    def key_type(key: str) -> object:
        raise exception

    return key_type


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("exception", [ValueError("no"), TypeError("no"), ValidationError("no")])
def test_value_type_and_validation_errors_make_a_key_malformed(exception: Exception) -> None:
    assert not fragments.ref_is_well_formed(define(key_type=_raising(exception)), "2")


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("exception", [RuntimeError("bug"), LookupError("bug"), ZeroDivisionError()])
def test_any_other_exception_from_key_type_propagates(exception: Exception) -> None:
    with pytest.raises(type(exception)):
        fragments.ref_is_well_formed(define(key_type=_raising(exception)), "2")


@pytest.mark.spec(REFS_AND_KEYS)
def test_a_fragment_that_sets_no_key_type_is_well_formed_without_a_key() -> None:
    assert fragments.ref_is_well_formed(define(), None)


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("key_type", [int, uuid.UUID, str])
def test_a_missing_key_is_malformed_for_a_fragment_that_sets_key_type(key_type: Any) -> None:
    assert not fragments.ref_is_well_formed(define(key_type=key_type), None)


@pytest.mark.spec(REFS_AND_KEYS)
def test_a_missing_key_is_malformed_when_a_base_sets_key_type() -> None:
    class Base(fragments.LiveFragment):
        key_type = str

        def allowed(self) -> bool:
            return True

    class Middle(Base):
        pass

    class Keyed(Middle):
        name = "probe.inherits"
        template = "probe.html"

    assert not fragments.ref_is_well_formed(Keyed, None)
    assert fragments.ref_is_well_formed(Keyed, "a")


@pytest.mark.spec(REFS_AND_KEYS)
def test_a_mixin_that_sets_key_type_counts() -> None:
    class ByText:
        key_type = str

    class Keyed(ByText, fragments.LiveFragment):
        name = "probe.mixed"
        template = "probe.html"

        def allowed(self) -> bool:
            return True

    assert not fragments.ref_is_well_formed(Keyed, None)


def parse_lower(key: str) -> str:
    if not key.islower():
        raise ValueError(key)
    return key


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_plain_function_as_key_type() -> None:
    cls = define(key_type=parse_lower)

    assert fragments.ref_is_well_formed(cls, "abc")
    assert not fragments.ref_is_well_formed(cls, "aBc")


@pytest.mark.spec(LIVE_FRAGMENT)
def test_self_key_stays_a_str(request_: Any) -> None:
    cls = define(key_type=int)

    assert fragments.ref_is_well_formed(cls, "2")
    key = cls(request_, "2").key
    assert key == "2"
    assert type(key) is str


# Registry and discovery


@pytest.mark.spec(REGISTRY)
def test_setup_autodiscovers_fragments_modules() -> None:
    # Only django.setup(), as in a management command: no URLconf or view is imported.
    code = textwrap.dedent("""
        import sys
        import django
        django.setup()
        from django_live_fragments.fragments import fragment_class
        cls = fragment_class("testapp.note")
        print(cls.__module__ if cls else None)
        print("tests.project.urls" in sys.modules, "tests.project.testapp.views" in sys.modules)
    """)
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "tests.project.settings"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests.project.testapp.fragments", "False False"]


@pytest.mark.spec(REGISTRY)
def test_isolated_registry_is_empty_and_restores_the_one_before() -> None:
    outer = define("probe.outer")

    with testing.isolated_registry():
        assert fragments.registry == {}
        inner = define("probe.inner")
        assert fragments.fragment_class("probe.inner") is inner
        define("probe.outer")  # no clash with the class outside
    assert fragments.fragment_class("probe.inner") is None
    assert fragments.fragment_class("probe.outer") is outer

    def fail_inside() -> None:
        with testing.isolated_registry():
            define("probe.inner")
            raise RuntimeError

    with pytest.raises(RuntimeError):
        fail_inside()
    assert fragments.registry == {"probe.outer": outer}


@pytest.mark.spec(REGISTRY)
def test_publishing_never_consults_the_registry() -> None:
    paths = [PACKAGE_ROOT / "publishing.py", *(PACKAGE_ROOT / "backends").glob("*.py")]
    imported: set[str] = set()
    bare: set[str] = set()  # `import x`, whose attributes the walk can't follow
    for path in paths:
        package = ".".join(("django_live_fragments", *path.relative_to(PACKAGE_ROOT).parent.parts))
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
                bare.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                imported.add(module)
                imported.update(f"{module}.{alias.name}" for alias in node.names)

    registry_names = {
        "django_live_fragments.fragments",
        "django_live_fragments.testing",
        "django_live_fragments.LiveFragment",
    }
    assert registry_names.isdisjoint(imported)
    assert "django_live_fragments" not in bare
    assert "django_live_fragments.backends.base" in imported  # the walk found the imports
