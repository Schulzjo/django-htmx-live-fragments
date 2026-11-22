"""The package's routes, included wherever the project chooses (`path("_live/", include(…))`)."""

from django.urls import path

from django_live_fragments import views

app_name = "django_live_fragments"

urlpatterns = [
    path("f/<str:name>/", views.refresh_view, name="refresh"),
    path("f/<str:name>/<str:key>/", views.refresh_view, name="refresh"),
    path("stream/", views.stream_view, name="stream"),
]
