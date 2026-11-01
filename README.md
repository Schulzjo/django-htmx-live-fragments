# django-htmx-live-fragments

Server-rendered Django fragments that refresh live when your data changes.

You declare a fragment, render it with a template tag, and publish a topic where your data
changes. Every browser showing a fragment subscribed to that topic re-fetches it through an
ordinary Django view — with your own auth — over one server-sent-events stream per page.
No polling, no full page reload, no client-side state.

> **Status: pre-alpha.** Nothing here is usable yet. The API is being built and will change
> without notice until 0.1.0.

## Requirements

- Python 3.12+
- Django 5.2 LTS, 6.0 or 6.1
- An ASGI server

## License

BSD-3-Clause. See
[LICENSE](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/LICENSE).
