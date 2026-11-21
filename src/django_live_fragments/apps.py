from django.apps import AppConfig
from django.core.signals import request_started
from django.utils.module_loading import autodiscover_modules

from django_live_fragments.rendering import stamp_request_start


class LiveFragmentsConfig(AppConfig):
    name = "django_live_fragments"
    verbose_name = "Live fragments"

    def ready(self) -> None:
        # Fragments register when defined, so importing each app's module registers them.
        autodiscover_modules("fragments")
        # Registers the system checks (settings.md#system-checks).
        from django_live_fragments import checks  # noqa: F401, PLC0415

        # Before any middleware or view: data-lf-at is the request's start (fragments.md#one-render-path).
        request_started.connect(stamp_request_start, dispatch_uid="django_live_fragments.request_start")
