"""Probe fragments in a browser: their plans, their page, and `window.lf`, the page's helpers.

A probe is a fragment of the test project whose refresh view answers what its plan says
(`tests/project/testapp/probes.py`). `lf` records every XHR the page sends, with when it was
sent and how it ended, so a test sees whether htmx issued a request and whether it was
aborted; every EventSource the page creates (`lf.streams`), with the URL it was asked for,
when it was created, opened, closed by the page and refused (an `error` that left it `CLOSED`),
each frame it received, and each `error` with its `readyState`; each delay a stream's listener
asked `setTimeout` for while handling a frame (`lf.timers`); and every `fetch()` the page makes,
with when it was sent, its status (0 for a network error), whether it carries
`LF-Response: 1`, and when its body was read, and what it was (`lf.fetches`). A test that sets
`window.lfStreamUrl` in an init script of its own changes the URL a stream connects to.

A request's `done` is taken at `readystatechange` DONE, before htmx's `onload` runs: the
client sends a pending refresh from there, so an end taken at `load` comes after the next
request was sent, and a correct client looks like it had two in flight.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlencode

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Mapping

    from playwright.sync_api import Page

# A deferred script runs within milliseconds of the page loading; a loaded CI runner can take seconds.
SCRIPT_MS = 10_000
# Every jitter at its lower bound, so a publish's refresh leaves at once.
NO_JITTER = "Math.random = () => 0;"
# Long enough for a request the client wrongly sends, or wrongly holds back, to show.
QUIET_MS = 1000
# A pending refresh leaves within milliseconds of the swap before it; a loaded runner, a second.
PROMPT_MS = 3000
# A refresh held in flight for good shows as one that never leaves within this.
HELD_MS = 5000
# The client's timer, after which it ends a refresh's wait itself (client.md#refreshing).
TIMER_MS = 30_000
# Five times the client's 50 ms debounce of a change to the page's fragments: by then a
# handover it asks for has made its new stream, even with the page's timers running late.
SETTLED_MS = 250

# Added before any script of the page, so it sees every XHR htmx sends.
PAGE_HELPERS = r"""
(() => {
  // Added by both `Probes` and the oracle: the first one wraps the page's XHR, fetch and EventSource.
  if (window.lf) return;
  const requests = [];
  const open = XMLHttpRequest.prototype.open;
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.lfProbe = {method, url: new URL(String(url), location.href).pathname};
    return open.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    // `wrappers`: how many elements on the page have this URL as their `hx-get` when it is sent.
    const wrappers = [...document.querySelectorAll('[hx-get]')]
      .filter((el) => el.getAttribute('hx-get') === this.lfProbe?.url).length;
    const request = {...this.lfProbe, sent: performance.now(), done: null, ended: null, status: null, wrappers};
    requests.push(request);
    this.addEventListener('readystatechange', () => {
      if (this.readyState === XMLHttpRequest.DONE && request.done === null) request.done = performance.now();
    });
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
  // When the page last changed as the client's MutationObserver sees it, for `audit`. The
  // document itself is observed: an init script runs before there is a body.
  let changed = 0;
  new MutationObserver(() => { changed = performance.now(); }).observe(document, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['data-lf-gone'],
  });
  const fetches = [];
  const fetchNative = window.fetch;
  window.fetch = function (input, init) {
    const url = new URL(String(input instanceof Request ? input.url : input), location.href).pathname;
    const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
    const record = {method, url, sent: performance.now(), status: null, marked: null, read: null, body: null};
    fetches.push(record);
    return fetchNative.call(this, input, init).then((response) => {
      record.status = response.status;
      record.marked = response.headers.get('LF-Response') === '1';
      // Read before whoever awaits the body runs on: what it does next has run once `read` is set.
      const text = response.text.bind(response);
      response.text = () => text().then((body) => {
        record.read = performance.now();
        record.body = body;
        return body;
      });
      return response;
    }, (error) => {
      // A network error: status 0, as an XHR's.
      record.status = 0;
      throw error;
    });
  };
  const streams = [];
  // Every EventSource the page created, for `lf.openStreams()`.
  const sources = [];
  // Each delay a listener of a stream asks `setTimeout` for while it handles a frame.
  const timers = [];
  let handling = null;
  const setTimeoutNative = window.setTimeout;
  window.setTimeout = function (callback, delay, ...rest) {
    if (handling !== null) timers.push({type: handling, delay: Number(delay) || 0});
    return setTimeoutNative.call(this, callback, delay, ...rest);
  };
  const Native = window.EventSource;
  const wrapped = new WeakMap();
  // A subclass, so `instanceof EventSource` and `EventSource.CLOSED` hold as without it.
  window.EventSource = class extends Native {
    constructor(url, init) {
      const asked = new URL(String(url), location.href);
      const sent = window.lfStreamUrl ? window.lfStreamUrl(new URL(asked)) : asked;
      super(String(sent), init);
      sources.push(this);
      const stream = {
        url: asked.pathname + asked.search, created: performance.now(), opened: null, closed: null, refused: null,
        frames: [], errors: [],
      };
      streams.push(stream);
      this.addEventListener('open', () => { if (stream.opened === null) stream.opened = performance.now(); });
      // Added before the client's own listener, so `refused` is set before the client acts on it.
      this.addEventListener('error', () => {
        stream.errors.push({at: performance.now(), state: this.readyState});
        if (this.readyState === Native.CLOSED && stream.refused === null) stream.refused = performance.now();
      });
      for (const type of ['heartbeat', 'refresh', 'refresh-all', 'rotate', 'warning']) {
        this.addEventListener(type, (e) => {
          stream.frames.push({type, id: e.lastEventId, data: e.data, at: performance.now()});
        });
      }
      const close = this.close.bind(this);
      this.close = () => { if (stream.closed === null) stream.closed = performance.now(); close(); };
    }
    addEventListener(type, listener, options) {
      if (typeof listener === 'function' && !wrapped.has(listener)) {
        wrapped.set(listener, function (e) {
          handling = e.type;
          try { return listener.call(this, e); } finally { handling = null; }
        });
      }
      return super.addEventListener(type, wrapped.get(listener) || listener, options);
    }
    removeEventListener(type, listener, options) {
      return super.removeEventListener(type, wrapped.get(listener) || listener, options);
    }
  };
  window.lf = {
    requests,
    fetches,
    streams,
    timers,
    // The type of the frame a stream's listener is handling now, or null.
    handling: () => handling,
    // The key of each refresh-view request sent so far, in order.
    refreshes: () => requests.map(keyOf).filter((key) => key !== null),
    refreshesOf: (key) => requests.filter((request) => keyOf(request) === key),
    posts: () => requests.filter((request) => request.method === 'POST'),
    // The key of each refresh-view request sent with `fetch()` so far, in order.
    fetched: () => fetches.map(keyOf).filter((key) => key !== null),
    openStreams: () => sources.filter((source) => source.readyState !== EventSource.CLOSED).length,
    sinceChange: () => performance.now() - changed,
    // The most refresh-view requests of one URL, so of one ref, in flight at once, by URL,
    // and the most wrappers of that URL on the page when one of them was sent.
    mostInFlight: () => {
      const byUrl = {};
      for (const request of requests) {
        if (request.method === 'GET' && request.url.startsWith('/_live/f/')) (byUrl[request.url] ??= []).push(request);
      }
      const most = {};
      for (const [url, sent] of Object.entries(byUrl)) {
        // An end at the same moment as a send comes first: the two weren't in flight together.
        const steps = sent.flatMap((r) => [[r.sent, 1], [r.done ?? Infinity, -1]]);
        steps.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
        let now = 0;
        let inFlight = 0;
        for (const [, step] of steps) { now += step; inFlight = Math.max(inFlight, now); }
        most[url] = {inFlight, wrappers: Math.max(...sent.map((r) => r.wrappers))};
      }
      return most;
    },
    // What each wrapper of `key` put on the page shows, in order, from now on.
    watch: (key) => {
      const shown = [];
      new MutationObserver((records) => {
        for (const record of records) {
          for (const node of record.addedNodes) {
            if (!(node instanceof Element)) continue;
            const found = [node, ...node.querySelectorAll('[data-lf-key]')].filter((el) => el.dataset.lfKey === key);
            for (const el of found) shown.push(el.querySelector(':scope > .n')?.textContent ?? el.textContent.trim());
          }
        }
      }).observe(document.body, {childList: true, subtree: true});
      return shown;
    },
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
        topic: str | None = None,
        bare: bool = False,
        mark: bool = False,
        raises: Iterable[int] = (),
        skips: Iterable[int] = (),
        cache: bool = False,
    ) -> str:
        """A new probe's key, its plan set: one key per test, since the server is shared."""
        key = uuid.uuid4().hex
        self.plan(
            key,
            statuses=statuses,
            delays=delays,
            children=children,
            button=button,
            target=target,
            link=link,
            topic=topic,
            bare=bare,
            mark=mark,
            raises=raises,
            skips=skips,
            cache=cache,
        )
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
        topic: str | None = None,
        bare: bool = False,
        mark: bool = False,
        raises: Iterable[int] = (),
        skips: Iterable[int] = (),
        cache: bool = False,
    ) -> None:
        """Sets the probe's plan, and counts its requests and its connects from 0 again."""
        form: dict[str, str | float | bool] = {"children": ",".join(children)}
        for field, numbers in (("statuses", statuses), ("delays", delays), ("raises", raises), ("skips", skips)):
            if listed := ",".join(map(str, numbers)):
                form[field] = listed
        texts = {"button": button, "target": target, "link": link, "topic": topic}
        form.update({field: value for field, value in texts.items() if value is not None})
        if bare:
            form["bare"] = True
        if mark:
            form["mark"] = True
        if cache:
            form["cache"] = True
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

    def cache(self, key: str) -> None:
        """Requests the probe's refresh URL once, so that a caching probe's cache holds this render."""
        response = self.page.request.get(f"{self.live_url}/_live/f/testapp.probe/{key}/")
        assert (response.status, response.headers.get("lf-response")) == (HTTPStatus.OK, "1")

    def publish(self, topic: str) -> None:
        """Publishes a probe topic through the server: a probe's key, or the topic its plan names."""
        response = self.page.request.post(f"{self.live_url}/probes/{topic}/publish/")
        assert (response.status, response.text()) == (HTTPStatus.OK, "published")

    def version(self, key: str, version: str) -> None:
        """Sets the probe's version through the server, and publishes nothing."""
        response = self.page.request.post(f"{self.live_url}/probes/{key}/version/", form={"version": version})
        assert (response.status, response.text()) == (HTTPStatus.OK, "set")

    def htmx_version(self) -> tuple[int, ...]:
        return tuple(int(part) for part in self.page.evaluate("htmx.version").split("."))


def audit(page: Page) -> None:
    """What every page with the client holds when it closes: exactly one stream open, none once
    no fragment is left (docs/spec/client.md#subscribing), and never two refreshes of one ref in
    flight at once (docs/spec/client.md#refreshing). A refresh of a ref sends one request per
    wrapper of it, so a ref on the page twice has two at once. A change to the page's fragments
    reaches the stream after the client's 50 ms debounce and a handover, whose stream a loaded
    runner can take seconds to open, so the count is given that long to settle.

    The count is read once the page has gone `SETTLED_MS` without a change, in the same read
    that checks it: a change just before would still be in the debounce, and a handover it
    asks for keeps the old stream open next to the new one until that one opens."""
    state = """(settled) => {
      const found = {
        open: lf.openStreams(),
        fragments: document.querySelectorAll('[data-lf-fragment]:not([data-lf-gone])').length,
        mostInFlight: lf.mostInFlight(),
      };
      if (settled === null) return found;
      return lf.sinceChange() >= settled && found.open === (found.fragments ? 1 : 0) && found;
    }"""
    try:
        found = page.wait_for_function(state, arg=SETTLED_MS, timeout=SCRIPT_MS).json_value()
    except PlaywrightTimeoutError:
        found = page.evaluate(state, None)
    expected = 1 if found["fragments"] else 0
    assert found["open"] == expected, f"{found['open']} streams open, with {found['fragments']} fragments"
    over = {url: most for url, most in found["mostInFlight"].items() if most["inFlight"] > max(most["wrappers"], 1)}
    assert over == {}


def open_page(probes: Probes, *, init: str = NO_JITTER, **path: Any) -> None:
    """Opens a probe page with the client, once its stream is open."""
    probes.page.add_init_script(init)
    probes.open(probes.path(client="head", **path))
    probes.page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)


def on_dom_content_loaded(page: Page, script: str) -> None:
    """Runs `script` on `DOMContentLoaded`, after htmx has loaded and before the client starts."""
    page.add_init_script(f"document.addEventListener('DOMContentLoaded', () => {{ {script} }});")


def requests(page: Page, key: str) -> list[dict[str, Any]]:
    """The refresh-view requests of the probe `key`, in the order they were sent."""
    found: list[dict[str, Any]] = page.evaluate("(key) => lf.refreshesOf(key)", key)
    return found


def until_ended(page: Page, key: str, count: int, timeout: float = HELD_MS) -> list[dict[str, Any]]:
    """The requests of `key`, once `count` of them have ended."""
    page.wait_for_function(
        "([key, count]) => lf.refreshesOf(key).filter((r) => r.ended !== null).length >= count",
        arg=[key, count],
        timeout=timeout,
    )
    return requests(page, key)


def until_sent(page: Page, key: str, count: int, timeout: float = HELD_MS) -> list[dict[str, Any]]:
    page.wait_for_function("([key, count]) => lf.refreshesOf(key).length >= count", arg=[key, count], timeout=timeout)
    return requests(page, key)


def shown(page: Page, key: str) -> str | None:
    found: str | None = page.evaluate("(key) => lf.W(key)?.querySelector(':scope > .n')?.textContent ?? null", key)
    return found


def watch(page: Page, key: str) -> None:
    page.evaluate("(key) => { window.lfShown = window.lfShown || {}; window.lfShown[key] = lf.watch(key); }", key)


def watched(page: Page, key: str) -> list[str]:
    found: list[str] = page.evaluate("(key) => window.lfShown[key]", key)
    return found


def ends(found: list[dict[str, Any]]) -> list[str | None]:
    return [request["ended"] for request in found]
