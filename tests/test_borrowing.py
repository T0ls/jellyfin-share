"""Lending and borrowing through /plugin/v1/catalog, /borrows and /received (docs/plugin-api.md, "Lending")."""

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import ADMIN, ALICE, BOB, PLUGIN_TOKEN, write

AUTH = {"Authorization": f"Bearer {PLUGIN_TOKEN}"}
# Library IDs from FakeJellyfin: Alice Movies 1, Alice Shows 2, Bob Movies 3, Bob Shows 4.
ALICE_MOVIES, ALICE_SHOWS, BOB_MOVIES = f"{1:032x}", f"{2:032x}", f"{3:032x}"
FILM, OTHER, COPY, SERIES, EPISODE, RECEIVED = ("1" * 32, "2" * 32, "3" * 32, "4" * 32, "5" * 32, "6" * 32)


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def lent(make_service, media, client):
    """Alice lends her movies (Film, Other) to everyone. Bob's copy of Film would be COPY."""
    _, roots = media
    service = make_service()
    items = service.fake.items
    items[FILM] = {"Type": "Movie", "Name": "Film", "ProductionYear": 2004,
                   "Path": str(write(roots["alice"]["movies"] / "Film" / "Film.mkv")), "ParentId": "f" * 32}
    items[OTHER] = {"Type": "Movie", "Name": "Other", "Path": str(write(roots["alice"]["movies"] / "Other.mkv")),
                    "ParentId": "f" * 32}
    items[COPY] = {"Type": "Movie", "Name": "Film", "Path": str(roots["bob"]["movies"] / "Film" / "Film.mkv")}
    save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True}})
    return service, roots


def call(client, method, path, user=BOB, **kwargs):
    headers = dict(AUTH)
    if user is not None:
        headers["X-Jellyfin-User-Id"] = user
    return client.request(method, "/plugin/v1" + path, headers=headers, **kwargs)


def ok(response):
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code and body["message"]


def libraries(client):
    return ok(call(client, "GET", "/libraries", user=None))


def library(body, library_id):
    return next(entry for entry in body["libraries"] if entry["id"] == library_id)


def save(client, settings):
    revision = libraries(client)["revision"]
    return ok(call(client, "PUT", "/libraries", user=None, json={"revision": revision, "libraries": settings}))


# --- Settings ----------------------------------------------------------------------------------

def test_lending_is_off_by_default_and_reported(make_service, client):
    service = make_service()
    body = libraries(client)
    assert body["features"] == ["lend"]
    assert library(body, ALICE_MOVIES)["setting"] == {"mode": "auto", "receive": True, "lend": False}
    assert library(body, ALICE_MOVIES)["lendsTo"] == []
    assert ok(call(client, "GET", "/catalog")) == {"libraries": []}
    body = save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True}})
    # Admin opens every library and Alice opens this one, so only Bob can borrow.
    assert library(body, ALICE_MOVIES)["lendsTo"] == [{"id": BOB, "name": "Bob"}]
    assert library(body, ALICE_MOVIES)["setting"] == {"mode": "auto", "receive": True, "lend": True}
    assert service.state["libraries"]["settings"] == {ALICE_MOVIES: {"mode": "auto", "receive": True, "lend": True}}
    body = save(client, {ALICE_MOVIES: {"mode": "auto", "lend": False}})
    assert service.state["libraries"]["settings"] == {}
    assert library(body, ALICE_MOVIES)["lendsTo"] == []


def test_lend_to_chosen_users(make_service, client):
    make_service()
    body = save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True, "lendTo": [ALICE.upper(), "9" * 32]}})
    assert library(body, ALICE_MOVIES)["setting"]["lendTo"] == ["9" * 32, ALICE]
    assert library(body, ALICE_MOVIES)["lendsTo"] == []
    assert ok(call(client, "GET", "/catalog"))["libraries"] == []
    body = save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True, "lendTo": [BOB]}})
    assert library(body, ALICE_MOVIES)["lendsTo"] == [{"id": BOB, "name": "Bob"}]


def test_borrowers_need_a_receiving_library(make_service, client):
    make_service()
    body = save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True},
                         BOB_MOVIES: {"mode": "auto", "receive": True, "receiveFrom": []}})
    assert library(body, ALICE_MOVIES)["lendsTo"] == []


@pytest.mark.parametrize("setting", [
    {"mode": "auto", "lend": "yes"},
    {"mode": "auto", "lendTo": [BOB]},
    {"mode": "auto", "lend": False, "lendTo": [BOB]},
    {"mode": "auto", "lend": True, "lendTo": BOB},
    {"mode": "auto", "lend": True, "lendTo": ["bob"]},
])
def test_malformed_lend_settings_are_rejected(make_service, client, setting):
    make_service()
    response = call(client, "PUT", "/libraries", user=None,
                    json={"revision": 0, "libraries": {ALICE_MOVIES: setting}})
    error(response, 400, "invalid_request")


def test_borrow_target_prefers_libraries_that_accept_the_lenders(make_service):
    directory = make_service().directory
    library = main.Library
    open_, alice_only, bob_only, nobody = (library(name, "movies", (), name) for name in ("a", "b", "c", "d"))
    directory.receiving[("x", "movies")] = [(1, open_, None), (1, alice_only, frozenset([ALICE])),
                                            (1, bob_only, frozenset([BOB])), (0, nobody, frozenset())]
    assert directory.borrow_target("x", "movies", (ALICE,)) is open_
    directory.receiving[("x", "movies")] = [(2, bob_only, frozenset([BOB])), (1, alice_only, frozenset([ALICE]))]
    assert directory.borrow_target("x", "movies", (BOB,)) is bob_only
    # No library accepts the lenders: any library that receives from someone.
    assert directory.borrow_target("x", "movies", ("z",)) is alice_only
    assert directory.borrow_target("x", "movies", ()) is alice_only
    directory.receiving[("x", "movies")] = [(0, nobody, frozenset())]
    assert directory.borrow_target("x", "movies", (ALICE,)) is None


# --- Catalog -----------------------------------------------------------------------------------

def test_catalog_lists_lent_libraries(lent, client):
    assert ok(call(client, "GET", "/catalog")) == {"libraries": [
        {"id": ALICE_MOVIES, "name": "Alice Movies", "kind": "movie", "owners": [{"id": ALICE, "name": "Alice"}]}]}
    # Alice can open the library, and Admin opens everything.
    assert ok(call(client, "GET", "/catalog", user=ALICE)) == {"libraries": []}
    assert ok(call(client, "GET", "/catalog", user=ADMIN)) == {"libraries": []}


def test_catalog_items_pages_and_searches(lent, client):
    service, _ = lent
    body = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}"))
    assert body == {"startIndex": 0, "total": 2, "items": [
        {"id": FILM, "name": "Film", "year": 2004, "kind": "movie", "received": False, "borrowed": False},
        {"id": OTHER, "name": "Other", "year": None, "kind": "movie", "received": False, "borrowed": False}]}
    # Items are read as a user who can open the library, users with access to all libraries first.
    assert service.fake.listed[-1]["userId"] == ADMIN
    assert service.fake.listed[-1]["IncludeItemTypes"] == "Movie"
    body = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}", params={"startIndex": 1, "limit": 1}))
    assert [item["id"] for item in body["items"]] == [OTHER] and body["total"] == 2 and body["startIndex"] == 1
    body = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}", params={"search": " oth "}))
    assert [item["id"] for item in body["items"]] == [OTHER]


def test_catalog_hides_shares_the_library_received(lent, client, media):
    service, roots = lent
    service.fake.items[RECEIVED] = {"Type": "Movie", "Name": "Mine",
                                    "Path": str(write(roots["bob"]["movies"] / "Mine.mkv")), "ParentId": "f" * 32}
    ok(call(client, "PUT", f"/items/{RECEIVED}/shares/{ALICE}"))
    # Alice's copy of Bob's movie, in the lent library: not lent onwards.
    service.fake.items["7" * 32] = {"Type": "Movie", "Name": "Mine", "Path": str(roots["alice"]["movies"] / "Mine.mkv")}
    body = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}"))
    assert [item["id"] for item in body["items"]] == [FILM, OTHER]
    assert body["total"] == 3
    error(call(client, "PUT", f"/borrows/{'7' * 32}"), 403, "not_lendable")


def test_catalog_errors(lent, client):
    error(call(client, "GET", f"/catalog/{BOB_MOVIES}"), 403, "not_lendable")
    error(call(client, "GET", f"/catalog/{ALICE_MOVIES}", user=ALICE), 403, "not_lendable")
    error(call(client, "GET", "/catalog/not-an-id"), 403, "not_lendable")
    for params in ({"limit": 0}, {"limit": 101}, {"startIndex": -1}, {"search": "x" * 201}, {"limit": "many"}):
        error(call(client, "GET", f"/catalog/{ALICE_MOVIES}", params=params), 400, "invalid_request")
    error(call(client, "GET", "/catalog", user=None), 400, "invalid_request")
    error(call(client, "GET", "/catalog", user="9" * 32), 403, "not_lendable")
    error(client.get("/plugin/v1/catalog", headers={"X-Jellyfin-User-Id": BOB}), 401, "unauthorized")


# --- Borrow and return -------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["hardlink", "symlink"])
def test_borrow_and_return(make_service, media, client, mode):
    _, roots = media
    service = make_service(mode=mode)
    service.fake.items[FILM] = {"Type": "Movie", "Name": "Film",
                                "Path": str(write(roots["alice"]["movies"] / "Film.mkv")), "ParentId": "f" * 32}
    save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True}})
    copy = roots["bob"]["movies"] / "Film.mkv"
    expected = {"itemId": FILM, "kind": "movie", "received": True, "borrowed": True,
                "library": {"id": BOB_MOVIES, "name": "Bob Movies"}}
    assert ok(call(client, "PUT", f"/borrows/{FILM}")) == expected
    assert copy.read_text() == "x" and copy.is_symlink() == (mode == "symlink")
    assert (roots["bob"]["movies"] / main.MARKER).is_file()
    assert service.state["shares"][0]["borrowed"] is True
    assert service.state["shares"][0]["owner"] == service.state["shares"][0]["recipient"] == BOB
    # Idempotent.
    assert ok(call(client, "PUT", f"/borrows/{FILM}")) == expected
    assert len(service.state["shares"]) == 1
    assert ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}"))["items"][0]["borrowed"] is True
    # The owner sees the borrow.
    assert ok(call(client, "GET", f"/items/{FILM}", user=ALICE))["recipients"] == [
        {"id": BOB, "name": "Bob", "shared": True, "borrowed": True}]
    assert ok(call(client, "DELETE", f"/borrows/{FILM}")) == {**expected, "received": False, "borrowed": False,
                                                              "library": None}
    assert not copy.exists() and not copy.is_symlink()
    assert service.state["shares"] == []
    assert ok(call(client, "DELETE", f"/borrows/{FILM}"))["received"] is False


def test_owner_can_revoke_a_borrow(lent, client):
    service, roots = lent
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    body = ok(call(client, "DELETE", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    assert body["recipients"] == [{"id": BOB, "name": "Bob", "shared": False, "borrowed": False}]
    assert not (roots["bob"]["movies"] / "Film").exists()


def test_borrowing_an_episode_borrows_the_series(make_service, media, client):
    _, roots = media
    service = make_service()
    show = roots["alice"]["tv"] / "Show"
    service.fake.items[SERIES] = {"Type": "Series", "Name": "Show", "Path": str(show)}
    service.fake.items[EPISODE] = {"Type": "Episode", "SeriesId": SERIES,
                                   "Path": str(write(show / "Season 1" / "S01E01.mkv"))}
    save(client, {ALICE_SHOWS: {"mode": "auto", "lend": True}})
    body = ok(call(client, "PUT", f"/borrows/{EPISODE}"))
    assert body["itemId"] == SERIES and body["kind"] == "series"
    assert (roots["bob"]["tv"] / "Show" / "Season 1" / "S01E01.mkv").exists()
    assert service.fake.listed == []
    body = ok(call(client, "GET", f"/catalog/{ALICE_SHOWS}"))
    assert body["items"] == [{"id": SERIES, "name": "Show", "year": None, "kind": "series", "received": True,
                              "borrowed": True}]


def test_borrow_errors(lent, client, media):
    service, roots = lent
    error(call(client, "PUT", "/borrows/not-an-id"), 400, "invalid_request")
    error(call(client, "PUT", f"/borrows/{'9' * 32}"), 403, "not_lendable")
    # Alice can open the library, so nothing is lent to her.
    error(call(client, "PUT", f"/borrows/{FILM}", user=ALICE), 403, "not_lendable")
    service.fake.items[SERIES] = {"Type": "Series", "Path": str(write(roots["alice"]["tv"] / "Show" / "e.mkv").parent)}
    error(call(client, "PUT", f"/borrows/{SERIES}"), 403, "not_lendable")
    # A movie in a folder that holds several movies.
    service.fake.items["8" * 32] = {"Type": "Movie", "Path": str(write(roots["alice"]["movies"] / "Pack" / "a.mkv")),
                                    "ParentId": "9" * 32}
    service.fake.items["9" * 32] = {"Type": "Folder", "Path": str(roots["alice"]["movies"] / "Pack")}
    error(call(client, "PUT", f"/borrows/{'8' * 32}"), 400, "layout_not_shareable")
    write(roots["bob"]["movies"] / "Other.mkv", "bob's")
    error(call(client, "PUT", f"/borrows/{OTHER}"), 409, "conflict")
    assert service.state["shares"] == []


def test_borrowing_a_shared_item_keeps_the_share(lent, client):
    service, roots = lent
    ok(call(client, "PUT", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    body = ok(call(client, "PUT", f"/borrows/{FILM}"))
    assert body["received"] is True and body["borrowed"] is False
    assert len(service.state["shares"]) == 1
    # Returning also removes shares the user received.
    assert ok(call(client, "DELETE", f"/borrows/{FILM}"))["received"] is False
    assert service.state["shares"] == []


def test_return_works_after_lending_stops(lent, client):
    service, roots = lent
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    save(client, {})
    assert ok(call(client, "GET", "/catalog")) == {"libraries": []}
    assert ok(call(client, "DELETE", f"/borrows/{FILM}"))["received"] is False
    assert not (roots["bob"]["movies"] / "Film").exists()
    error(call(client, "DELETE", f"/borrows/{FILM}"), 404, "item_unavailable")


# --- Received items ----------------------------------------------------------------------------

def test_received_borrow_by_the_users_copy(lent, client):
    service, roots = lent
    error(call(client, "GET", f"/received/{COPY}"), 404, "not_received")
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    expected = {"itemId": COPY, "kind": "movie", "borrowed": True, "from": None,
                "library": {"id": ALICE_MOVIES, "name": "Alice Movies"}}
    assert ok(call(client, "GET", f"/received/{COPY}")) == expected
    assert ok(call(client, "DELETE", f"/received/{COPY}")) == expected
    assert service.state["shares"] == [] and not (roots["bob"]["movies"] / "Film").exists()


def test_received_share(lent, client):
    service, roots = lent
    ok(call(client, "PUT", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    body = ok(call(client, "GET", f"/received/{COPY}"))
    assert body["borrowed"] is False and body["from"] == {"id": ALICE, "name": "Alice"}
    ok(call(client, "DELETE", f"/received/{COPY}"))
    assert service.state["shares"] == []
    error(call(client, "DELETE", f"/received/{COPY}"), 404, "not_received")


def test_own_items_are_not_received(lent, client):
    error(call(client, "GET", f"/received/{FILM}", user=ALICE), 404, "not_received")
    error(call(client, "DELETE", f"/received/{FILM}", user=ALICE), 404, "not_received")
    error(call(client, "GET", "/received/bad", user=ALICE), 400, "invalid_request")


def test_borrows_survive_a_restart(lent, client, make_service):
    service, _ = lent
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    service.close()
    service = make_service()
    assert service.state["shares"][0]["borrowed"] is True
    assert ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}"))["items"][0]["borrowed"] is True


def test_an_item_is_never_linked_twice_for_the_same_user(lent, client, media, tmp_path):
    service, roots = lent
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    # Bob gets a second receiving library that sorts first, so new shares for him would land there.
    extra = tmp_path / "media" / "bob" / "extra"
    extra.mkdir()
    service.fake.add_library("Bob Extra", "movies", [extra], [BOB], 20)
    service.refresh()
    assert service.directory.target(BOB, "movies", ALICE).name == "Bob Extra"
    body = ok(call(client, "PUT", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    assert body["recipients"] == [{"id": BOB, "name": "Bob", "shared": True, "borrowed": True}]
    assert len(service.state["shares"]) == 1 and not (extra / "Film").exists()
    # The same holds between two shares.
    ok(call(client, "DELETE", f"/borrows/{FILM}"))
    service.fake.items[OTHER]["ParentId"] = "f" * 32
    ok(call(client, "PUT", f"/items/{OTHER}/shares/{BOB}", user=ALICE))
    assert (extra / "Other.mkv").exists()
    service.fake.folders = [folder for folder in service.fake.folders if folder["Name"] != "Bob Extra"]
    service.refresh()
    ok(call(client, "PUT", f"/items/{OTHER}/shares/{BOB}", user=ALICE))
    assert [share["target"] for share in service.state["shares"]] == [str(extra / "Other.mkv")]
    # A modified copy is a conflict, not a second link.
    (extra / "Other.mkv").unlink()
    write(extra / "Other.mkv", "changed")
    error(call(client, "PUT", f"/items/{OTHER}/shares/{BOB}", user=ALICE), 409, "conflict")
    assert len(service.state["shares"]) == 1


CAROL = "d" * 32
FAMILY = f"{10:032x}"


@pytest.fixture
def family(lent, tmp_path):
    """Bob and Carol both open Family Movies. Bob's own movies library does not receive."""
    service, roots = lent
    fake = service.fake
    fake.users[CAROL] = {"Name": "Carol", "Policy": {"EnabledFolders": []}}
    folder = tmp_path / "media" / "family" / "movies"
    folder.mkdir(parents=True)
    fake.add_library("Family Movies", "movies", [folder], [BOB, CAROL], 10)
    service.refresh()
    return service, folder


def lend_to(client, borrowers, **bob_movies):
    setting = {"mode": "auto", "lend": True, **({"lendTo": borrowers} if borrowers is not None else {})}
    return save(client, {ALICE_MOVIES: setting, BOB_MOVIES: {"mode": "auto", **bob_movies}})


def test_borrows_never_reach_users_the_library_is_not_lent_to(family, client):
    service, folder = family
    # Lent to Bob only, and Carol also opens his only receiving library: Bob cannot borrow.
    body = lend_to(client, [BOB], receive=False)
    assert library(body, ALICE_MOVIES)["lendsTo"] == []
    assert ok(call(client, "GET", "/catalog")) == {"libraries": []}
    error(call(client, "PUT", f"/borrows/{FILM}"), 403, "not_lendable")
    # Lent to both of them, or to everyone: the shared library is fine.
    for borrowers in ([BOB, CAROL], None):
        body = lend_to(client, borrowers, receive=False)
        assert library(body, ALICE_MOVIES)["lendsTo"] == [{"id": BOB, "name": "Bob"}, {"id": CAROL, "name": "Carol"}]
    assert ok(call(client, "PUT", f"/borrows/{FILM}"))["library"] == {"id": FAMILY, "name": "Family Movies"}
    assert (folder / "Film").exists()


def test_users_who_can_open_the_lending_library_may_see_borrows(family, client):
    service, folder = family
    # Alice can open her own library, so a library Bob shares with her is fine. Carol is not involved.
    service.fake.users[ALICE]["Policy"]["EnabledFolders"].append(BOB_MOVIES)
    service.refresh()
    body = lend_to(client, [BOB])
    assert library(body, ALICE_MOVIES)["lendsTo"] == [{"id": BOB, "name": "Bob"}]
    assert ok(call(client, "PUT", f"/borrows/{FILM}"))["library"] == {"id": BOB_MOVIES, "name": "Bob Movies"}


def test_a_private_library_wins_over_a_preferred_shared_one(family, client):
    service, folder = family
    # Family Movies accepts shares from Alice and Bob Movies does not, but only Bob Movies keeps the borrow
    # away from Carol.
    save(client, {ALICE_MOVIES: {"mode": "auto", "lend": True, "lendTo": [BOB]},
                  BOB_MOVIES: {"mode": "auto", "receiveFrom": [CAROL]},
                  FAMILY: {"mode": "none", "receiveFrom": [ALICE]}})
    assert ok(call(client, "PUT", f"/borrows/{FILM}"))["library"] == {"id": BOB_MOVIES, "name": "Bob Movies"}
    assert not (folder / "Film").exists()
