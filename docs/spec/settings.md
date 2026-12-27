# Settings, checks and exceptions

## Settings

All settings live in one dict, `LIVE_FRAGMENTS`, and every key has a default.

| Key | Default | Meaning |
|---|---|---|
| `BACKEND` | `"django_live_fragments.backends.memory.MemoryBackend"` | a dotted path, `str` |
| `BACKEND_URL` | `"valkey://localhost:6379/0"` | a `str`, read by `PubSubBackend` only |
| `HEARTBEAT_SECONDS` | `25` | a positive, finite `int` or `float`: the keepalive interval; must stay below every proxy's idle timeout. The client's limit for a silent stream derives from it ([client.md](client.md#reconnecting), "silent stream") |
| `STREAM_MAX_AGE` | `900` | a finite `int` or `float` greater than twice `HEARTBEAT_SECONDS`: seconds before a planned rotation, randomised ±20%. A stream's request lasts its connect plus at most [the revocation bound](security.md#trust-model), and must end within the platform's request timeout. Cloud Run's defaults to 300 s, so a deployment there raises it to 1,100 s or more, or sets `STREAM_MAX_AGE` to 230 or less |

Settings are read in `conf.py` only. When it first reads them, it raises
`ImproperlyConfigured`, naming the key, if `LIVE_FRAGMENTS` is not a dict or a value is
not of its type and range.

## Module constants

Everything else that could be a setting is a constant, internal to the package and not
configurable. The values of the constants below are stated only here; the rest of the spec
uses their names.

| Constant | Value | Bounds |
|---|---|---|
| `MAX_REFS` | 200 | the refs one connection subscribes ([stream.md](stream.md#limits-on-the-connect-path)) |
| `URL_BUDGET` | 6,000 bytes, encoded; a constant in the client script | the stream URL ([stream.md](stream.md#limits-on-the-connect-path)) |
| `CATCH_UP_MARGIN` | 5 s | how far before `since` catch-up looks ([wire-format.md](wire-format.md#time)) |
| `LAST_PUBLISHED_TTL` | 1 h | how long a topic's last-published time and the last bus gap are kept ([wire-format.md](wire-format.md#time)) |
| `PUBLISH_TIMEOUT` | 2 s | a publish, and each step of the listener's connect ([backends.md](backends.md#pubsubbackend-and-its-client-libraries)) |
| `CONNECT_TIMEOUT` | 5 s | a stream connect's subscribe and reads, together ([stream.md](stream.md#the-stream-view)) |
| `QUEUE_SIZE` | 1,000 | the topics a subscription's queue holds ([backends.md](backends.md#interface)) |
| `LIVENESS_INTERVAL` | 10 s | how often the listener sends `PING`, and how long it waits for the reply ([backends.md](backends.md#pubsubbackend-and-its-client-libraries)); twice this bounds how long one commit's failed publishes hold it ([publishing.md](publishing.md)); a refused connect is logged at most once in it |
| `RECONNECT_BACKOFF` | 0.5 s, doubling to 5 s | the bound of the listener's random reconnect delay ([backends.md](backends.md#the-two-backends)) |
| `SUBSCRIBE_BATCH` | 10,000 | the topics one `SUBSCRIBE` of the listener's connect sends ([backends.md](backends.md#the-two-backends)) |

## System checks

Four checks, and no more without a decision. Their IDs are what `SILENCED_SYSTEM_CHECKS`
lists: a deployment that really runs one process silences `django_live_fragments.W001`.

| ID | Check | Level |
|---|---|---|
| `django_live_fragments.E001` | every registered fragment has a `template` that loads: one missing, not found or not compiling is an error naming the fragment | error |
| `django_live_fragments.E002` | `BACKEND` can be built: it imports, and calling it, as the first publish does, gives a `Backend` and raises nothing. So a missing client library, a `client_library` the package doesn't know and a `BACKEND_URL` `PubSubBackend` can't parse are errors ([backends.md](backends.md#pubsubbackend-and-its-client-libraries)) | error |
| `django_live_fragments.W001` | `MemoryBackend` is configured ([backends.md](backends.md#the-two-backends)). A deploy check, run only by `manage.py check --deploy`: as an ordinary check it would warn on every test run, where `DEBUG` is off | warning |
| `django_live_fragments.W002` | `LIVE_FRAGMENTS` contains a key the package doesn't read (a typo, or a removed setting) | warning |

## Exceptions

The package has no exceptions of its own. Configuration mistakes raise Django's
`ImproperlyConfigured`; template misuse raises Django's `TemplateSyntaxError`.

## Logging

One logger, `django_live_fragments`, and eight kinds of line:

| Line | Level | Spec |
|---|---|---|
| a publish failed, naming the topic | `ERROR` | [publishing.md](publishing.md) |
| a ref's server code raised at connect, with the traceback, or its `refresh_on()` returned something other than a list or tuple of strings | `ERROR` | [stream.md](stream.md#the-stream-view) |
| a connection had more refs than it could subscribe: over `MAX_REFS`, or left out by the client to fit the URL budget (`dropped`) | `WARNING` | [stream.md](stream.md#limits-on-the-connect-path) |
| the listener lost its bus connection; once per outage, not per attempt | `WARNING` | [backends.md](backends.md#the-two-backends) |
| the listener reconnected, naming how long it was down, and sent `refresh-all` | `INFO` | [backends.md](backends.md#the-two-backends) |
| in `DEBUG`, a publish that reached no subscriber (`MemoryBackend` only) | `WARNING` | [backends.md](backends.md#the-two-backends) |
| a time the package keeps on the bus isn't one, naming the key | `WARNING` | [wire-format.md](wire-format.md#frames) |
| a stream connect was answered 503, with the exception; at most one line per `LIVENESS_INTERVAL` per process, since every open tab retries during an outage | `WARNING` | [stream.md](stream.md#the-stream-view) |
