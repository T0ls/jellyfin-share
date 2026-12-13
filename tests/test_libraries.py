"""Library owners, receiving, and settings, through /plugin/v2/libraries (docs/plugin-api.md, "Libraries")."""

import json
import logging

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import ADMIN, ALICE, BOB, PERSONAL, PLUGIN_TOKEN, owned_by, write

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
    """Alice and Bob both open Family Movies, which holds FILM. Carol has her own movies library.

    Neither library is configured until a test saves settings (see configured()).
    """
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


def configured(overrides=None):
    """Personal libraries owned by their users, Carol's too, then the overrides by library ID."""
    return {**PERSONAL, CAROL_MOVIES: owned_by(CAROL), **(overrides or {})}


def libraries(client):
    response = client.get("/plugin/v2/libraries", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def library(body, library_id):
    return next(entry for entry in body["libraries"] if entry["id"] == library_id)


def save(client, settings, revision=None):
    if revision is None:
        revision = libraries(client)["revision"]
    response = client.put("/plugin/v2/libraries", headers=AUTH, json={"revision": revision, "libraries": settings})
    return response


def saved(client, settings):
    response = save(client, settings)
    assert response.status_code == 200, response.text
    return response.json()


def item(client, user, method="GET", recipient=None):
    path = f"/plugin/v2/items/{FILM}" + (f"/shares/{recipient}" if recipient else "")
    return client.request(method, path, headers={**AUTH, "X-Jellyfin-User-Id": user})


def names(response):
    assert response.status_code == 200, response.text
    return [(entry["name"], entry["shared"]) for entry in response.json()["recipients"]]


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    return response.json()["message"]


def codes(entry):
    return [problem["code"] for problem in entry["problems"]]


# --- Report ------------------------------------------------------------------------------------

def test_report_lists_owners_access_and_receivers(make_service, media, client):
    _, roots = media
    make_service()
    body = libraries(client)
    assert set(body) == {"revision", "ownerEditing", "users", "libraries"} and body["ownerEditing"] is True
    assert [entry["name"] for entry in body["libraries"]] == ["Alice Movies", "Alice Shows", "Bob Movies",
                                                              "Bob Shows"]
    person = {ADMIN: {"id": ADMIN, "name": "Admin"}, ALICE: {"id": ALICE, "name": "Alice"},
              BOB: {"id": BOB, "name": "Bob"}}
    assert library(body, ALICE_MOVIES) == {
        "id": ALICE_MOVIES, "name": "Alice Movies", "kind": "movie",
        "locations": [str(roots["alice"]["movies"])],
        "setting": {"owners": [ALICE], "receive": True, "lend": False},
        "suggestedOwners": [],
        "access": [{"id": ADMIN, "name": "Admin", "allLibraries": True},
                   {"id": ALICE, "name": "Alice", "allLibraries": False}],
        "owners": [person[ALICE]],
        "viewers": [],
        "receivesFor": [{**person[ALICE], "from": None}],
        "senders": [{**person[ADMIN], "eligible": False, "reason": "owns_no_library"},
                    {**person[ALICE], "eligible": True, "reason": None},
                    {**person[BOB], "eligible": True, "reason": None}],
        "borrowers": [{**person[ADMIN], "eligible": False, "reason": "all_libraries"},
                      {**person[ALICE], "eligible": False, "reason": "opens_library"},
                      {**person[BOB], "eligible": True, "reason": None}],
        "lendsTo": [],
        "problems": [],
    }


def test_report_needs_token_and_readiness(make_service, client):
    make_service.fake.available = False
    make_service(refresh=False)
    assert client.get("/plugin/v2/libraries").status_code == 401
    error(client.get("/plugin/v2/libraries", headers=AUTH), 503, "not_ready")


def test_unconfigured_libraries_are_inert_and_suggest_an_owner(make_service, family, client, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    make_service()
    body = libraries(client)
    entry = library(body, FAMILY)
    assert entry["setting"] is None and entry["owners"] == [] and entry["receivesFor"] == []
    assert codes(entry) == ["unconfigured"] and entry["suggestedOwners"] == []
    # Exactly one user opens Carol Movies, so she is suggested, but nothing applies until it is saved.
    assert library(body, CAROL_MOVIES)["suggestedOwners"] == [CAROL]
    assert library(body, CAROL_MOVIES)["receivesFor"] == []
    assert 'Library "Family Movies": This library is not configured yet' in caplog.text
    error(item(client, ALICE), 403, "not_owner")


def test_unmounted_and_overlapping_folders_are_reported(make_service, media, client):
    tmp_path, roots = media
    fake = make_service.fake
    fake.add_library("Missing", "movies", [tmp_path / "not-mounted"], [ALICE], 9)
    (roots["alice"]["movies"] / "nested").mkdir()
    fake.add_library("Nested", "movies", [roots["alice"]["movies"] / "nested"], [BOB], 12)
    service = make_service()
    body = saved(client, {**PERSONAL, f"{9:032x}": owned_by(ALICE), f"{12:032x}": owned_by(BOB)})
    assert codes(library(body, f"{9:032x}")) == ["folder_unavailable"]
    for library_id in (ALICE_MOVIES, f"{12:032x}"):
        entry = library(body, library_id)
        assert codes(entry) == ["folders_overlap"] and entry["owners"] == []
    assert roots["alice"]["movies"] not in service.directory.all_roots()
    # Bob still receives in his own library.
    assert service.directory.target(BOB, "movies", ALICE).locations[0] == roots["bob"]["movies"]


# --- Owners and viewers ------------------------------------------------------------------------

def test_owners_share_and_viewers_do_not(make_service, family, client):
    make_service()
    body = saved(client, configured({FAMILY: owned_by(ALICE)}))
    assert body["revision"] == 1
    entry = library(body, FAMILY)
    assert entry["setting"] == {"owners": [ALICE], "receive": True, "lend": False}
    assert entry["owners"] == [{"id": ALICE, "name": "Alice"}] and entry["problems"] == []
    # Bob already opens Family Movies and Admin opens everything: only Carol can receive.
    assert names(item(client, ALICE)) == [("Carol", False)]
    error(item(client, ALICE, "PUT", BOB), 400, "invalid_recipient")
    assert names(item(client, ALICE, "PUT", CAROL)) == [("Carol", True)]
    assert (family["carol"] / "Film.mkv").exists()
    # Bob can open the library but is a viewer: he cannot share from it.
    error(item(client, BOB), 403, "not_owner")


def test_several_owners_manage_each_others_shares(make_service, family, client):
    make_service()
    saved(client, configured({FAMILY: owned_by(ALICE, owners=[ALICE, BOB, ADMIN])}))
    names(item(client, ALICE, "PUT", CAROL))
    assert names(item(client, BOB)) == [("Carol", True)]
    assert names(item(client, BOB, "DELETE", CAROL)) == [("Carol", False)]
    assert not (family["carol"] / "Film.mkv").exists()
    assert names(item(client, ADMIN)) == [("Carol", False)]


def test_admin_can_own_a_library(make_service, media, client):
    _, roots = media
    service = make_service()
    service.fake.items[FILM] = {"Type": "Movie", "Path": str(write(roots["alice"]["movies"] / "Film.mkv")),
                                "ParentId": "f" * 32}
    saved(client, {**PERSONAL, ALICE_MOVIES: owned_by(ADMIN)})
    assert names(item(client, ADMIN, "PUT", BOB)) == [("Bob", True)]
    error(item(client, ALICE), 403, "not_owner")


def test_unusable_owners_are_ignored_and_reported(make_service, family, client):
    service = make_service()
    service.fake.users[BOB]["Policy"]["IsDisabled"] = True
    service.refresh()
    body = saved(client, configured({FAMILY: owned_by(ALICE, owners=[ALICE, CAROL]),
                                     ALICE_MOVIES: owned_by(ALICE, owners=[]),
                                     BOB_MOVIES: owned_by(BOB)}))
    assert codes(library(body, FAMILY)) == ["owner_without_access"]
    assert library(body, FAMILY)["owners"] == [{"id": ALICE, "name": "Alice"}]
    assert codes(library(body, BOB_MOVIES)) == ["owner_unavailable"]
    assert library(body, ALICE_MOVIES)["problems"] == []
    for library_id in (ALICE_MOVIES, BOB_MOVIES):
        assert library(body, library_id)["owners"] == []


def test_shares_go_only_into_libraries_the_recipient_owns(make_service, family, client):
    service = make_service()
    # Carol also opens Bob Movies, as a viewer. Her own library does not receive.
    service.fake.users[CAROL]["Policy"]["EnabledFolders"].append(BOB_MOVIES)
    service.refresh()
    body = saved(client, configured({FAMILY: owned_by(ALICE), CAROL_MOVIES: owned_by(CAROL, receive=False)}))
    assert library(body, BOB_MOVIES)["receivesFor"] == [{"id": BOB, "name": "Bob", "from": None}]
    assert service.directory.target(CAROL, "movies", ALICE) is None
    # Carol owns no library that receives, so she is not a recipient, even though she would see Bob's copy.
    error(item(client, ALICE, "PUT", CAROL), 400, "no_target_library")
    assert names(item(client, ALICE)) == []


def test_recipients_show_who_else_sees_the_copy(make_service, family, media, client):
    _, roots = media
    service = make_service()
    service.fake.users[CAROL]["Policy"]["EnabledFolders"].append(BOB_MOVIES)
    service.refresh()
    service.fake.items[FILM]["Path"] = str(write(roots["alice"]["movies"] / "Film.mkv"))
    body = item(client, ALICE).json()
    bob = next(entry for entry in body["recipients"] if entry["id"] == BOB)
    assert bob["viewers"] == [{"id": BOB, "name": "Bob"}, {"id": CAROL, "name": "Carol"}]


# --- Settings ----------------------------------------------------------------------------------

def test_settings_apply_at_once_and_persist(make_service, family, client, media):
    tmp_path, _ = media
    service = make_service()
    service.fake.requests.clear()
    settings = configured({FAMILY: owned_by(ALICE), "9" * 32: owned_by(ALICE, owners=[], receive=False)})
    saved(client, settings)
    assert service.fake.requests == []  # no Jellyfin round trip
    assert family["family"] in service.directory.roots(ALICE, "movies")
    stored = json.loads((tmp_path / "state" / "shares.json").read_text())["libraries"]
    # Settings of unknown libraries are kept but not listed.
    stored.pop("locations")  # remembered folders, see test_settings_follow_a_library_jellyfin_gave_a_new_id
    assert stored == {"format": main.SETTINGS_FORMAT, "revision": 1, "settings": settings}
    assert "9" * 32 not in [entry["id"] for entry in libraries(client)["libraries"]]
    service.close()
    make_service()
    assert library(libraries(client), FAMILY)["owners"] == [{"id": ALICE, "name": "Alice"}]
    # Libraries left out become not configured.
    assert saved(client, {})["revision"] == 2
    assert library(libraries(client), FAMILY)["setting"] is None
    assert library(libraries(client), ALICE_MOVIES)["setting"] is None


def test_stale_revision_is_a_conflict(make_service, family, client):
    make_service()
    saved(client, configured({FAMILY: owned_by(ALICE)}))
    error(save(client, configured(), revision=0), 409, "conflict")
    assert library(libraries(client), FAMILY)["setting"]["owners"] == [ALICE]


@pytest.mark.parametrize("body", [
    {"revision": 0, "libraries": {FAMILY: {}}},
    {"revision": 0, "libraries": {FAMILY: {"owners": ALICE}}},
    {"revision": 0, "libraries": {FAMILY: {"owners": ["alice"]}}},
    {"revision": 0, "libraries": {FAMILY: {"owners": [ALICE], "receive": "yes"}}},
    {"revision": 0, "libraries": {FAMILY: {"owners": [ALICE], "extra": 1}}},
    {"revision": 0, "libraries": {FAMILY: {"mode": "user", "userId": ALICE}}},
    {"revision": 0, "libraries": {FAMILY: {"owners": [ALICE], "mode": "user"}}},
    {"revision": 0, "libraries": {"family": {"owners": []}}},
    {"revision": 0, "libraries": {FAMILY: {"owners": []},
                                  f"{FAMILY[:8]}-{FAMILY[8:12]}-{FAMILY[12:16]}-{FAMILY[16:20]}-{FAMILY[20:]}":
                                      {"owners": []}}},
    {"revision": "0", "libraries": {}},
    {"libraries": {}},
    {"revision": 0, "libraries": {}, "extra": True},
])
def test_malformed_settings_are_rejected(make_service, family, client, body):
    make_service()
    error(client.put("/plugin/v2/libraries", headers=AUTH, json=body), 400, "invalid_request")
    assert libraries(client)["revision"] == 0


def test_dashed_ids_are_normalized(make_service, family, client):
    make_service()
    dashed = f"{ALICE[:8]}-{ALICE[8:12]}-{ALICE[12:16]}-{ALICE[16:20]}-{ALICE[20:]}".upper()
    body = saved(client, configured({FAMILY.upper(): owned_by(ALICE, owners=[dashed, ALICE])}))
    assert library(body, FAMILY)["setting"]["owners"] == [ALICE]


def test_invalid_stored_settings_stop_startup(make_service, media):
    service = make_service()
    service.state["libraries"]["settings"][FAMILY] = {"owners": "alice"}
    service.save()
    service.close()
    with pytest.raises(RuntimeError, match="library settings"):
        make_service()


def test_removed_variables_are_reported(make_service, monkeypatch, caplog):
    monkeypatch.setenv("TARGET_LIBRARIES", "Alice Movies")
    make_service()
    assert "TARGET_LIBRARIES is no longer used" in caplog.text


# --- Upgrade from settings with modes (before 3.0.0) -------------------------------------------

def test_settings_with_modes_are_converted_once(make_service, family, media, client, caplog):
    tmp_path, _ = media
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    state = tmp_path / "state" / "shares.json"
    state.parent.mkdir(parents=True)
    # Alice Movies and Carol Movies have no setting (automatic, one user each), Family Movies is automatic
    # with two users, and Bob's libraries use the other modes.
    state.write_text(json.dumps({"version": 2, "shares": [], "updates": {}, "libraries": {"revision": 4, "settings": {
        f"{2:032x}": {"mode": "none", "receive": False},
        BOB_MOVIES: {"mode": "everyone", "receive": True, "receiveFrom": [CAROL], "lend": True, "lendTo": [CAROL]},
        f"{4:032x}": {"mode": "user", "userId": BOB, "receive": True},
    }}}))
    service = make_service(settings=None)
    stored = service.state["libraries"]
    assert stored["format"] == main.SETTINGS_FORMAT and stored["revision"] == 5
    assert stored["settings"] == {
        ALICE_MOVIES: {"owners": [ALICE], "receive": True, "lend": False},
        f"{2:032x}": {"owners": [], "receive": False, "lend": False},
        BOB_MOVIES: {"owners": sorted([ADMIN, BOB]), "receive": True, "receiveFrom": [CAROL], "lend": True,
                     "lendTo": [CAROL]},
        f"{4:032x}": {"owners": [BOB], "receive": True, "lend": False},
        CAROL_MOVIES: {"owners": [CAROL], "receive": True, "lend": False},
    }
    assert 'Library "Family Movies": automatic ownership had 2 users, so it is now not configured' in caplog.text
    assert 'Library "Bob Movies": everyone ownership is now owners: Admin, Bob' in caplog.text
    assert library(libraries(client), FAMILY)["setting"] is None
    # Converted once: a restart leaves the settings alone.
    service.close()
    caplog.clear()
    make_service(settings=None)
    assert "converted" not in caplog.text


# --- Preview -----------------------------------------------------------------------------------

def preview(client, settings, **extra):
    return client.post("/plugin/v2/libraries/preview", headers=AUTH, json={"libraries": settings, **extra})


def test_preview_shows_the_effect_without_saving(make_service, family, client, media):
    tmp_path, _ = media
    service = make_service()
    saved(client, configured({FAMILY: owned_by(ALICE, owners=[ALICE, BOB])}))
    stored = (tmp_path / "state" / "shares.json").read_text()
    service.fake.requests.clear()
    response = preview(client, configured({FAMILY: owned_by(ALICE), CAROL_MOVIES: owned_by(CAROL, receive=False)}))
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["revision"] == 1
    assert library(body, FAMILY)["setting"] == {"owners": [ALICE], "receive": True, "lend": False}
    assert library(body, FAMILY)["owners"] == [{"id": ALICE, "name": "Alice"}]
    assert library(body, CAROL_MOVIES)["receivesFor"] == []
    # Nothing changed: stored settings, revision, live owners, and no Jellyfin request.
    assert (tmp_path / "state" / "shares.json").read_text() == stored
    assert library(libraries(client), FAMILY)["setting"]["owners"] == [ALICE, BOB]
    assert service.directory.target(CAROL, "movies", ALICE).id == CAROL_MOVIES
    assert service.fake.requests == []


def test_preview_reports_problems_and_ignores_revision(make_service, family, client):
    make_service()
    body = preview(client, configured({FAMILY: owned_by(CAROL)}), revision=99).json()
    assert codes(library(body, FAMILY)) == ["owner_without_access"]
    assert body["revision"] == 0


@pytest.mark.parametrize("body", [
    {"libraries": {FAMILY: {"mode": "user"}}},
    {"libraries": {"family": {"owners": []}}},
    {"revision": "0", "libraries": {}},
    {},
])
def test_malformed_preview_is_rejected(make_service, family, client, body):
    make_service()
    error(client.post("/plugin/v2/libraries/preview", headers=AUTH, json=body), 400, "invalid_request")


def test_preview_needs_token_and_readiness(make_service, client):
    make_service.fake.available = False
    make_service(refresh=False)
    assert client.post("/plugin/v2/libraries/preview", json={"libraries": {}}).status_code == 401
    error(client.post("/plugin/v2/libraries/preview", headers=AUTH, json={"libraries": {}}), 503, "not_ready")


# --- Receiving from chosen users ---------------------------------------------------------------

def test_report_lists_enabled_users(make_service, family, client):
    service = make_service()
    service.fake.users[BOB]["Policy"]["IsDisabled"] = True
    service.refresh()
    assert libraries(client)["users"] == [{"id": ADMIN, "name": "Admin"}, {"id": ALICE, "name": "Alice"},
                                          {"id": CAROL, "name": "Carol"}]


def test_receive_from_limits_who_can_share_with_the_user(make_service, family, client):
    make_service()
    body = saved(client, configured({FAMILY: owned_by(ALICE), CAROL_MOVIES: owned_by(CAROL, receiveFrom=[BOB])}))
    assert library(body, CAROL_MOVIES)["setting"] == {"owners": [CAROL], "receive": True, "receiveFrom": [BOB],
                                                      "lend": False}
    assert library(body, CAROL_MOVIES)["receivesFor"] == [
        {"id": CAROL, "name": "Carol", "from": [{"id": BOB, "name": "Bob"}]}]
    # Carol accepts shares from Bob only, so Alice cannot share with her.
    assert names(item(client, ALICE)) == []
    error(item(client, ALICE, "PUT", CAROL), 400, "no_target_library")
    # An empty list accepts nobody.
    body = saved(client, configured({FAMILY: owned_by(ALICE), CAROL_MOVIES: owned_by(CAROL, receiveFrom=[])}))
    assert library(body, CAROL_MOVIES)["receivesFor"] == []
    saved(client, configured({FAMILY: owned_by(ALICE), CAROL_MOVIES: owned_by(CAROL, receiveFrom=[ALICE])}))
    assert names(item(client, ALICE, "PUT", CAROL)) == [("Carol", True)]
    assert (family["carol"] / "Film.mkv").exists()


def test_each_sender_gets_the_library_that_accepts_them(make_service, family, client):
    service = make_service()
    # Carol also owns Carol Shared, which more users open, so Carol Movies is preferred when it accepts.
    shared = family["carol"].parent / "shared"
    shared.mkdir()
    service.fake.add_library("Carol Shared", "movies", [shared], [CAROL, BOB], 13)
    service.refresh()
    body = saved(client, configured({CAROL_MOVIES: owned_by(CAROL, receiveFrom=[BOB]),
                                     f"{13:032x}": owned_by(CAROL)}))
    directory = service.directory
    assert directory.target(CAROL, "movies", BOB).id == CAROL_MOVIES
    assert directory.target(CAROL, "movies", ALICE).id == f"{13:032x}"
    assert library(body, f"{13:032x}")["receivesFor"] == [
        {"id": CAROL, "name": "Carol", "from": [{"id": ADMIN, "name": "Admin"}, {"id": ALICE, "name": "Alice"}]}]
    assert library(body, CAROL_MOVIES)["receivesFor"] == [
        {"id": CAROL, "name": "Carol", "from": [{"id": BOB, "name": "Bob"}]}]


@pytest.mark.parametrize("setting", [
    {"owners": [CAROL], "receive": False, "receiveFrom": [ALICE]},
    {"owners": [CAROL], "receiveFrom": ALICE},
    {"owners": [CAROL], "receiveFrom": ["alice"]},
    {"owners": [CAROL], "receiveFrom": [1]},
])
def test_malformed_receive_from_is_rejected(make_service, family, client, setting):
    make_service()
    error(save(client, configured({CAROL_MOVIES: setting})), 400, "invalid_request")
    error(preview(client, configured({CAROL_MOVIES: setting})), 400, "invalid_request")


def test_receive_from_ids_are_normalized(make_service, family, client):
    make_service()
    dashed = f"{BOB[:8]}-{BOB[8:12]}-{BOB[12:16]}-{BOB[16:20]}-{BOB[20:]}".upper()
    body = saved(client, configured({CAROL_MOVIES: owned_by(CAROL, receiveFrom=[dashed, BOB, ALICE])}))
    assert library(body, CAROL_MOVIES)["setting"]["receiveFrom"] == sorted([ALICE, BOB])


def test_senders_and_borrowers_explain_who_is_not_eligible(make_service, family, client):
    make_service()
    body = saved(client, configured({FAMILY: owned_by(ALICE), CAROL_MOVIES: owned_by(CAROL, receive=False)}))
    reasons = {entry["id"]: entry["reason"] for entry in library(body, FAMILY)["borrowers"]}
    # Alice and Bob open Family Movies, and Carol's only library does not receive.
    assert reasons == {ADMIN: "all_libraries", ALICE: "opens_library", BOB: "opens_library",
                       CAROL: "no_receiving_library"}
    reasons = {entry["id"]: entry["reason"] for entry in library(body, BOB_MOVIES)["borrowers"]}
    assert reasons == {ADMIN: "all_libraries", ALICE: None, BOB: "opens_library", CAROL: "no_receiving_library"}
    senders = {entry["id"]: entry["eligible"] for entry in library(body, BOB_MOVIES)["senders"]}
    assert senders == {ADMIN: False, ALICE: True, BOB: True, CAROL: True}


# --- Library IDs that Jellyfin changes, and removed libraries -------------------------------------

def test_settings_follow_a_library_jellyfin_gave_a_new_id(make_service, family, client, caplog):
    service = make_service()
    saved(client, configured({FAMILY: owned_by(ALICE, lend=True)}))
    revision = libraries(client)["revision"]
    # Jellyfin 12.4 gives a renamed library a new ID (verified 2026-12-13): the folders stay the same.
    renamed = next(folder for folder in service.fake.folders if folder["ItemId"] == FAMILY)
    renamed.update(ItemId="7" * 32, Name="Cinema")
    for user in service.fake.users.values():
        user["Policy"]["EnabledFolders"] = ["7" * 32 if f == FAMILY else f for f in user["Policy"]["EnabledFolders"]]
    with caplog.at_level(logging.WARNING):
        service.refresh()
    body = libraries(client)
    assert library(body, "7" * 32)["setting"] == owned_by(ALICE, lend=True)
    assert FAMILY not in [entry["id"] for entry in body["libraries"]]
    assert body["revision"] == revision + 1
    assert "new Jellyfin ID" in caplog.text and "removed from Jellyfin" not in caplog.text
    assert family["family"] in service.directory.roots(ALICE, "movies")


def test_a_new_library_with_other_folders_does_not_take_settings(make_service, family, client, caplog):
    service = make_service()
    saved(client, configured({FAMILY: owned_by(ALICE)}))
    service.fake.folders = [folder for folder in service.fake.folders if folder["ItemId"] != FAMILY]
    service.fake.add_library("Other", "movies", [family["carol"].parent / "other"], [ALICE], 12)
    (family["carol"].parent / "other").mkdir()
    with caplog.at_level(logging.WARNING):
        service.refresh()
    body = libraries(client)
    assert library(body, f"{12:032x}")["setting"] is None
    stored = service.state["libraries"]
    assert stored["settings"][FAMILY] == owned_by(ALICE)  # kept for when the library comes back
    assert stored["locations"][FAMILY] == [str(family["family"])]
    assert f"The configured library {FAMILY} ({family['family']}) was removed from Jellyfin" in caplog.text
    assert "Nothing was deleted: 0 shares" in caplog.text
