"""The widgets and forms recipes in a browser: a chart drawn by app JavaScript, and a form's
input, inside a live fragment, across the client's refreshes and its gone path.

The test project holds the recipe as recipes.md writes it: `SalesChart` in option A
(`testapp.sales_a`) and option B (`testapp.sales_b`), keyed by a report so that tests share
no chart, the lifecycle script (`static/testapp/charts.js`) and echarts. A chart's data
changes through the server (`POST /sales/<report>/`), and its fragment is gone when the
user loses the permission its `allowed()` asks for. Every page is audited when the test ends
(`tests/browser/probes.py`): one stream open, never two refreshes of one ref in flight.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page

WIDGETS = "recipes.md#client-side-widgets"
FORMS = "recipes.md#forms-and-in-progress-input"
# The refreshes the widgets row names for option A.
OPTION_A_REFRESHES = 20

# Every chart echarts creates on the page, from before htmx's first `htmx:load` on: a
# `DOMContentLoaded` listener added now runs after the deferred scripts and before htmx's own.
COUNT_CHARTS = """
window.lfCharts = [];
document.addEventListener('DOMContentLoaded', () => {
  const init = echarts.init;
  echarts.init = function (...args) {
    const chart = init.apply(this, args);
    if (!lfCharts.includes(chart)) lfCharts.push(chart);
    return chart;
  };
});
"""
# What the page shows of a chart: its element, its instance, the zoom and the data drawn.
CHART_STATE = """(id) => {
  const el = document.getElementById(id);
  const chart = el && echarts.getInstanceByDom(el);
  const option = chart?.getOption();
  return {
    sameElement: el === window.lfKept.el,
    sameInstance: chart === window.lfKept.chart,
    keptDisposed: !!window.lfKept.chart.isDisposed(),
    zoom: option ? [option.dataZoom[0].start, option.dataZoom[0].end] : null,
    drawn: option ? option.series[0].data : null,
  };
}"""


def until_caught_up(page: Page, key: str) -> None:
    """Waits until the page's stream is open and its catch-up refresh of `key` has landed.

    Data written within `CATCH_UP_MARGIN` before the page was rendered is refreshed once
    more on connect (stream.md#stream-lifecycle), and every chart's test records sales just before.
    """
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)
    page.wait_for_function(
        "(key) => { const sent = lf.refreshesOf(key); return sent.length > 0 && sent.every((r) => r.ended !== null); }",
        arg=key,
        timeout=HELD_MS,
    )
    page.evaluate("lf.settled()")


@pytest.fixture
def audited() -> Iterator[list[Page]]:
    pages: list[Page] = []
    yield pages
    for page in pages:
        audit(page)


class Charts:
    """A user allowed to see sales, with reports of their own, and pages of their charts."""

    def __init__(self, page: Page, live_url: str) -> None:
        self.page = page
        self.live_url = live_url
        self.probes = Probes(page, live_url)
        page.add_init_script(NO_JITTER)
        page.add_init_script(COUNT_CHARTS)
        self.user = uuid.uuid4().hex
        self.post(f"/users/{self.user}/login/", expect="logged in")
        self.allow(allowed=True)

    def post(self, path: str, *, expect: str, form: dict[str, str | float | bool] | None = None) -> None:
        response = self.page.request.post(self.live_url + path, form=form)
        assert (response.status, response.text()) == (HTTPStatus.OK, expect)

    def allow(self, *, allowed: bool) -> None:
        """Grants or revokes the user's `testapp.view_sale`, which `SalesChart.allowed()` asks for."""
        self.post(f"/users/{self.user}/sales-permission/", form={"allowed": str(int(allowed))}, expect="set")

    def report(self, *totals: int) -> str:
        """A new report, its sales recorded before any page shows it."""
        report = uuid.uuid4().hex
        for total in totals:
            self.sale(report, total)
        return report

    def sale(self, report: str, total: int) -> None:
        """Records a sale through the server, which publishes the report's topic."""
        self.post(f"/sales/{report}/", form={"total": str(total)}, expect="recorded")

    def open(self, option: str, report: str) -> str:
        """Opens a page of the report's chart in `option` once its stream is open and the chart
        is drawn, keeps its element and instance in `window.lfKept`, and answers its `id` (option B's)."""
        self.page.goto(f"{self.live_url}/charts/?{option}={report}")
        until_caught_up(self.page, report)
        self.page.wait_for_function(
            "(key) => lf.W(key)?.querySelector('[data-chart]')?.hasAttribute('_echarts_instance_')",
            arg=report,
            timeout=SCRIPT_MS,
        )
        found: str = self.page.evaluate(
            """(key) => {
              const el = lf.W(key).querySelector('[data-chart]');
              window.lfKept = {el, chart: echarts.getInstanceByDom(el), wrapper: lf.W(key)};
              return el.id;
            }""",
            report,
        )
        return found

    def until_shown(self, report: str, data: list[int]) -> None:
        """Waits until the report's fragment holds `data` as its JSON, and its swap has settled."""
        self.page.wait_for_function(
            """([key, data]) => {
              const json = lf.W(key)?.querySelector('script[type="application/json"]');
              return json && JSON.stringify(JSON.parse(json.textContent).series[0].data) === JSON.stringify(data);
            }""",
            arg=[report, data],
            timeout=HELD_MS,
        )
        self.page.evaluate("lf.settled()")

    def state(self, chart_id: str) -> dict[str, Any]:
        found: dict[str, Any] = self.page.evaluate(CHART_STATE, chart_id)
        return found


@pytest.fixture
def charts(page: Page, live_url: str, audited: list[Page]) -> Charts:
    audited.append(page)
    return Charts(page, live_url)


@pytest.mark.spec(WIDGETS)
@pytest.mark.required("widgets")
def test_option_b_keeps_its_instance_and_zoom_across_three_refreshes(charts: Charts) -> None:
    totals = [3, 1, 4, 1, 5, 9, 2, 6, 5, 3]
    report = charts.report(*totals)
    chart_id = charts.open("b", report)
    charts.page.evaluate("() => lfKept.chart.dispatchAction({type: 'dataZoom', start: 20, end: 60})")
    assert charts.state(chart_id)["zoom"] == [20, 60]

    for total in (5, 8, 9):
        totals.append(total)
        charts.sale(report, total)
        charts.until_shown(report, totals)

        assert charts.state(chart_id) == {
            "sameElement": True,
            "sameInstance": True,
            "keptDisposed": False,
            "zoom": [20, 60],
            "drawn": totals,
        }


@pytest.mark.spec(WIDGETS)
@pytest.mark.required("widgets")
def test_hx_preserve_survives_the_wrappers_swap(charts: Charts) -> None:
    report = charts.report(2, 7)
    chart_id = charts.open("b", report)
    charts.page.evaluate(
        """() => {
          window.lfLoads = [];
          htmx.onLoad((root) => {
            const el = root.querySelector?.('[data-chart]');
            if (!el) return;
            const data = JSON.parse(document.getElementById(el.id + '-data').textContent);
            lfLoads.push({preserved: el === lfKept.el, root: root.dataset.lfKey ?? null, data: data.series[0].data});
          });
        }"""
    )

    charts.sale(report, 1)
    charts.until_shown(report, [2, 7, 1])

    assert charts.page.evaluate(
        """(id) => ({
          newWrapper: lf.W(lfKept.wrapper.dataset.lfKey) !== lfKept.wrapper,
          oldWrapperConnected: lfKept.wrapper.isConnected,
          inNewWrapper: lf.W(lfKept.wrapper.dataset.lfKey).contains(lfKept.el),
          found: document.getElementById(id) === lfKept.el,
        })""",
        chart_id,
    ) == {"newWrapper": True, "oldWrapperConnected": False, "inNewWrapper": True, "found": True}
    # htmx.onLoad ran for the new wrapper, with the preserved element inside and the new JSON.
    assert charts.page.evaluate("window.lfLoads") == [{"preserved": True, "root": report, "data": [2, 7, 1]}]


@pytest.mark.spec(WIDGETS)
def test_two_keyed_charts_keep_their_own_elements_and_data(charts: Charts) -> None:
    # A preserved element's `id` holds the key, so two charts of one fragment don't collide.
    first = charts.report(1, 2)
    second = charts.report(7, 8)
    charts.page.goto(f"{charts.live_url}/charts/?b={first}&b={second}")
    until_caught_up(charts.page, first)
    until_caught_up(charts.page, second)
    charts.page.wait_for_function(
        "(keys) => keys.every((k) => lf.W(k)?.querySelector('[data-chart]')?.hasAttribute('_echarts_instance_'))",
        arg=[first, second],
        timeout=SCRIPT_MS,
    )
    charts.page.evaluate(
        """(keys) => {
          window.lfKeptAll = keys.map((k) => {
            const el = lf.W(k).querySelector('[data-chart]');
            return {el, chart: echarts.getInstanceByDom(el)};
          });
        }""",
        [first, second],
    )

    charts.sale(first, 3)
    charts.until_shown(first, [1, 2, 3])

    assert charts.page.evaluate(
        """(keys) => keys.map((k, i) => {
          const el = lf.W(k).querySelector('[data-chart]');
          const chart = echarts.getInstanceByDom(el);
          return {
            sameElement: el === lfKeptAll[i].el,
            sameInstance: chart === lfKeptAll[i].chart,
            disposed: !!lfKeptAll[i].chart.isDisposed(),
            drawn: chart?.getOption().series[0].data ?? null,
          };
        })""",
        [first, second],
    ) == [
        {"sameElement": True, "sameInstance": True, "disposed": False, "drawn": [1, 2, 3]},
        {"sameElement": True, "sameInstance": True, "disposed": False, "drawn": [7, 8]},
    ]


@pytest.mark.spec(WIDGETS)
@pytest.mark.required("widgets")
def test_option_a_keeps_one_live_instance_over_20_refreshes(charts: Charts) -> None:
    totals = [4]
    report = charts.report(*totals)
    charts.open("a", report)

    for total in range(1, OPTION_A_REFRESHES + 1):
        totals.append(total)
        charts.sale(report, total)
        charts.until_shown(report, totals)
        # The old chart's disposal is deferred a task past its element's cleanup.
        charts.page.wait_for_function(
            "() => lfCharts.filter((chart) => !chart.isDisposed()).length === 1", timeout=HELD_MS
        )

    assert charts.page.evaluate(
        """([key, refreshes]) => {
          const live = lfCharts.filter((chart) => !chart.isDisposed());
          return {
            // A chart for each refresh at least: a swap replaced before it settled draws none.
            created: lfCharts.length >= 1 + refreshes,
            live: live.length,
            onThePage: live.length === 1 && live[0].getDom() === lf.W(key).querySelector('[data-chart]'),
            disposedDetached: lfCharts
              .filter((chart) => !!chart.isDisposed())
              .every((chart) => !chart.getDom()?.isConnected),
            drawn: live[0]?.getOption().series[0].data,
          };
        }""",
        [report, OPTION_A_REFRESHES],
    ) == {"created": True, "live": 1, "onThePage": True, "disposedDetached": True, "drawn": totals}


@pytest.mark.spec(WIDGETS)
@pytest.mark.required("widgets")
@pytest.mark.parametrize("option", ["a", "b"])
def test_a_gone_fragment_disposes_its_chart(charts: Charts, option: str) -> None:
    report = charts.report(6, 2)
    charts.open(option, report)

    charts.allow(allowed=False)
    charts.sale(report, 4)
    charts.page.wait_for_function("(key) => lf.W(key) === null", arg=report, timeout=HELD_MS)
    charts.page.evaluate("lf.settled()")

    assert charts.page.evaluate(
        "() => ({connected: lfKept.el.isConnected, disposed: !!lfKept.chart.isDisposed(), "
        "live: lfCharts.filter((chart) => !chart.isDisposed()).length})"
    ) == {"connected": False, "disposed": True, "live": 0}


@pytest.mark.spec(FORMS)
def test_a_preserved_input_keeps_what_was_typed(page: Page, live_url: str, audited: list[Page]) -> None:
    audited.append(page)
    probes = Probes(page, live_url)
    page.add_init_script(NO_JITTER)
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    pk = str(uuid.uuid4().int % 2**62)
    response = page.request.post(f"{live_url}/notes/", form={"pk": pk, "title": "first"})
    assert (response.status, response.text()) == (HTTPStatus.CREATED, pk)
    probes.open(f"/live/?form={pk}")
    # Creating a note publishes nothing, so no catch-up refresh follows.
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)
    page.fill(f"#note-{pk}-draft", "half-typed")
    page.fill(f"[data-lf-key='{pk}'] .plain", "typed, not preserved")
    page.evaluate("(pk) => { window.lfDraft = document.getElementById(`note-${pk}-draft`); }", pk)

    response = page.request.post(f"{live_url}/notes/{pk}/rename/", form={"title": "renamed"})
    assert (response.status, response.text()) == (HTTPStatus.OK, "renamed")
    page.wait_for_function(
        "(pk) => lf.W(pk)?.querySelector('.title')?.textContent === 'renamed'", arg=pk, timeout=HELD_MS
    )
    page.evaluate("lf.settled()")

    assert page.evaluate(
        """(pk) => ({
          draft: document.getElementById(`note-${pk}-draft`).value,
          sameDraft: document.getElementById(`note-${pk}-draft`) === lfDraft,
          untouched: document.getElementById(`note-${pk}-untouched`).value,
          plain: lf.W(pk).querySelector('.plain').value,
        })""",
        pk,
    ) == {
        # The preserved input keeps what was typed, and the one nobody typed in keeps the
        # title it was rendered with: it never shows the server's change.
        "draft": "half-typed",
        "sameDraft": True,
        "untouched": "first",
        # The refresh replaced the rest of the form, and what was typed into it.
        "plain": "renamed",
    }
