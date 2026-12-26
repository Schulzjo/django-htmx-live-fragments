"""The htmx facts the client relies on, each against the package's own wrapper and refresh view.

No client runs here: each refresh is `htmx.trigger(el, "lf:refresh")`, as the client
triggers it. CI runs these in three engines, on the oldest and the newest htmx.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from tests.browser.probes import Probes

if TYPE_CHECKING:
    from playwright.sync_api import ConsoleMessage
    from playwright.sync_api import Dialog
    from playwright.sync_api import Page

pytestmark = [
    pytest.mark.spec("client.md#the-htmx-event-order-this-relies-on"),
    pytest.mark.required("htmx event order"),
]

VIEW_TRANSITIONS = "htmx.config.globalViewTransitions = true;"
# The first htmx that fires `htmx:historyRestore` before a view transition's swap.
LATE_RESTORE_FROM = (2, 0, 5)
# What Chromium and WebKit print themselves for a response with an error status.
RESOURCE_ERROR = "Failed to load resource"


@pytest.fixture
def probes(page: Page, live_url: str) -> Probes:
    return Probes(page, live_url)


# The `htmx:afterRequest` that arrives after the wrapper's swap.


@pytest.mark.parametrize(
    "config",
    ["", VIEW_TRANSITIONS + "htmx.config.defaultSwapDelay = 300;"],
    ids=["default", "view transitions and a swap delay"],
)
def test_after_request_arrives_on_the_detached_element(probes: Probes, config: str) -> None:
    key = probes.new()
    probes.open(probes.path(f=[key]))
    probes.page.evaluate(config)

    seen = probes.page.evaluate(
        """async (key) => {
          const el = lf.W(key);
          const arrived = lf.next(el, 'htmx:afterRequest').then(() => {
            const now = lf.W(key);
            return {
              detached: !el.isConnected,
              replacedInPlace: now !== null && now !== el && now.parentElement.id === 'root',
              shown: now && now.querySelector('.n').textContent,
            };
          });
          htmx.trigger(el, 'lf:refresh');
          return await lf.within(arrived);
        }""",
        key,
    )

    # Swapped before the event, so the element is detached and its new render in its place.
    assert seen == {"detached": True, "replacedInPlace": True, "shown": "1"}


@pytest.mark.parametrize(
    ("kind", "status"),
    [("403", 403), ("404", 404), ("500", 500), ("network error", 0), ("htmx:abort", 0)],
)
def test_after_request_arrives_for_errors_and_aborts(probes: Probes, kind: str, status: int) -> None:
    key = probes.new(
        statuses=[int(kind)] if kind.isdigit() else [],
        delays=[2000] if kind == "htmx:abort" else [],
    )
    if kind == "network error":
        probes.page.route(f"**/_live/f/testapp.probe/{key}/", lambda route: route.abort())
    probes.open(probes.path(f=[key]))

    statuses = probes.page.evaluate(
        """async ([key, kind]) => {
          const el = lf.W(key); const statuses = [];
          el.addEventListener('htmx:afterRequest', (e) => statuses.push(e.detail.xhr.status));
          htmx.trigger(el, 'lf:refresh');
          if (kind === 'htmx:abort') { await lf.wait(100); htmx.trigger(el, 'htmx:abort'); }
          await lf.until(() => statuses.length > 0);
          await lf.wait(300);
          return statuses;
        }""",
        [key, kind],
    )

    # `detail.successful` is undefined, not false, for a network error or an abort: the status only.
    assert statuses == [status]


def test_after_request_arrives_again_on_the_nearest_attached_ancestor(probes: Probes) -> None:
    nested = probes.new()
    container = probes.new(children=[nested])
    probes.open(probes.path(f=[container]))

    seen = probes.page.evaluate(
        """async ([container, nested]) => {
          const el = lf.W(nested); const xhrs = []; const onDocument = []; const onElement = [];
          const xhr = (x) => { if (!xhrs.includes(x)) xhrs.push(x); return xhrs.indexOf(x); };
          const name = (elt) => elt === el ? 'nested'
            : elt.classList.contains('children') && elt.parentElement === lf.W(container) ? "container's children"
            : elt.outerHTML.slice(0, 60);
          for (const type of ['htmx:beforeRequest', 'htmx:afterRequest']) {
            document.addEventListener(type, (e) => onDocument.push([type, name(e.detail.elt), xhr(e.detail.xhr)]));
          }
          el.addEventListener('htmx:afterRequest', (e) => onElement.push([name(e.detail.elt), xhr(e.detail.xhr)]));
          htmx.trigger(el, 'lf:refresh');
          await lf.until(() => onDocument.length >= 2);
          await lf.wait(300);
          return {onDocument, onElement};
        }""",
        [container, nested],
    )

    # The first `afterRequest` fires on the detached element, which no longer bubbles to
    # `document`; the second on the nearest ancestor still attached, a plain `<div>`.
    assert seen == {
        "onDocument": [["htmx:beforeRequest", "nested", 0], ["htmx:afterRequest", "container's children", 0]],
        "onElement": [["nested", 0]],
    }


def test_consume_stops_a_nested_refresh_at_its_wrapper(probes: Probes) -> None:
    nested = probes.new()
    container = probes.new(children=[nested])
    probes.open(probes.path(f=[container]))

    refreshes = probes.page.evaluate(
        """async (nested) => {
          const done = lf.next(lf.W(nested), 'htmx:afterRequest');
          htmx.trigger(lf.W(nested), 'lf:refresh');
          await lf.within(done); await lf.wait(300);
          return lf.refreshes();
        }""",
        nested,
    )

    assert refreshes == [nested]


# The settle step after a swap.


def test_a_swapped_in_wrapper_issues_a_request_only_once_processed(probes: Probes) -> None:
    # The first refresh swaps; the others get a 403, so the processed element stays.
    key = probes.new(statuses=[200, 403])
    probes.open(probes.path(f=[key]))

    issued = probes.page.evaluate(
        """async (key) => {
          const sent = () => lf.refreshesOf(key).length;
          const el = lf.W(key);
          const swapped = lf.next(el, 'htmx:afterRequest');
          htmx.trigger(el, 'lf:refresh'); await lf.within(swapped);
          const fresh = lf.W(key);
          let before = sent(); htmx.trigger(fresh, 'lf:refresh'); const unprocessed = sent() - before;
          htmx.process(fresh);
          const ended = lf.next(fresh, 'htmx:afterRequest');
          before = sent(); htmx.trigger(fresh, 'lf:refresh'); const processed = sent() - before;
          await lf.within(ended); await lf.settled();
          before = sent(); htmx.trigger(fresh, 'lf:refresh'); await lf.wait(300);
          const afterSettle = sent() - before;
          return {fresh: fresh !== el, unprocessed, processed, afterSettle, stayed: lf.W(key) === fresh};
        }""",
        key,
    )

    assert issued == {"fresh": True, "unprocessed": 0, "processed": 1, "afterSettle": 1, "stayed": True}


@pytest.mark.parametrize("early", [True, False], ids=["processed before it settled", "control: page load"])
def test_the_settle_step_forgets_the_request_in_flight(probes: Probes, early: bool) -> None:  # noqa: FBT001
    key = probes.new(delays=[0, 1500, 0] if early else [1500, 0])
    probes.open(probes.path(f=[key]))

    seen = probes.page.evaluate(
        """async ([key, early]) => {
          let el = lf.W(key);
          if (early) {
            const swapped = lf.next(el, 'htmx:afterRequest');
            htmx.trigger(el, 'lf:refresh'); await lf.within(swapped);
            el = lf.W(key); htmx.process(el);
          }
          htmx.trigger(el, 'lf:refresh');
          const first = lf.refreshesOf(key).at(-1);
          await lf.settled();
          htmx.trigger(el, 'htmx:abort'); await lf.wait(50);
          const before = lf.refreshesOf(key).length;
          htmx.trigger(el, 'lf:refresh');
          const second = lf.refreshesOf(key).length - before;
          await lf.until(() => first.ended !== null);
          return {first: first.ended, second};
        }""",
        [key, early],
    )

    # Forgotten, the request is neither aborted by `htmx:abort` nor replaced by the second.
    assert seen == ({"first": "load", "second": 1} if early else {"first": "abort", "second": 1})


@pytest.mark.parametrize("process", [True, False], ids=["container processed", "control"])
def test_processing_a_fragment_forgets_a_nested_request_in_flight(probes: Probes, process: bool) -> None:  # noqa: FBT001
    nested = probes.new(delays=[1500, 0])
    container = probes.new(children=[nested])
    probes.open(probes.path(f=[container]))

    seen = probes.page.evaluate(
        """async ([container, nested, process]) => {
          const el = lf.W(nested);
          htmx.trigger(el, 'lf:refresh');
          const first = lf.refreshesOf(nested)[0];
          await lf.wait(50);
          if (process) htmx.process(lf.W(container));
          htmx.trigger(el, 'htmx:abort'); await lf.wait(50);
          const before = lf.refreshesOf(nested).length;
          htmx.trigger(el, 'lf:refresh');
          const second = lf.refreshesOf(nested).length - before;
          await lf.until(() => first.ended !== null);
          return {first: first.ended, second};
        }""",
        [container, nested, process],
    )

    assert seen == ({"first": "load", "second": 1} if process else {"first": "abort", "second": 1})


# Removing a fragment.


@pytest.mark.parametrize("config", ["", VIEW_TRANSITIONS], ids=["default", "view transitions"])
def test_a_delete_swap_cleans_up_and_removes_before_returning(probes: Probes, config: str) -> None:
    deleted = probes.new(children=[probes.new()], button="")
    removed = probes.new(button="")
    probes.open(probes.path(f=[deleted, removed]))
    probes.page.evaluate(config)

    seen = probes.page.evaluate(
        """async ([deleted, removed]) => {
          const cleaned = []; let el = lf.W(deleted);
          document.addEventListener('htmx:beforeCleanupElement', (e) => cleaned.push([e.target, el.isConnected]));
          const inside = [el, ...el.querySelectorAll('*')];
          htmx.swap(el, '', {swapStyle: 'delete', transition: false});
          const swap = {
            connected: el.isConnected,
            cleaned: cleaned.map(([target]) => inside.indexOf(target)).sort((a, b) => a - b),
            whileConnected: cleaned.every(([, connected]) => connected),
            elements: inside.length,
          };
          cleaned.length = 0; el = lf.W(removed);
          // An event on a detached element no longer reaches `document`, but reaches the element.
          el.addEventListener('htmx:beforeCleanupElement', (e) => cleaned.push([e.target, el.isConnected]));
          htmx.remove(el);
          const remove = {connected: el.isConnected};
          await lf.wait(100);
          remove.cleaned = cleaned.length;
          return {swap, remove};
        }""",
        [deleted, removed],
    )

    elements = seen["swap"].pop("elements")
    # The wrapper, its button, its count, its children's `<div>`, and the nested wrapper's two.
    assert elements > 5  # noqa: PLR2004
    assert seen == {
        "swap": {"connected": False, "cleaned": list(range(elements)), "whileConnected": True},
        "remove": {"connected": False, "cleaned": 0},
    }


# A refresh by hand.


@pytest.mark.parametrize("listener", ["none", "stops it", "lets it through"])
@pytest.mark.parametrize("target", ["wrapper", "inside", "HX-Trigger header"])
def test_an_lf_refresh_by_hand(probes: Probes, target: str, listener: str) -> None:
    key = probes.new(button="trigger=lf:refresh")
    probes.open(probes.path(f=[key]))

    seen = probes.page.evaluate(
        """async ([key, target, listener]) => {
          const el = lf.W(key); const captured = [];
          if (listener !== 'none') {
            document.addEventListener('lf:refresh', (e) => {
              captured.push(e.target === el ? 'wrapper' : el.contains(e.target) ? 'inside' : 'elsewhere');
              if (listener === 'stops it') e.stopPropagation();
            }, true);
          }
          if (target === 'wrapper') htmx.trigger(el, 'lf:refresh');
          if (target === 'inside') htmx.trigger(el.querySelector('.n'), 'lf:refresh');
          if (target === 'HX-Trigger header') {
            el.querySelector('.probe-button').click();
            await lf.until(() => lf.posts().length === 1 && lf.posts()[0].ended !== null);
          }
          await lf.wait(300);
          return {refreshes: lf.refreshes(), captured};
        }""",
        [key, target, listener],
    )

    assert seen == {
        "refreshes": [] if listener == "stops it" else [key],
        "captured": [] if listener == "none" else ["wrapper" if target == "wrapper" else "inside"],
    }


# `htmx:beforeSwap`, `isError` and the response's headers.


@pytest.mark.parametrize("status", [200, 403, 500])
@pytest.mark.parametrize(
    "config",
    ["", "htmx.config.responseHandling = [{code: '204', swap: false}, {code: '...', swap: true}];"],
    ids=["default", "responseHandling swaps every status"],
)
def test_before_swap_fires_on_the_element_for_every_response(probes: Probes, config: str, status: int) -> None:
    key = probes.new(statuses=[status])
    probes.open(probes.path(f=[key]))
    probes.page.evaluate(config)

    seen = probes.page.evaluate(
        """async (key) => {
          const el = lf.W(key); const seen = {beforeSwap: []};
          el.addEventListener('htmx:beforeSwap', (e) => {
            seen.beforeSwap.push({onElement: e.target === el, shouldSwap: e.detail.shouldSwap});
            e.detail.shouldSwap = false;
          });
          const ended = lf.next(el, 'htmx:afterRequest');
          htmx.trigger(el, 'lf:refresh');
          seen.afterRequest = (await lf.within(ended)).xhr.status;
          seen.kept = lf.W(key) === el && el.isConnected && el.querySelector('.n').textContent === '0';
          return seen;
        }""",
        key,
    )

    swaps = status == 200 or bool(config)  # noqa: PLR2004
    assert seen == {"beforeSwap": [{"onElement": True, "shouldSwap": swaps}], "afterRequest": status, "kept": True}


def test_a_nested_requests_before_swap_reaches_the_wrapper(probes: Probes) -> None:
    key = probes.new(button="")
    probes.open(probes.path(f=[key]))

    seen = probes.page.evaluate(
        """async (key) => {
          const el = lf.W(key); const button = el.querySelector('.probe-button');
          let sent = null; const reached = [];
          button.addEventListener('htmx:beforeRequest', (e) => { sent = e.detail.xhr; });
          el.addEventListener('htmx:beforeSwap', (e) => {
            reached.push({fromButton: e.target === button, sameXhr: e.detail.xhr === sent});
          });
          const ended = lf.next(button, 'htmx:afterRequest');
          button.click(); await lf.within(ended);
          return reached;
        }""",
        key,
    )

    assert seen == [{"fromButton": True, "sameXhr": True}]


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("is_error", [False, None], ids=["isError false", "control: left as htmx set it"])
def test_is_error_false_keeps_htmx_quiet(probes: Probes, is_error: bool | None, status: int) -> None:  # noqa: FBT001
    key = probes.new(statuses=[status])
    printed: list[str] = []

    def keep(message: ConsoleMessage) -> None:
        if not message.text.startswith(RESOURCE_ERROR):
            printed.append(f"{message.type}: {message.text}")

    probes.page.on("console", keep)
    probes.open(probes.path(f=[key]))

    seen = probes.page.evaluate(
        """async ([key, set]) => {
          const el = lf.W(key); const seen = {responseError: 0, error: 0};
          document.addEventListener('htmx:responseError', () => seen.responseError++);
          document.addEventListener('htmx:error', () => seen.error++);
          el.addEventListener('htmx:beforeSwap', (e) => {
            e.detail.shouldSwap = false;
            if (set) e.detail.isError = false;
          });
          const ended = lf.next(el, 'htmx:afterRequest');
          htmx.trigger(el, 'lf:refresh');
          const detail = await lf.within(ended);
          await lf.wait(200);
          return {...seen, successful: detail.successful};
        }""",
        [key, is_error is False],
    )

    if is_error is False:
        assert (seen, printed) == ({"responseError": 0, "error": 0, "successful": True}, [])
    else:
        assert seen == {"responseError": 1, "error": 1, "successful": False}
        assert [line for line in printed if line.startswith("error:") and f"Error Code {status}" in line]


@pytest.mark.parametrize("status", [200, 403, 404])
def test_the_response_headers_are_read_from_the_xhr(probes: Probes, status: int) -> None:
    key = probes.new(statuses=[status])
    probes.open(probes.path(f=[key]))

    seen = probes.page.evaluate(
        """async (key) => {
          const el = lf.W(key); const seen = {};
          el.addEventListener('htmx:beforeSwap', (e) => {
            seen.beforeSwap = e.detail.xhr.getResponseHeader('LF-Response');
          });
          const ended = lf.next(el, 'htmx:afterRequest');
          htmx.trigger(el, 'lf:refresh');
          seen.afterRequest = (await lf.within(ended)).xhr.getResponseHeader('LF-Response');
          return seen;
        }""",
        key,
    )

    assert seen == {"beforeSwap": "1", "afterRequest": "1"}


# Any htmx request, and history.


RECORD_ON_DOCUMENT = """([key, gone]) => {
  window.recorded = []; const xhrs = [];
  const xhr = (x) => { if (!xhrs.includes(x)) xhrs.push(x); return xhrs.indexOf(x); };
  for (const type of ['htmx:beforeRequest', 'htmx:beforeSwap', 'htmx:afterSwap']) {
    document.addEventListener(type, (e) => {
      const found = lf.W(key);
      recorded.push([type, xhr(e.detail.xhr), found !== null && found !== gone]);
    });
  }
}"""


@pytest.mark.parametrize("request_kind", ["refresh", "boosted navigation"])
def test_any_requests_events_reach_document_with_one_xhr(probes: Probes, request_kind: str) -> None:
    key = probes.new()
    if request_kind == "refresh":
        probes.open(probes.path(f=[key]))
        # Found once swapped means a new element: the one the page loaded is the old.
        probes.page.evaluate("(key) => { window.old = lf.W(key); }", key)
    else:
        start = probes.new()
        probes.open(probes.path(f=[start], body="boost", link=probes.path(f=[key], body="boost")))
        probes.page.evaluate("() => { window.old = null; }")
    probes.page.evaluate(f"(key) => ({RECORD_ON_DOCUMENT})([key, window.old])", key)

    if request_kind == "refresh":
        probes.page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", key)
    else:
        probes.page.click("#link")
    probes.page.wait_for_function("() => recorded.some(([type]) => type === 'htmx:afterSwap')")

    assert probes.page.evaluate("recorded") == [
        ["htmx:beforeRequest", 0, False],
        ["htmx:beforeSwap", 0, False],
        ["htmx:afterSwap", 0, True],
    ]


@pytest.mark.parametrize("view_transitions", [False, True], ids=["", "view transitions"])
@pytest.mark.parametrize("source", ["cache", "server"])
def test_history_restore_reaches_document(probes: Probes, source: str, view_transitions: bool) -> None:  # noqa: FBT001
    key = probes.new()
    probes.open(probes.path(f=[key], body="boost", link=probes.path(f=[probes.new()], body="boost")))
    config = (VIEW_TRANSITIONS if view_transitions else "") + (
        "htmx.config.historyCacheSize = 0;" if source == "server" else ""
    )
    rendered = probes.page.evaluate(
        """([key, config]) => {
          eval(config);
          window.restored = [];
          document.addEventListener('htmx:historyRestore', () => restored.push(lf.W(key)?.dataset.lfAt ?? null));
          return lf.W(key).dataset.lfAt;
        }""",
        [key, config],
    )
    probes.page.click("#link")
    probes.page.wait_for_function("(key) => lf.W(key) === null", arg=key)

    if source == "server":
        with probes.page.expect_response(
            lambda r: r.request.headers.get("hx-history-restore-request") == "true"
        ) as got:
            probes.page.go_back()
        match = re.search(rf'data-lf-key="{key}" data-lf-at="(\d+)"', got.value.text())
        assert match is not None
        rendered = match[1]
    else:
        probes.page.go_back()
    probes.page.wait_for_function("(key) => restored.length > 0 && lf.W(key) !== null", arg=key)

    late = (
        view_transitions
        and probes.htmx_version() >= LATE_RESTORE_FROM
        and probes.page.evaluate("'startViewTransition' in document")
    )
    restored = probes.page.evaluate("(key) => ({atEvent: restored, now: lf.W(key).dataset.lfAt})", key)
    assert restored == {"atEvent": [None] if late else [rendered], "now": rendered}


@pytest.mark.parametrize("source", ["cache", "server"])
def test_a_late_restore_announces_its_swap(probes: Probes, source: str) -> None:
    key = probes.new()
    probes.open(probes.path(f=[key], body="boost", link=probes.path(f=[probes.new()], body="boost")))
    if probes.htmx_version() < LATE_RESTORE_FROM or not probes.page.evaluate("'startViewTransition' in document"):
        pytest.skip("the swap has run when the event fires")
    probes.page.evaluate(VIEW_TRANSITIONS + ("htmx.config.historyCacheSize = 0;" if source == "server" else ""))
    probes.page.click("#link")
    probes.page.wait_for_function("(key) => lf.W(key) === null", arg=key)
    probes.page.evaluate(
        """(key) => {
          window.recorded = [];
          for (const type of ['htmx:beforeTransition', 'htmx:historyRestore', 'htmx:afterSwap']) {
            document.addEventListener(type, (event) => recorded.push(
              [type, event.target === document.body, Boolean(event.detail.xhr), lf.W(key) !== null]), true);
          }
        }""",
        key,
    )
    probes.page.go_back()
    probes.page.wait_for_function("() => recorded.some(([type]) => type === 'htmx:afterSwap')")

    # Whether it fires on the history element, whether it has a request, whether the content is in.
    # The event itself carries the request of a restore from the server.
    types = [[type_, on_body, shown] for type_, on_body, _, shown in probes.page.evaluate("recorded")]
    assert types == [
        ["htmx:beforeTransition", True, False],
        ["htmx:historyRestore", True, False],
        ["htmx:afterSwap", True, True],
    ]
    swaps = [has_xhr for type_, _, has_xhr, _ in probes.page.evaluate("recorded") if type_ != "htmx:historyRestore"]
    assert swaps == [False, False]


# Where a refresh swaps, and what keeps working after it.


def test_a_refresh_ignores_what_body_sets(probes: Probes) -> None:
    # The button's request is in flight when the refresh is sent, and ends after its swap.
    key = probes.new(button="delay=600")
    dialogs: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        dialogs.append(dialog.message)
        dialog.dismiss()

    probes.page.on("dialog", dismiss)
    probes.open(probes.path(f=[key], body="inherit"))

    seen = probes.page.evaluate(
        """async (key) => {
          const history0 = history.length; const url0 = location.href;
          const el = lf.W(key); const button = el.querySelector('.probe-button');
          const posted = lf.next(button, 'htmx:afterRequest');
          button.click(); await lf.wait(100);
          const refreshed = lf.next(el, 'htmx:afterRequest');
          htmx.trigger(el, 'lf:refresh');
          await lf.within(refreshed); await lf.within(posted);
          // htmx's own `onload` runs before the probe's `load` listener, and settles the button later.
          await lf.until(() => lf.posts()[0].ended !== null); await lf.settled();
          const now = lf.W(key);
          return {
            replacedInPlace: now !== el && now.parentElement.id === 'root',
            shown: now.querySelector('.n').textContent,
            main: document.getElementById('main').innerHTML,
            moreHistory: history.length - history0,
            sameUrl: location.href === url0,
            button: button.innerHTML,
            post: lf.posts().map((request) => request.ended),
          };
        }""",
        key,
    )

    assert (seen, dialogs) == (
        {
            "replacedInPlace": True,
            "shown": "1",
            "main": "main",
            "moreHistory": 0,
            "sameUrl": True,
            "button": "<b>posted</b>",
            "post": ["load"],
        },
        [],
    )


@pytest.mark.parametrize("where", ["row", "item"])
def test_a_row_or_item_wrapper_is_swapped_in_place(probes: Probes, where: str) -> None:
    key = probes.new()
    probes.open(probes.path(row=[key]) if where == "row" else probes.path(item=[key]))

    seen = probes.page.evaluate(
        """async (key) => {
          for (let i = 0; i < 2; i++) {
            const ended = lf.next(lf.W(key), 'htmx:afterRequest');
            htmx.trigger(lf.W(key), 'lf:refresh');
            await lf.within(ended); await lf.settled();
          }
          const el = lf.W(key); const siblings = [...el.parentElement.children];
          return {
            tag: el.tagName, parent: el.parentElement.id, at: siblings.indexOf(el),
            around: [siblings[0].textContent, siblings.at(-1).textContent], shown: el.querySelector('.n').textContent,
          };
        }""",
        key,
    )

    assert seen == {
        "tag": {"row": "TR", "item": "LI"}[where],
        "parent": {"row": "rows", "item": "items"}[where],
        "at": 1,
        "around": ["before", "after"],
        "shown": "2",
    }


def test_nested_fragments_survive_a_container_swap(probes: Probes) -> None:
    nested = probes.new()
    container = probes.new(children=[nested])
    probes.open(probes.path(f=[container]))

    seen = probes.page.evaluate(
        """async ([container, nested]) => {
          const before = lf.W(nested);
          const swapped = lf.next(lf.W(container), 'htmx:afterRequest');
          htmx.trigger(lf.W(container), 'lf:refresh'); await lf.within(swapped); await lf.settled();
          const survived = lf.W(nested);
          const refreshed = lf.next(survived, 'htmx:afterRequest');
          htmx.trigger(survived, 'lf:refresh'); await lf.within(refreshed);
          const now = lf.W(nested);
          return {
            newElement: survived !== null && survived !== before,
            refreshes: lf.refreshes(),
            inContainer: lf.W(container).contains(now),
            shown: now.querySelector('.n').textContent,
          };
        }""",
        [container, nested],
    )

    assert seen == {"newElement": True, "refreshes": [container, nested], "inContainer": True, "shown": "1"}


def test_hx_inside_a_swapped_fragment_keeps_working(probes: Probes) -> None:
    key = probes.new(button="")
    probes.open(probes.path(f=[key]))

    seen = probes.page.evaluate(
        """async (key) => {
          const swapped = lf.next(lf.W(key), 'htmx:afterRequest');
          htmx.trigger(lf.W(key), 'lf:refresh'); await lf.within(swapped); await lf.settled();
          const button = lf.W(key).querySelector('.probe-button');
          const posted = lf.next(button, 'htmx:afterRequest');
          button.click(); await lf.within(posted); await lf.settled();
          return {button: button.innerHTML, posts: lf.posts().length, connected: button.isConnected};
        }""",
        key,
    )

    assert seen == {"button": "<b>posted</b>", "posts": 1, "connected": True}
