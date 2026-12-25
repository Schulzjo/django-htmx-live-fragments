"""The package's four system checks (docs/spec/settings.md#system-checks)."""

import ast
import re
import sys
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import django
import pytest
from django.core import checks
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.test import override_settings

import django_live_fragments
from django_live_fragments import LiveFragment

pytestmark = pytest.mark.spec("settings.md#system-checks")

needs_partials = pytest.mark.skipif(django.VERSION < (6, 0), reason="template partials arrived in Django 6.0")

TEMPLATES = {
    "page.html": "<p>{{ fragment.name }}</p>",
    "broken.html": "{% if %}",
    "with_part.html": "{% partialdef part %}<p>part</p>{% endpartialdef %}",
}


@pytest.fixture
def locmem_templates() -> Iterator[None]:
    """Templates from a dict, so a test can name one that is missing or doesn't compile."""
    loader = ("django.template.loaders.locmem.Loader", TEMPLATES)
    engine = {"BACKEND": "django.template.backends.django.DjangoTemplates", "OPTIONS": {"loaders": [loader]}}
    with override_settings(TEMPLATES=[engine]):
        yield


def _ours(*, deploy: bool = False) -> list[checks.CheckMessage]:
    messages = checks.run_checks(include_deployment_checks=deploy)
    return [m for m in messages if str(m.id).startswith("django_live_fragments.")]


def _ids(*, deploy: bool = False) -> list[str]:
    return [str(m.id) for m in _ours(deploy=deploy)]


def _only(check_id: str, *, deploy: bool = False) -> checks.CheckMessage:
    (message,) = [m for m in _ours(deploy=deploy) if m.id == check_id]
    return message


def _fragment(**attributes: Any) -> type[LiveFragment]:
    def allowed(self: LiveFragment) -> bool:
        return True

    return type("ChecksFragment", (LiveFragment,), {"name": "checks.frag", "allowed": allowed, **attributes})


# --- E001: every registered fragment has a template that loads ---


@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_reports_a_fragment_without_a_template() -> None:
    _fragment()

    message = _only("django_live_fragments.E001")

    assert message.level == checks.ERROR
    assert "'checks.frag'" in message.msg
    assert "template" in message.msg


@pytest.mark.usefixtures("registry", "locmem_templates")
@pytest.mark.parametrize("template", [None, 3, ""])
def test_e001_reports_a_template_that_is_not_a_template_name(template: object) -> None:
    _fragment(template=template)

    message = _only("django_live_fragments.E001")

    assert "'checks.frag'" in message.msg


@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_reports_a_fragment_whose_template_is_not_found() -> None:
    _fragment(template="nowhere.html")

    message = _only("django_live_fragments.E001")

    assert message.level == checks.ERROR
    assert "'checks.frag'" in message.msg
    assert "'nowhere.html'" in message.msg


@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_reports_a_fragment_whose_template_does_not_compile() -> None:
    _fragment(template="broken.html")

    message = _only("django_live_fragments.E001")

    assert message.level == checks.ERROR
    assert "'checks.frag'" in message.msg
    assert "'broken.html'" in message.msg


@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_names_each_fragment_that_fails() -> None:
    def allowed(self: LiveFragment) -> bool:
        return True

    type("A", (LiveFragment,), {"name": "checks.a", "template": "nowhere.html", "allowed": allowed})
    type("B", (LiveFragment,), {"name": "checks.b", "template": "page.html", "allowed": allowed})
    type("C", (LiveFragment,), {"name": "checks.c", "template": "broken.html", "allowed": allowed})

    named = [m.msg for m in _ours() if m.id == "django_live_fragments.E001"]

    reported = sorted(name for msg in named for name in ("checks.a", "checks.b", "checks.c") if f"'{name}'" in msg)

    assert reported == ["checks.a", "checks.c"]


@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_accepts_a_template_that_loads() -> None:
    _fragment(template="page.html")

    assert "django_live_fragments.E001" not in _ids()


@needs_partials
@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_accepts_a_partial_that_loads() -> None:
    _fragment(template="with_part.html#part")

    assert "django_live_fragments.E001" not in _ids()


@needs_partials
@pytest.mark.usefixtures("registry", "locmem_templates")
def test_e001_reports_a_missing_partial() -> None:
    _fragment(template="with_part.html#other")

    message = _only("django_live_fragments.E001")

    assert "'with_part.html#other'" in message.msg


def test_e001_passes_for_the_test_projects_fragments() -> None:
    assert "django_live_fragments.E001" not in _ids()


# --- E002: BACKEND can be built ---


@pytest.mark.parametrize(
    "backend",
    [
        "tests.no_such_module.Backend",
        "django_live_fragments.backends.memory.NoSuchBackend",
        "MemoryBackend",
    ],
)
def test_e002_reports_a_backend_that_does_not_import(backend: str) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": backend}):
        message = _only("django_live_fragments.E002")

    assert message.level == checks.ERROR
    assert repr(backend) in message.msg


@pytest.mark.parametrize(
    "backend", ["django_live_fragments.backends.memory.MemoryBackend", "tests.backends.RecordingBackend"]
)
def test_e002_accepts_an_importable_backend(backend: str) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": backend}):
        assert "django_live_fragments.E002" not in _ids(deploy=True)


PUBSUB = "django_live_fragments.backends.pubsub.PubSubBackend"


def _missing(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    # A None in sys.modules makes `import name` raise ImportError, as for a library not installed.
    for name in names:
        for module in [m for m in sys.modules if m == name or m.startswith(f"{name}.")]:
            monkeypatch.delitem(sys.modules, module)
        monkeypatch.setitem(sys.modules, name, None)


def test_e002_reports_pubsub_without_a_client_library(monkeypatch: pytest.MonkeyPatch) -> None:
    _missing(monkeypatch, "valkey", "redis")
    with override_settings(LIVE_FRAGMENTS={"BACKEND": PUBSUB}):
        message = _only("django_live_fragments.E002")

    assert message.level == checks.ERROR
    assert message.msg.startswith(f"LIVE_FRAGMENTS['BACKEND'] is {PUBSUB!r}")
    assert "django-htmx-live-fragments[valkey]" in message.msg


@pytest.mark.parametrize("library", ["redis", "valkey"])
def test_e002_names_the_forced_librarys_extra(monkeypatch: pytest.MonkeyPatch, library: str) -> None:
    from tests.pubsub_backends import FORCED

    # The other library stays installed: the check picks the client as the backend does.
    _missing(monkeypatch, library)
    with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library]}):
        message = _only("django_live_fragments.E002")

    assert f"django-htmx-live-fragments[{library}]" in message.msg


@pytest.mark.parametrize(
    "backend", [PUBSUB, "tests.pubsub_backends.RedisPubSubBackend", "tests.pubsub_backends.ValkeyPubSubBackend"]
)
def test_e002_passes_for_pubsub_with_its_library(backend: str) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": backend}):
        assert "django_live_fragments.E002" not in _ids(deploy=True)


SECRET = "s3cr3t-pw"  # noqa: S105 - a password no message may hold
BACKENDS = "backends.md#pubsubbackend-and-its-client-libraries"


@pytest.mark.spec(BACKENDS)
@pytest.mark.parametrize(
    ("url", "says"),
    [
        pytest.param(f"localhost:{SECRET}@6379", "it has no scheme", id="no scheme"),
        pytest.param(f"http://user:{SECRET}@x", "not http://", id="http"),
        pytest.param(f"redis://user:{SECRET}@x:port/0", "ValueError", id="port not a number"),
    ],
)
def test_e002_reports_a_backend_url_pubsub_cannot_use(url: str, says: str) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": PUBSUB, "BACKEND_URL": url}):
        message = _only("django_live_fragments.E002")

    assert message.level == checks.ERROR
    assert message.msg.startswith(f"LIVE_FRAGMENTS['BACKEND'] is {PUBSUB!r}, which can't be built")
    assert says in message.msg
    assert SECRET not in message.msg
    assert SECRET not in str(message.hint)


def test_e002_names_only_the_type_of_an_error_that_is_not_improperly_configured() -> None:
    # A URL parse error can quote the URL; the port is where a password would sit.
    url = f"redis://user@x:{SECRET}/0"
    with override_settings(LIVE_FRAGMENTS={"BACKEND": PUBSUB, "BACKEND_URL": url}):
        message = _only("django_live_fragments.E002")

    assert message.msg.endswith("which can't be built: it raised ValueError.")


@pytest.mark.spec(BACKENDS)
def test_e002_reports_a_client_library_the_package_does_not_know() -> None:
    backend = "tests.pubsub_backends.UnknownLibraryPubSubBackend"
    with override_settings(LIVE_FRAGMENTS={"BACKEND": backend}):
        message = _only("django_live_fragments.E002")

    assert message.msg.startswith(f"LIVE_FRAGMENTS['BACKEND'] is {backend!r}, which can't be built")
    assert "client_library must be" in message.msg


@pytest.mark.parametrize("backend", ["django.http.HttpResponse", "django.utils.timezone.now"])
def test_e002_reports_a_backend_that_builds_something_else(backend: str) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": backend}):
        message = _only("django_live_fragments.E002")

    assert message.msg.startswith(f"LIVE_FRAGMENTS['BACKEND'] is {backend!r}, which gives ")
    assert "not a Backend" in message.msg


def test_e002_accepts_a_factory_function_that_gives_a_backend() -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.memory_backend_factory"}):
        assert "django_live_fragments.E002" not in _ids(deploy=True)


# --- W001: MemoryBackend is configured, a deploy check ---


@pytest.mark.parametrize("live_fragments", [{}, {"BACKEND": "tests.backends.RecordingBackend"}])
def test_w001_warns_for_memory_backend_under_deploy(live_fragments: dict[str, str]) -> None:
    with override_settings(LIVE_FRAGMENTS=live_fragments):
        message = _only("django_live_fragments.W001", deploy=True)

    assert message.level == checks.WARNING
    assert "MemoryBackend" in message.msg


def test_w001_is_not_an_ordinary_check() -> None:
    assert "django_live_fragments.W001" not in _ids(deploy=False)


@pytest.mark.parametrize("backend", ["tests.backends.NotMemoryBackend", "tests.no_such_module.Backend"])
def test_w001_is_silent_for_another_backend(backend: str) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": backend}):
        assert "django_live_fragments.W001" not in _ids(deploy=True)


# --- W002: a key the package doesn't read ---


def test_w002_warns_for_a_key_the_package_does_not_read() -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND_URL": "valkey://bus:6379/0", "HEARTBEAT": 10}):
        message = _only("django_live_fragments.W002")

    assert message.level == checks.WARNING
    assert "'HEARTBEAT'" in message.msg
    assert "BACKEND_URL" not in message.msg


def test_w002_is_silent_for_the_four_keys() -> None:
    every_key = {
        "BACKEND": "django_live_fragments.backends.memory.MemoryBackend",
        "BACKEND_URL": "valkey://bus:6379/0",
        "HEARTBEAT_SECONDS": 10,
        "STREAM_MAX_AGE": 300,
    }
    with override_settings(LIVE_FRAGMENTS=every_key):
        assert "django_live_fragments.W002" not in _ids(deploy=True)


# --- Silencing, as manage.py check does it ---


def _check_output() -> str:
    out, err = StringIO(), StringIO()
    try:
        call_command("check", deploy=True, stdout=out, stderr=err)
    except SystemCheckError as error:
        return f"{out.getvalue()}{err.getvalue()}{error}"
    return f"{out.getvalue()}{err.getvalue()}"


def _cause(check_id: str) -> dict[str, Any]:
    if check_id == "django_live_fragments.E002":
        return {"LIVE_FRAGMENTS": {"BACKEND": "tests.no_such_module.Backend"}}
    if check_id == "django_live_fragments.W002":
        return {"LIVE_FRAGMENTS": {"HEARTBEAT": 10}}
    return {}


@pytest.mark.usefixtures("registry")
@pytest.mark.parametrize(
    "check_id",
    [
        "django_live_fragments.E001",
        "django_live_fragments.E002",
        "django_live_fragments.W001",
        "django_live_fragments.W002",
    ],
)
def test_each_check_is_silenced_by_its_id(check_id: str) -> None:
    _fragment(template="nowhere.html")
    with override_settings(**_cause(check_id)):
        reported = _check_output()
        with override_settings(SILENCED_SYSTEM_CHECKS=[check_id]):
            silenced = _check_output()

    assert check_id in reported
    assert check_id not in silenced


# --- Four checks, and no more without a decision ---


def _spec_check_ids() -> set[str]:
    spec = Path(__file__).resolve().parent.parent / "docs" / "spec" / "settings.md"
    section = spec.read_text(encoding="utf-8").split("## System checks", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `(django_live_fragments\.[EW]\d{3})` \|", section, flags=re.MULTILINE))


def _package_check_ids() -> set[str]:
    """Every `id=` a `CheckMessage` is given anywhere in the package."""
    ids = set()
    for path in Path(django_live_fragments.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.keyword) and node.arg == "id" and isinstance(node.value, ast.Constant):
                ids.add(str(node.value.value))
    return ids


def test_the_package_has_the_four_checks_of_the_spec() -> None:
    assert _spec_check_ids() == {
        "django_live_fragments.E001",
        "django_live_fragments.E002",
        "django_live_fragments.W001",
        "django_live_fragments.W002",
    }
    assert _package_check_ids() == _spec_check_ids()


def test_the_package_registers_four_checks() -> None:
    # Counted as functions, not IDs: a fifth check could carry no ID, or reuse one.
    ours = {
        check
        for check in checks.registry.registry.get_checks(include_deployment_checks=True)
        if check.__module__.startswith("django_live_fragments")
    }

    assert len(ours) == len(_spec_check_ids())
