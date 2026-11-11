# Settings, checks and exceptions

## Settings

All settings live in one dict, `LIVE_FRAGMENTS`, and every key has a default.

| Key | Default | Meaning |
|---|---|---|
| `BACKEND` | `"django_live_fragments.backends.memory.MemoryBackend"` | dotted path |
| `BACKEND_URL` | `"valkey://localhost:6379/0"` | read by `PubSubBackend` only |
| `HEARTBEAT_SECONDS` | `25` | keepalive interval; must stay below every proxy's idle timeout |
| `STREAM_MAX_AGE` | `900` | seconds before a planned rotation, randomised ±20%; plus 20% must stay below the platform's request timeout (Cloud Run's defaults to 300 s) |

Settings are read in `conf.py` only. Everything else that could be a setting is a module
constant: `MAX_REFS` (200), `CATCH_UP_MARGIN` (5 s), `LAST_PUBLISHED_TTL` (1 h), the queue
bound (1,000), the listener's liveness interval and deadline (10 s each),
`PUBLISH_TIMEOUT` (2 s) and the connect's bus deadline (5 s). The client's URL budget
(6,000 bytes) is a constant in the script.

## System checks

Four checks, and no more without a decision:

| Check | Level |
|---|---|
| every registered fragment's template resolves | error |
| `BACKEND` is importable | error |
| `MemoryBackend` is configured ([backends.md](backends.md#the-two-backends)). A deploy check, run only by `manage.py check --deploy`: as an ordinary check it would warn on every test run, where `DEBUG` is off | warning |
| `LIVE_FRAGMENTS` contains a key the package doesn't read (a typo, or a removed setting) | warning |

## Exceptions

The package has no exceptions of its own. Configuration mistakes raise Django's
`ImproperlyConfigured`; template misuse raises Django's `TemplateSyntaxError`.

## Logging

One logger, `django_live_fragments`, and six kinds of line:

| Line | Level | Spec |
|---|---|---|
| a publish failed, naming the topic | `ERROR` | [publishing.md](publishing.md) |
| a ref's `allowed()` or `refresh_on()` raised at connect, with the traceback | `ERROR` | [stream.md](stream.md#the-stream-view) |
| a connection had more refs than it could subscribe: over `MAX_REFS`, or left out by the client to fit the URL budget (`dropped`) | `WARNING` | [stream.md](stream.md#limits-on-the-connect-path) |
| the listener lost its bus connection; once per outage, not per attempt | `WARNING` | [backends.md](backends.md#the-two-backends) |
| the listener reconnected, naming how long it was down, and sent `refresh-all` | `INFO` | [backends.md](backends.md#the-two-backends) |
| in `DEBUG`, a publish that reached no subscriber (`MemoryBackend` only) | `WARNING` | [backends.md](backends.md#the-two-backends) |
