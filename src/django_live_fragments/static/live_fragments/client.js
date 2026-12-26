// The client of django-htmx-live-fragments, loaded by {% live_fragments_js %}: one stream per
// page, whose events refresh the page's fragments through htmx. See docs/spec/client.md.
(() => {
  "use strict";

  const PREFIX = "django-live-fragments:";
  // The stream URL's limit, in encoded bytes (docs/spec/settings.md#module-constants).
  const URL_BUDGET = 6000;
  const WRAPPER = "[data-lf-fragment]";
  // An element in the page named `currentScript` shadows the property: the configuration
  // comes only from a real script element (docs/spec/client.md#subscribing, "start-up").
  const script = document.currentScript;
  if (!(script instanceof HTMLScriptElement)) {
    console.error(`${PREFIX} document.currentScript isn't the client's script element (an element named currentScript shadows it), so the client does nothing`);
    return;
  }
  // A second run in one document, the tag twice or in a boosted `<body>`, does nothing: the
  // marker is set before the first listener, on `window`, where no element can clobber it.
  const RUNNING = Symbol.for("django-live-fragments");
  if (window[RUNNING]) {
    console.error(`${PREFIX} the client script ran a second time in this document, so this run does nothing`);
    return;
  }
  window[RUNNING] = true;
  const config = script.dataset;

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
    // The URL's length for count + 1 refs, summed rather than encoded: a field is ASCII, and
    // the fragment set is read up to 20 times a second on a busy page.
    const head = bytes(`${config.lfStreamUrl}?`);
    const tail = (n) => {
      const query = new URLSearchParams();
      if (since !== null) query.set("since", String(since));
      if (n < refs.length) query.set("dropped", String(refs.length - n));
      return query.toString().length;
    };
    let count = 0;
    let sum = 0;
    while (count < refs.length) {
      const fieldsLength = sum + fields[count].length;
      const after = tail(count + 1);
      const separators = count + (after ? 1 : 0);
      if (head + fieldsLength + separators + after > URL_BUDGET) break;
      sum = fieldsLength;
      count += 1;
    }
    return { url: url(count), kept: refs.slice(0, count), left: refs.slice(count) };
  }

  // The smallest `data-lf-at` among `els`, or null for none.
  function oldest(els) {
    const at = Math.min(...els.map((el) => Number(el.dataset.lfAt)).filter(Number.isFinite));
    return Number.isFinite(at) ? at : null;
  }

  // An element is new until a stream whose URL was built while it was on the page has opened.
  // New is judged by element, through a token: the wrapper a refresh swaps in, and each
  // fragment nested in it, take the token of the element for the same ref that they replaced.
  const tokens = new WeakMap();
  const tokenOf = (el) => {
    if (!tokens.has(el)) tokens.set(el, {});
    return tokens.get(el);
  };
  // The tokens of the elements no longer new.
  const covered = new WeakSet();
  const isNew = (el) => !covered.has(tokenOf(el));

  // What a new stream resumes from (client.md#reconnecting, "since"), for `mine`, the elements
  // of the refs it will subscribe, among `els`, the wrappers on the page: the smallest
  // `data-lf-at` of the new ones, or the last id if that is older and an element that is not
  // new remains; the last id if none is new.
  function sinceFor(mine, els) {
    const at = oldest(mine.filter(isNew));
    if (at === null) return lastId;
    return lastId !== null && lastId < at && els.some((el) => !isNew(el)) ? lastId : at;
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
  // The refreshes an event asked for that wait out their jitter, per ref: pending too.
  const queued = new Map();

  function refreshLater(ref, delay) {
    queued.set(ref, (queued.get(ref) ?? 0) + 1);
    setTimeout(() => {
      const left = queued.get(ref) - 1;
      if (left) queued.set(ref, left);
      else queued.delete(ref);
      refreshRef(ref);
    }, delay);
  }

  const busy = (ref) => inFlight.has(ref) || dirty.has(ref) || queued.has(ref);

  // Per ref, the moment of the last refresh by hand that no refresh started after it has
  // settled yet: such a refresh swaps whatever the version (client.md#refreshing, "by hand").
  const byHand = new Map();

  async function refreshRef(ref) {
    if (inFlight.has(ref)) {
      dirty.add(ref);
      return;
    }
    inFlight.add(ref);
    const started = ++moment;
    try {
      await Promise.all(elementsFor(ref).map((el) => refreshElement(el, started)));
    } finally {
      inFlight.delete(ref);
      // Settled: succeeded or found gone on every wrapper within reach.
      if (byHand.get(ref) < started && !elementsFor(ref).some((el) => el.hasAttribute("data-lf-stale"))) {
        byHand.delete(ref);
      }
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
  function refreshElement(el, started) {
    const ref = refOf(el);
    return new Promise((done) => {
      let xhr = null;
      // The response's `data-lf-at` when the client keeps the element for its unchanged version.
      let keptAt = null;
      const onBefore = (event) => {
        if (event.detail.elt === el) xhr = event.detail.xhr;
      };
      // Only a marked 200 is swapped, whatever `htmx.config.responseHandling` says.
      const onSwap = (event) => {
        if (xhr === null || event.detail.xhr !== xhr) return;
        if (marked(xhr) && xhr.status === 200) {
          keptAt = byHand.get(ref) < started ? null : unchanged(el, xhr);
          if (keptAt !== null) {
            event.detail.shouldSwap = false;
            return;
          }
          const heir = heirs(el);
          // A skipped ref that came back is on the page with nothing subscribed to it: its
          // element is new, as one a change added.
          if (cameBack(ref)) heir.delete(ref);
          replaced.set(xhr, heir);
        } else {
          event.detail.shouldSwap = false;
        }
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
        onResult(el, ref, result, keptAt);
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

  // The response's `data-lf-at` when the element and the marked 200 `xhr` carry the same
  // `data-lf-version`, else null. Parsed in a template, which runs nothing.
  function unchanged(el, xhr) {
    if (!el.hasAttribute("data-lf-version")) return null;
    const template = document.createElement("template");
    template.innerHTML = xhr.responseText.trim();
    const fresh = template.content.querySelector(WRAPPER);
    if (fresh === null || fresh.getAttribute("data-lf-version") !== el.getAttribute("data-lf-version")) return null;
    return fresh.getAttribute("data-lf-at");
  }

  // `xhr` is null for a refresh that ended at REFRESH_TIMEOUT; `keptAt` is the response's
  // `data-lf-at` when the client kept the element. See docs/spec/client.md#results.
  function onResult(el, ref, xhr, keptAt) {
    if (marked(xhr) && xhr.status === 200) {
      if (el.hasAttribute("data-lf-stale")) recovered(ref);
      // Swapped, htmx put the new wrapper in without the old one's marks. Not swapped, the
      // element was kept for its version, or an app cancelled the swap: its content is no newer.
      if (!swapped.has(xhr)) {
        el.removeAttribute("data-lf-stale");
        if (keptAt !== null) el.setAttribute("data-lf-at", keptAt);
        // A skipped ref that came back is new, as the swapped-in element would be.
        if (cameBack(ref)) tokens.set(el, {});
      }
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
      byHand.set(refOf(wrapper), ++moment);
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
  // Per refresh that swaps, the token of each wrapper it replaces, by ref: the wrapper itself
  // and the fragments nested in it, the first of a ref in DOM order.
  const replaced = new WeakMap();
  // The htmx requests whose response was swapped in.
  const swapped = new WeakSet();
  const heirs = (el) => {
    const found = new Map();
    for (const wrapper of [el, ...el.querySelectorAll(WRAPPER)]) {
      if (!found.has(refOf(wrapper))) found.set(refOf(wrapper), tokenOf(wrapper));
    }
    return found;
  };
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
      swapped.add(xhr);
      const sent = sentAt.get(xhr);
      // The refresh view's render always follows its request (`never_cache`); any other may be a cache's.
      const cached = !marked(xhr);
      const heir = replaced.get(xhr) ?? new Map();
      replaced.delete(xhr);
      const again = new Set();
      for (const el of wrappers()) {
        if (old.has(el)) continue;
        const ref = refOf(el);
        // A refresh's swap takes the place of what it replaced, and is new only if that was.
        if (heir.has(ref)) tokens.set(el, heir.get(ref));
        if (Math.max(heard.get(ref) ?? 0, heardAll) > sent) again.add(ref);
        else if (cached && lastId !== null && Number(el.dataset.lfAt) < lastId) again.add(ref);
      }
      for (const ref of again) refreshRef(ref);
    },
    true,
  );

  // A boosted link or form inside a fragment navigates the page: it takes the page's target,
  // swap and select, which the wrapper keeps from it (docs/spec/client.md#boosted-links-and-forms).
  // Per request configuration, which its events share: read when the request is made.
  const boosted = new WeakMap();
  const attribute = (el, name) => el.getAttribute(name) || el.getAttribute(`data-${name}`);

  // The value htmx would find for `name` without the wrappers, and the element that sets it;
  // null when it finds none, or finds it without passing a wrapper.
  function pageValue(el, name) {
    let passed = false;
    for (let from = el; from !== null; from = from.parentElement) {
      if (from.matches(WRAPPER)) {
        passed = true;
        continue;
      }
      const closed = from === el ? null : attribute(from, "hx-disinherit");
      if (closed && (closed === "*" || closed.split(" ").includes(name))) return null;
      const value = attribute(from, name);
      if (value) return passed && value !== "unset" ? { value, from } : null;
    }
    return null;
  }

  // htmx's own selector lookup (`closest …`, `find …`), which it hands only to an extension.
  function lookUp(el, selector) {
    let found = null;
    const name = "live-fragments-lookup";
    htmx.defineExtension(name, { init: (api) => (found = api.querySelectorExt(el, selector)) });
    htmx.removeExtension(name);
    return found instanceof Element ? found : null;
  }

  document.addEventListener(
    "htmx:configRequest",
    (event) => {
      const request = event.detail;
      // Under `disableInheritance` a wrapper stops nothing, and htmx has found every value.
      if (!request.boosted || htmx.config.disableInheritance) return;
      const el = request.elt;
      // htmx falls back to `<body>`: any other target is the link's own, or `htmx.ajax()`'s.
      const page = request.target === document.body ? pageValue(el, "hx-target") : null;
      let target = null;
      if (page !== null) {
        target = page.value === "this" ? page.from : lookUp(el, page.value);
        if (target === null) {
          event.preventDefault();
          htmx.trigger(el, "htmx:targetError", { error: "htmx:targetError", target: page.value });
          return;
        }
        request.target = target;
        request.headers["HX-Target"] = target.getAttribute("id");
      }
      boosted.set(request, {
        target,
        swap: pageValue(el, "hx-swap")?.value,
        select: pageValue(el, "hx-select")?.value,
      });
    },
    true,
  );
  document.addEventListener(
    "htmx:beforeRequest",
    (event) => {
      const target = boosted.get(event.detail.requestConfig)?.target;
      if (target) event.detail.target = target;
    },
    true,
  );
  // A header or `htmx.config.responseHandling` has set its override by now, and wins.
  document.addEventListener(
    "htmx:beforeSwap",
    (event) => {
      const page = boosted.get(event.detail.requestConfig);
      if (page === undefined) return;
      event.detail.swapOverride ??= page.swap;
      event.detail.selectOverride ??= page.select;
    },
    true,
  );

  // A refused stream's reopen comes after a random 1 to 10 s, doubled per consecutive refusal up to 60 s.
  const REOPEN_FIRST = [1000, 10_000];
  const REOPEN_CAP = 60_000;
  // An open stream on which nothing has arrived, or a connect that hasn't opened, for twice the
  // heartbeat is replaced at once: EventSource has no idle timeout and no connect timeout.
  const SILENT_LIMIT = 2 * Number(config.lfHeartbeat) * 1000;

  // The stream the page relies on, and the new half of a handover until its `open`.
  let current = null;
  let pending = null;
  // A handover asked for while `pending` connects runs, if still needed, once that opens.
  let asked = false;
  // The reopen of a refused stream, and the refusals since a stream last opened.
  let reopen = null;
  let refusals = 0;

  // The server subscribes the first `refCap` refs of a URL: learned from a stream's warning of
  // refs dropped over its cap, and every ref until one comes.
  let refCap = Infinity;

  // The handovers that retry refs whose server code raised at connect, and subscribe skipped
  // refs that came back, come after a random 1 to 10 s, doubled per consecutive stream that
  // reported failed refs, or on which a skipped ref came back, up to 5 minutes.
  const UNSUBSCRIBED_FIRST = [1000, 10_000];
  const UNSUBSCRIBED_CAP = 300_000;
  const backoff = (count) => Math.min(random(...UNSUBSCRIBED_FIRST) * 2 ** count, UNSUBSCRIBED_CAP);
  // Those consecutive streams, and the two pending handovers.
  let reports = 0;
  let backs = 0;
  const failedRetry = { timer: null, due: Infinity };
  const backRetry = { timer: null, due: Infinity };

  function arm(retry, delay) {
    clearTimeout(retry.timer);
    retry.due = performance.now() + delay;
    retry.timer = setTimeout(() => {
      disarm(retry);
      handover();
    }, delay);
  }

  function disarm(retry) {
    clearTimeout(retry.timer);
    retry.timer = null;
    retry.due = Infinity;
  }

  // A refresh of a ref the stream named in `failed_refs` succeeded after failing: the system has
  // recovered, so the pending handover runs after a random 1 to 10 s if that comes sooner, the
  // count kept.
  function recovered(ref) {
    if (current === null || !current.failed.has(ref) || failedRetry.timer === null) return;
    const delay = random(...UNSUBSCRIBED_FIRST);
    if (performance.now() + delay < failedRetry.due) arm(failedRetry, delay);
  }

  // A refresh of a ref the stream named in `skipped_refs` got a marked 200: `allowed()` has turned
  // true since the connect. The first such ref of a stream arms the handover and counts the stream.
  function cameBack(ref) {
    if (current === null || !current.skipped.delete(ref)) return false;
    if (!current.cameBack) {
      current.cameBack = true;
      arm(backRetry, backoff(backs));
      backs += 1;
    }
    return true;
  }

  // A stream reports failed refs in the warning after its first frame, or never: its first
  // event after that frame that is anything else, or its end before one, resets the count.
  function judge(stream, failed) {
    stream.frames += 1;
    if (stream.frames === 1 || stream.judged) return;
    stream.judged = true;
    if (!failed) reports = 0;
  }

  // A stream that ends without a skipped ref having come back on it resets that count too.
  function end(stream) {
    if (stream.ended) return;
    stream.ended = true;
    if (!stream.cameBack) backs = 0;
    if (stream.judged) return;
    stream.judged = true;
    reports = 0;
  }

  // The stream the page would open now: its URL, the refs it carries and those left out, its
  // `since`, and `mine`, the elements of the refs the server will subscribe. Only those can be
  // new to it: an element whose ref is left out stays as new as it was, until a change lets it in.
  function plan() {
    const els = wrappers();
    const refs = refsOf(els);
    // Any time in milliseconds this century has 13 digits: which refs fit doesn't depend on it.
    const reach = new Set(streamUrl(refs, lastId ?? oldest(els)).kept.slice(0, refCap));
    const mine = els.filter((el) => reach.has(refOf(el)));
    const since = sinceFor(mine, els);
    return { ...streamUrl(refs, since), since, els, mine };
  }

  // A new stream of the refs on the page now, or null when there are none to subscribe.
  function connect() {
    const { url, kept, left, since, els, mine } = plan();
    if (left.length) {
      console.error(
        `${PREFIX} ${left.length} refs left out of the stream URL, which would pass its budget of ` +
          `${URL_BUDGET} bytes; they render but won't refresh: ${left.join(" ")}`,
      );
    }
    if (!kept.length) return null;
    // The elements the URL was built with: the stream's `open` makes them no longer new, and
    // those it leaves out new again, whatever a stream before covered.
    const covers = mine.map((el) => [refOf(el), tokenOf(el)]);
    const subscribed = new Set(mine);
    const outs = els.filter((el) => !subscribed.has(el)).map(tokenOf);
    const stream = {
      es: new EventSource(url),
      refs: kept,
      since,
      covers,
      outs,
      opened: false,
      heard: 0,
      watch: null,
      frames: 0,
      judged: false,
      ended: false,
      // The refs its warning named, and whether a skipped one came back on it.
      failed: new Set(),
      skipped: new Set(),
      cameBack: false,
      // Every ref its warning named, failed or skipped: none of them is subscribed.
      named: new Set(),
      // Its last id, and how often it dropped or was closed.
      id: null,
      drops: 0,
    };
    const es = stream.es;
    listen(stream);
    es.addEventListener("open", () => onOpen(stream));
    es.addEventListener("error", () => onError(stream));
    for (const type of ["heartbeat", "refresh", "refresh-all", "rotate"]) {
      es.addEventListener(type, (event) => {
        lastId = Number(event.lastEventId);
        stream.id = lastId;
      });
    }
    for (const type of ["open", "heartbeat", "refresh", "refresh-all", "rotate", "warning"]) {
      es.addEventListener(type, () => listen(stream));
    }
    for (const type of ["heartbeat", "refresh", "refresh-all", "rotate", "warning"]) {
      es.addEventListener(type, (event) => {
        judge(stream, type === "warning" && "failed_refs" in JSON.parse(event.data));
      });
    }
    es.addEventListener("refresh", (event) => {
      const at = ++moment;
      for (const ref of JSON.parse(event.data)) {
        heard.set(ref, at);
        refreshLater(ref, random(0, 250));
      }
    });
    // Every ref on the page, those the stream doesn't subscribe included, spread over 5 s.
    es.addEventListener("refresh-all", () => {
      heardAll = ++moment;
      for (const ref of refsOf(wrappers())) refreshLater(ref, random(0, 5000));
    });
    // A planned rotation: the server goes on delivering until the client closes the stream.
    es.addEventListener("rotate", () => {
      if (stream === current) handover();
    });
    es.addEventListener("warning", (event) => {
      const { dropped_refs: dropped, failed_refs: failed, skipped_refs: skipped } = JSON.parse(event.data);
      for (const ref of [...(failed ?? []), ...(skipped ?? [])]) stream.named.add(ref);
      // Not logged: a deleted object or a revoked permission is ordinary.
      if (skipped) stream.skipped = new Set(skipped);
      if (failed) {
        stream.failed = new Set(failed);
        const delay = backoff(reports);
        reports += 1;
        console.error(
          `${PREFIX} the server's code raised for ${failed.length} refs at connect; they render but ` +
            `won't refresh until a stream subscribes them, tried again in ${Math.round(delay / 1000)} s: ` +
            failed.join(" "),
        );
        // The old stream stays open until the handover's is, so every other ref stays live.
        arm(failedRetry, delay);
      }
      if (dropped) {
        console.error(
          `${PREFIX} the stream dropped ${dropped} refs over its cap of refs per connection; ` +
            "they render but won't refresh",
        );
        // The server drops the last refs of the URL: their elements are covered by no stream.
        refCap = stream.refs.length - dropped;
        const out = new Set(stream.refs.slice(refCap));
        for (const [ref, token] of stream.covers) if (out.has(ref)) covered.delete(token);
      }
    });
    // After the frame's other listeners, so a `refresh` frame's own refreshes are queued.
    for (const type of ["heartbeat", "refresh", "refresh-all", "rotate"]) {
      es.addEventListener(type, () => verdict(check));
    }
    return stream;
  }

  // The limit counts again from now. One timer per stream, which re-arms for what is left
  // when it fires, so no frame sets a timer.
  function listen(stream) {
    stream.heard = performance.now();
    if (stream.watch !== null) return;
    const check = () => {
      const left = stream.heard + SILENT_LIMIT - performance.now();
      stream.watch = left > 0 ? setTimeout(check, left) : null;
      if (left <= 0) onSilent(stream);
    };
    stream.watch = setTimeout(check, SILENT_LIMIT);
  }

  function close(stream) {
    stream.drops += 1;
    end(stream);
    stream.es.close();
    clearTimeout(stream.watch);
    stream.watch = null;
  }

  // Closed and replaced at once, with the `since` its elements call for now: the new half of a
  // handover by another, the old half staying open meanwhile; the page's stream by a new one.
  function onSilent(stream) {
    if (stream.es.readyState === EventSource.CLOSED) return;
    close(stream);
    if (stream === pending) {
      pending = connect();
      if (pending === null) closeAll();
    } else if (stream === current) {
      open();
    }
  }

  function onOpen(stream) {
    refusals = 0;
    // Each connect, EventSource's own reconnect included, is a stream of its own to the server.
    stream.frames = 0;
    stream.judged = false;
    stream.ended = false;
    stream.failed = new Set();
    stream.skipped = new Set();
    stream.cameBack = false;
    stream.named = new Set();
    // EventSource's own reconnect opens it again; its retry resumes from its own last id.
    const first = !stream.opened;
    if (first) {
      stream.opened = true;
      // Its first frame will carry its since: a stream that dies before that resumes from it.
      if (stream.since !== null) lastId = stream.since;
      for (const token of stream.outs) covered.delete(token);
      for (const [, token] of stream.covers) covered.add(token);
    }
    // It tried every ref on the page, the failed and skipped ones included: its own warning
    // arms the handovers again.
    if (!wrappers().some(isNew)) {
      disarm(failedRetry);
      disarm(backRetry);
    }
    if (!first || stream !== pending) return;
    // The handover: the old stream closes only once the new one is live.
    const old = current;
    current = stream;
    pending = null;
    if (old !== null) close(old);
    if (asked) {
      asked = false;
      const now = plan();
      if (!sameRefs(now.kept, stream.refs) || now.mine.some(isNew)) handover();
    }
  }

  // EventSource retries a stream that ended (`CONNECTING`), never one answered with anything
  // but a 200 (`CLOSED`), so the client reopens that one. It reports a page navigating away the
  // same way, before `pagehide`: the reopen waits in a timer, which `pagehide` cancels.
  function onError(stream) {
    stream.drops += 1;
    end(stream);
    // A retry's request goes out after the `retry:` delay, and nothing more is fired until `open`.
    if (stream.es.readyState !== EventSource.CLOSED) {
      listen(stream);
      return;
    }
    clearTimeout(stream.watch);
    stream.watch = null;
    if (stream === pending) {
      // The old stream's native retry would open a second stream next to the reopen. The
      // refused one takes its place, so the set compares to the refs the reopen will carry.
      if (current !== null) close(current);
      current = stream;
      pending = null;
      asked = false;
    } else if (stream !== current || pending !== null) {
      return;
    }
    clearTimeout(reopen);
    const delay = Math.min(random(...REOPEN_FIRST) * 2 ** refusals, REOPEN_CAP);
    refusals += 1;
    reopen = setTimeout(() => {
      reopen = null;
      open();
    }, delay);
  }

  // One EventSource per page: opening does nothing while one is open or opening, or handing over.
  function open() {
    if (pending !== null || (current !== null && current.es.readyState !== EventSource.CLOSED)) return;
    current = connect();
  }

  // Replaces the stream with one for the refs on the page now, one handover at a time.
  function handover() {
    if (pending !== null) {
      asked = true;
      return;
    }
    if (current === null || current.es.readyState === EventSource.CLOSED) {
      current = null;
      open();
      return;
    }
    pending = connect();
    if (pending === null) closeAll();
  }

  function closeAll() {
    for (const stream of [pending, current]) if (stream !== null) close(stream);
    pending = current = null;
    asked = false;
    clearTimeout(reopen);
    reopen = null;
  }

  // The same refs in another order are the same set.
  const sameRefs = (a, b) => {
    const others = new Set(b);
    return a.length === others.size && a.every((ref) => others.has(ref));
  };

  // A history restore brings back elements as old as their snapshot, which no request the
  // client saw rendered. `htmx:historyRestore` arms the handover, and the next DOM change that
  // brings fragment elements in runs it, with them. With view transitions, htmx 2.0.5 and
  // later fire the event before the swap: `due` counts the restores whose swap is still to
  // come, and what arrives before the last of them isn't restored content.
  let restoring = false;
  let restored = new Set();
  let due = 0;
  const arrived = (records) =>
    records.flatMap((record) =>
      [...record.addedNodes]
        .filter((node) => node instanceof Element)
        .flatMap((node) => [...(node.matches(WRAPPER) ? [node] : []), ...node.querySelectorAll(WRAPPER)]),
    );

  // The fragment set, recomputed after any DOM change: the refs a stream's URL would carry now,
  // so a ref left out to fit the budget is not in it. A set that becomes empty closes the
  // stream, one that stops being empty opens one, and one that changed, or was restored from
  // history, hands it over.
  function onDomChange() {
    // Run even when the wrappers that spent the arming were swapped out again meanwhile:
    // `since` is computed from what is on the page now.
    const armed = restored.size > 0;
    const back = wrappers().filter((el) => restored.has(el));
    restored = new Set();
    const refs = plan().kept;
    const latest = pending ?? current;
    if (!refs.length) closeAll();
    else if (latest === null) open();
    else if (armed || !sameRefs(refs, latest.refs)) handover();
    // The snapshot kept the mark, and nothing guarantees a retry is still pending for it.
    for (const ref of refsOf(back.filter((el) => el.hasAttribute("data-lf-stale")))) refreshRef(ref);
  }

  // Verify mode (client.md#verify-mode): one check every 60 s while the tab is visible. A check
  // whose versions differ waits T (acceptance.md#the-freshness-invariant), then for an id of its
  // stream more than CATCH_UP_MARGIN past the fetched render, which on a healthy stream comes
  // within HEARTBEAT_SECONDS + LIVENESS_INTERVAL + CATCH_UP_MARGIN of the fetch; 5 s after that,
  // the system isn't healthy and the check is discarded. Both constants are the server's.
  const VERIFY_EVERY = 60_000;
  const T = 15_000;
  const CATCH_UP_MARGIN = 5000;
  const LIVENESS_INTERVAL = 10_000;
  const VERIFY_LIMIT = Number(config.lfHeartbeat) * 1000 + LIVENESS_INTERVAL + CATCH_UP_MARGIN + 5000;
  // The check that waits (step 4), which holds the turns; the check fetched last, whose answer
  // alone goes on, so a fetch that never answers holds nothing; and the refs checked this round.
  let check = null;
  let lastCheck = null;
  const round = new Set();

  // Whether the stream subscribes the ref: in its URL, within the cap, and not named in its warning.
  function subscribes(stream, ref) {
    const index = stream.refs.indexOf(ref);
    return index !== -1 && index < refCap && !stream.named.has(ref);
  }

  function verifyTurn() {
    setTimeout(verifyTurn, VERIFY_EVERY);
    if (check !== null || document.visibilityState !== "visible") return;
    const stream = current;
    if (stream === null || stream.es.readyState !== EventSource.OPEN) return;
    const candidates = wrappers().filter(
      (el) =>
        el.hasAttribute("data-lf-version") &&
        !el.hasAttribute("data-lf-stale") &&
        subscribes(stream, refOf(el)) &&
        !busy(refOf(el)),
    );
    if (!candidates.length) return;
    let el = candidates.find((candidate) => !round.has(refOf(candidate)));
    if (el === undefined) {
      round.clear();
      el = candidates[0];
    }
    round.add(refOf(el));
    verify(el, stream);
  }

  async function verify(el, stream) {
    const c = {
      ref: refOf(el),
      recorded: el.getAttribute("data-lf-version"),
      stream,
      drops: stream.drops,
      sent: performance.now(),
      fresh: null,
      after: null,
      waited: false,
      timers: [],
    };
    lastCheck = c;
    let fresh = null;
    try {
      // Outside htmx: nothing is swapped, and the ref's refresh state is untouched.
      const response = await fetch(el.getAttribute("hx-get"), { credentials: "same-origin" });
      if (response.status === 200 && response.headers.get("LF-Response") === "1") {
        // Parsed as htmx parses it, so a `<tr>` wrapper survives.
        const template = document.createElement("template");
        template.innerHTML = (await response.text()).trim();
        fresh = template.content.querySelector(WRAPPER);
      }
    } catch {
      fresh = null;
    }
    // Anything but a marked 200 ends the check: the refresh path handles gone and failing fragments.
    if (lastCheck !== c || fresh === null || fresh.getAttribute("data-lf-version") === c.recorded) return;
    check = c;
    c.fresh = fresh.getAttribute("data-lf-version");
    c.after = Number(fresh.dataset.lfAt) + CATCH_UP_MARGIN;
    c.timers.push(
      setTimeout(() => {
        c.waited = true;
        verdict(c);
      }, T),
      setTimeout(() => finishCheck(c), VERIFY_LIMIT - (performance.now() - c.sent)),
    );
  }

  function finishCheck(c) {
    for (const timer of c.timers) clearTimeout(timer);
    if (check === c) check = null;
  }

  // Once T is over, at each id: discarded if the stream dropped or was replaced, or no longer
  // subscribes the ref; reported once an id has passed the render, if the ref still shows the
  // recorded version and the refresh path has nothing under way for it.
  function verdict(c) {
    if (c === null || check !== c || !c.waited) return;
    if (c.stream.drops !== c.drops || !subscribes(c.stream, c.ref)) {
      finishCheck(c);
      return;
    }
    if (!(c.stream.id > c.after)) return;
    finishCheck(c);
    const els = elementsFor(c.ref);
    if (busy(c.ref) || els.some((el) => el.hasAttribute("data-lf-stale"))) return;
    if (!els.some((el) => el.getAttribute("data-lf-version") === c.recorded)) return;
    const wait = Math.round((performance.now() - c.sent) / 1000);
    console.error(
      `${PREFIX} verify mode: ${c.ref} still shows version ${c.recorded} ${wait} s after a fresh render ` +
        `showed ${c.fresh}; the cause is a write that didn't call refresh(), or a bug in the package`,
    );
  }

  let started = false;

  function start() {
    if (started) return;
    started = true;
    if (!window.htmx) {
      console.error(`${PREFIX} the client needs htmx (2.0.4 or later), and window.htmx is missing`);
      return;
    }
    let reading = null;
    new MutationObserver((records) => {
      // Once a restore's swap is in, every wrapper that arrives before the run counts as
      // restored: the app may replace a restored one at once.
      if ((restoring && !due) || restored.size) {
        const found = arrived(records);
        if (found.length) restoring = false;
        for (const el of found) restored.add(el);
      }
      // 50 ms after the first change since the last run, never restarted: a page that never
      // stops changing is still read (client.md#subscribing, "fragment set").
      if (reading === null) {
        reading = setTimeout(() => {
          reading = null;
          onDomChange();
        }, 50);
      }
    }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["data-lf-gone"] });
    // A restore's swap has no request in its events, unlike a boosted link's, which also swaps
    // the history element.
    const swapsHistory = (event) =>
      !event.detail?.xhr &&
      event.target === (document.querySelector("[hx-history-elt],[data-hx-history-elt]") ?? document.body);
    // Whether the swap that htmx announces a restore for, later in the same task, is under way.
    let transition = false;
    document.addEventListener(
      "htmx:beforeTransition",
      (event) => {
        if (!swapsHistory(event)) return;
        transition = true;
        queueMicrotask(() => {
          transition = false;
        });
      },
      true,
    );
    document.addEventListener(
      "htmx:afterSwap",
      (event) => {
        if (!swapsHistory(event)) return;
        // Without a transition after all (no support, or a listener prevented it), the swap
        // comes before the event.
        if (transition) transition = false;
        else if (due) due -= 1;
      },
      true,
    );
    document.addEventListener(
      "htmx:historyRestore",
      () => {
        restoring = true;
        if (transition) due += 1;
        transition = false;
      },
      true,
    );
    // A page that leaves, or enters the back/forward cache, closes its stream; one that comes
    // back from the cache has none, and no DOM change to announce it.
    window.addEventListener("pagehide", closeAll);
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) open();
    });
    open();
    if ("lfVerify" in config) setTimeout(verifyTurn, VERIFY_EVERY);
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
