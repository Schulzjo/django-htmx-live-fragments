"""The public names: where each imports from, and that they are the budget's, no more.

See docs/spec/index.md#what-the-user-writes and #concepts-a-user-holds-the-budget.
"""

import inspect
import pkgutil
import re
from dataclasses import fields
from importlib.util import find_spec
from pathlib import Path

import pytest
from django.apps import apps
from django.template import Context
from django.template import Template
from django.urls import include
from django.urls import reverse
from django.utils.module_loading import import_string

import django_live_fragments
import django_live_fragments.templatetags
from django_live_fragments import conf
from django_live_fragments.templatetags.live_fragments import register

INDEX = Path(__file__).resolve().parent.parent / "docs" / "spec" / "index.md"

# Public names the spec lists that a later phase ships; each PR that adds one removes it here.
TAGS_TO_COME = {"live_fragments_js"}  # with the client, phase 4
PUBSUB_BACKEND = "django_live_fragments.backends.pubsub.PubSubBackend"  # phase 3


def _budget_names() -> set[str]:
    """Every backticked name in the budget's table, as written there."""
    text = INDEX.read_text(encoding="utf-8")
    section = text.split("### Concepts a user holds (the budget)", 1)[1].split("**28 concepts**", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("|") and "---" not in line]
    return {name for row in rows[1:] for name in re.findall(r"`([^`]+)`", row)}


def _budget_tags() -> set[str]:
    return {m.group(1) for name in _budget_names() if (m := re.match(r"\{% (\w+)", name))}


def _budget_settings() -> set[str]:
    return {name for name in _budget_names() if re.fullmatch(r"[A-Z][A-Z0-9_]*", name)}


def _budget_package_names() -> set[str]:
    """The names a user imports: identifiers that are neither settings nor `LiveFragment`'s own."""
    fragment_names = set(dir(django_live_fragments.LiveFragment)) | set(
        django_live_fragments.LiveFragment.__annotations__
    )
    names = {name.removesuffix("()") for name in _budget_names()}
    return {
        name
        for name in names
        if name.isidentifier() and name not in fragment_names and not re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
    }


@pytest.mark.spec("index.md#concepts-a-user-holds-the-budget")
def test_the_budget_table_parses() -> None:
    # A guard on the parser below, so a reworded table fails here and not as an empty set.
    assert _budget_tags() == {"live_fragment", "live_fragments_js"}
    assert _budget_settings() == {"BACKEND", "BACKEND_URL", "HEARTBEAT_SECONDS", "STREAM_MAX_AGE"}
    assert _budget_package_names() == {"LiveFragment", "refresh"}


@pytest.mark.spec("index.md#concepts-a-user-holds-the-budget")
def test_the_package_exports_the_budgets_names() -> None:
    assert set(django_live_fragments.__all__) == _budget_package_names()


@pytest.mark.spec("index.md#concepts-a-user-holds-the-budget")
def test_the_package_has_no_other_public_attribute() -> None:
    # A re-export not in __all__ is still importable from the package, so it counts too.
    public = {
        name
        for name, value in vars(django_live_fragments).items()
        if not name.startswith("_") and not inspect.ismodule(value)
    }

    assert public == _budget_package_names()


@pytest.mark.spec("index.md#concepts-a-user-holds-the-budget")
def test_the_package_has_one_template_library() -> None:
    libraries = {module.name for module in pkgutil.iter_modules(django_live_fragments.templatetags.__path__)}

    assert libraries == {"live_fragments"}


@pytest.mark.spec("index.md#concepts-a-user-holds-the-budget")
def test_the_template_library_registers_the_budgets_tags() -> None:
    registered = set(register.tags) | set(register.filters)

    assert _budget_tags() >= TAGS_TO_COME
    assert registered.isdisjoint(TAGS_TO_COME)
    assert registered == _budget_tags() - TAGS_TO_COME


@pytest.mark.spec("index.md#concepts-a-user-holds-the-budget")
def test_conf_reads_the_budgets_settings() -> None:
    assert {field.name for field in fields(conf.Settings)} == _budget_settings()


@pytest.mark.spec("index.md#what-the-user-writes")
def test_the_public_names_import_from_where_the_spec_says() -> None:
    from django_live_fragments import LiveFragment
    from django_live_fragments import refresh
    from django_live_fragments.backends.base import Backend
    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.testing import isolated_registry

    using = inspect.signature(refresh).parameters["using"]
    memory = import_string("django_live_fragments.backends.memory.MemoryBackend")

    assert inspect.isclass(LiveFragment)
    assert using.default is None
    assert inspect.isfunction(LiveFragment.version)
    assert issubclass(memory, Backend)
    assert inspect.isclass(Subscription)
    assert callable(isolated_registry)
    assert apps.get_app_config("django_live_fragments").name == "django_live_fragments"
    assert include("django_live_fragments.urls")[1] == "django_live_fragments"
    assert reverse("django_live_fragments:refresh", args=["a.b"]).endswith("/f/a.b/")


@pytest.mark.spec("index.md#what-the-user-writes")
def test_the_template_library_loads_by_its_name() -> None:
    assert Template("{% load live_fragments %}ok").render(Context()) == "ok"


@pytest.mark.spec("index.md#what-the-user-writes")
def test_the_names_still_to_come_are_absent() -> None:
    # Each fails once its name ships, so the PR that ships it moves it into the tests above.
    assert "live_fragments_js" not in register.tags
    assert find_spec(PUBSUB_BACKEND.rpartition(".")[0]) is None
