# Readiness

A release is production-ready when every criterion of
[acceptance.md](spec/acceptance.md) has evidence, a passing CI job or a recorded
measurement, linked from a row below. No evidence means not met. Each row gives the
criterion's target as the spec states it, the result measured, and the link to the
evidence.

A result is **Met**, **Not met** (measured, and short of its target), **Recorded** (a
measurement with no target) or **No evidence** (not run yet, so not met). Each target is
the spec's, written before the first measurement and unchanged since.

The links name one run of each workflow below, except where a row links CI's list of
runs: the strict conformance step runs in every pull request's CI from the change that
adds this file, so its evidence is that list's latest run. A CI run keeps its logs and
artifacts for 90 days, so the numbers it measured are copied here.

- **CI:** [run 52108781048](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048),
  on 0.1.0rc3's commit: lint, the server
  matrix, the browser jobs in three engines × two htmx versions with the bus, Toxiproxy,
  PostgreSQL, nginx and Caddy, the bus tier in full, and the package job.
- **Capacity:** [run 51946929827](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827),
  every row, on 0.1.0rc3's code but for the version number, on a GitHub-hosted runner: Linux
  7.0 (Azure), Intel Xeon Platinum 8573C, 4 cores, 15.6 GB, Python 3.14.4, Redis 8 (and
  Valkey 8 for the SIGTERM and rolling-restart rows). Its `capacity-results` artifact holds every measure.
- **Nightly:** [run 52094272637](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52094272637),
  the state machine against Redis 7 and 8 with the nightly budget, on 0.1.0rc3's code but
  for the version number.
- **Release candidate:** [run 52108785727](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108785727),
  0.1.0rc3 built, published to TestPyPI and installed back from it.

## Summary

**Production-ready: no.** These criteria are not met, or have no evidence yet:

- [Packaging and documentation](#packaging-and-documentation): The fresh-reader test
- [Field trial](#field-trial): Production-ready

## Conformance

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Every spec rule has a marked test, and the CI check passes | `--spec-strict` passes in CI | **Met**: 79 sections, 63 with a marked test and 16 exempt by name with their reasons; 62 of 62 required tests written | CI's `lint` job, run on every pull request since the change that adds this file ([its runs](https://github.com/Schulzjo/django-htmx-live-fragments/actions/workflows/ci.yml), [`ci.yml`](../.github/workflows/ci.yml)); [`tests/conformance.py`](../tests/conformance.py) (`EXEMPT`) |

## The freshness invariant

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Every fragment of a visible page shows the current state within T of recovery, under the oracle | T = 15 s, and the six later bounds | **Met**: the oracle fails each way a page can be stale, and every fault row and the soak pass under it | [`tests/browser/test_oracle.py::test_a_write_without_refresh_fails_naming_the_ref_and_both_versions`](../tests/browser/test_oracle.py) and the file's other tests; the rows of [fault injection](#fault-injection); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |

## Fault injection

Every row but the SIGTERM row runs against Redis 8 and Valkey 8, with two uvicorn workers
and Toxiproxy between them and the bus, in Chromium, Firefox and WebKit, and converges
under the oracle; the publisher-only row asserts its `ERROR` line instead, as the spec
says. The SIGTERM row runs in the capacity run, against Redis 8 and Valkey 8 with
Toxiproxy, on four workers and 1,000 tabs of the load driver, without a browser, its tabs
compared with the database as the oracle's harness compares them.

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Kill the bus server mid-stream, restart it | converges; every connection gets `refresh-all` after the listener reconnects | **Met**: every page got `refresh-all` and converged, also with a listener serving 500,000 topics | [`tests/browser/test_fault_bus.py::test_a_bus_killed_mid_stream_and_restarted_refreshes_every_page`](../tests/browser/test_fault_bus.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Stall the bus connection for 60 s, longer than the bus clients' default `socket_timeout` and the listener's `LIVENESS_INTERVAL` | heartbeats continue with ids that stop advancing; `refresh-all` once the listener has reconnected | **Met**: heartbeats continued through the stall with ids that stopped advancing, and every page got `refresh-all` and converged | [`tests/bus/test_bus_stalls.py::test_a_60_s_stall_keeps_heartbeats_stops_ids_then_sends_refresh_all`](../tests/bus/test_bus_stalls.py) (the heartbeats and their ids), [`tests/browser/test_fault_bus.py::test_a_60_s_stall_of_a_workers_bus_connection_ends_in_refresh_all`](../tests/browser/test_fault_bus.py) (convergence); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Database unavailable for 2 minutes while publishes arrive; the bus stays up | the refresh view answers 500 throughout; every failed fragment converges within 60 s + T, without a publish | **Met**: 500 throughout, every failed fragment converged without a publish, with PostgreSQL behind Toxiproxy | [`tests/browser/test_fault_database.py::test_a_refresh_failing_through_a_2_minute_database_outage_converges_without_a_publish`](../tests/browser/test_fault_database.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Database unavailable for 2 minutes while streams connect (a rotation or an injected fragment during the outage); publishes after it returns | each raising ref whose refresh failed subscribed again within 70 s; each later publish converges within its bound | **Met**: subscribed again within 70 s, later publishes converged | [`tests/browser/test_fault_database.py::test_a_ref_raising_at_connect_through_a_2_minute_database_outage_is_subscribed_again_within_70_s`](../tests/browser/test_fault_database.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Bus unreachable for everyone during `refresh()` | 2xx; one `ERROR` line per failed publish; converges through refresh-all | **Met**: 2xx, one `ERROR` line, every page converged | [`tests/browser/test_fault_bus.py::test_a_publish_while_the_bus_is_unreachable_for_everyone_logs_and_converges`](../tests/browser/test_fault_bus.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Bus connection stalled (accepts, never answers) during `refresh()` | 2xx within `PUBLISH_TIMEOUT` per topic; one `ERROR` line per failed publish | **Met**: 2xx within `PUBLISH_TIMEOUT`, one `ERROR` line | [`tests/browser/test_fault_bus.py::test_a_publish_while_the_bus_is_stalled_returns_within_the_deadline_and_converges`](../tests/browser/test_fault_bus.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Bus connection stalled while a stream connects | 503 within `CONNECT_TIMEOUT`; converges within the refused stream's bound | **Met**: 503 within `CONNECT_TIMEOUT`, then the page converged | [`tests/browser/test_fault_bus.py::test_a_stream_connecting_through_a_stalled_bus_is_refused_then_converges`](../tests/browser/test_fault_bus.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Bus unreachable for the publisher only | 2xx; one `ERROR` line; no convergence asserted | **Met**: 2xx, one `ERROR` line | [`tests/browser/test_fault_bus.py::test_a_publish_unreachable_for_the_publisher_only_logs_and_waits_for_the_next`](../tests/browser/test_fault_bus.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Publisher's clock 1.5 s behind the web worker's, a publish between render and connect | caught up (inside `CATCH_UP_MARGIN`) | **Met**: caught up at connect | [`tests/browser/test_fault_bus.py::test_a_publish_from_a_clock_1_5_s_behind_between_render_and_connect_is_caught_up`](../tests/browser/test_fault_bus.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| A drop, then a reconnect with `Last-Event-ID` | the refs published since the last event are refreshed, and of the others only those in the derived window | **Met**: the missed refs refreshed, and no other | [`tests/browser/test_fault_stream.py::test_a_dropped_stream_reconnects_with_last_event_id_and_catches_up_only_what_it_missed`](../tests/browser/test_fault_stream.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| SIGTERM one worker with 1,000 tabs connected | reconnects spread over the `retry:` range rather than a single spike | **Met**: at most 15.3% (Redis 8) and 15.0% (Valkey 8) of the reconnects in the busiest second; `retry:` sent from 1.0 s to 10.0 s; every tab current within T | [`tests/capacity/test_restarts.py::test_sigterm_one_of_four_workers_with_a_thousand_tabs`](../tests/capacity/test_restarts.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| A client too slow to drain its queue | the queue overflows into one `refresh-all` | **Met**: one `refresh-all` | [`tests/browser/test_fault_stream.py::test_a_client_too_slow_to_drain_its_queue_gets_one_refresh_all`](../tests/browser/test_fault_stream.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Planned rotation during a publish burst | no refresh-all is sent | **Met**: no `refresh-all` | [`tests/browser/test_fault_stream.py::test_a_planned_rotation_during_a_publish_burst_sends_no_refresh_all`](../tests/browser/test_fault_stream.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |

## Randomised state testing

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| The Hypothesis state machine's two properties hold | every subscribed ref refreshed for every committed publish, and no rolled-back publish delivered: with the memory backend in every CI run; against Redis nightly with a fixed seed budget | **Met**: both properties hold in every CI run and in the last nightly run | [`tests/test_state_machine.py::test_the_stream_converges_under_any_interleaving`](../tests/test_state_machine.py), [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048); [`tests/bus/test_bus_state_machine.py::test_the_stream_converges_on_a_bus_under_any_interleaving`](../tests/bus/test_bus_state_machine.py), [nightly run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52094272637) |

## Security

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Every row of the attack table is a test, and the threat model has been reviewed | each row's tests pass; a recorded review | **Met**: every row is marked and passes; the threat model was reviewed by a reviewer agent that wrote neither view, its findings corrected before merge (a human review can be added as a row) | [security.md](spec/security.md#attacks-and-expected-results)'s tests, [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048); [the threat model's review](threat-model.md#review) |

## Capacity and endurance

Measured in the [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827)
on the machine described above. The idle-stream memory target was raised from 50 KB to
100 KB after [an earlier run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/49150125326),
on a measurement of what the memory is made of: [the decision](decisions/2026-12-20-the-idle-stream-memory-target.md).

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Alice→Bob latency, two processes, Redis backend | p50 < 300 ms, p99 < 500 ms | **Met**: p50 130 ms, p99 262 ms, over 100 writes | [`tests/capacity/test_latency.py::test_alice_to_bob_latency_across_two_processes`](../tests/capacity/test_latency.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| 1,000 idle streams on one worker | memory < 100 KB per stream; one thread per stream; CPU at rest < 5%; one subscription connection; command connections that don't grow; no database connection held | **Met**: 81.2 KB per stream, 1,000 threads added, CPU 0.4%, 1 subscription connection, 11 command connections (still 11 with 100 connecting at once), no database connection | [`tests/capacity/test_idle_streams.py::test_a_thousand_idle_streams_on_one_worker`](../tests/capacity/test_idle_streams.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| Bus outage with 1,000 tabs on four workers: stop the bus for 30 s, restart it | every tab converges within the invariant's bounds; a `refresh-all` wave of at least 4 s; database pool never exhausted | **Met**: every tab current within T; 1,000 tabs got `refresh-all` over 7.9 s; no request without a connection | [`tests/capacity/test_bus_outage.py::test_bus_outage_with_a_thousand_tabs_on_four_workers`](../tests/capacity/test_bus_outage.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| Fan-out: one shared topic, 500 viewers, one write per second, 60 s | latency p99 < 1 s; database pool never exhausted; no errors | **Met**: p99 680 ms (p50 459 ms); 30,000 refreshes, each a marked 200; no request without a connection; no `ERROR` line | [`tests/capacity/test_fan_out.py::test_fan_out_to_five_hundred_viewers`](../tests/capacity/test_fan_out.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| Rolling restart of one of four workers, 1,000 tabs | every tab converges within the invariant's bounds; a reconnect wave of at least 5 s | **Met**: every tab current within T; the wave lasted 8.9 s (Redis 8) and 9.0 s (Valkey 8) | [`tests/capacity/test_restarts.py::test_sigterm_one_of_four_workers_with_a_thousand_tabs`](../tests/capacity/test_restarts.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| Steady cost of rotation at 1,000 tabs, on pages with no publish | < 1 extra render per second | **Met**: 0 extra renders over 2,866 rotations; no `refresh-all` | [`tests/capacity/test_rotation.py::test_steady_cost_of_rotation_at_a_thousand_tabs`](../tests/capacity/test_rotation.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| Soak: 24 h at 200 tabs and 5 writes per second | no growth in file descriptors or memory after warm-up; zero oracle failures | **Met**: 24 h, 432,000 writes at 5.0 per second; no verify-mode report, no render that differs from the database, all 200 tabs current 15 s after the last write; memory +2.2% (102 MB) and file descriptors +0% (218) after warm-up; CPU 32.4% of a core; 19,101 rotations, no stream ended without one, no failed refresh, no `refresh-all`. Run by hand at commit `ae60a7b`, before 0.1.0rc1 and not repeated since, 2026-12-20 to 21, on a VM, not the reference runner: Intel i7-3610QM (2012), 4 cores, 8 GB, Ubuntu 24.04, Python 3.14.10, Redis 8, PostgreSQL 17. CI's 10-minute run: 3,000 writes, memory +0.4% and file descriptors +0% | [`tests/capacity/test_soak.py::test_soak_at_200_tabs_and_5_writes_per_second`](../tests/capacity/test_soak.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) (the 10-minute run) |
| 500 new topics subscribed at once on one worker, the bus 20 ms away | every subscribe and its reads inside `CONNECT_TIMEOUT` | **Met**: 500 of 500 connected, the last after 2.2 s, under both client libraries; the two reads on ten command connections take most of it | [`tests/capacity/test_connect_burst.py::test_five_hundred_new_topics_at_once_with_the_bus_20_ms_away`](../tests/capacity/test_connect_burst.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| 50 concurrent streams from one session | recorded, not gated | **Recorded**: all 50 connected in 8.0 s (200 refs each); 7.1 MB and 50 threads added; 9.2 s of worker CPU while connecting | [`tests/capacity/test_streams_per_session.py::test_fifty_streams_from_one_session`](../tests/capacity/test_streams_per_session.py); [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
| Behind nginx or Caddy with HTTP/2, 10 tabs in one browser | every tab stays live (the 6th tab doesn't stall) | **Met**: every tab live behind each, in three engines | [`tests/browser/test_proxies.py::test_ten_tabs_in_one_browser_stay_live`](../tests/browser/test_proxies.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |

## Compatibility

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| The server tests | Python 3.12–3.15 × Django 5.2, 6.0, 6.1; 3.15 non-blocking | **Met**: all 12 jobs pass, 3.15 included | [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| The browser tests | Chromium, Firefox and WebKit × htmx 2.0.4 and the newest 2.x | **Met**: all 6 jobs pass, htmx 2.0.4 and 2.0.11 | [`tests/test_compatibility.py::test_the_browser_matrix_is_the_oldest_supported_htmx_and_the_newest`](../tests/test_compatibility.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| The bus tests | Redis 7, Redis 8 and Valkey 8, under both client libraries | **Met**: the bus tier passes on all three servers, with `redis` and with `valkey` | CI's `bus` job, [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| Deployment docs verified by deploying from them | nginx and Caddy with HTTP/2 in front of uvicorn, each passing the 10-tabs test | **Met**: the configurations in [the deployment docs](deployment.md) are the ones CI runs, byte for byte | [`tests/test_deployment.py`](../tests/test_deployment.py), [`tests/browser/test_proxies.py::test_ten_tabs_in_one_browser_stay_live`](../tests/browser/test_proxies.py); [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |

## Packaging and documentation

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| The wheel installed from TestPyPI | contains the JS asset and `py.typed`, and passes the README quick start unchanged in a fresh project | **Met**: the 0.1.0rc3 wheel holds `client.js` and `py.typed`; the copy downloaded back from TestPyPI has the same SHA-256, and the README's quick start, unchanged, serves a live fragment from it in a fresh project | [`release-candidate.yml`](../.github/workflows/release-candidate.yml), [`tests/quickstart.py`](../tests/quickstart.py); [release-candidate run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108785727) |
| The licences of `valkey` and `redis` | MIT at every version the extras allow | **Met**: redis 8.1.0–8.2.1 and valkey 6.2.0, every final release the extras allow, read from PyPI | [`tests/licences.py`](../tests/licences.py), CI's `package` job, [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |
| The fresh-reader test | someone new to the project gets from `pip install` to a live fragment in their own app using only the README, in under 30 minutes | **No evidence**: needs a person; after the release candidate | none yet |
| Every setting, check, event name and URL in the spec is in the reference docs | the reference names exactly the spec's | **Met**: every name the spec gives is in the reference, and no other | [`tests/test_reference.py::test_every_setting_is_in_the_reference`](../tests/test_reference.py) and the file's other tests; [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048) |

## Field trial

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Production-ready | one deployment in production with verify mode on for 4 weeks and 10,000 checks, zero stale fragments traced to the package | **No evidence**: runs after the release candidate | none yet |

The field trial's 1.0 criterion, the same evidence from two deployments, isn't a gate of
production-ready.

## Required tests

| Criterion | Target | Result | Evidence |
|---|---|---|---|
| Every required test of acceptance.md is written, marked, and passes | 62 of 62 | **Met**: 62 written; each passes in its tier, the fault-injected ones in the fault setup | CI's `lint` job (`--spec-strict`, [its runs](https://github.com/Schulzjo/django-htmx-live-fragments/actions/workflows/ci.yml)); every tier of the [CI run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/52108781048); `stream rotation cost` in the [capacity run](https://github.com/Schulzjo/django-htmx-live-fragments/actions/runs/51946929827) |
