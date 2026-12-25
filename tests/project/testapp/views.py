import asyncio
import os
import time
from http import HTTPStatus

from django.contrib.auth import login
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.db import connection
from django.db import transaction
from django.http import HttpRequest
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.views.decorators.http import require_POST

from django_live_fragments import conf
from django_live_fragments.backends import get_backend
from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import ref_is_well_formed
from tests import echarts
from tests.project.testapp import jobs
from tests.project.testapp import services
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room
from tests.project.testapp.models import orders_for
from tests.project.testapp.models import rooms_for


def harness(request: HttpRequest) -> HttpResponse:
    return render(request, "testapp/harness.html")


def harness_process(request: HttpRequest) -> JsonResponse:
    """The process that answered, its backend's class and URL, and its `LIVENESS_INTERVAL`:
    which process of one origin served a request, and what it was started with."""
    backend = type(get_backend())
    return JsonResponse(
        {
            "pid": os.getpid(),
            "backend": f"{backend.__module__}.{backend.__qualname__}",
            "backend_url": conf.live_settings().BACKEND_URL,
            "liveness_interval": conf.LIVENESS_INTERVAL,
        }
    )


def harness_pool(request: HttpRequest) -> JsonResponse:
    """This process's pid and its database connection pool's counters, as psycopg's pool
    keeps them (`requests_errors` counts the requests that got no connection); 404 without one."""
    pool = getattr(connection, "pool", None)
    if pool is None:
        return JsonResponse({}, status=HTTPStatus.NOT_FOUND)
    return JsonResponse({"pid": os.getpid(), "max_size": pool.max_size, **pool.get_stats()})


def versions(request: HttpRequest) -> JsonResponse:
    """Each ref's version (`f`, repeatable) as the database gives it now to this request's user,
    from a new instance's `allowed()` and `version()`, not from a render; a ref the request
    may not see, `gone` with the status the refresh view would answer: the oracle's
    comparison (docs/spec/acceptance.md#the-freshness-invariant)."""
    found: dict[str, str | None] = {}
    gone: dict[str, int] = {}
    for ref in request.GET.getlist("f"):
        name, colon, after_colon = ref.partition(":")
        key = after_colon if colon else None
        cls = fragment_class(name)
        if cls is None or not ref_is_well_formed(cls, key):
            gone[ref] = HTTPStatus.NOT_FOUND
            continue
        fragment = cls(request, key)
        if not fragment.allowed():
            gone[ref] = HTTPStatus.FORBIDDEN
            continue
        found[ref] = fragment.version()
    return JsonResponse({"versions": found, "gone": gone})


def room_page(request: HttpRequest, pk: int) -> HttpResponse:
    """A room's page, seeding its fragment from the user's rooms: the recommended query."""
    room = get_object_or_404(rooms_for(request.user), pk=pk)
    return render(request, "testapp/room_page.html", {"room": room})


def room_page_unscoped(request: HttpRequest, pk: int) -> HttpResponse:
    """The same page seeded from every room: the mistake security.md's attack table names."""
    room = get_object_or_404(Room, pk=pk)
    return render(request, "testapp/room_page.html", {"room": room})


@require_POST
def create_note(request: HttpRequest) -> HttpResponse:
    """A new note with the pk given, answered with it: a test in another process makes its data here."""
    note = Note.objects.create(pk=int(request.POST["pk"]), title=request.POST["title"])
    return HttpResponse(str(note.pk), status=HTTPStatus.CREATED)


@require_POST
def delete_note(request: HttpRequest, pk: int) -> HttpResponse:
    """Deletes the note without publishing, as a write that skips `refresh()` would."""
    get_object_or_404(Note, pk=pk).delete()
    return HttpResponse("deleted")


@require_POST
def burst_note(request: HttpRequest, pk: int) -> HttpResponse:
    """`count` renames of the note, each published, spread over `over` ms (`services.burst_note`)."""
    services.burst_note(get_object_or_404(Note, pk=pk), int(request.POST["count"]), int(request.POST["over"]))
    return HttpResponse("burst")


@require_POST
def log_in(request: HttpRequest, username: str) -> HttpResponse:
    """Logs the browser in as `username`, a user made on first use: the test project has no passwords."""
    user, _ = User.objects.get_or_create(username=username)
    login(request, user)
    return HttpResponse("logged in")


@require_POST
def create_room(request: HttpRequest) -> HttpResponse:
    """A room named `name` whose members are the users `members` names (comma-separated), answered with its pk."""
    room = Room.objects.create(name=request.POST["name"])
    room.members.set(User.objects.filter(username__in=request.POST["members"].split(",")))
    return HttpResponse(str(room.pk), status=HTTPStatus.CREATED)


@require_POST
def set_members(request: HttpRequest, pk: int) -> HttpResponse:
    """Makes the users `members` names (comma-separated) the room's members, without publishing."""
    room = get_object_or_404(Room, pk=pk)
    room.members.set(User.objects.filter(username__in=request.POST["members"].split(",")))
    return HttpResponse("set")


@require_POST
def rename_room(request: HttpRequest, pk: int) -> HttpResponse:
    """A member renames one of their rooms, as posting to it would change it; 404 for anyone else."""
    services.rename_room(get_object_or_404(rooms_for(request.user), pk=pk), request.POST["name"])
    return HttpResponse("renamed")


def live_page(request: HttpRequest) -> HttpResponse:
    """Notes (`note`), notes' forms (`form`), rooms (`room`) and boards holding a note
    (`board`) by pk, each repeatable, with the client: a room the user isn't a member of
    renders nothing, as its fragment's `allowed()` says. `boost` sets `hx-boost` on `<body>`,
    `link` adds an `<a id="link">` to that path, and `get` a `<button id="get">` that swaps
    `#notes` for the one at that path, as an app's `hx-get` would; `verify` sets verify mode on."""
    context = {
        "notes": request.GET.getlist("note"),
        "forms": request.GET.getlist("form"),
        "rooms": request.GET.getlist("room"),
        "boards": request.GET.getlist("board"),
        "boost": "boost" in request.GET,
        "link": request.GET.get("link", ""),
        "get": request.GET.get("get", ""),
        "verify": "verify" in request.GET,
    }
    return render(request, "testapp/live_page.html", context)


@require_POST
def rename_note(request: HttpRequest, pk: int) -> HttpResponse:
    services.rename_note(get_object_or_404(Note, pk=pk), request.POST["title"])
    return HttpResponse("renamed")


@require_POST
def rename_note_timed(request: HttpRequest, pk: int) -> HttpResponse:
    """Renames the note as `rename_note` does, and answers when the write committed, in ms
    since the epoch: where a capacity row's latency starts (docs/spec/acceptance.md#capacity-and-endurance)."""
    committed: list[float] = []
    with transaction.atomic():
        # Registered before the service's publish, so it runs first once the write commits.
        transaction.on_commit(lambda: committed.append(time.time() * 1000))
        services.rename_note(get_object_or_404(Note, pk=pk), request.POST["title"])
    return HttpResponse(f"{committed[0]:.3f}")


@require_POST
async def stop_listener(request: HttpRequest) -> HttpResponse:
    """Cancels this worker's bus listener, as its event loop closing does; 404 if it has none."""
    listener = getattr(get_backend(), "_listeners", {}).get(asyncio.get_running_loop())
    if listener is None:
        return HttpResponse(status=HTTPStatus.NOT_FOUND)
    listener.task.cancel()
    await asyncio.gather(listener.task, return_exceptions=True)
    return HttpResponse("stopped")


async def listener_queues(request: HttpRequest) -> HttpResponse:
    """The queue length of each subscription this worker's bus listener serves, as a JSON
    list in no order; 404 if it has no listener."""
    listener = getattr(get_backend(), "_listeners", {}).get(asyncio.get_running_loop())
    if listener is None:
        return HttpResponse(status=HTTPStatus.NOT_FOUND)
    return JsonResponse([subscription.queue.qsize() for subscription in listener.serving], safe=False)


# The subscriptions `subscribe_topics` made, kept for the process's life.
_held: list[object] = []


@require_POST
async def subscribe_topics(request: HttpRequest) -> HttpResponse:
    """Subscribes `count` topics named `<prefix>:<n>` on this worker's backend, and keeps the
    subscription, so the worker's listener serves them as it would its streams' topics."""
    prefix = request.POST["prefix"]
    topics = [f"{prefix}:{n}" for n in range(int(request.POST["count"]))]
    _held.append(await get_backend().subscribe(topics))
    return HttpResponse("subscribed")


@require_POST
def set_sales_permission(request: HttpRequest, username: str) -> HttpResponse:
    """Grants `username` `testapp.view_sale` when `allowed` is "1", else revokes it."""
    user, _ = User.objects.get_or_create(username=username)
    permission = Permission.objects.get(content_type__app_label="testapp", codename="view_sale")
    if request.POST["allowed"] == "1":
        user.user_permissions.add(permission)
    else:
        user.user_permissions.remove(permission)
    return HttpResponse("set")


@require_POST
def record_sale(request: HttpRequest, report: str) -> HttpResponse:
    services.record_sale(report, int(request.POST["total"]))
    return HttpResponse("recorded")


def charts_page(request: HttpRequest) -> HttpResponse:
    """The reports' charts in option A (`a`) and option B (`b`), each repeatable, with the
    client, echarts and the widgets recipe's lifecycle script."""
    context = {"a": request.GET.getlist("a"), "b": request.GET.getlist("b"), "echarts_script": echarts.STATIC_PATH}
    return render(request, "testapp/charts.html", context)


def jobs_page(request: HttpRequest) -> HttpResponse:
    """The status of each job in `key`, with the client and the replacing-polling recipe's script."""
    return render(request, "testapp/jobs.html", {"keys": request.GET.getlist("key")})


@require_POST
def start_job(request: HttpRequest, key: str) -> HttpResponse:
    services.start_job(key, int(request.POST["total"]), float(request.POST["expected"]))
    return HttpResponse("started")


@require_POST
def run_job(request: HttpRequest, key: str) -> HttpResponse:
    """Runs the job in one open transaction and answers once it committed."""
    services.run_job(key)
    return HttpResponse("ran")


@require_POST
def step_job(request: HttpRequest, key: str) -> HttpResponse:
    """Lets a running job take its next step."""
    jobs.steps(key).release()
    return HttpResponse("stepped")


@require_POST
def finish_job(request: HttpRequest, key: str) -> HttpResponse:
    services.finish_job(key)
    return HttpResponse("finished")


@require_POST
def add_file(request: HttpRequest, key: str) -> HttpResponse:
    services.add_file(key)
    return HttpResponse("added")


def orders_page(request: HttpRequest) -> HttpResponse:
    """The user's orders, with the client and the newer-data recipe's script."""
    return render(request, "testapp/orders.html", {"orders": orders_for(request.user)})


@require_POST
def add_own_order(request: HttpRequest) -> HttpResponse:
    """The user's own action: adds an order and answers with the region it re-renders."""
    services.add_order(request.user.pk, request.POST["title"])  # type: ignore[arg-type]
    return render(request, "testapp/_orders.html", {"orders": orders_for(request.user)})


@require_POST
def add_order_for(request: HttpRequest, username: str) -> HttpResponse:
    """Someone else's change: adds an order for `username`."""
    services.add_order(get_object_or_404(User, username=username).pk, request.POST["title"])
    return HttpResponse("added")
