from django.contrib import admin
from django.contrib.staticfiles.views import serve
from django.urls import URLPattern
from django.urls import URLResolver
from django.urls import include
from django.urls import path
from django.urls import re_path

from tests.project import held
from tests.project.board import views as board
from tests.project.testapp import monitoring
from tests.project.testapp import probes
from tests.project.testapp import views

urlpatterns: list[URLPattern | URLResolver] = [
    path("_live/", include("django_live_fragments.urls")),
    path("admin/", admin.site.urls),
    path("harness/", views.harness),
    path("harness/process/", views.harness_process),
    path("harness/pool/", views.harness_pool),
    path("listener/stop/", views.stop_listener),
    path("listener/queues/", views.listener_queues),
    path("listener/topics/", views.subscribe_topics),
    path("oracle/versions/", views.versions),
    path("charts/", views.charts_page),
    path("jobs/", views.jobs_page),
    path("orders/", views.orders_page),
    path("orders/add/", views.add_own_order),
    path("orders/for/<str:username>/", views.add_order_for),
    path("jobs/<str:key>/", views.start_job),
    path("jobs/<str:key>/run/", views.run_job),
    path("jobs/<str:key>/step/", views.step_job),
    path("jobs/<str:key>/finish/", views.finish_job),
    path("jobs/<str:key>/files/", views.add_file),
    path("boards/", board.boards_page),
    path("boards/new/", board.create_board),
    path("boards/<int:pk>/cards/", board.create_card),
    path("cards/<int:pk>/edit/", board.edit_card),
    path("cards/<int:pk>/delete/", board.delete_card),
    path("cards/<int:pk>/move/", board.move_card),
    path("cards/<int:pk>/confirm-delete/", board.confirm_delete, name="card-delete"),
    path("live/", views.live_page),
    path("live-fragment-report/", monitoring.report, name="live-fragment-report"),
    path("notes/", views.create_note),
    path("notes/<int:pk>/burst/", views.burst_note),
    path("notes/<int:pk>/delete/", views.delete_note),
    path("users/<str:username>/login/", views.log_in),
    path("users/<str:username>/sales-permission/", views.set_sales_permission),
    path("streams/hold/", held.hold_streams),
    path("probes/", probes.page),
    path("probes/post/", probes.post),
    path("probes/<str:key>/", probes.set_plan),
    path("probes/<str:key>/version/", probes.set_version),
    path("probes/<str:topic>/publish/", probes.publish),
    path("notes/<int:pk>/rename/", views.rename_note),
    path("notes/<int:pk>/rename/timed/", views.rename_note_timed),
    path("rooms/", views.create_room),
    path("sales/<str:report>/", views.record_sale),
    path("rooms/<int:pk>/", views.room_page),
    path("rooms/<int:pk>/rename/", views.rename_room),
    path("rooms/<int:pk>/members/", views.set_members),
    path("rooms/<int:pk>/unscoped/", views.room_page_unscoped),
    # uvicorn serves no static files, and staticfiles_urlpatterns() is empty unless DEBUG.
    re_path(r"^static/(?P<path>.*)$", serve, {"insecure": True}),
]
