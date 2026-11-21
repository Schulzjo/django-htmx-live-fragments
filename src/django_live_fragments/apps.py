from django.apps import AppConfig
from django.utils.module_loading import autodiscover_modules


class LiveFragmentsConfig(AppConfig):
    name = "django_live_fragments"
    verbose_name = "Live fragments"

    def ready(self) -> None:
        # Fragments register when defined, so importing each app's module registers them.
        autodiscover_modules("fragments")
