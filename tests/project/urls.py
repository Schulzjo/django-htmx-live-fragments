from django.contrib.staticfiles.views import serve
from django.urls import URLPattern
from django.urls import URLResolver
from django.urls import include
from django.urls import path
from django.urls import re_path

from tests.project.testapp import probes
from tests.project.testapp import views

urlpatterns: list[URLPattern | URLResolver] = [
    path("_live/", include("django_live_fragments.urls")),
    path("harness/", views.harness),
    path("harness/process/", views.harness_process),
    path("listener/stop/", views.stop_listener),
    path("notes/", views.create_note),
    path("probes/", probes.page),
    path("probes/post/", probes.post),
    path("probes/<str:key>/", probes.set_plan),
    path("probes/<str:topic>/publish/", probes.publish),
    path("notes/<int:pk>/rename/", views.rename_note),
    path("rooms/<int:pk>/", views.room_page),
    path("rooms/<int:pk>/unscoped/", views.room_page_unscoped),
    # uvicorn serves no static files, and staticfiles_urlpatterns() is empty unless DEBUG.
    re_path(r"^static/(?P<path>.*)$", serve, {"insecure": True}),
]
