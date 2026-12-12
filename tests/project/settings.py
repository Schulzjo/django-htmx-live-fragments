"""The package's own test project. Tests never import the example app."""

import json
import os
from urllib.parse import urlsplit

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

DATABASES: dict[str, dict[str, object]] = {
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
# PostgreSQL instead, for a worker a test cuts off from its database through a proxy
# (tests/postgres.py): `postgres://user:password@host:port/name`.
if "LF_TEST_DATABASE_URL" in os.environ:
    _database = urlsplit(os.environ["LF_TEST_DATABASE_URL"])
    # A connect through a proxy that is down fails at once; this bounds one that hangs,
    # far inside the client's 30 s wait for a refresh.
    _options: dict[str, object] = {"connect_timeout": 5}
    # Django's connection pool, at most this many, for a worker of the capacity tier
    # (tests/capacity/): every request's thread borrows from it, and one that waits longer
    # than `timeout` for a connection fails.
    if "LF_TEST_DATABASE_POOL" in os.environ:
        _options["pool"] = {"min_size": 1, "max_size": int(os.environ["LF_TEST_DATABASE_POOL"]), "timeout": 10}
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _database.path.lstrip("/"),
        "USER": _database.username,
        "PASSWORD": _database.password,
        "HOST": _database.hostname,
        "PORT": _database.port,
        "OPTIONS": _options,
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
# The package's lines carry their level, which a test of an `ERROR` line asserts.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"level": {"format": "%(levelname)s: %(message)s"}},
    "handlers": {
        "stderr": {"class": "logging.StreamHandler"},
        "stderr_level": {"class": "logging.StreamHandler", "formatter": "level"},
    },
    "loggers": {
        "django": {"handlers": ["stderr"], "level": "WARNING"},
        # No level: it inherits the root's, which a test with `caplog` lowers.
        "django_live_fragments": {"handlers": ["stderr_level"]},
    },
}

# A process a test starts, such as a management command, is pointed at a bus this way.
if "LF_TEST_LIVE_FRAGMENTS" in os.environ:
    LIVE_FRAGMENTS = json.loads(os.environ["LF_TEST_LIVE_FRAGMENTS"])
