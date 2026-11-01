from importlib.metadata import version

from django.apps import apps
from django.core.management import call_command

import django_live_fragments


def test_the_version_has_one_source() -> None:
    assert version("django-htmx-live-fragments") == django_live_fragments.__version__


def test_the_app_is_installed() -> None:
    assert apps.is_installed("django_live_fragments")


def test_system_checks_pass() -> None:
    call_command("check", fail_level="WARNING")
