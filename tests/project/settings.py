"""The package's own test project. Tests never import the example app."""

import json
import os

from tests import htmx

SECRET_KEY = "tests-only-not-secret"  # noqa: S105
DEBUG = False
USE_TZ = True
ALLOWED_HOSTS = ["testserver", "127.0.0.1"]

INSTALLED_APPS = [
    # The board's `CardAdmin` (board/admin.py) runs in the real admin.
    "django.contrib.admin",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.messages",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "django_live_fragments",
    "tests.project.testapp",
    "tests.project.board",
]

MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Applies a browser test's plan to a probe fragment's refresh (testapp/probes.py).
    "tests.project.testapp.probes.probe_middleware",
]

ROOT_URLCONF = "tests.project.urls"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # A file, for servers that share one (tests/browser/serve.py): `:memory:` gives
        # every connection its own empty database.
        "NAME": os.environ.get("LF_TEST_DATABASE", ":memory:"),
    },
    # A second database, for refresh(using=…), which waits for its commit.
    "other": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    },
}

STATIC_URL = "static/"

# The htmx the base template loads; an unknown version stops the server from starting.
LF_TEST_HTMX = htmx.requested()

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "tests.project.testapp.context_processors.htmx",
            ],
        },
    },
]

# Errors and warnings go to stderr, where pytest shows them with the test that failed, also
# from the server the browser tests run against. Django's default mails them when not DEBUG.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"stderr": {"class": "logging.StreamHandler"}},
    "loggers": {"django": {"handlers": ["stderr"], "level": "WARNING"}},
}

# A process a test starts, such as a management command, is pointed at a bus this way.
if "LF_TEST_LIVE_FRAGMENTS" in os.environ:
    LIVE_FRAGMENTS = json.loads(os.environ["LF_TEST_LIVE_FRAGMENTS"])
