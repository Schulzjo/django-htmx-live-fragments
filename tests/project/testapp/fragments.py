"""The test project's fragments, autodiscovered by `apps.ready()`."""

from functools import cached_property
from typing import Any

from django_live_fragments import LiveFragment
from tests.project.testapp.models import Note


class NoteFragment(LiveFragment):
    name = "testapp.note"
    template = "testapp/_note.html"
    key_type = int

    def allowed(self) -> bool:
        return self.note is not None

    def context(self) -> dict[str, Any]:
        return {"note": self.note}

    @cached_property
    def note(self) -> Note | None:
        if self.key is None:
            return None
        return Note.objects.filter(pk=self.key).first()
