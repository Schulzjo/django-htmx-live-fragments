"""`refresh()`, the only publishing call (docs/spec/publishing.md)."""

import logging
from time import monotonic

from django.db import transaction

from django_live_fragments import conf
from django_live_fragments.backends import get_backend

logger = logging.getLogger("django_live_fragments")

_RECORD = "_live_fragments_commit"


def refresh(topic: str, using: str | None = None) -> None:
    """Publish `topic` once the current transaction on `using` commits; at once in autocommit."""
    if not isinstance(topic, str):
        # Raised here, not in the publish after the commit, so the traceback names the caller.
        msg = f"refresh() takes a topic that is a str, not {type(topic).__name__}."  # type: ignore[unreachable]
        raise TypeError(msg)
    commit = _current_commit(using)
    transaction.on_commit(lambda: commit.publish(topic), using=using, robust=True)


def _current_commit(using: str | None) -> "_Commit":
    # The record lives on the connection, which belongs to one thread.
    connection = transaction.get_connection(using)
    commit = getattr(connection, _RECORD, None)
    if commit is None:
        commit = _Commit(connection)
        setattr(connection, _RECORD, commit)
    return commit


class _Commit:
    """What one commit has sent, filled only as its callbacks run.

    A callback dropped with its savepoint leaves no trace, and the first callback that runs
    lets the record go, so a refresh() after it belongs to the next commit.
    """

    def __init__(self, connection: object) -> None:
        self._connection = connection
        self._sent: set[str] = set()
        self._failing_since: float | None = None

    def publish(self, topic: str) -> None:
        if getattr(self._connection, _RECORD, None) is self:
            delattr(self._connection, _RECORD)
        if topic in self._sent:
            return
        self._sent.add(topic)
        if self._failing_since is not None and monotonic() - self._failing_since >= 2 * conf.LIVENESS_INTERVAL:
            logger.error("refresh(%r) was not published: this commit's publishes kept failing", topic)
            return
        started = monotonic()
        if _publish(topic):
            self._failing_since = None
        elif self._failing_since is None:
            self._failing_since = started


def _publish(topic: str) -> bool:
    # robust=True alone would log on django.db.backends.base, naming the lambda.
    try:
        get_backend().publish(topic)
    except Exception:
        logger.exception("refresh(%r) was not published", topic)
        return False
    return True
