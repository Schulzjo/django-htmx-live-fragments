"""The recipe of docs/spec/recipes.md#watching-verify-mode-in-production: the middleware that
counts verify mode's checks, and the view that takes a report.

The test project holds the recipe's blocks as the page prints them, so what is tested here and
in tests/browser/test_recipe_monitoring.py is what a reader copies.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from inspect import iscoroutinefunction
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import AsyncClient
from django.test import Client
from django.test import override_settings

from tests.conformance import SPEC
from tests.test_deployment import blocks

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.http import HttpRequest

RECIPE = "recipes.md#watching-verify-mode-in-production"
APP = Path(__file__).resolve().parent / "project" / "testapp"
LOGGER = "live_fragment_checks"
CUT = 2000
REPORT = "/live-fragment-report/"


def _block(info: str, starts: str) -> str:
    (block,) = [b for b in blocks(info, SPEC / "recipes.md") if b.startswith(starts)]
    return block


@pytest.fixture
def counted(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    caplog.set_level(logging.INFO, logger=LOGGER)
    with override_settings(MIDDLEWARE=["tests.project.testapp.monitoring.count_checks", *settings.MIDDLEWARE]):
        yield caplog


def _lines(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == LOGGER]


@pytest.fixture
def probe(client: Client) -> str:
    """The refresh URL of a probe that answers 200."""
    return _probe(client, 200)


def _probe(client: Client, status: int) -> str:
    key = f"monitored{status}"
    assert client.post(f"/probes/{key}/", {"statuses": str(int(status))}).content == b"planned"
    return f"/_live/f/testapp.probe/{key}/"


@pytest.mark.spec(RECIPE)
def test_the_test_project_runs_the_recipe_the_page_prints() -> None:
    module = (APP / "monitoring.py").read_text(encoding="utf-8")
    script = (APP / "static" / "testapp" / "lf_report.js").read_text(encoding="utf-8")
    page = (APP / "templates" / "testapp" / "probe_page.html").read_text(encoding="utf-8")
    _, tag, client = _block("django", "{# in the base template's <head>, before the client").splitlines()

    _, _, recipe = module.partition("# mypy: ignore-errors\n")
    assert recipe == _block("python", "# monitoring.py")
    assert script == _block("js", "// lf_report.js")
    # The same tag, with the test project's name for the file, and before the client.
    head = page.index(tag.replace("'lf_report.js'", "'testapp/lf_report.js'"))
    assert client == "{% live_fragments_js verify=True %}"
    assert head < page.index("{% live_fragments_js verify=verify %}")


@pytest.mark.spec(RECIPE)
def test_an_answered_check_is_counted_once(client: Client, counted: pytest.LogCaptureFixture, probe: str) -> None:
    assert client.get(probe).status_code == HTTPStatus.OK

    assert _lines(counted) == [("INFO", f"checked {probe}")]


@pytest.mark.spec(RECIPE)
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_an_answered_check_is_counted_under_the_async_handler(
    async_client: AsyncClient, counted: pytest.LogCaptureFixture
) -> None:
    path = "/_live/f/testapp.probe/monitoredasync/"
    assert (await async_client.get(path)).status_code == HTTPStatus.OK

    assert _lines(counted) == [("INFO", f"checked {path}")]


@pytest.mark.spec(RECIPE)
def test_a_refresh_is_not_counted(client: Client, counted: pytest.LogCaptureFixture, probe: str) -> None:
    assert client.get(probe, headers={"HX-Request": "true"}).status_code == HTTPStatus.OK

    assert _lines(counted) == []


@pytest.mark.spec(RECIPE)
@pytest.mark.parametrize("status", [HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND, HTTPStatus.INTERNAL_SERVER_ERROR])
def test_an_answer_without_the_fragment_is_not_counted(
    client: Client, counted: pytest.LogCaptureFixture, status: HTTPStatus
) -> None:
    client.raise_request_exception = False
    assert client.get(_probe(client, status)).status_code == status

    assert _lines(counted) == []


@pytest.mark.spec(RECIPE)
def test_another_page_is_not_counted(client: Client, counted: pytest.LogCaptureFixture) -> None:
    assert client.get("/probes/").status_code == HTTPStatus.OK

    assert _lines(counted) == []


@pytest.mark.spec(RECIPE)
def test_the_counter_keeps_an_async_stack_async() -> None:
    from tests.project.testapp import monitoring

    count_checks: Any = monitoring.count_checks

    async def answer(request: HttpRequest) -> HttpResponse:
        return HttpResponse()

    assert iscoroutinefunction(count_checks(answer))
    assert count_checks.async_capable
    assert count_checks.sync_capable


@pytest.fixture
def reporter(db: None) -> Client:
    """A logged-in browser, with CSRF checks on, as `sendBeacon` meets them."""
    client = Client(enforce_csrf_checks=True)
    client.force_login(User.objects.create_user("ann"))
    return client


@pytest.fixture
def csrf() -> Iterator[None]:
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, "django.middleware.csrf.CsrfViewMiddleware"]):
        yield


@pytest.mark.spec(RECIPE)
@pytest.mark.usefixtures("csrf")
def test_a_report_is_one_line_whatever_it_holds(reporter: Client, caplog: pytest.LogCaptureFixture) -> None:
    response = reporter.post(REPORT, "/a/: stale\nERROR forged", content_type="text/plain")

    assert (response.status_code, response.content) == (HTTPStatus.NO_CONTENT, b"")
    assert _lines(caplog) == [("ERROR", r"reported by ann: '/a/: stale\nERROR forged'")]


@pytest.mark.spec(RECIPE)
def test_a_long_report_is_cut(reporter: Client, caplog: pytest.LogCaptureFixture) -> None:
    assert reporter.post(REPORT, "x" * (CUT + 1), content_type="text/plain").status_code == HTTPStatus.NO_CONTENT

    assert _lines(caplog) == [("ERROR", f"reported by ann: '{'x' * CUT}'")]


@pytest.mark.spec(RECIPE)
@pytest.mark.django_db
def test_a_report_from_someone_not_logged_in_is_refused(client: Client, caplog: pytest.LogCaptureFixture) -> None:
    response = client.post(REPORT, "stale", content_type="text/plain")

    assert response.status_code == HTTPStatus.FOUND
    assert _lines(caplog) == []


@pytest.mark.spec(RECIPE)
def test_a_report_is_a_post(reporter: Client, caplog: pytest.LogCaptureFixture) -> None:
    assert reporter.get(REPORT).status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert _lines(caplog) == []
