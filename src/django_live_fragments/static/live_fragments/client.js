// The client of django-htmx-live-fragments, loaded by {% live_fragments_js %}: one stream per
// page, whose events refresh the page's fragments through htmx. See docs/spec/client.md.
(() => {
  "use strict";

  const PREFIX = "django-live-fragments:";
  // The stream URL's limit, in encoded bytes (docs/spec/settings.md#module-constants).
  const URL_BUDGET = 6000;
  const WRAPPER = "[data-lf-fragment]";
  const config = document.currentScript.dataset;

  const random = (low, high) => low + Math.random() * (high - low);
  const bytes = (text) => new TextEncoder().encode(text).length;

  const refOf = (el) =>
    el.hasAttribute("data-lf-key") ? `${el.dataset.lfFragment}:${el.dataset.lfKey}` : el.dataset.lfFragment;
  // The wrappers a refresh may reach, in DOM order: one marked `data-lf-gone` is out of reach.
  const wrappers = () => [...document.querySelectorAll(WRAPPER)].filter((el) => !el.hasAttribute("data-lf-gone"));
  const refsOf = (els) => [...new Set(els.map(refOf))];
  const elementsFor = (ref) => wrappers().filter((el) => refOf(el) === ref);

  // The stream URL for the first refs that fit URL_BUDGET, in order, and the refs left out.
  function streamUrl(refs, since) {
    const fields = refs.map((ref) => new URLSearchParams([["f", ref]]).toString());
    const url = (count) => {
      const query = new URLSearchParams();
      if (since !== null) query.set("since", String(since));
      if (count < refs.length) query.set("dropped", String(refs.length - count));
      return `${config.lfStreamUrl}?${[...fields.slice(0, count), query.toString()].filter(Boolean).join("&")}`;
    };
    let count = 0;
    while (count < refs.length && bytes(url(count + 1)) <= URL_BUDGET) count += 1;
    return { url: url(count), kept: refs.slice(0, count), left: refs.slice(count) };
  }

  // The oldest moment the page can't vouch for: the smallest `data-lf-at` on the page.
  function firstSince(els) {
    const since = Math.min(...els.map((el) => Number(el.dataset.lfAt)).filter(Number.isFinite));
    return Number.isFinite(since) ? since : null;
  }

  // A refresh's longest wait, after which it counts as failed and its request is aborted.
  const REFRESH_TIMEOUT = 30_000;
  // A failed ref's first retry comes after a random 3 to 6 s, doubled per consecutive failure up to 60 s.
  const RETRY_FIRST = [3000, 6000];
  const RETRY_CAP = 60_000;

  // One refresh in flight and one pending per ref, keyed by the ref string, which survives
  // the swap; the element doesn't. htmx's own queue would drop the trailing refresh.
  const inFlight = new Set();
  const dirty = new Set();
  // The wrapper the client is triggering `lf:refresh` on: dispatch is synchronous.
  let dispatching = null;

  async function refreshRef(ref) {
    if (inFlight.has(ref)) {
      dirty.add(ref);
      return;
    }
    inFlight.add(ref);
    try {
      await Promise.all(elementsFor(ref).map(refreshElement));
    } finally {
      inFlight.delete(ref);
      // The swap is synchronous, so this finds the new elements.
      if (dirty.delete(ref)) refreshRef(ref);
    }
  }

  // Only the refresh view's own responses carry its mark; any other status is a failure.
  const marked = (xhr) => xhr !== null && xhr.getResponseHeader("LF-Response") === "1";
  const isGone = (xhr) => marked(xhr) && (xhr.status === 403 || xhr.status === 404);

  // Resolves when the element's own request ends, or after REFRESH_TIMEOUT. The listeners are
  // on the element: one detached before its response arrives gets `htmx:afterRequest` only
  // there. The request is known by its `xhr`, since the events of a request made inside the
  // wrapper bubble to it, and an ancestor gets a second `htmx:afterRequest` for it.
  function refreshElement(el) {
    const ref = refOf(el);
    return new Promise((done) => {
      let xhr = null;
      const onBefore = (event) => {
        if (event.detail.elt === el) xhr = event.detail.xhr;
      };
      // Only a marked 200 is swapped, whatever `htmx.config.responseHandling` says.
      const onSwap = (event) => {
        if (xhr === null || event.detail.xhr !== xhr) return;
        if (!(marked(xhr) && xhr.status === 200)) event.detail.shouldSwap = false;
        // Gone is an answer, not an error: htmx neither fires its error events nor logs it.
        if (isGone(xhr)) event.detail.isError = false;
      };
      const onAfter = (event) => {
        if (event.detail.xhr === xhr) finish(xhr);
      };
      const finish = (result) => {
        el.removeEventListener("htmx:beforeRequest", onBefore);
        el.removeEventListener("htmx:beforeSwap", onSwap);
        el.removeEventListener("htmx:afterRequest", onAfter);
        clearTimeout(timer);
        onResult(el, ref, result);
        done();
      };
      // htmx brings no `htmx:afterRequest` for a request an app cancelled, and can no longer
      // abort one it forgot when the element settled: the timer ends the wait itself, as a failure.
      const timer = setTimeout(() => {
        finish(null);
        if (xhr) xhr.abort();
      }, REFRESH_TIMEOUT);
      el.addEventListener("htmx:beforeRequest", onBefore);
      el.addEventListener("htmx:beforeSwap", onSwap);
      el.addEventListener("htmx:afterRequest", onAfter);
      // A swapped-in wrapper has no trigger listener until its swap settles.
      htmx.process(el);
      dispatching = el;
      try {
        htmx.trigger(el, "lf:refresh");
      } finally {
        dispatching = null;
      }
    });
  }

  // Consecutive failures and the pending retry, per ref.
  const failures = new Map();
  const retries = new Map();

  // A ref has succeeded, or been found gone, once no wrapper of it within reach is still stale:
  // a ref on the page twice may have failed on its other wrapper.
  function settled(ref) {
    if (elementsFor(ref).some((el) => el.hasAttribute("data-lf-stale"))) return;
    failures.delete(ref);
    clearTimeout(retries.get(ref));
    retries.delete(ref);
  }

  // `xhr` is null for a refresh that ended at REFRESH_TIMEOUT. See docs/spec/client.md#results.
  function onResult(el, ref, xhr) {
    if (marked(xhr) && xhr.status === 200) {
      // htmx has swapped the new wrapper in, without the old one's marks.
      settled(ref);
    } else if (isGone(xhr)) {
      const gone = new CustomEvent("lf:gone", { bubbles: true, cancelable: true, detail: { ref, status: xhr.status } });
      // A `delete` swap runs htmx's cleanup, as `htmx.remove()` doesn't; `transition: false`
      // keeps a view transition from holding the removal back.
      if (el.dispatchEvent(gone)) htmx.swap(el, "", { swapStyle: "delete", transition: false });
      else el.setAttribute("data-lf-gone", "");
      // Deleted or marked gone, the element is out of reach now.
      settled(ref);
    } else {
      el.setAttribute("data-lf-stale", "");
      if (retries.has(ref)) return;
      const count = failures.get(ref) ?? 0;
      failures.set(ref, count + 1);
      const delay = Math.min(random(...RETRY_FIRST) * 2 ** count, RETRY_CAP);
      // A retry is an ordinary refresh, of the ref's elements on the page then: none, once they left.
      retries.set(
        ref,
        setTimeout(() => {
          retries.delete(ref);
          refreshRef(ref);
        }, delay),
      );
    }
  }

  // By hand: every `lf:refresh` on a wrapper or inside one, but the client's own, is stopped
  // before htmx sees it and runs as a refresh of the nearest wrapper's ref.
  document.addEventListener(
    "lf:refresh",
    (event) => {
      const wrapper = event.target instanceof Element ? event.target.closest(WRAPPER) : null;
      if (wrapper === null || event.target === dispatching) return;
      event.stopPropagation();
      refreshRef(refOf(wrapper));
    },
    true,
  );

  // A swap in flight (docs/spec/client.md#refreshing). Moments are the browser's, counted
  // in one sequence, so "after the request was sent" compares no clock and has no ties.
  let moment = 0;
  // Per ref, the moment its last `refresh` event arrived; `refresh-all` counts for every ref.
  const heard = new Map();
  let heardAll = 0;
  // Per htmx request, the moment it was sent, and the wrappers on the page before its swap.
  const sentAt = new WeakMap();
  const before = new WeakMap();
  // The id of the last event received, a server time.
  let lastId = null;

  // Capture phase: an app listener that stops these events can't hide a request from the client.
  document.addEventListener("htmx:beforeRequest", (event) => sentAt.set(event.detail.xhr, ++moment), true);
  document.addEventListener(
    "htmx:beforeSwap",
    (event) => {
      if (sentAt.has(event.detail.xhr)) before.set(event.detail.xhr, new Set(wrappers()));
    },
    true,
  );
  // htmx fires `htmx:afterSwap` once per element it swapped in, all after the whole swap: the first acts.
  document.addEventListener(
    "htmx:afterSwap",
    (event) => {
      const xhr = event.detail.xhr;
      const old = before.get(xhr);
      if (old === undefined) return;
      before.delete(xhr);
      const sent = sentAt.get(xhr);
      // The refresh view's render always follows its request (`never_cache`); any other may be a cache's.
      const cached = !marked(xhr);
      const again = new Set();
      for (const el of wrappers()) {
        if (old.has(el)) continue;
        const ref = refOf(el);
        if (Math.max(heard.get(ref) ?? 0, heardAll) > sent) again.add(ref);
        else if (cached && lastId !== null && Number(el.dataset.lfAt) < lastId) again.add(ref);
      }
      for (const ref of again) refreshRef(ref);
    },
    true,
  );

  let stream = null;

  function open() {
    // One EventSource per page: opening does nothing while one is open or opening.
    if (stream !== null && stream.readyState !== EventSource.CLOSED) return;
    const els = wrappers();
    const { url, kept, left } = streamUrl(refsOf(els), firstSince(els));
    if (left.length) {
      console.error(
        `${PREFIX} ${left.length} refs left out of the stream URL, which would pass its budget of ` +
          `${URL_BUDGET} bytes; they render but won't refresh: ${left.join(" ")}`,
      );
    }
    if (!kept.length) return;
    stream = new EventSource(url);
    for (const type of ["heartbeat", "refresh", "refresh-all", "rotate"]) {
      stream.addEventListener(type, (event) => {
        lastId = Number(event.lastEventId);
      });
    }
    stream.addEventListener("refresh", (event) => {
      const at = ++moment;
      for (const ref of JSON.parse(event.data)) {
        heard.set(ref, at);
        setTimeout(() => refreshRef(ref), random(0, 250));
      }
    });
    // Every ref on the page, those the stream doesn't subscribe included, spread over 5 s.
    stream.addEventListener("refresh-all", () => {
      heardAll = ++moment;
      for (const ref of refsOf(wrappers())) setTimeout(() => refreshRef(ref), random(0, 5000));
    });
    stream.addEventListener("warning", (event) => {
      const dropped = JSON.parse(event.data).dropped_refs;
      if (dropped) {
        console.error(
          `${PREFIX} the stream dropped ${dropped} refs over its cap of refs per connection; ` +
            "they render but won't refresh",
        );
      }
    });
  }

  let started = false;

  function start() {
    if (started) return;
    started = true;
    if (!window.htmx) {
      console.error(`${PREFIX} the client needs htmx (2.0.4 or later), and window.htmx is missing`);
      return;
    }
    open();
  }

  // A deferred script whose tag comes before htmx's runs first, with readyState already
  // "interactive": only "complete" says DOMContentLoaded has passed, and so htmx has run.
  if (document.readyState === "complete") {
    start();
  } else {
    document.addEventListener("DOMContentLoaded", start);
    window.addEventListener("load", start);
  }
})();
