"""The package's system checks, registered when `apps.ready()` imports this module.

See docs/spec/settings.md#system-checks: four checks, and no more without a decision.
"""

from dataclasses import fields
from typing import Any

from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.template import TemplateDoesNotExist
from django.template import TemplateSyntaxError
from django.template.loader import get_template
from django.utils.module_loading import import_string

from django_live_fragments import conf
from django_live_fragments.backends.memory import MemoryBackend
from django_live_fragments.backends.pubsub import PubSubBackend
from django_live_fragments.backends.pubsub import _import_library
from django_live_fragments.fragments import LiveFragment
from django_live_fragments.fragments import registry


@checks.register
def check_templates(app_configs: Any, **kwargs: Any) -> list[checks.CheckMessage]:
    """E001: every registered fragment has a template that loads."""
    errors: list[checks.CheckMessage] = []
    for cls in registry.values():
        problem = _template_problem(cls)
        if problem is not None:
            msg = f"The live fragment {cls.name!r} ({cls.__module__}.{cls.__qualname__}) {problem}."
            errors.append(checks.Error(msg, id="django_live_fragments.E001"))
    return errors


def _template_problem(cls: type[LiveFragment]) -> str | None:
    # Loading, not rendering: a template that doesn't compile raises TemplateSyntaxError.
    template = getattr(cls, "template", None)
    if not isinstance(template, str) or not template:
        return "sets no template name"
    try:
        get_template(template)
    except TemplateDoesNotExist:
        return f"has template {template!r}, which no template loader finds"
    except TemplateSyntaxError as error:
        return f"has template {template!r}, which doesn't compile: {error}"
    return None


@checks.register
def check_backend(app_configs: Any, **kwargs: Any) -> list[checks.CheckMessage]:
    """E002: `BACKEND` is importable, and a `PubSubBackend` finds its client library."""
    backend = conf.live_settings().BACKEND
    try:
        imported = import_string(backend)
    except ImportError as error:
        msg = f"LIVE_FRAGMENTS['BACKEND'] is {backend!r}, which doesn't import: {error}"
        return [checks.Error(msg, id="django_live_fragments.E002")]
    if isinstance(imported, type) and issubclass(imported, PubSubBackend):
        # The client is picked as the backend picks it when it is built.
        try:
            _import_library(imported)
        except ImproperlyConfigured as error:
            msg = f"LIVE_FRAGMENTS['BACKEND'] is {backend!r}, which can't be built: {error}"
            return [checks.Error(msg, id="django_live_fragments.E002")]
    return []


@checks.register(deploy=True)
def check_memory_backend(app_configs: Any, **kwargs: Any) -> list[checks.CheckMessage]:
    """W001: `MemoryBackend` reaches only the streams of the process that publishes."""
    try:
        backend = import_string(conf.live_settings().BACKEND)
    except ImportError:
        return []  # E002 reports it.
    if not (isinstance(backend, type) and issubclass(backend, MemoryBackend)):
        return []
    msg = (
        "LIVE_FRAGMENTS['BACKEND'] is a MemoryBackend: with more than one worker process, "
        "a publish in one never reaches the streams on another."
    )
    hint = (
        "Use django_live_fragments.backends.pubsub.PubSubBackend, or, if the deployment "
        "really runs one process, add django_live_fragments.W001 to SILENCED_SYSTEM_CHECKS."
    )
    return [checks.Warning(msg, hint=hint, id="django_live_fragments.W001")]


@checks.register
def check_unknown_keys(app_configs: Any, **kwargs: Any) -> list[checks.CheckMessage]:
    """W002: `LIVE_FRAGMENTS` holds a key the package doesn't read."""
    known = ", ".join(field.name for field in fields(conf.Settings))
    return [
        checks.Warning(
            f"LIVE_FRAGMENTS has the key {key!r}, which the package doesn't read.",
            hint=f"A typo, or a removed setting. The keys it reads are {known}.",
            id="django_live_fragments.W002",
        )
        for key in conf.unknown_keys()
    ]
