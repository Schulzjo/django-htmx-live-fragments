"""`refresh()`, the only publishing call (docs/spec/publishing.md)."""

import logging

from django.db import transaction

from django_live_fragments.backends import get_backend

logger = logging.getLogger("django_live_fragments")


def refresh(topic: str, using: str | None = None) -> None:
    """Publish `topic` once the current transaction on `using` commits; at once in autocommit."""
    transaction.on_commit(lambda: _publish(topic), using=using, robust=True)


def _publish(topic: str) -> None:
    # robust=True alone would log on django.db.backends.base, naming the lambda.
    try:
        get_backend().publish(topic)
    except Exception:
        logger.exception("refresh(%r) was not published", topic)
