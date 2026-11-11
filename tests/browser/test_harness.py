"""The harness itself: a browser loads a page and a static script from uvicorn."""

from http import HTTPStatus
from urllib.parse import urlsplit

from playwright.sync_api import Page
from playwright.sync_api import Response
from playwright.sync_api import expect


def test_a_browser_runs_a_script_served_by_uvicorn(page: Page, live_url: str) -> None:
    errors: list[str] = []
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    responses: dict[str, Response] = {}
    page.on("response", lambda response: responses.update({urlsplit(response.url).path: response}))

    page.goto(f"{live_url}/harness/")

    expect(page.locator("html")).to_have_attribute("data-probe", "ran")
    script = responses["/static/testapp/probe.js"]
    assert script.status == HTTPStatus.OK
    assert script.headers["server"] == "uvicorn"
    assert errors == []
