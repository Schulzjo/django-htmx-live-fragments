import pytest

from tests.project.testapp.models import Note


@pytest.mark.django_db
def test_the_test_project_has_a_database() -> None:
    Note.objects.create(title="hello")

    assert Note.objects.count() == 1


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_async_tests_reach_the_database() -> None:
    await Note.objects.acreate(title="hello")

    assert await Note.objects.acount() == 1
