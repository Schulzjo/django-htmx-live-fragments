"""Every form of callable `key_type` takes, as a type checker and the refresh view see it.

`uv run mypy` checks the classes below: a form the annotation refuses fails CI's type check.
See docs/spec/fragments.md#livefragment.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any
from typing import Self

import pytest
from django.test import Client

from django_live_fragments import LiveFragment

LIVEFRAGMENT = "fragments.md#livefragment"

KEY = "0b5e3c62-61f0-4b0e-9b5f-2a7d4c1e8f90"


class Opaque:
    """A class whose own `__new__` takes the key, as some value types do."""

    def __new__(cls, key: str) -> Self:
        if not key.startswith("o"):
            raise ValueError(key)
        instance = super().__new__(cls)
        instance.key = key
        return instance

    key: str

    def __str__(self) -> str:
        return self.key


def parse_even(key: str) -> int:
    value = int(key)
    if value % 2:
        raise ValueError(key)
    return value


class Parsers:
    @classmethod
    def lower(cls, key: str) -> str:
        if key != key.lower():
            raise ValueError(key)
        return key

    @staticmethod
    def upper(key: str) -> str:
        if key != key.upper():
            raise ValueError(key)
        return key


# The spec's example, as fragments.md prints it.
@dataclass(frozen=True)
class PriceKey:
    product_id: int
    currency: str

    @classmethod
    def parse(cls, key: str) -> PriceKey:
        product_id, currency = key.split("-")  # a ValueError makes the key malformed
        return cls(int(product_id), currency)

    def __str__(self) -> str:
        return f"{self.product_id}-{self.currency}"


class Shown(LiveFragment):
    template = "testapp/_probe.html"

    def allowed(self) -> bool:
        return True

    def context(self) -> dict[str, Any]:
        assert self.key is not None
        value = type(self).key_type(self.key)
        return {"n": f"{type(value).__name__}:{value}"}


def define_fragments() -> None:
    """One fragment per form; each line is also what mypy checks."""

    class ByInt(Shown):
        name = "forms.int"
        key_type = int

    class ByUuid(Shown):
        name = "forms.uuid"
        key_type = uuid.UUID

    class ByOwnNew(Shown):
        name = "forms.own_new"
        key_type = Opaque

    class ByFunction(Shown):
        name = "forms.function"
        key_type = parse_even

    class ByClassmethod(Shown):
        name = "forms.classmethod"
        key_type = Parsers.lower

    class ByStaticmethod(Shown):
        name = "forms.staticmethod"
        key_type = Parsers.upper

    class Price(Shown):
        name = "forms.price"
        key_type = PriceKey.parse


@pytest.mark.spec(LIVEFRAGMENT)
@pytest.mark.parametrize(
    ("name", "good", "shown", "bad"),
    [
        ("forms.int", "7", "int:7", "x"),
        ("forms.uuid", KEY, f"UUID:{KEY}", "7"),
        ("forms.own_new", "ok", "Opaque:ok", "no"),
        ("forms.function", "8", "int:8", "7"),
        ("forms.classmethod", "ab", "str:ab", "Ab"),
        ("forms.staticmethod", "AB", "str:AB", "Ab"),
        ("forms.price", "7-EUR", "PriceKey:7-EUR", "7"),
    ],
)
def test_each_form_of_key_type_serves_its_key(registry: None, name: str, good: str, shown: str, bad: str) -> None:
    define_fragments()

    served = Client().get(f"/_live/f/{name}/{good}/")
    refused = Client().get(f"/_live/f/{name}/{bad}/")

    assert served.status_code == HTTPStatus.OK
    assert f'id="n-{good}">{shown}</span>' in served.content.decode()
    assert refused.status_code == HTTPStatus.NOT_FOUND
