"""`{% live_fragment %}`, a fragment's first paint seeded from the view's query, and
`{% live_fragments_js %}`, the client's script tag.

See docs/spec/fragments.md#the-template-tags and docs/spec/fragments.md#seeding.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from django import template
from django.template.base import token_kwargs
from django.templatetags.static import static
from django.urls import reverse
from django.utils import functional
from django.utils.html import format_html
from django.utils.safestring import SafeString

from django_live_fragments import conf
from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import is_allowed
from django_live_fragments.fragments import ref_is_well_formed
from django_live_fragments.fragments import requires_key
from django_live_fragments.rendering import render_fragment

if TYPE_CHECKING:
    from django.template.base import FilterExpression
    from django.template.base import Parser
    from django.template.base import Token

    from django_live_fragments.fragments import LiveFragment

register = template.Library()

# Neither subclasses the other, and neither defines __set__, so an instance value shadows both.
CACHED_PROPERTIES = (functools.cached_property, functional.cached_property)


@register.simple_tag
def live_fragments_js(*, verify: object = False) -> SafeString:
    """`{% live_fragments_js [verify=…] %}`: the client's script tag, whose attributes are its whole configuration."""
    return format_html(
        '<script src="{}" defer data-lf-stream-url="{}" data-lf-heartbeat="{}"{}></script>',
        static("live_fragments/client.js"),
        reverse("django_live_fragments:stream"),
        conf.live_settings().HEARTBEAT_SECONDS,
        SafeString(" data-lf-verify") if verify else "",
    )


@register.tag("live_fragment")
def live_fragment(parser: Parser, token: Token) -> LiveFragmentNode:
    """`{% live_fragment "<name>" [key=…] [seed=…]… %}`; every argument resolves at render."""
    bits = token.split_contents()
    if len(bits) < 2:  # noqa: PLR2004
        msg = f"{bits[0]} takes the fragment's name first."
        raise template.TemplateSyntaxError(msg)
    arguments = token_kwargs(bits[2:], parser, support_legacy=False)
    if len(arguments) != len(bits) - 2:
        msg = f"{bits[0]} takes the name, then only key=… and seed=… arguments."
        raise template.TemplateSyntaxError(msg)
    key = arguments.pop("key", None)
    return LiveFragmentNode(parser.compile_filter(bits[1]), key, arguments)


class LiveFragmentNode(template.Node):
    def __init__(
        self, name: FilterExpression, key: FilterExpression | None, seeds: dict[str, FilterExpression]
    ) -> None:
        self.name = name
        self.key = key
        self.seeds = seeds

    def render(self, context: template.Context) -> SafeString:
        request = getattr(context, "request", None)
        name = self.name.resolve(context)
        if request is None:
            msg = (
                f"{{% live_fragment {name!r} %}} needs the request: "
                "render the template with it, as render(request, …) does."
            )
            raise template.TemplateSyntaxError(msg)
        cls = fragment_class(name) if isinstance(name, str) else None
        if cls is None:
            msg = f"No live fragment is named {name!r}."
            raise template.TemplateSyntaxError(msg)
        if self.key is None and requires_key(cls):
            msg = f"{cls.name!r} sets key_type, so it needs key=… (docs/spec/wire-format.md#refs-and-keys)."
            raise template.TemplateSyntaxError(msg)
        key = None if self.key is None else _checked_key(cls, self.key.resolve(context))
        fragment = cls(request, key)
        for seed, value in self.seeds.items():
            if not _is_cached_property(cls, seed):
                msg = f"{cls.name!r} can't be seeded with {seed!r}: only a cached_property of the fragment can."
                raise template.TemplateSyntaxError(msg)
            setattr(fragment, seed, value.resolve(context))
        if not is_allowed(fragment):
            return SafeString()
        return render_fragment(fragment)


def _checked_key(cls: type[LiveFragment], value: object) -> str:
    # None is an unsaved object or a mistyped variable: an unkeyed fragment omits `key`.
    key = "" if value is None else str(value)
    if not ref_is_well_formed(cls, key):
        msg = f"{value!r} is not a well-formed key for {cls.name!r} (docs/spec/wire-format.md#refs-and-keys)."
        raise template.TemplateSyntaxError(msg)
    return key


def _is_cached_property(cls: type[LiveFragment], name: str) -> bool:
    # The first class in the MRO that defines the name decides, as attribute lookup does.
    for klass in cls.__mro__:
        if name in vars(klass):
            return isinstance(vars(klass)[name], CACHED_PROPERTIES)
    return False
