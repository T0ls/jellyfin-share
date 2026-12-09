"""Library ownership and receiving libraries, set through /plugin/v1/libraries (docs/plugin-api.md)."""

import json
import logging

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import ADMIN, ALICE, BOB, PLUGIN_TOKEN, write

AUTH = {"Authorization": f"Bearer {PLUGIN_TOKEN}"}
CAROL = "d" * 32
FILM = "1" * 32
# Library IDs from FakeJellyfin: Alice Movies 1, Alice Shows 2, Bob Movies 3, Bob Shows 4.
ALICE_MOVIES, BOB_MOVIES = f"{1:032x}", f"{3:032x}"
FAMILY, CAROL_MOVIES = f"{10:032x}", f"{11:032x}"


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def family(make_service, media):
    """Alice and Bob both open Family Movies, which holds FILM. Carol has her own movies library."""
    tmp_path, roots = media
    fake = make_service.fake
    fake.users[CAROL] = {"Name": "Carol", "Policy": {"EnabledFolders": []}}
    folders = {name: tmp_path / "media" / name / "movies" for name in ("family", "carol")}
    for folder in folders.values():
        folder.mkdir(parents=True)
    fake.add_library("Family Movies", "movies", [folders["family"]], [ALICE, BOB], 10)
    fake.add_library("Carol Movies", "movies", [folders["carol"]], [CAROL], 11)
    fake.items[FILM] = {"Type": "Movie", "Path": str(write(folders["family"] / "Film.mkv")), "ParentId": "f" * 32}
    return folders


def libraries(client):
    response = client.get("/plugin/v1/libraries", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def library(body, library_id):
    return next(entry for entry in body["libraries"] if entry["id"] == library_id)


def save(client, settings, revision=None):
    if revision is None:
        revision = libraries(client)["revision"]
    return client.put("/plugin/v1/libraries", headers=AUTH, json={"revision": revision, "libraries": settings})


def item(client, user, method="GET", recipient=None):
    path = f"/plugin/v1/items/{FILM}" + (f"/shares/{recipient}" if recipient else "")
    return client.request(method, path, headers={**AUTH, "X-Jellyfin-User-Id": user})


def names(response):
    assert response.status_code == 200, response.text
    return [(entry["name"], entry["shared"]) for entry in response.json()["recipients"]]


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    return response.json()["message"]


# --- Report ------------------------------------------------------------------------------------

def test_report_lists_owners_access_and_receivers(make_service, media, client):
    _, roots = media
    make_service()
    body = libraries(client)
    assert body["revision"] == 0
    assert [entry["name"] for entry in body["libraries"]] == ["Alice Movies", "Alice Shows", "Bob Movies",
                                                              "Bob Shows"]
    assert library(body, ALICE_MOVIES) == {
        "id": ALICE_MOVIES, "name": "Alice Movies", "kind": "movie",
        "locations": [str(roots["alice"]["movies"])],
        "setting": {"mode": "auto", "receive": True, "lend": False},
        "access": [{"id": ADMIN, "name": "Admin", "allLibraries": True},
                   {"id": ALICE, "name": "Alice", "allLibraries": False}],
        "owners": [{"id": ALICE, "name": "Alice"}],
        "receivesFor": [{"id": ALICE, "name": "Alice", "from": None}],
        "lendsTo": [],
        "problems": [],
    }


def test_report_needs_token_and_readiness(make_service, client):
    make_service.fake.available = False
    make_service(refresh=False)
    assert client.get("/plugin/v1/libraries").status_code == 401
    error(client.get("/plugin/v1/libraries", headers=AUTH), 503, "not_ready")


def test_library_seen_by_several_users_has_no_automatic_owner(make_service, family, client, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    make_service()
    entry = library(libraries(client), FAMILY)
    assert entry["owners"] == [] and [p["code"] for p in entry["problems"]] == ["no_single_user"]
    assert "not Alice, Bob" in entry["problems"][0]["message"]
    assert 'Library "Family Movies" (movie): owned by nobody' in caplog.text
    error(item(client, ALICE), 403, "not_owner")


def test_unmounted_and_overlapping_folders_are_reported(make_service, media, client):
    tmp_path, roots = media
    fake = make_service.fake
    fake.add_library("Missing", "movies", [tmp_path / "not-mounted"], [ALICE], 9)
    (roots["alice"]["movies"] / "nested").mkdir()
    fake.add_library("Nested", "movies", [roots["alice"]["movies"] / "nested"], [BOB], 12)
    service = make_service()
    body = libraries(client)
    assert [p["code"] for p in library(body, f"{9:032x}")["problems"]] == ["folder_unavailable"]
    for library_id in (ALICE_MOVIES, f"{12:032x}"):
        entry = library(body, library_id)
        assert [p["code"] for p in entry["problems"]] == ["folders_overlap"] and entry["owners"] == []
    assert roots["alice"]["movies"] not in service.directory.all_roots()
    # Bob still receives in his own library.
    assert service.directory.target(BOB, "movies", ALICE).locations[0] == roots["bob"]["movies"]


# --- Settings ----------------------------------------------------------------------------------

def test_chosen_owner_shares_with_users_who_cannot_see_the_library(make_service, family, client):
    make_service()
    body = save(client, {FAMILY: {"mode": "user", "userId": ALICE}}).json()
    assert body["revision"] == 1
    entry = library(body, FAMILY)
    assert entry["setting"] == {"mode": "user", "userId": ALICE, "receive": True, "lend": False}
    assert entry["owners"] == [{"id": ALICE, "name": "Alice"}] and entry["problems"] == []
    # Bob already opens Family Movies and Admin opens everything: only Carol can receive.
    assert names(item(client, ALICE)) == [("Carol", False)]
    error(item(client, ALICE, "PUT", BOB), 400, "invalid_recipient")
    assert names(item(client, ALICE, "PUT", CAROL)) == [("Carol", True)]
    assert (family["carol"] / "Film.mkv").exists()
    # Bob can open the library but does not own it.
    error(item(client, BOB), 403, "not_owner")


def test_everyone_mode_lets_every_user_with_access_manage_shares(make_service, family, client):
    make_service()
    save(client, {FAMILY: {"mode": "everyone"}})
    names(item(client, ALICE, "PUT", CAROL))
    assert names(item(client, BOB)) == [("Carol", True)]
    assert names(item(client, BOB, "DELETE", CAROL)) == [("Carol", False)]
    assert not (family["carol"] / "Film.mkv").exists()
    # The admin opens the library, so owns it too.
    assert names(item(client, ADMIN)) == [("Carol", False)]


def test_admin_can_own_a_library(make_service, media, client):
    _, roots = media
    service = make_service()
    service.fake.items[FILM] = {"Type": "Movie", "Path": str(write(roots["alice"]["movies"] / "Film.mkv")),
                                "ParentId": "f" * 32}
    save(client, {ALICE_MOVIES: {"mode": "user", "userId": ADMIN}})
    assert names(item(client, ADMIN, "PUT", BOB)) == [("Bob", True)]
    error(item(client, ALICE), 403, "not_owner")


def test_none_mode_and_unusable_owners_fail_closed(make_service, family, client):
    service = make_service()
    service.fake.users[BOB]["Policy"]["IsDisabled"] = True
    service.refresh()
    body = save(client, {FAMILY: {"mode": "user", "userId": CAROL}, ALICE_MOVIES: {"mode": "none"},
                         BOB_MOVIES: {"mode": "user", "userId": BOB}}).json()
    assert [p["code"] for p in library(body, FAMILY)["problems"]] == ["owner_without_access"]
    assert [p["code"] for p in library(body, BOB_MOVIES)["problems"]] == ["owner_unavailable"]
    assert library(body, ALICE_MOVIES)["problems"] == []
    for library_id in (FAMILY, ALICE_MOVIES, BOB_MOVIES):
        assert library(body, library_id)["owners"] == []
    error(item(client, ALICE), 403, "not_owner")


def test_receive_setting_chooses_the_target_library(make_service, family, media, client):
    _, roots = media
    service = make_service()
    # Carol also opens Bob Movies. Her own library has fewer users, so it receives.
    service.fake.users[CAROL]["Policy"]["EnabledFolders"].append(BOB_MOVIES)
    service.refresh()
    assert service.directory.target(CAROL, "movies", ALICE).id == CAROL_MOVIES
    body = save(client, {CAROL_MOVIES: {"mode": "auto", "receive": False},
                         FAMILY: {"mode": "user", "userId": ALICE}}).json()
    assert library(body, BOB_MOVIES)["receivesFor"] == [{"id": BOB, "name": "Bob", "from": None},
                                                        {"id": CAROL, "name": "Carol", "from": None}]
    names(item(client, ALICE, "PUT", CAROL))
    assert (roots["bob"]["movies"] / "Film.mkv").exists()
    save(client, {BOB_MOVIES: {"mode": "auto", "receive": False}, CAROL_MOVIES: {"mode": "auto", "receive": False},
                  FAMILY: {"mode": "user", "userId": ALICE}})
    # Carol keeps the existing share, so she is still listed, but cannot receive new ones.
    assert names(item(client, ALICE)) == [("Carol", True)]
    names(item(client, ALICE, "DELETE", CAROL))
    assert names(item(client, ALICE)) == []
    error(item(client, ALICE, "PUT", CAROL), 400, "no_target_library")


def test_settings_apply_at_once_and_persist(make_service, family, client, media):
    tmp_path, _ = media
    service = make_service()
    service.fake.requests.clear()
    save(client, {FAMILY: {"mode": "user", "userId": ALICE}, "9" * 32: {"mode": "none"}})
    assert service.fake.requests == []  # no Jellyfin round trip
    assert service.directory.roots(ALICE, "movies")[-1] == family["family"]
    stored = json.loads((tmp_path / "state" / "shares.json").read_text())["libraries"]
    # Defaults are not stored; settings of unknown libraries are kept but not listed.
    assert stored == {"revision": 1, "settings": {FAMILY: {"mode": "user", "userId": ALICE, "receive": True},
                                                  "9" * 32: {"mode": "none", "receive": True}}}
    assert "9" * 32 not in [entry["id"] for entry in libraries(client)["libraries"]]
    service.close()
    make_service()
    assert library(libraries(client), FAMILY)["owners"] == [{"id": ALICE, "name": "Alice"}]
    # Libraries left out go back to automatic.
    assert save(client, {}).json()["revision"] == 2
    assert library(libraries(client), FAMILY)["owners"] == []


def test_stale_revision_is_a_conflict(make_service, family, client):
    make_service()
    save(client, {FAMILY: {"mode": "everyone"}})
    error(save(client, {FAMILY: {"mode": "none"}}, revision=0), 409, "conflict")
    assert library(libraries(client), FAMILY)["setting"]["mode"] == "everyone"


@pytest.mark.parametrize("body", [
    {"revision": 0, "libraries": {FAMILY: {"mode": "owner"}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "user"}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "user", "userId": "alice"}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "everyone", "userId": ALICE}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "auto", "receive": "yes"}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "auto", "extra": 1}}},
    {"revision": 0, "libraries": {"family": {"mode": "auto"}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "none"},
                                  f"{FAMILY[:8]}-{FAMILY[8:12]}-{FAMILY[12:16]}-{FAMILY[16:20]}-{FAMILY[20:]}":
                                      {"mode": "auto"}}},
    {"revision": "0", "libraries": {}},
    {"libraries": {}},
    {"revision": 0, "libraries": {}, "extra": True},
])
def test_malformed_settings_are_rejected(make_service, family, client, body):
    make_service()
    error(client.put("/plugin/v1/libraries", headers=AUTH, json=body), 400, "invalid_request")
    assert libraries(client)["revision"] == 0


def test_dashed_ids_are_normalized(make_service, family, client):
    make_service()
    dashed = f"{ALICE[:8]}-{ALICE[8:12]}-{ALICE[12:16]}-{ALICE[16:20]}-{ALICE[20:]}".upper()
    body = save(client, {FAMILY.upper(): {"mode": "user", "userId": dashed}}).json()
    assert library(body, FAMILY)["setting"]["userId"] == ALICE


def test_invalid_stored_settings_stop_startup(make_service, media):
    tmp_path, _ = media
    service = make_service()
    service.state["libraries"]["settings"][FAMILY] = {"mode": "user"}
    service.save()
    service.close()
    with pytest.raises(RuntimeError, match="library settings"):
        make_service()


def test_removed_variables_are_reported(make_service, monkeypatch, caplog):
    monkeypatch.setenv("TARGET_LIBRARIES", "Alice Movies")
    make_service()
    assert "TARGET_LIBRARIES is no longer used" in caplog.text


# --- Preview -----------------------------------------------------------------------------------

def preview(client, settings, **extra):
    return client.post("/plugin/v1/libraries/preview", headers=AUTH, json={"libraries": settings, **extra})


def test_preview_shows_the_effect_without_saving(make_service, family, client, media):
    tmp_path, _ = media
    service = make_service()
    save(client, {FAMILY: {"mode": "everyone"}})
    stored = (tmp_path / "state" / "shares.json").read_text()
    service.fake.requests.clear()
    response = preview(client, {FAMILY: {"mode": "user", "userId": ALICE}, CAROL_MOVIES: {"mode": "auto",
                                                                                          "receive": False}})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["revision"] == 1
    assert library(body, FAMILY)["setting"] == {"mode": "user", "userId": ALICE, "receive": True, "lend": False}
    assert library(body, FAMILY)["owners"] == [{"id": ALICE, "name": "Alice"}]
    assert library(body, CAROL_MOVIES)["receivesFor"] == []
    # Nothing changed: stored settings, revision, live owners, and no Jellyfin request.
    assert (tmp_path / "state" / "shares.json").read_text() == stored
    assert library(libraries(client), FAMILY)["setting"]["mode"] == "everyone"
    assert service.directory.target(CAROL, "movies", ALICE).id == CAROL_MOVIES
    assert service.fake.requests == []


def test_preview_reports_problems_and_ignores_revision(make_service, family, client):
    make_service()
    body = preview(client, {FAMILY: {"mode": "user", "userId": CAROL}}, revision=99).json()
    assert [p["code"] for p in library(body, FAMILY)["problems"]] == ["owner_without_access"]
    assert body["revision"] == 0


@pytest.mark.parametrize("body", [
    {"libraries": {FAMILY: {"mode": "user"}}},
    {"libraries": {"family": {"mode": "auto"}}},
    {"revision": "0", "libraries": {}},
    {},
])
def test_malformed_preview_is_rejected(make_service, family, client, body):
    make_service()
    error(client.post("/plugin/v1/libraries/preview", headers=AUTH, json=body), 400, "invalid_request")


def test_preview_needs_token_and_readiness(make_service, client):
    make_service.fake.available = False
    make_service(refresh=False)
    assert client.post("/plugin/v1/libraries/preview", json={"libraries": {}}).status_code == 401
    error(client.post("/plugin/v1/libraries/preview", headers=AUTH, json={"libraries": {}}), 503, "not_ready")


# --- Receiving from chosen users ---------------------------------------------------------------

def test_report_lists_enabled_users(make_service, family, client):
    service = make_service()
    service.fake.users[BOB]["Policy"]["IsDisabled"] = True
    service.refresh()
    assert libraries(client)["users"] == [{"id": ADMIN, "name": "Admin"}, {"id": ALICE, "name": "Alice"},
                                          {"id": CAROL, "name": "Carol"}]


def test_receive_from_limits_who_can_share_with_the_user(make_service, family, client):
    make_service()
    body = save(client, {FAMILY: {"mode": "user", "userId": ALICE},
                         CAROL_MOVIES: {"mode": "auto", "receiveFrom": [BOB]}}).json()
    assert library(body, CAROL_MOVIES)["setting"] == {"mode": "auto", "receive": True, "receiveFrom": [BOB], "lend": False}
    assert library(body, CAROL_MOVIES)["receivesFor"] == [
        {"id": CAROL, "name": "Carol", "from": [{"id": BOB, "name": "Bob"}]}]
    # Carol accepts shares from Bob only, so Alice cannot share with her.
    assert names(item(client, ALICE)) == []
    error(item(client, ALICE, "PUT", CAROL), 400, "no_target_library")
    # An empty list accepts nobody.
    body = save(client, {FAMILY: {"mode": "user", "userId": ALICE},
                         CAROL_MOVIES: {"mode": "auto", "receiveFrom": []}}).json()
    assert library(body, CAROL_MOVIES)["receivesFor"] == []
    body = save(client, {FAMILY: {"mode": "user", "userId": ALICE},
                         CAROL_MOVIES: {"mode": "auto", "receiveFrom": [ALICE]}}).json()
    assert names(item(client, ALICE, "PUT", CAROL)) == [("Carol", True)]
    assert (family["carol"] / "Film.mkv").exists()


def test_each_sender_gets_the_library_that_accepts_them(make_service, family, client):
    service = make_service()
    # Carol also opens Bob Movies, which has more users, so her own library is preferred when it accepts.
    service.fake.users[CAROL]["Policy"]["EnabledFolders"].append(BOB_MOVIES)
    service.refresh()
    body = save(client, {CAROL_MOVIES: {"mode": "auto", "receiveFrom": [BOB]}}).json()
    directory = service.directory
    assert directory.target(CAROL, "movies", BOB).id == CAROL_MOVIES
    assert directory.target(CAROL, "movies", ALICE).id == BOB_MOVIES
    assert library(body, BOB_MOVIES)["receivesFor"] == [
        {"id": BOB, "name": "Bob", "from": None},
        {"id": CAROL, "name": "Carol", "from": [{"id": ADMIN, "name": "Admin"}, {"id": ALICE, "name": "Alice"}]}]
    assert library(body, CAROL_MOVIES)["receivesFor"] == [
        {"id": CAROL, "name": "Carol", "from": [{"id": BOB, "name": "Bob"}]}]


@pytest.mark.parametrize("setting", [
    {"mode": "auto", "receive": False, "receiveFrom": [ALICE]},
    {"mode": "auto", "receiveFrom": ALICE},
    {"mode": "auto", "receiveFrom": ["alice"]},
    {"mode": "auto", "receiveFrom": [1]},
])
def test_malformed_receive_from_is_rejected(make_service, family, client, setting):
    make_service()
    error(save(client, {CAROL_MOVIES: setting}), 400, "invalid_request")
    error(preview(client, {CAROL_MOVIES: setting}), 400, "invalid_request")


def test_receive_from_ids_are_normalized(make_service, family, client):
    make_service()
    dashed = f"{BOB[:8]}-{BOB[8:12]}-{BOB[12:16]}-{BOB[16:20]}-{BOB[20:]}".upper()
    body = save(client, {CAROL_MOVIES: {"mode": "auto", "receiveFrom": [dashed, BOB, ALICE]}}).json()
    assert library(body, CAROL_MOVIES)["setting"]["receiveFrom"] == sorted([ALICE, BOB])
