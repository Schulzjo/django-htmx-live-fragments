"""`LiveFragment`, the registry it joins by being defined, and the key check.

See docs/spec/fragments.md and docs/spec/wire-format.md#refs-and-keys.
"""

from __future__ import annotations

import inspect
import re
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar

from django.core.exceptions import ImproperlyConfigured
from django.core.exceptions import ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest

NAME_FORMAT = re.compile(r"[a-z0-9_]+(\.[a-z0-9_]+)*")
KEY_FORMAT = re.compile(r"[A-Za-z0-9_-]{1,64}")
TAG_FORMAT = re.compile(r"[a-z][a-z0-9-]*")

registry: dict[str, type[LiveFragment]] = {}


class LiveFragment:
    """A server-rendered fragment that refreshes when one of its topics is published."""

    name: ClassVar[str]
    template: ClassVar[str]
    # Not `Callable[[str], object]`: mypy binds that like a method and refuses a classmethod,
    # a staticmethod or a class with its own `__new__` as the value.
    key_type: ClassVar[Callable[..., object]] = str
    tag: ClassVar[str] = "div"

    def __init__(self, request: HttpRequest, key: str | None = None) -> None:
        self.request = request
        self.key = key

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not _matches(TAG_FORMAT, cls.tag):
            msg = f"{_path(cls)}.tag must match {TAG_FORMAT.pattern}, not {cls.tag!r}."
            raise ImproperlyConfigured(msg)
        # An inherited name leaves the class abstract, so a fragment can be subclassed.
        if "name" in cls.__dict__:
            _register(cls)

    def allowed(self) -> bool:
        """Whether this request may see the fragment; every registered fragment overrides it."""
        raise NotImplementedError

    def refresh_on(self) -> list[str]:
        """The topics whose publish refreshes this fragment."""
        return []

    def context(self) -> dict[str, Any]:
        """The template's context, besides `fragment` and `key`."""
        return {}

    def version(self) -> str | None:
        """A string that changes whenever the data shown changes, for verify mode."""
        return None


def is_allowed(fragment: LiveFragment) -> bool:
    """Whether the request may see `fragment`: its `allowed()`, which must return `True` or `False`.

    Anything else raises `ImproperlyConfigured`: a coroutine, a generator or an uncalled method is
    truthy, and would let everyone in.
    """
    result: object = fragment.allowed()
    if result is True or result is False:
        return result
    refuse_awaitable(result)
    msg = f"{fragment.name}: allowed() returned {type(result).__name__}, not True or False."
    raise ImproperlyConfigured(msg)


def refuse_awaitable(value: object) -> None:
    """Closes a coroutine the package won't await, so that it warns of nothing."""
    if inspect.iscoroutine(value):
        value.close()


def fragment_class(name: str) -> type[LiveFragment] | None:
    """The fragment registered under `name`, or `None`."""
    return registry.get(name)


def ref_is_well_formed(cls: type[LiveFragment], key: str | None) -> bool:
    """Whether `key` matches the key format and round-trips through `cls.key_type`; for no key
    (`None`), whether `cls` can do without one.

    Any exception from `key_type` other than the three of a malformed key propagates.
    """
    if key is None:
        return not requires_key(cls)
    if not _matches(KEY_FORMAT, key):
        return False
    try:
        value = cls.key_type(key)
    except (ValueError, TypeError, ValidationError):
        return False
    return str(value) == key


def requires_key(cls: type[LiveFragment]) -> bool:
    """Whether `cls` sets `key_type`, itself or in a base: `str` counts, the default doesn't."""
    setter = next(klass for klass in cls.__mro__ if "key_type" in vars(klass))
    return setter is not LiveFragment


def _register(cls: type[LiveFragment]) -> None:
    if not _matches(NAME_FORMAT, cls.name):
        msg = f"{_path(cls)}.name must match {NAME_FORMAT.pattern}, not {cls.name!r}."
        raise ImproperlyConfigured(msg)
    if cls.allowed is LiveFragment.allowed:
        msg = f"{_path(cls)} must override allowed(); `return True` makes it public."
        raise ImproperlyConfigured(msg)
    # The package calls each hook without awaiting it: an async one returns a truthy coroutine.
    for hook in (*_HOOKS, "key_type"):
        method = getattr(cls, hook)
        if inspect.iscoroutinefunction(method) or inspect.isasyncgenfunction(method):
            msg = f"{_path(cls)}.{hook}() is async; the package calls it synchronously."
            raise ImproperlyConfigured(msg)
    key_type: object = cls.key_type
    if not callable(key_type):
        msg = f"{_path(cls)}.key_type must be callable, not {key_type!r}."
        raise ImproperlyConfigured(msg)
    existing = registry.get(cls.name)
    # The same class again is a module reload; the same file under two module paths isn't.
    if existing is not None and _identity(existing) != _identity(cls):
        msg = (
            f"Two fragments are named {cls.name!r}: {_in_module(existing)} and {_in_module(cls)}. "
            "If both are one module imported under two paths, check sys.path."
        )
        raise ImproperlyConfigured(msg)
    registry[cls.name] = cls


# Every method a subclass overrides, found by walking the class so that a new one is covered.
_HOOKS = tuple(
    name for name, value in vars(LiveFragment).items() if not name.startswith("_") and inspect.isfunction(value)
)


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _path(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _in_module(cls: type) -> str:
    return f"`{cls.__qualname__}` in module `{cls.__module__}`"


def _identity(cls: type) -> tuple[str, str]:
    # A pair, not the dotted path: `chat.views` + `C` and `chat` + `views.C` join alike.
    return (cls.__module__, cls.__qualname__)
