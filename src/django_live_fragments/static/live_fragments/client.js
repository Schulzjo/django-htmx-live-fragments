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

  // Resolves when the element's own request ends, or after REFRESH_TIMEOUT. The listeners are
  // on the element: one detached before its response arrives gets `htmx:afterRequest` only
  // there. The request is known by its `xhr`, since an ancestor gets a second
  // `htmx:afterRequest` for a request made inside it.
  function refreshElement(el) {
    return new Promise((done) => {
      let xhr = null;
      const onBefore = (event) => {
        if (event.detail.elt === el) xhr = event.detail.xhr;
      };
      const onAfter = (event) => {
        if (event.detail.xhr === xhr) finish();
      };
      const finish = () => {
        el.removeEventListener("htmx:beforeRequest", onBefore);
        el.removeEventListener("htmx:afterRequest", onAfter);
        clearTimeout(timer);
        done();
      };
      // htmx brings no `htmx:afterRequest` for a request an app cancelled, and can no longer
      // abort one it forgot when the element settled: the timer ends the wait itself.
      const timer = setTimeout(() => {
        finish();
        if (xhr) xhr.abort();
      }, REFRESH_TIMEOUT);
      el.addEventListener("htmx:beforeRequest", onBefore);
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
    stream.addEventListener("refresh", (event) => {
      for (const ref of JSON.parse(event.data)) setTimeout(() => refreshRef(ref), random(0, 250));
    });
    // Every ref on the page, those the stream doesn't subscribe included, spread over 5 s.
    stream.addEventListener("refresh-all", () => {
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
