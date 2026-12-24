"""Unlisted lending and borrowing from a direct link (docs/plugin-api.md, "Lending")."""

import pytest

from conftest import ALICE, owned_by, write
from test_borrowing import ALICE_MOVIES, FILM, NONE, call, client, error, library, ok, save  # noqa: F401


@pytest.fixture
def film(make_service, media):
    _, roots = media
    service = make_service()
    service.fake.items[FILM] = {"Type": "Movie", "Name": "Film", "ProductionYear": 2004, "ParentId": "f" * 32,
                                "Path": str(write(roots["alice"]["movies"] / "Film" / "Film.mkv"))}
    return service, roots


def test_unlisted_libraries_lend_only_by_item(film, client):
    _, roots = film
    body = save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True, lendUnlisted=True)})
    assert library(body, ALICE_MOVIES)["setting"]["lendUnlisted"] is True
    assert ok(call(client, "GET", "/catalog")) == {"libraries": []}
    error(call(client, "GET", f"/catalog/{ALICE_MOVIES}"), 403, "not_lendable")
    info = ok(call(client, "GET", f"/borrows/{FILM}"))
    assert info == {"itemId": FILM, "kind": "movie", "name": "Film", "year": 2004, **NONE, "library": None}
    assert ok(call(client, "PUT", f"/borrows/{FILM}"))["received"] is True
    assert (roots["bob"]["movies"] / "Film" / "Film.mkv").exists()
    assert ok(call(client, "GET", f"/borrows/{FILM}"))["borrowed"] is True


def test_listed_libraries_answer_the_link_route_too(film, client):
    save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True)})
    assert ok(call(client, "GET", "/catalog"))["libraries"][0]["id"] == ALICE_MOVIES
    assert ok(call(client, "GET", f"/borrows/{FILM}"))["name"] == "Film"


def test_libraries_that_do_not_lend_stay_closed_to_links(film, client):
    error(call(client, "GET", f"/borrows/{FILM}"), 403, "not_lendable")
    error(call(client, "GET", f"/borrows/{'9' * 32}"), 403, "not_lendable")  # unknown: not told apart
    error(call(client, "GET", "/borrows/nope"), 400, "invalid_request")
    save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True)})
    error(call(client, "GET", f"/borrows/{'f' * 32}"), 403, "not_lendable")  # a folder, like Jellyfin's empty ID


def test_unlisted_needs_lend(film, client):
    revision = ok(call(client, "GET", "/libraries", user=None))["revision"]
    response = call(client, "PUT", "/libraries", user=None,
                    json={"revision": revision, "libraries": {ALICE_MOVIES: owned_by(ALICE, lendUnlisted=True)}})
    error(response, 400, "invalid_request")
