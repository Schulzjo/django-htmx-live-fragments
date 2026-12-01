"""Probe fragments in a browser: their plans, their page, and `window.lf`, the page's helpers.

A probe is a fragment of the test project whose refresh view answers what its plan says
(`tests/project/testapp/probes.py`). `lf` records every XHR the page sends, with how it
ended, so a test sees whether htmx issued a request and whether it was aborted.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlencode

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Mapping

    from playwright.sync_api import Page

# A deferred script runs within milliseconds of the page loading; a loaded CI runner can take seconds.
SCRIPT_MS = 10_000

# Added before any script of the page, so it sees every XHR htmx sends.
PAGE_HELPERS = r"""
(() => {
  const requests = [];
  const open = XMLHttpRequest.prototype.open;
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.lfProbe = {method, url: new URL(String(url), location.href).pathname};
    return open.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    const request = {...this.lfProbe, ended: null, status: null};
    requests.push(request);
    for (const how of ['load', 'abort', 'error', 'timeout']) {
      this.addEventListener(how, () => {
        if (request.ended === null) { request.ended = how; request.status = this.status; }
      });
    }
    return send.apply(this, args);
  };
  const keyOf = (request) => {
    const match = /^\/_live\/f\/[^/]+\/([^/]+)\/$/.exec(request.url);
    return request.method === 'GET' && match ? match[1] : null;
  };
  window.lf = {
    requests,
    // The key of each refresh-view request sent so far, in order.
    refreshes: () => requests.map(keyOf).filter((key) => key !== null),
    refreshesOf: (key) => requests.filter((request) => keyOf(request) === key),
    posts: () => requests.filter((request) => request.method === 'POST'),
    W: (key) => document.querySelector(`[data-lf-key="${key}"]`),
    wait: (ms) => new Promise((done) => setTimeout(done, ms)),
    // The detail of the next `type` event dispatched on `el` itself, not bubbled from inside it.
    next: (el, type) => new Promise((done) => {
      const listener = (e) => {
        if (e.target !== el) return;
        el.removeEventListener(type, listener);
        done(e.detail);
      };
      el.addEventListener(type, listener);
    }),
    within: (promise, ms = 5000) => Promise.race([
      promise,
      new Promise((_, fail) => setTimeout(() => fail(new Error(`nothing within ${ms} ms`)), ms)),
    ]),
    until: async (test, ms = 5000) => {
      const end = performance.now() + ms;
      while (!test()) {
        if (performance.now() > end) throw new Error(`not true within ${ms} ms: ${test}`);
        await new Promise((done) => setTimeout(done, 10));
      }
    },
    // A swapped-in element's trigger listener comes when its swap settles, 20 ms later.
    settled: () => new Promise((done) => setTimeout(done, 100)),
  };
})();
"""


class Probes:
    """Plans probes on the server and opens pages of them."""

    def __init__(self, page: Page, live_url: str) -> None:
        self.page = page
        self.live_url = live_url
        page.add_init_script(PAGE_HELPERS)

    def new(  # noqa: PLR0913 (one keyword per field of the plan)
        self,
        *,
        statuses: Iterable[int] = (),
        delays: Iterable[int] = (),
        children: Iterable[str] = (),
        button: str | None = None,
        target: str | None = None,
        link: str | None = None,
    ) -> str:
        """A new probe's key, its plan set: one key per test, since the server is shared."""
        key = uuid.uuid4().hex
        self.plan(key, statuses=statuses, delays=delays, children=children, button=button, target=target, link=link)
        return key

    def plan(  # noqa: PLR0913 (one keyword per field of the plan)
        self,
        key: str,
        *,
        statuses: Iterable[int] = (),
        delays: Iterable[int] = (),
        children: Iterable[str] = (),
        button: str | None = None,
        target: str | None = None,
        link: str | None = None,
    ) -> None:
        """Sets the probe's plan, and counts its requests from 0 again."""
        form: dict[str, str | float | bool] = {"children": ",".join(children)}
        for field, numbers in (("statuses", statuses), ("delays", delays)):
            if listed := ",".join(map(str, numbers)):
                form[field] = listed
        texts = {"button": button, "target": target, "link": link}
        form.update({field: value for field, value in texts.items() if value is not None})
        response = self.page.request.post(f"{self.live_url}/probes/{key}/", form=form)
        assert (response.status, response.text()) == (HTTPStatus.OK, "planned")

    def path(
        self,
        *,
        f: Iterable[str] = (),
        row: Iterable[str] = (),
        item: Iterable[str] = (),
        attrs: Mapping[str, str] | None = None,
        **more: str,
    ) -> str:
        """The path of a page of probes: `f` in `#root`, `row` in a table, `item` in a list,
        and `attrs` on `<body>`."""
        query = [("f", key) for key in f] + [("row", key) for key in row] + [("item", key) for key in item]
        query += [("attr", f"{name}={value}") for name, value in (attrs or {}).items()]
        return "/probes/?" + urlencode(query + list(more.items()))

    def open(self, path: str) -> None:
        self.page.goto(self.live_url + path)
        self.page.wait_for_function("() => window.htmx !== undefined", timeout=SCRIPT_MS)

    def htmx_version(self) -> tuple[int, ...]:
        return tuple(int(part) for part in self.page.evaluate("htmx.version").split("."))
