# Deploying

What a deployment of `django-htmx-live-fragments` needs, and configurations for uvicorn,
Gunicorn, nginx and Caddy. CI runs the nginx and Caddy configurations below, byte for byte,
in front of uvicorn, with ten tabs of one browser kept live behind each. Every requirement
here breaks a refresh or catch-up *silently* when it doesn't hold: no error, just a fragment
that stays stale.

## Requirements

### An ASGI server that closes streams when it stops

The package is ASGI only: under WSGI the stream view raises `ImproperlyConfigured`. Each
open tab holds one stream, which ends only when the browser leaves or the stream rotates.
A worker that waits for its open requests to finish before it stops waits until it is
killed, so the server must close them after a grace period: uvicorn's
`--timeout-graceful-shutdown` ([below](#uvicorn)), which Gunicorn's uvicorn worker has to be
given in code ([below](#gunicorn)). The browsers then reconnect, spread over
the stream's `retry:` range, to the workers still running, and catch up on what they missed
([stream.md](spec/stream.md#stream-lifecycle)).

### HTTP/2 between the browser and the edge

A browser opens about six HTTP/1.1 connections per origin, shared by all its tabs, and
each tab's stream holds one. From the sixth tab of a site, no page load or refresh of it
gets a connection, in any tab, in Chromium and Safari. Over HTTP/2 every request shares one connection. uvicorn
speaks only HTTP/1.1, so put a proxy that speaks HTTP/2 to the browser in front of it:
nginx or Caddy below, or a load balancer that does. Browsers speak HTTP/2 only over TLS.
Under uvicorn alone, in development, keep to four tabs
([backends.md](spec/backends.md#what-a-backend-does), "the limits").

### File descriptors, threads and memory per worker

Each open stream costs a worker one socket, one idle thread (Django's ASGI handler keeps a
thread per request until the response ends) and about 80 KB of memory, its thread
included, of which Django and uvicorn take about 58 KB. Raise
`ulimit -n` and `ulimit -u` (a container's `pids` limit) above the streams a worker serves,
with room for the refreshes. What sizes a deployment more than the number of connections
is the refresh load: writes per second to a topic × viewers of that topic × fragments on
their page bound to it ([backends.md](spec/backends.md#what-a-backend-does)).

### A refresh reads committed data

`refresh()` publishes after the transaction commits, and every browser showing the topic
fetches the fragment again at once. A refresh that reads the primary sees the write. One
that reads a replica a second behind renders the old state, and nothing refreshes it
again. Route fragment reads to the primary, or to replicas that never lag.

### One bus per project

Pub/sub channels ignore the database number in `BACKEND_URL` (`/0`, `/1`), while the
times the package stores respect it. Two projects, or staging and production, on one
Valkey or Redis server trigger each other's refreshes but catch up only from their own
times. Give each project its own server.

### A private bus with a password

Anyone who reaches the bus can publish on the package's channels, and every browser
showing a topic then fetches its fragments again; anyone who can write its keys can make
catch-up refresh everything. That is load on your app, never content: no HTML travels on
the bus ([threat-model.md](threat-model.md#outside-these-four)). Keep the bus to the app:

- a password (`requirepass`), or an ACL user limited to the package's keys and
  channels, `lf:*`, named in `BACKEND_URL` (`redis://lf:<password>@bus:6379/0`);
- TLS between hosts: `rediss://` or `valkeys://`;
- no port published beyond the app's network: no `ports:` for the bus in Docker Compose,
  and a firewall or security group that admits only the app's hosts.

The ACL user, as a line of the server's configuration file or ACL file:

```
user lf on >CHANGE-ME resetkeys ~lf:* resetchannels &lf:* +@all -@dangerous -@scripting -scan -randomkey -pubsub -client|tracking
```

It reads and writes only keys and channels that start with `lf:`. It can't run the
dangerous commands (`FLUSHALL`, `FLUSHDB`, `CONFIG`, `KEYS`, `SHUTDOWN` and the like) or
scripts and functions, and it can't learn other keys' or channels' names with `SCAN`,
`RANDOMKEY`, `PUBSUB` or `CLIENT TRACKING`. Other keys' values and other channels'
messages stay out of its reach.

### No eviction of the package's keys

Catch-up reads the time each topic was last published from keys the package keeps on the
bus, `lf:last:*`, each with an expiry. A `volatile-*` eviction policy evicts exactly those
keys, and catch-up then misses their publishes. An `allkeys-*` policy can also evict the
marker `lf:alive`, which costs every browser a needless refresh of everything. Set

```
maxmemory-policy noeviction
```

or give the bus enough memory that eviction never starts, and monitor its memory: a full
bus under `noeviction` refuses every publish, each logged as an `ERROR` on
`django_live_fragments`, and their fragments stay stale until their topics are published
again.

### No cluster mode

Catch-up reads many keys in one `MGET`, which a Valkey or Redis Cluster refuses when the
keys live on different nodes. Use a single server (with a replica for failover, if you
like).

### A bus far away

Keep the bus close to the workers. A bus in another region, or behind a slow proxy, costs
every new stream its round trip three times: the `SUBSCRIBE` in flight when it arrives, its
own, which carries the topics of every connect that waited with it, and its two reads on ten
command connections. So a worker opens about 5 ÷ the round trip in seconds streams a second:
250 at 20 ms, 25 at 200 ms. A burst that needs longer than `CONNECT_TIMEOUT` (5 s), such as
every tab of a worker reconnecting at once, gets 503 for the rest, and those tabs reopen
([backends.md](spec/backends.md#what-a-backend-does), "the limits").

## uvicorn

```bash
uvicorn mysite.asgi:application --host 127.0.0.1 --port 8000 --workers 4 --timeout-graceful-shutdown 5
```

With more than one worker process, configure `PubSubBackend`: `MemoryBackend` delivers a
publish only to the streams of the process that made it, and the deploy check
`manage.py check --deploy` warns while it is configured. uvicorn serves no static files:
serve `STATIC_ROOT` from the proxy, or with WhiteNoise, as for any Django project. Without
it, the client script 404s and no fragment on the page is live.

**Always set `--timeout-graceful-shutdown`.** uvicorn up to 0.44 stops without it; from 0.45
on it waits for every open tab, so an upgrade of uvicorn alone can make each deploy hang.
Keep it shorter than what the platform allows before it kills the process: `docker stop`
waits 10 s.

**In development too:** `--reload` restarts the server the same way, so without the timeout
a changed file isn't picked up until every tab is closed:

```bash
uvicorn mysite.asgi:application --reload --timeout-graceful-shutdown 1
```

## Gunicorn

Gunicorn runs uvicorn through the `uvicorn-worker` package, whose worker doesn't pass a
graceful timeout on, and Gunicorn has no option for it. With a tab open, the worker then
stops only when Gunicorn kills it, after its `--graceful-timeout` (30 s by default), or when
the platform kills both before that. Set the timeout in a subclass:

```python
# mysite/uvicorn_worker.py
from uvicorn_worker import UvicornWorker


class StreamingUvicornWorker(UvicornWorker):
    CONFIG_KWARGS = {**UvicornWorker.CONFIG_KWARGS, "timeout_graceful_shutdown": 5}
```

```bash
gunicorn mysite.asgi:application -k mysite.uvicorn_worker.StreamingUvicornWorker --workers 4
```

Keep it below `--graceful-timeout` as well as below the platform's limit. What the uvicorn
section says about `PubSubBackend` and static files holds here too.

## Log lines to act on

The package logs on `django_live_fragments`; the reference has
[every line](reference.md#logging). These need someone. Log the logger at `INFO`, or the
line that says an outage is over is missing.

| Line | What it means for the pages | What to do |
|---|---|---|
| `refresh('…') was not published` | the bus failed or refused the publish, so the topic's fragments can stay stale until its next publish or a reload | look at the bus: is it reachable, is its memory full ([above](#no-eviction-of-the-packages-keys))? |
| `The bus listener lost its connection, and reconnects` | nothing refreshes on this worker's pages until `The bus listener reconnected` follows; then every fragment on them refreshes | nothing if it follows; without it, the bus is still unreachable from this worker |
| `A stream connect was answered 503` | the page shows its content and isn't live yet; the browser tries again by itself | expected during an outage; otherwise the bus is too slow or [too far away](#a-bus-far-away) for `CONNECT_TIMEOUT` |
| `A stream connect had more refs than it subscribes` | the refs over the limit never refresh on that page | show fewer fragments on the page: both limits are fixed ([reference](reference.md#module-constants)) |
| `Live fragment ref '…' raised at connect` | that fragment isn't live until a later try succeeds; the page retries with growing pauses | fix the exception in the traceback, which is the app's own code or its database |

A write that never called `refresh()` logs nothing here: nobody told the package.
[Verify mode](spec/recipes.md#watching-verify-mode-in-production) finds those.

## Log lines that are not failures

- **`Cancel 3 running task(s), timeout graceful shutdown exceeded`**, an `ERROR` from uvicorn
  whenever it stops with tabs open: the timeout closing their streams, as it should.
  Chromium's console shows `ERR_INCOMPLETE_CHUNKED_ENCODING` for each, and the browser
  reconnects by itself.
- **`CancelledError exception in shielded future`**, with a traceback, on Python 3.14: someone
  left a page while its stream was connecting. Python logs it when the project has a
  middleware that isn't async-capable; with only async-capable middleware
  ([Django's docs](https://docs.djangoproject.com/en/stable/topics/http/middleware/#asynchronous-support))
  the line doesn't appear.

## nginx

This goes inside nginx's `http` block, for example as a file in `conf.d/`. Change the
upstream's address to where uvicorn listens, `server_name` to your domain, the certificate
to your own, and `/_live/` to the path you include the package's URLs at.

```nginx
# nginx in front of uvicorn: HTTP/2 and TLS to the browser, HTTP/1.1 to uvicorn. This file
# goes inside nginx's `http` block (the image includes it from conf.d/).
# The stream needs no buffering setting here: its `X-Accel-Buffering: no` stops nginx
# buffering it, and its heartbeat (25 s) comes well within `proxy_read_timeout` (60 s).
# `large_client_header_buffers` keeps its default (4 8k), which bounds the request line.

# At most 50 open streams per client address; every other request is unlimited.
limit_conn_zone $binary_remote_addr zone=streams:10m;

upstream django {
    # Where uvicorn listens. The tests run nginx in Docker and uvicorn on its host, port 16450;
    # on one machine this is 127.0.0.1 and uvicorn's --port.
    server host.docker.internal:16450;
    keepalive 16;
}

server {
    listen 443 ssl;
    http2 on;
    server_name localhost;

    # A browser speaks HTTP/2 only over TLS. The tests make a self-signed certificate when
    # the container starts (certificate.sh); a deployment names its own.
    ssl_certificate /etc/nginx/certs/localhost.crt;
    ssl_certificate_key /etc/nginx/certs/localhost.key;

    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    # The stream view: the path the package's URLs are included at, then `stream/`.
    location /_live/stream/ {
        limit_conn streams 50;
        limit_conn_status 429;
        proxy_pass http://django;
    }

    location / {
        proxy_pass http://django;
    }
}
```

The stream sends `X-Accel-Buffering: no`, so nginx passes each frame on as it comes, and
its heartbeat every 25 s keeps it within nginx's `proxy_read_timeout` (60 s). Keep
`large_client_header_buffers` at its default, or larger: the client keeps the stream's URL
within 6,000 bytes, which fits the default.

The block passes `/static/` to Django, because the tests' project serves its own static
files. Yours doesn't under uvicorn: add a location for them to the `server` block, unless
WhiteNoise serves them.

```
location /static/ {
    alias /path/to/STATIC_ROOT/;
}
```

## Caddy

Change `localhost` to your domain, and the upstream's address to where uvicorn listens.
Caddy gets a certificate for the domain and speaks HTTP/2 by default. As with nginx, the
block passes `/static/` to Django; inside the site block, before `reverse_proxy`, serve
your `STATIC_ROOT` unless WhiteNoise does:

```
handle_path /static/* {
	root * /path/to/STATIC_ROOT
	file_server
}
```

```caddyfile
# Caddy in front of uvicorn: HTTP/2 and TLS to the browser, HTTP/1.1 to uvicorn. Caddy
# flushes a `text/event-stream` response as it comes, so the stream needs nothing here.
# Unlike the nginx example, this sets no limit on open streams per client address: Caddy
# has none built in (docs/deployment.md, "A limit on streams per IP").

localhost {
	# A certificate from Caddy's own local CA, as it gives `localhost`; a deployment names
	# its domain instead, and Caddy gets a certificate for it.
	tls internal
	# Where uvicorn listens. The tests run Caddy in Docker and uvicorn on its host, port
	# 16450; on one machine this is 127.0.0.1 and uvicorn's --port.
	reverse_proxy host.docker.internal:16450
}
```

## A limit on streams per IP

The package doesn't limit how many streams one user or address opens, and each connect
runs `allowed()` for up to 200 refs ([security.md](spec/security.md#a-limit-on-concurrent-streams)).
Limit them at the proxy.

- **nginx:** the configuration above allows 50 open streams per client address, with
  `limit_conn_zone` and `limit_conn` on the stream's location only, and answers the next
  with 429. Over HTTP/2, nginx counts each request as a connection, so the limit counts
  streams, not browsers. Each tab holds one stream, and two for a moment while it rotates;
  refreshes and page loads aren't limited. Users behind one NAT, such as an office, share
  an address: raise the number to fit them. The browser reopens a refused stream after a
  pause and keeps trying.
- **Behind a load balancer or CDN,** nginx sees the balancer's address, and the limit
  applies to the whole site at once: past 50 streams every new tab's stream is refused.
  Let nginx read the client's address from the header the balancer sets, with
  `set_real_ip_from <the balancer's addresses>;` and
  `real_ip_header X-Forwarded-For;` in the `server` block, or set the limit on the
  balancer instead.
- **Caddy** has no limit on open connections built in. The `caddy-ratelimit` plugin, in a
  Caddy built with `xcaddy`, limits the rate of requests per address, which bounds how
  fast streams are opened rather than how many stay open. Otherwise, set the limit at the
  load balancer or firewall in front of Caddy.

## A Content Security Policy

The client's stream and its refreshes are requests to the page's own origin, and the client
is one static file with no inline script and no `eval`. So this policy costs the package
nothing:

```http
Content-Security-Policy: connect-src 'self'; script-src 'self'
```

Where `STATIC_URL` is on another origin, such as a CDN, add that origin to `script-src`.
Under `script-src 'self'`, htmx can't evaluate strings, so your own `hx-on` attributes,
`js:` values and event filters need `'unsafe-eval'` in it; the package's attributes use
none of them. With `connect-src 'self'`, the browser refuses a fetch, an XHR or an
EventSource to any other origin, whatever a script on the page asks, though not an image
or a form.

The client reads its configuration only from its own `<script>` element, so an element
injected into the page with `name="currentScript"` stops it rather than redirecting its
stream ([client.md](spec/client.md#subscribing)). Other properties of `document` can be
shadowed the same way, by the `name` of a form, image, embed, iframe or object, or by an
object's `id`. The client and htmx use some of them, such as `querySelectorAll`: an
injected `<form name="querySelectorAll">` or `<object id="querySelectorAll">` stops live
updates on that page. If your pages show HTML that users write, use a sanitiser that
strips `name` attributes, and `id` from `<object>` (or drops `<object>` elements).

## `STREAM_MAX_AGE` and the platform's request timeout

A stream rotates after `STREAM_MAX_AGE` seconds, randomised by ±20%, and the server closes
it 10 s after asking the browser to rotate. So a stream lasts at most `STREAM_MAX_AGE` ×
1.2 + 10 s: 1,090 s at the default of 900. The platform also counts the connect before it,
up to 5 s of it on the bus. A platform that ends requests sooner cuts the stream off first.
The browser reconnects and catches up, so nothing is lost, but every
tab then reconnects on the platform's schedule rather than a spread-out one, and a revoked
user keeps the subscription for as long as the platform's timeout rather than the
package's ([security.md](spec/security.md#trust-model), the revocation bound).

Keep the two together below the platform's request timeout. Cloud Run's defaults to 300 s,
so there either raise it to 1,100 s or more, or set `STREAM_MAX_AGE` to 230 or less, in
`LIVE_FRAGMENTS` ([settings.md](spec/settings.md#settings)). nginx and Caddy end no
stream that still sends heartbeats.
