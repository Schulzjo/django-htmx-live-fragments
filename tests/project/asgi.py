"""The test project as an ASGI application: what uvicorn serves to the browser tests, with
streams a test can hold back (`tests/project/held.py`)."""

import os

from django.core.asgi import get_asgi_application

from tests.project.held import held

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.project.settings")

application = held(get_asgi_application())
