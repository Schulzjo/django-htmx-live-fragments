"""The test project as an ASGI application: what uvicorn serves to the browser tests."""

from django.core.asgi import get_asgi_application

application = get_asgi_application()
