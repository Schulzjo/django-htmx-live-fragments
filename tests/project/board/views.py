"""The board's pages and writes for the browser tests: each write is a member's, through the
board's services, and answers 404 for a board or card the requester can't see."""

from http import HTTPStatus

from django.contrib.auth.models import User
from django.http import Http404
from django.http import HttpRequest
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.views.decorators.http import require_http_methods
from django.views.decorators.http import require_POST

from tests.project.board import services
from tests.project.board.models import Board
from tests.project.board.models import Card
from tests.project.board.models import boards_for

# Each layout's container fragment: pattern A, pattern B, pattern B as table rows, and
# pattern B with each item's button next to its fragment.
CONTAINERS = {"a": "board.cards", "b": "board.live_cards", "rows": "board.card_table", "panel": "board.card_panel"}


def boards_page(request: HttpRequest) -> HttpResponse:
    """The boards `board` names (repeatable), each as the container of `pattern`, with the
    client; `verify` sets verify mode on."""
    container = CONTAINERS.get(request.GET.get("pattern", ""))
    if container is None:
        raise Http404
    boards = [get_object_or_404(boards_for(request.user), pk=pk) for pk in request.GET.getlist("board")]
    context = {"container": container, "boards": boards, "verify": "verify" in request.GET}
    return render(request, "board/boards_page.html", context)


def _card(request: HttpRequest, pk: int) -> Card:
    return get_object_or_404(Card.objects.filter(board__in=boards_for(request.user)), pk=pk)


@require_POST
def create_board(request: HttpRequest) -> HttpResponse:
    """A board named `name` whose members are the users `members` names (comma-separated), answered with its pk."""
    board = Board.objects.create(name=request.POST["name"])
    board.members.set(User.objects.filter(username__in=request.POST["members"].split(",")))
    return HttpResponse(str(board.pk), status=HTTPStatus.CREATED)


@require_POST
def create_card(request: HttpRequest, pk: int) -> HttpResponse:
    board = get_object_or_404(boards_for(request.user), pk=pk)
    card = services.create_card(board, title=request.POST["title"], position=int(request.POST["position"]))
    return HttpResponse(str(card.pk), status=HTTPStatus.CREATED)


@require_POST
def edit_card(request: HttpRequest, pk: int) -> HttpResponse:
    """Sets the card's `title` or `position`, whichever is given, with the service of the
    page's pattern (`pattern`): pattern A's publishes the board for any edit, since its list
    renders the title."""
    fields: dict[str, str | int] = {}
    if "title" in request.POST:
        fields["title"] = request.POST["title"]
    if "position" in request.POST:
        fields["position"] = int(request.POST["position"])
    edit = services.edit_listed_card if request.POST["pattern"] == "a" else services.edit_card
    edit(_card(request, pk), **fields)
    return HttpResponse("edited")


@require_POST
def delete_card(request: HttpRequest, pk: int) -> HttpResponse:
    services.delete_card(_card(request, pk))
    return HttpResponse("deleted")


@require_POST
def move_card(request: HttpRequest, pk: int) -> HttpResponse:
    card = _card(request, pk)
    services.move_card(card, get_object_or_404(boards_for(request.user), pk=int(request.POST["board"])))
    return HttpResponse("moved")


@require_http_methods(["GET", "POST"])
def confirm_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """The delete confirmation for a slot next to the list, and its form's target: a delete
    answers with an empty body, which closes it (docs/spec/recipes.md#forms-and-in-progress-input)."""
    card = _card(request, pk)
    if request.method == "GET":
        return render(request, "board/_delete_card.html", {"card": card})
    services.delete_card(card)
    return HttpResponse()
