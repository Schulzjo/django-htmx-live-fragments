"""The oracle of the freshness invariant (docs/spec/acceptance.md#the-freshness-invariant),
which a scenario runs once every bound it allows has passed.

An `Oracle` is made on the browser context before the scenario opens its pages: it adds the
page helpers (`tests/browser/probes.py`) to every page, installs Playwright's clock, which
runs as real time does until the oracle moves it, and records verify mode's reports. Its
`check()` fails unless, on each open page of the context:

- every fragment shows the version the test project's `/oracle/versions/` gives now, from
  the database rather than a render, so a fresh render that is itself wrong is caught too;
  a ref the page's stream doesn't subscribe because the page is over a limit (dropped over
  `MAX_REFS`, or left out of the URL) is left out, as verify mode leaves it out;
- verify mode, run turn by turn on the page's clock, has checked every ref it picks, each
  answering a marked 200; the clock moves in steps that never leave a stream twice its
  heartbeat without a frame, so the client never replaces it as silent;
- verify mode reported nothing, at any time in the test.

A page whose versions differ isn't run through verify mode: the difference already fails it,
and a check that finds one holds the turns.
"""

from __future__ import annotations

import html
import math
import re
from collections import defaultdict
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlencode
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.browser.probes import PAGE_HELPERS
from tests.browser.probes import SCRIPT_MS

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext
    from playwright.sync_api import ConsoleMessage
    from playwright.sync_api import Page

# The settings to serve a page under the oracle with: the oracle never lets a stream go
# twice its heartbeat without a frame, and on a short heartbeat it must wait for frames in
# real time, which leaves the page clock at most twice as fast as real time. An hour gives
# room for about a hundred turns; `STREAM_MAX_AGE` must be more than twice the heartbeat.
ORACLE_SETTINGS = {"HEARTBEAT_SECONDS": 3600, "STREAM_MAX_AGE": 3 * 3600}
# Verify mode's turn, and what its wait adds to `HEARTBEAT_SECONDS` before a check is
# discarded: `LIVENESS_INTERVAL`, `CATCH_UP_MARGIN` and 5 s (client.md#verify-mode).
TURN_MS = 60_000
DISCARD_AFTER_HEARTBEAT_MS = 10_000 + 5000 + 5000
# What a step of the clock leaves of a stream's silent limit, for a frame on its way.
SILENT_MARGIN_MS = 1500
# Past this heartbeat the oracle doesn't wait for one in real time: the pass ends there.
FRAME_WAIT_MS = 30_000
REPORT = "django-live-fragments: verify mode:"
# The client's budget for the stream URL, encoded (settings.md#module-constants).
URL_BUDGET = 6000

# The page as the oracle reads it, once a stream is open and no refresh is in flight; false
# until then. A stream's subscribed refs are the first of its URL, all but the number its
# warning dropped over the cap; `named` are those its warnings named as failed or skipped.
# `over` are the refs under the invariant's third exception: those the stream dropped over
# the cap, and those the client leaves out of a URL built now to fit `URL_BUDGET` (the
# client's `streamUrl`, with the open stream's `since`); any other ref is compared.
STATE = """([waiting, budget]) => {
  const script = document.querySelector('script[data-lf-stream-url]');
  const wrappers = [...document.querySelectorAll('[data-lf-fragment]')].map((el) => ({
    ref: el.hasAttribute('data-lf-key') ? `${el.dataset.lfFragment}:${el.dataset.lfKey}` : el.dataset.lfFragment,
    version: el.getAttribute('data-lf-version'),
    stale: el.hasAttribute('data-lf-stale'),
    gone: el.hasAttribute('data-lf-gone'),
    url: el.getAttribute('hx-get'),
  }));
  const live = [...new Set(wrappers.filter((w) => !w.gone).map((w) => w.ref))];
  const open = lf.streams.filter((s) => s.opened !== null && s.closed === null && s.refused === null);
  const stream = open.at(-1);
  let subscribed = null;
  const named = [];
  const over = [];
  if (stream !== undefined) {
    const query = new URL(stream.url, location.href).searchParams;
    const refs = query.getAll('f');
    let dropped = 0;
    for (const frame of stream.frames.filter((f) => f.type === 'warning')) {
      const data = JSON.parse(frame.data);
      dropped = data.dropped_refs ?? dropped;
      named.push(...(data.failed_refs ?? []), ...(data.skipped_refs ?? []));
    }
    subscribed = refs.slice(0, refs.length - dropped);
    over.push(...refs.slice(refs.length - dropped));
    const since = query.get('since');
    const fields = live.map((ref) => new URLSearchParams([['f', ref]]).toString());
    const url = (count) => {
      const rest = new URLSearchParams();
      if (since !== null) rest.set('since', since);
      if (count < live.length) rest.set('dropped', String(live.length - count));
      return `${script.dataset.lfStreamUrl}?${[...fields.slice(0, count), rest.toString()].filter(Boolean).join('&')}`;
    };
    let count = 0;
    while (count < live.length && new TextEncoder().encode(url(count + 1)).length <= budget) count += 1;
    over.push(...live.slice(count));
  }
  const state = {
    verify: script?.hasAttribute('data-lf-verify') ?? false,
    heartbeat: Number(script?.dataset.lfHeartbeat),
    wrappers,
    subscribed,
    named,
    over,
    inFlight: lf.requests.filter((r) => r.ended === null).length,
  };
  const ready = !live.length || (subscribed !== null && state.inFlight === 0);
  return (ready || !waiting) && state;
}"""
# The checks verify mode has fetched: the refresh-view GETs the page made with `fetch()`.
CHECKS = """() => lf.fetches.filter((f) => f.method === 'GET' && f.url.startsWith('/_live/f/'))"""
# Every check answered, and the body of a marked 200, which the client compares, read.
ANSWERED = """() => lf.fetches.filter((f) => f.method === 'GET' && f.url.startsWith('/_live/f/'))
  .every((f) => f.status !== null && (f.read !== null || !(f.status === 200 && f.marked)))"""
# How much page time is left before the first stream still open would go silent.
ROOM = """(silent) => {
  const open = lf.streams.filter((s) => s.closed === null && s.refused === null);
  const left = open.map((s) => Math.max(s.created, s.opened ?? 0, ...s.frames.map((f) => f.at)) + silent);
  return {now: performance.now(), room: Math.min(...left) - performance.now()};
}"""
FRAME_AFTER = """(after) => lf.streams.some((s) => s.closed === null && s.frames.some((f) => f.at > after))"""


class Oracle:
    def __init__(self, context: BrowserContext) -> None:
        self.context = context
        self.reports: defaultdict[Page | None, list[str]] = defaultdict(list)
        context.add_init_script(PAGE_HELPERS)
        context.clock.install()
        context.on("console", self._console)

    def _console(self, message: ConsoleMessage) -> None:
        if message.type == "error" and message.text.startswith(REPORT):
            self.reports[message.page].append(message.text)

    def check(self) -> None:
        found = self.findings()
        assert not found, "\n".join(found)

    def findings(self) -> list[str]:
        """What breaks the invariant on each open page, each line naming the page's path."""
        pages = self.context.pages
        found = [f"{urlsplit(page.url).path}: {line}" for page in pages for line in self._page(page)]
        closed = [text for page, texts in self.reports.items() if page not in pages for text in texts]
        found += [f"a closed page: verify mode reported: {text}" for text in closed]
        return found

    def _page(self, page: Page) -> list[str]:
        try:
            state = page.wait_for_function(STATE, arg=[True, URL_BUDGET], timeout=SCRIPT_MS).json_value()
        except PlaywrightTimeoutError:
            state = page.evaluate(STATE, [False, URL_BUDGET])
            found = ["no stream open" if state["subscribed"] is None else "a refresh still in flight"]
        else:
            found = self._versions(page, state) or self._verify_every_ref(page, state)
        found += [f"verify mode reported: {text}" for text in self.reports[page]]
        return list(dict.fromkeys(found))

    def _versions(self, page: Page, state: dict[str, Any]) -> list[str]:
        """Each wrapper whose version isn't the database's, and each marked gone whose fragment
        isn't, but those over the page's limits."""
        over = set(state["over"])
        compared = [wrapper for wrapper in state["wrappers"] if wrapper["ref"] not in over]
        if not compared:
            return []
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(page.url))
        query = urlencode([("f", ref) for ref in dict.fromkeys(wrapper["ref"] for wrapper in compared)])
        response = page.request.get(f"{origin}/oracle/versions/?{query}")
        assert response.status == HTTPStatus.OK, (response.status, response.text())
        database = response.json()
        found = []
        for wrapper in compared:
            ref = wrapper["ref"]
            if wrapper["gone"]:
                if ref not in database["gone"]:
                    found.append(f"{ref} is marked gone, and its fragment answers 200 now")
            elif ref in database["gone"]:
                found.append(f"{ref} is on the page, and its fragment answers {database['gone'][ref]} now")
            elif wrapper["version"] != database["versions"][ref]:
                found.append(
                    f"{ref} shows version {wrapper['version']!r}; the database has {database['versions'][ref]!r}"
                )
        return found

    def _verify_every_ref(self, page: Page, state: dict[str, Any]) -> list[str]:
        """Runs verify mode's turns until it has checked every ref it picks, as it picks them."""
        if not state["verify"]:
            return ["verify mode is off"]
        named = set(state["named"])
        subscribed = set(state["subscribed"] or ())
        picked = [
            wrapper["ref"]
            for wrapper in state["wrappers"]
            if wrapper["version"] is not None
            and not wrapper["stale"]
            and not wrapper["gone"]
            and wrapper["ref"] in subscribed
            and wrapper["ref"] not in named
        ]
        picked = list(dict.fromkeys(picked))
        refs = {wrapper["url"]: wrapper["ref"] for wrapper in state["wrappers"] if not wrapper["gone"]}
        shown = {wrapper["ref"]: wrapper["version"] for wrapper in state["wrappers"] if not wrapper["gone"]}
        before = len(page.evaluate(CHECKS))
        heartbeat_ms = state["heartbeat"] * 1000
        # One turn a ref, one more for a round under way, and those a check that waits holds.
        turns = len(picked) + 2 + math.ceil((heartbeat_ms + DISCARD_AFTER_HEARTBEAT_MS) / TURN_MS)
        answers: dict[str, dict[str, Any]] = {}
        for _ in range(turns):
            if answers.keys() >= set(picked) or not self._advance(page, TURN_MS, heartbeat_ms):
                break
            page.wait_for_function(ANSWERED, timeout=SCRIPT_MS)
            for fetched in page.evaluate(CHECKS)[before:]:
                if fetched["url"] in refs:
                    answers.setdefault(refs[fetched["url"]], fetched)
        return [line for ref in picked if (line := judged(ref, answers.get(ref), shown[ref])) is not None]

    def _advance(self, page: Page, ms: float, heartbeat_ms: float) -> bool:
        """Runs the page's clock `ms` on, in steps that leave every open stream short of its
        silent limit, waiting in real time for a frame where none is left; false where that
        wait would be longer than `FRAME_WAIT_MS`. The clock runs on while the oracle waits,
        so a step leaves a heartbeat's worth of the limit for the wait that follows it."""
        silent_ms = 2 * heartbeat_ms
        waits = heartbeat_ms <= FRAME_WAIT_MS
        left = page.evaluate(ROOM, silent_ms)
        until = left["now"] + ms
        while left["now"] < until:
            step = min(until - left["now"], left["room"] - SILENT_MARGIN_MS - (heartbeat_ms if waits else 0))
            if step >= 1:
                page.clock.run_for(math.ceil(step))
            elif not waits:
                return False
            else:
                page.wait_for_function(FRAME_AFTER, arg=left["now"], timeout=heartbeat_ms + SCRIPT_MS)
            left = page.evaluate(ROOM, silent_ms)
        return True


def judged(ref: str, answer: dict[str, Any] | None, shown: str | None) -> str | None:
    """What is wrong with verify mode's check of `ref`, answered `answer`, on a page showing `shown`."""
    if answer is None:
        return f"verify mode didn't check {ref}"
    if answer["status"] != HTTPStatus.OK:
        return f"verify mode's check of {ref} answered {answer['status']}"
    if not answer["marked"]:
        return f"verify mode's check of {ref} answered a 200 without LF-Response"
    fresh = rendered_version(answer["body"])
    if fresh != shown:
        # The page matches the database, so the render is what's wrong: verify mode would
        # wait, and report it after the oracle has returned.
        return f"verify mode's check of {ref} answered version {fresh!r}; the page and the database have {shown!r}"
    return None


def rendered_version(body: str) -> str | None:
    """The `data-lf-version` of the wrapper a refresh-view response starts with."""
    tag = re.match(r"\s*<[^>]*>", body)
    version = re.search(r'\sdata-lf-version="([^"]*)"', tag[0]) if tag else None
    return html.unescape(version[1]) if version else None
