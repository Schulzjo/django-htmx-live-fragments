"""`refresh()`, `get_backend()`, and where a publish comes from (docs/spec/publishing.md)."""

from __future__ import annotations

import dataclasses
import functools
import logging
import threading
import time
import weakref
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import signals as model_signals
from django.dispatch import Signal
from django.test import override_settings

from django_live_fragments import backends
from django_live_fragments import conf
from django_live_fragments import publishing
from django_live_fragments.backends.memory import MemoryBackend
from tests.backends import BusError
from tests.backends import RecordingBackend
from tests.backends import SlowBackend
from tests.project.testapp.models import Note
from tests.project.testapp.topics import note_topic

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from django.test import Client

    Capture = Callable[..., AbstractContextManager[list[Callable[[], object]]]]

REFRESH = "publishing.md#refreshtopic-str-using-str--none--none---none"
WHERE = "publishing.md#publish-where-the-change-happens"


@pytest.fixture
def recording() -> Iterator[RecordingBackend]:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        backend = backends.get_backend()
        assert isinstance(backend, RecordingBackend)
        yield backend


@pytest.mark.spec(REFRESH)
@pytest.mark.required("on-commit")
@pytest.mark.django_db
def test_refresh_sends_nothing_until_the_outermost_commit(
    recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with transaction.atomic():
            with transaction.atomic():
                publishing.refresh("room:2")
            assert recording.published == []
        assert recording.published == []

    assert recording.published == ["room:2"]
    assert len(callbacks) == 1


def _refresh_then_raise(topic: str) -> None:
    with transaction.atomic():
        publishing.refresh(topic)
        raise RuntimeError


@pytest.mark.spec(REFRESH)
@pytest.mark.required("on-commit")
@pytest.mark.django_db(transaction=True)
def test_a_rollback_publishes_nothing(recording: RecordingBackend) -> None:
    with pytest.raises(RuntimeError):
        _refresh_then_raise("raised")
    with transaction.atomic():
        publishing.refresh("set-rollback")
        transaction.set_rollback(True)
    with transaction.atomic():
        publishing.refresh("committed")
        with pytest.raises(RuntimeError):
            _refresh_then_raise("rolled-back-savepoint")

    assert recording.published == ["committed"]


@pytest.mark.spec(REFRESH)
@pytest.mark.parametrize(
    "backend", ["tests.backends.RecordingBackend", "django_live_fragments.backends.pubsub.PubSubBackend"]
)
@pytest.mark.parametrize("topic", [123, None, b"room:1", ["room:1"]])
@pytest.mark.django_db
def test_a_topic_that_is_not_a_str_raises_at_the_call(
    backend: str, topic: object, django_capture_on_commit_callbacks: Capture
) -> None:
    with (
        override_settings(LIVE_FRAGMENTS={"BACKEND": backend}),
        django_capture_on_commit_callbacks(execute=True) as callbacks,
        transaction.atomic(),
        pytest.raises(TypeError, match=r"^refresh\(\) takes a topic that is a str, not "),
    ):
        publishing.refresh(topic)  # type: ignore[arg-type]

    assert callbacks == []


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db
def test_a_str_subclass_is_a_topic(recording: RecordingBackend, django_capture_on_commit_callbacks: Capture) -> None:
    class Topic(str):
        __slots__ = ()

    with django_capture_on_commit_callbacks(execute=True):
        publishing.refresh(Topic("room:3"))

    assert recording.published == ["room:3"]


@pytest.mark.spec(REFRESH)
@pytest.mark.required("on-commit")
@pytest.mark.django_db(transaction=True)
def test_without_a_transaction_refresh_publishes_at_once(recording: RecordingBackend) -> None:
    publishing.refresh("webhook")

    assert recording.published == ["webhook"]


@pytest.mark.spec(REFRESH)
@pytest.mark.required("on-commit")
@pytest.mark.django_db
def test_a_topic_refreshed_500_times_in_one_commit_is_sent_once(
    recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        for _ in range(500):
            publishing.refresh("room:2")
        publishing.refresh("room:3")

    assert recording.published == ["room:2", "room:3"]


def _refresh_in_a_savepoint_that_rolls_back(topic: str) -> None:
    with pytest.raises(RuntimeError):
        _refresh_then_raise(topic)


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_a_call_in_a_rolled_back_savepoint_suppresses_neither_an_earlier_nor_a_later_one(
    recording: RecordingBackend,
) -> None:
    with transaction.atomic():
        publishing.refresh("earlier")
        _refresh_in_a_savepoint_that_rolls_back("earlier")
        _refresh_in_a_savepoint_that_rolls_back("later")
        publishing.refresh("later")
        _refresh_in_a_savepoint_that_rolls_back("dropped")

    assert recording.published == ["earlier", "later"]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_after_a_rollback_the_next_transaction_sends(recording: RecordingBackend) -> None:
    with transaction.atomic():
        publishing.refresh("room:2")
        transaction.set_rollback(True)
    with transaction.atomic():
        publishing.refresh("room:2")

    assert recording.published == ["room:2"]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_two_commits_send_twice(recording: RecordingBackend) -> None:
    for _ in range(2):
        with transaction.atomic():
            publishing.refresh("room:2")
            publishing.refresh("room:2")

    assert recording.published == ["room:2", "room:2"]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_in_autocommit_every_call_sends(recording: RecordingBackend) -> None:
    publishing.refresh("room:2")
    publishing.refresh("room:2")

    assert recording.published == ["room:2", "room:2"]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_a_refresh_from_an_on_commit_hook_after_the_send_goes_out_again(recording: RecordingBackend) -> None:
    with transaction.atomic():
        publishing.refresh("room:2")
        transaction.on_commit(lambda: publishing.refresh("room:2"))

    assert recording.published == ["room:2", "room:2"]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True, databases={"default", "other"})
def test_two_databases_dont_share_what_was_sent(recording: RecordingBackend) -> None:
    with transaction.atomic(), transaction.atomic(using="other"):
        publishing.refresh("room:2")
        publishing.refresh("room:2", using="other")

    assert recording.published == ["room:2", "room:2"]


class _FailingUntil(MemoryBackend):
    """Fails each publish after advancing a fake clock, except the topics in `succeed`."""

    def __init__(self, clock: list[float], step: float, succeed: set[str]) -> None:
        super().__init__()
        self.clock, self.step, self.succeed = clock, step, succeed
        self.tried: list[str] = []

    def publish(self, topic: str) -> None:
        self.tried.append(topic)
        self.clock[0] += self.step
        if topic not in self.succeed:
            raise BusError(topic)


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_failed_publishes_hold_one_commit_for_at_most_twice_the_liveness_interval(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [1000.0]
    # Each failed publish takes 7 s, far from the 10 s an off-by-one interval would give.
    backend = _FailingUntil(clock, 7.0, succeed={"ok"})
    monkeypatch.setattr(publishing, "get_backend", lambda: backend)
    monkeypatch.setattr(publishing, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 10.0)

    with caplog.at_level(logging.ERROR), transaction.atomic():
        # Failing 7, 14, 21 s: the fourth is past 20 s and not tried.
        for topic in ["a", "b", "c", "d", "e"]:
            publishing.refresh(topic)

    assert backend.tried == ["a", "b", "c"]
    skipped = [r for r in caplog.records if r.exc_info is None]
    assert [(r.name, r.levelname) for r in skipped] == [("django_live_fragments", "ERROR")] * 2
    assert "'d'" in skipped[0].getMessage()
    assert "'e'" in skipped[1].getMessage()


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_a_success_in_between_resets_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    backend = _FailingUntil(clock, 7.0, succeed={"ok"})
    monkeypatch.setattr(publishing, "get_backend", lambda: backend)
    monkeypatch.setattr(publishing, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 10.0)

    with transaction.atomic():
        for topic in ["a", "b", "ok", "c", "d", "e", "f"]:
            publishing.refresh(topic)

    assert backend.tried == ["a", "b", "ok", "c", "d", "e"]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_the_next_commit_starts_with_a_fresh_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    backend = _FailingUntil(clock, 7.0, succeed=set())
    monkeypatch.setattr(publishing, "get_backend", lambda: backend)
    monkeypatch.setattr(publishing, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 10.0)

    for prefix in ["x", "y"]:
        with transaction.atomic():
            for n in range(4):
                publishing.refresh(f"{prefix}{n}")

    assert backend.tried == ["x0", "x1", "x2", "y0", "y1", "y2"]


@pytest.mark.spec(REFRESH)
@pytest.mark.required("on-commit")
@pytest.mark.django_db(transaction=True, databases={"default", "other"})
def test_using_waits_for_that_databases_commit(recording: RecordingBackend) -> None:
    with transaction.atomic(using="other"):
        publishing.refresh("waits-for-other", using="other")
        assert recording.published == []
    assert recording.published == ["waits-for-other"]

    # A transaction open on `default` doesn't hold back a publish that waits for `other`.
    with transaction.atomic():
        publishing.refresh("other-in-autocommit", using="other")
        assert recording.published == ["waits-for-other", "other-in-autocommit"]


@pytest.mark.spec(REFRESH)
@pytest.mark.required("on-commit")
@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_refresh_from_async_code_through_sync_to_async(recording: RecordingBackend) -> None:
    await sync_to_async(publishing.refresh)("from-async")

    assert recording.published == ["from-async"]


@pytest.mark.spec(REFRESH)
@pytest.mark.required("robust publish")
@pytest.mark.django_db(transaction=True)
def test_a_failed_publish_logs_the_topic_and_the_request_succeeds(
    client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    note = Note.objects.create(title="old")

    with (
        override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RaisingBackend"}),
        caplog.at_level(logging.ERROR),
    ):
        response = client.post(f"/notes/{note.pk}/rename/", {"title": "new"})

    assert response.status_code == HTTPStatus.OK
    note.refresh_from_db()
    assert note.title == "new"
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert [(record.name, record.levelname) for record in errors] == [("django_live_fragments", "ERROR")]
    assert repr(note_topic(note.pk)) in errors[0].getMessage()
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[0] is BusError


@pytest.mark.spec(REFRESH)
@pytest.mark.required("robust publish")
@pytest.mark.django_db(transaction=True)
def test_robust_on_commit_is_the_backstop(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def failing_publish(topic: str) -> None:
        msg = f"{topic}: logging itself failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(publishing, "_publish", failing_publish)

    with caplog.at_level(logging.ERROR):
        publishing.refresh("room:2")

    assert [record.name for record in caplog.records] == ["django.db.backends.base"]


@pytest.mark.spec("backends.md#the-two-backends")
def test_get_backend_is_built_from_the_settings_and_again_after_they_change() -> None:
    first = backends.get_backend()

    assert type(first) is MemoryBackend
    assert backends.get_backend() is first
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        assert type(backends.get_backend()) is RecordingBackend
    after = backends.get_backend()
    assert type(after) is MemoryBackend
    assert after is not first

    # Equal settings again are still a change: the backend is new, with nothing carried over.
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        earlier = backends.get_backend()
        earlier.publish("room:2")
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        later = backends.get_backend()
        assert isinstance(later, RecordingBackend)
        assert later is not earlier
        assert later.published == []


@pytest.mark.spec("backends.md#the-two-backends")
def test_get_backend_builds_one_backend_for_concurrent_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SlowBackend, "built", 0)
    callers = 8
    start = threading.Barrier(callers)
    got: list[object] = []

    def call() -> None:
        start.wait()
        got.append(backends.get_backend())

    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.SlowBackend"}):
        threads = [threading.Thread(target=call) for _ in range(callers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert len(got) == callers
    assert len({id(backend) for backend in got}) == 1
    assert SlowBackend.built == 1


@pytest.mark.spec("backends.md#the-two-backends")
def test_get_backend_builds_one_backend_while_callers_race_through_the_settings_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fields = dataclasses.fields

    def slow_fields(*args: Any) -> Any:
        time.sleep(0.02)
        return read_fields(*args)

    # Reading the settings is what is slow now, not building the backend.
    monkeypatch.setattr(conf, "fields", slow_fields)
    callers = 8
    start = threading.Barrier(callers)
    got: list[object] = []

    def call() -> None:
        start.wait()
        got.append(backends.get_backend())

    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        threads = [threading.Thread(target=call) for _ in range(callers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        got.append(backends.get_backend())

    assert len(got) == callers + 1
    assert len({id(backend) for backend in got}) == 1


@pytest.mark.spec("backends.md#the-two-backends")
def test_get_backend_builds_one_backend_while_another_reader_is_mid_read(monkeypatch: pytest.MonkeyPatch) -> None:
    read_fields = dataclasses.fields
    reading = threading.Event()

    def slow_fields(*args: Any) -> Any:
        if threading.current_thread() is reader:
            reading.set()
            time.sleep(0.1)
        return read_fields(*args)

    # Another reader of the settings (the stream) is mid-read while get_backend() builds.
    monkeypatch.setattr(conf, "fields", slow_fields)
    reader = threading.Thread(target=conf.live_settings)
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        reader.start()
        assert reading.wait(2)
        first = backends.get_backend()
        reader.join()
        assert backends.get_backend() is first


def _model_signal_receivers_from(prefix: str) -> list[str]:
    found = []
    for name, signal in vars(model_signals).items():
        if not isinstance(signal, Signal):
            continue
        for entry in signal.receivers:
            reference = entry[1]
            receiver = reference() if isinstance(reference, weakref.ReferenceType) else reference
            # A functools.partial has no __module__ of its own; the function it wraps does.
            module = getattr(getattr(receiver, "func", receiver), "__module__", None) or ""
            if module.startswith(prefix):
                found.append(f"{name}: {module}.{getattr(receiver, '__qualname__', receiver)}")
    return found


@pytest.mark.spec(WHERE)
def test_the_package_connects_no_receiver_to_a_model_signal() -> None:
    def receiver(**kwargs: object) -> None:
        pass

    wrapped = functools.partial(receiver, extra=1)

    # The search sees a receiver when there is one, a partial included.
    model_signals.post_save.connect(receiver, sender=Note)
    model_signals.pre_save.connect(wrapped, sender=Note, weak=False)
    try:
        found = _model_signal_receivers_from(__name__)
        assert {entry.partition(":")[0] for entry in found} == {"post_save", "pre_save"}
    finally:
        model_signals.post_save.disconnect(receiver, sender=Note)
        model_signals.pre_save.disconnect(wrapped, sender=Note)

    assert _model_signal_receivers_from("django_live_fragments") == []


@pytest.mark.spec(WHERE)
@pytest.mark.django_db
def test_a_service_test_patches_refresh_where_the_service_imports_it() -> None:
    from tests.project.testapp import services

    note = Note.objects.create(title="old")

    with mock.patch("tests.project.testapp.services.refresh") as refresh:
        services.rename_note(note, "new")

    assert refresh.call_args_list == [mock.call(note_topic(note.pk))]


@pytest.mark.spec("index.md#the-package-in-one-paragraph")
@pytest.mark.required("unpublished write")
@pytest.mark.django_db
def test_queryset_update_refreshes_nothing(
    recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    from tests.project.testapp import services

    note = Note.objects.create(title="old")

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        changed = services.rename_notes(Note.objects.filter(pk=note.pk), "by update")

    assert changed == 1
    assert Note.objects.get(pk=note.pk).title == "by update"
    assert callbacks == []
    assert recording.published == []

    # The same note, written through the service that calls refresh(), is published.
    with django_capture_on_commit_callbacks(execute=True):
        services.rename_note(note, "by save")
    assert recording.published == [note_topic(note.pk)]


@pytest.mark.spec(REFRESH)
@pytest.mark.django_db(transaction=True)
def test_the_bound_holds_from_exactly_twice_the_liveness_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    backend = _FailingUntil(clock, 10.0, succeed=set())
    monkeypatch.setattr(publishing, "get_backend", lambda: backend)
    monkeypatch.setattr(publishing, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 10.0)

    with transaction.atomic():
        for topic in ["a", "b", "c"]:
            publishing.refresh(topic)

    assert backend.tried == ["a", "b"]


@pytest.mark.spec("acceptance.md#fault-injection")
@pytest.mark.django_db(transaction=True)
def test_a_topic_refreshed_three_times_on_a_failing_bus_is_tried_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _FailingUntil([0.0], 0.0, succeed=set())
    monkeypatch.setattr(publishing, "get_backend", lambda: backend)

    with caplog.at_level(logging.ERROR), transaction.atomic():
        for _ in range(3):
            publishing.refresh("room:2")

    assert backend.tried == ["room:2"]
    assert [(r.name, r.levelname) for r in caplog.records] == [("django_live_fragments", "ERROR")]
