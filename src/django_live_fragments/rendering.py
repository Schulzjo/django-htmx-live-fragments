"""`render_fragment`, the only function that renders a fragment, and the request's start.

See docs/spec/fragments.md#one-render-path.
"""

from __future__ import annotations

import inspect
import time
from typing import TYPE_CHECKING
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html
from django.utils.html import format_html_join

from django_live_fragments.fragments import refuse_awaitable

if TYPE_CHECKING:
    from django.http import HttpRequest
    from django.utils.safestring import SafeString

    from django_live_fragments.fragments import LiveFragment

STARTED_AT = "django_live_fragments.started_at"

# Every inherited attribute that decides where a refresh goes or whether it is asked about,
# set on the wrapper and kept from its content: decision the-wrapper-is-closed-to-htmx-inheritance.
CLOSED_TO_HTMX = (
    ("hx-trigger", "lf:refresh consume"),
    ("hx-target", "this"),
    ("hx-swap", "outerHTML transition:false swap:0s"),
    ("hx-sync", "this:replace"),
    ("hx-select", "unset"),
    ("hx-select-oob", "unset"),
    ("hx-confirm", "unset"),
    ("hx-prompt", "unset"),
    ("hx-push-url", "false"),
    ("hx-replace-url", "false"),
    (
        "hx-disinherit",
        "hx-target hx-swap hx-sync hx-select hx-select-oob hx-confirm hx-prompt hx-push-url hx-replace-url",
    ),
)


def render_fragment(fragment: LiveFragment) -> SafeString:
    """The fragment's template, rendered with its request, inside the wrapper.

    The caller has checked the name and the key, and `allowed()` returned true.
    """
    context = {"fragment": fragment, "key": fragment.key, **fragment.context()}
    # Before the template renders: docs/spec/fragments.md#one-render-path says why.
    version: object = fragment.version()
    if inspect.isawaitable(version):
        refuse_awaitable(version)
        msg = f"{fragment.name}: version() returned {type(version).__name__}, which is never awaited."
        raise ImproperlyConfigured(msg)
    content = render_to_string(fragment.template, context, request=fragment.request)
    attributes: list[tuple[str, object]] = [("data-lf-fragment", fragment.name)]
    if fragment.key is not None:
        attributes.append(("data-lf-key", fragment.key))
    attributes.append(("data-lf-at", request_start(fragment.request)))
    if version is not None:
        attributes.append(("data-lf-version", version))
    args = [fragment.name] if fragment.key is None else [fragment.name, fragment.key]
    attributes.append(("hx-get", reverse("django_live_fragments:refresh", args=args)))
    attributes.extend(CLOSED_TO_HTMX)
    return format_html(
        "<{tag} {attributes}>{content}</{tag}>",
        tag=fragment.tag,
        attributes=format_html_join(" ", '{}="{}"', attributes),
        content=content,
    )


def request_start(request: HttpRequest) -> int:
    """When the request started, in ms; for a request that sent no `request_started`, now."""
    store = _store(request)
    if STARTED_AT not in store:
        store[STARTED_AT] = _now_ms()
    return int(store[STARTED_AT])


def stamp_request_start(
    *, scope: dict[str, Any] | None = None, environ: dict[str, Any] | None = None, **kwargs: object
) -> None:
    """The `request_started` receiver: stamps the dict the request will share, before the view runs."""
    store = scope if scope is not None else environ
    if store is not None:
        store[STARTED_AT] = _now_ms()


def _store(request: HttpRequest) -> dict[str, Any]:
    # An ASGIRequest holds the scope the receiver stamped; a WSGIRequest's META is its environ.
    scope = getattr(request, "scope", None)
    return scope if isinstance(scope, dict) else request.META


def _now_ms() -> int:
    return time.time_ns() // 1_000_000
