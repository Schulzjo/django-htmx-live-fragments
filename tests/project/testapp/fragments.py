"""The test project's fragments, autodiscovered by `apps.ready()`."""

import uuid
from functools import cached_property
from typing import Any

from django_live_fragments import LiveFragment
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room
from tests.project.testapp.models import rooms_for
from tests.project.testapp.topics import note_topic


class NoteFragment(LiveFragment):
    name = "testapp.note"
    template = "testapp/_note.html"
    key_type = int

    def allowed(self) -> bool:
        return self.note is not None

    def refresh_on(self) -> list[str]:
        # What `services.rename_note` publishes.
        return [note_topic(self.key)]  # type: ignore[arg-type]

    def context(self) -> dict[str, Any]:
        return {"note": self.note}

    @cached_property
    def note(self) -> Note | None:
        if self.key is None:
            return None
        return Note.objects.filter(pk=self.key).first()


class RoomBase(LiveFragment):
    """A room, for its members only, looked up the recommended way (index.md, rule 1).

    It sets no `name`, so it is an abstract base and isn't registered.
    """

    template = "testapp/_room.html"

    def allowed(self) -> bool:
        return self.room is not None

    def context(self) -> dict[str, Any]:
        return {"room": self.room}

    @cached_property
    def room(self) -> Room | None:
        raise NotImplementedError


class RoomFragment(RoomBase):
    name = "testapp.room"
    key_type = int

    @cached_property
    def room(self) -> Room | None:
        # A key that is None finds nothing, like another user's key.
        return rooms_for(self.request.user).filter(pk=self.key).first()  # type: ignore[misc]


class RoomByUuidFragment(RoomBase):
    name = "testapp.room_by_uuid"
    key_type = uuid.UUID

    @cached_property
    def room(self) -> Room | None:
        return rooms_for(self.request.user).filter(uuid=self.key).first()  # type: ignore[misc]
