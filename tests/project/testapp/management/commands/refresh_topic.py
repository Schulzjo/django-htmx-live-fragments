"""`manage.py refresh_topic <topic>`: a publish from a process that is not a web worker."""

from typing import Any

from django.core.management.base import BaseCommand
from django.core.management.base import CommandParser

from django_live_fragments import refresh


class Command(BaseCommand):
    help = "Calls refresh() for one topic."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("topic")

    def handle(self, *args: Any, **options: Any) -> None:
        refresh(options["topic"])
