# Threat model

What an attacker can do to a project that uses `django-htmx-live-fragments`, beyond what the
project's own views already allow. The rules are in
[security.md](spec/security.md#trust-model); this page reads them from the attacker's side.
Each claim about the package's own behaviour names the tests that show it.

**What an attacker controls.** Two views read what a browser sends, and nothing else in the
package does (`test_client_data_is_read_only_in_the_views`):

- the **stream**, `GET /_live/stream/`: the refs in `f`, `since`, `dropped` and the
  `Last-Event-ID` header;
- the **refresh view**, `GET /_live/f/<name>/<key>/`: the name and the key in the path.

Neither changes the project's data, and neither publishes: every publish is server code
calling `refresh()`, so a browser can't make another browser refresh. Both are open to
anonymous requests, even behind Django's `LoginRequiredMiddleware`, so `allowed()` is the
only gate in front of a fragment; one that doesn't check the user is public
(`test_the_view_never_redirects`,
`test_login_required_middleware_doesnt_redirect_the_stream`). No HTML travels on the stream: content comes only from
the refresh view, which runs the fragment's `allowed()` on every request, as the user the
request's session names.

## A forged ref

A `?f=` list naming fragments or keys the attacker may not see.

- **Achieves:** nothing beyond what the refresh view answers anyway. Each forged ref is
  skipped, subscribed to no topic, and named back to the attacker in the `warning` and
  catch-up frames, so the attacker's own client fetches it and gets 403 or 404. A forged
  list can only shrink the subscription
  (`test_a_forged_ref_to_another_users_key_is_not_subscribed`,
  `test_an_anonymous_connect_for_a_non_public_fragment_is_not_subscribed`,
  `test_a_forged_ref_is_fetched_gets_403_and_is_removed`).
- **Costs the server:** one `allowed()` per ref, at most `MAX_REFS` (200) per connect
  (`test_over_max_refs_subscribes_the_first_and_warns`). A ref whose `allowed()` or
  `refresh_on()` raises on a key the attacker picked writes an `ERROR` line with its
  traceback, up to 200 per connect
  (`test_a_raising_ref_is_logged_named_and_reported`). A forged `since` or
  `Last-Event-ID` makes catch-up refresh more of the attacker's own fragments, all of
  them (`test_refresh_all_when_since_is_missing_or_malformed`), or fewer, which harms only
  the attacker's own page; a forged `dropped` adds a
  false number to a warning line (`test_a_well_formed_dropped_is_logged_only`,
  `test_a_malformed_dropped_is_ignored`).
- **Not bounded by the package:** the number of streams. One user or IP can open as many
  as the server accepts, each costing a connect's `allowed()` calls; the limit belongs at
  the proxy ([security.md](spec/security.md#a-limit-on-concurrent-streams)).

## A stolen session

An attacker holding a victim's session cookie.

- **Achieves:** what the victim can see through the project's own pages, and no more: every
  fragment is authorised by `allowed()` as the victim. The stream adds one thing those
  pages don't: it tells the attacker *when* the fragments on a page change, as they
  change, never *what* changed.
- **Can't:** write anything through the package, or reach another user's fragments
  (`test_keyed_idor`).
- **Ends:** when the project ends the session (logout, a password change, a flushed
  session), the next refresh runs as an anonymous user, so a fragment that isn't public
  answers 403. An open stream authorised the refs when it connected, so it keeps naming
  them, without content, until it ends: within **the revocation bound**,
  `STREAM_MAX_AGE` + 20% + 10 s (1,090 s at the default 900 s), which the next section
  shows. Its reconnect is authorised again, as anonymous.
- **Kept alive:** under `SESSION_SAVE_EVERY_REQUEST`, Django's `SessionMiddleware` saves
  the session and renews its cookie's expiry on every request, each stream connect and
  each refresh included. An open page reconnects at
  each rotation, so a live page, or an attacker's client that behaves like one, keeps an
  idle session from ever expiring.
- **The project's part:** the session cookie itself (HTTPS, `Secure`, `HttpOnly`, Django's
  default `SameSite=Lax`), and an absolute session lifetime rather than an idle one where
  sessions must end. The package sends no CORS headers, so another origin can't read a
  fragment or a stream through the victim's browser
  (`test_neither_view_sends_cors_headers`).

## A revoked user

A user who could see a fragment when the page rendered, and can't any more.

- **Content:** gone at the next refresh, which runs `allowed()` again: a marked 403
  (`test_revoked_access_is_a_marked_403_at_the_next_refresh`), on which the client fires
  `lf:gone` and removes the fragment (`test_a_forged_ref_is_fetched_gets_403_and_is_removed`).
- **Subscription:** an open stream keeps the ref until its planned rotation, so for up to
  the revocation bound the user learns that the fragment changed, never what. The server
  enforces the bound: it sends `rotate` within `STREAM_MAX_AGE` ± 20% and ends the stream
  10 s later whether or not the client closed it
  (`test_rotation_reaches_each_bound`, `test_the_grace_after_rotate_is_ten_seconds`,
  `test_after_rotate_the_stream_delivers_and_heartbeats_then_ends`). The new stream skips
  the revoked ref, the client's fetch of it gets 403, and the fragment is removed even if
  nothing was published
  (`test_a_fragment_whose_user_loses_access_before_a_rotation_is_removed`).
- **The project's part:** a smaller `STREAM_MAX_AGE` if that bound is too long for what a
  change's timing reveals ([settings.md](spec/settings.md#settings)).

## A crafted key

A key, or a whole ref, made up to reach another object or to break something.

- **Another user's object:** found only if the fragment's `allowed()` doesn't authorise
  `self.key`. With the lookup the spec recommends, inside a query scoped to the user, the
  key finds nothing: 403 from the view, skipped by the stream (`test_keyed_idor`,
  `test_a_room_of_someone_else_is_a_marked_403`). This is the one rule the package can't
  check ([index.md](spec/index.md#rules-the-package-cannot-check), rule 1), and the same
  holds for an object seeded from a query that isn't scoped
  (`test_an_unscoped_seed_renders_once_and_its_refresh_is_a_403`).
- **A malformed key** (`:`, over 64 characters, or one that doesn't round-trip through the
  fragment's `key_type`, such as `abc` or `007` for `int`) is rejected before `allowed()`
  or any other method of the fragment runs: a marked 404 from the view, skipped by the
  stream, never a 500 (`test_unknown_name_and_malformed_key_are_a_marked_404`,
  `test_a_key_of_the_wrong_type_is_a_404_without_an_error`, `test_key_type`). Only the
  format check comes before all of the fragment's code: `key_type` runs on the key. A key
  with `/` (or `%2F`), or an empty one, never reaches the view: Django's URL resolver
  answers an unmarked 404
  (`test_a_key_the_url_pattern_cant_match_is_djangos_unmarked_404`).
- **A missing key** is malformed for a fragment that sets `key_type`: a marked 404 from the
  view, skipped by the stream, with none of the fragment's code run
  (`test_a_keyed_url_without_its_key_is_a_marked_404`,
  `test_a_missing_key_is_skipped_before_any_fragment_code`). In a fragment that sets none,
  `self.key` is `None`, which the scoped lookup doesn't find: 403.
- **What the package can't prevent** is a 500 and an `ERROR` line per request from the
  fragment's own code: a fragment without `key_type` that parses its key (`int(self.key)`),
  or a `key_type` that raises anything but `ValueError`, `TypeError` or `ValidationError`
  (`test_any_other_exception_from_key_type_propagates`).
- **Injection:** a key reaches HTML or a URL only after it matched `[A-Za-z0-9_-]{1,64}`. A
  ref the stream names back is JSON in one `data:` line, so a line break in it starts no
  frame and no field (`test_a_crafted_ref_adds_no_frame_and_no_field`).

## Outside these four

- **The bus.** Anyone who can publish on it can make every subscribed browser re-fetch its
  fragments: load, never content. Keep it on a private network, with a password
  ([deployment.md](deployment.md#a-private-bus-with-a-password)).
- **The project's own fragments.** A fragment whose `allowed()` is wrong leaks through the
  refresh view exactly as a wrong permission check leaks through any view.

## Review

Reviewed by someone who wrote neither the stream nor the refresh view.

| Date | Reviewer | What was checked | Result |
|---|---|---|---|
| 2026-12-13 | a reviewer agent (Claude Opus 5.5) with a fresh context, which wrote neither view | every claim against `views.py`, `stream.py`, `fragments.py`, `rendering.py`, the client script and the cited tests; probes of session renewal, `LoginRequiredMiddleware`, frame and log injection | the claims held but for five, corrected on this page before it was merged: session renewal under `SESSION_SAVE_EVERY_REQUEST`, the views' exemption from `LoginRequiredMiddleware` and the `ERROR` lines of raising refs were missing; `key_type` running on the key and the resolver's 404 for `/` were overstated; revocation's removal cited tests that didn't show it |
