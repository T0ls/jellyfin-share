"""The acting user's own settings: /plugin/v2/me and its library and preference routes (docs/plugin-api.md)."""

import json

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import ADMIN, ALICE, BOB, PERSONAL, PLUGIN_TOKEN, owned_by

AUTH = {"Authorization": f"Bearer {PLUGIN_TOKEN}"}
CAROL = "d" * 32
ALICE_MOVIES, ALICE_SHOWS, BOB_MOVIES = f"{1:032x}", f"{2:032x}", f"{3:032x}"


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def call(client, method, path, user=ALICE, **kwargs):
    headers = {**AUTH, **({"X-Jellyfin-User-Id": user} if user else {})}
    return client.request(method, "/plugin/v2" + path, headers=headers, **kwargs)


def ok(response):
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code


def library(body, library_id):
    return next(entry for entry in body["libraries"] if entry["id"] == library_id)


def test_me_lists_the_libraries_the_user_owns(make_service, client):
    service = make_service()
    # Carol views Alice Movies.
    service.fake.users[CAROL] = {"Name": "Carol", "Policy": {"EnabledFolders": [ALICE_MOVIES]}}
    service.refresh()
    body = ok(call(client, "GET", "/me"))
    assert body["revision"] == 0 and body["canEdit"] is True
    assert body["preferences"] == {"showControls": True}
    assert [entry["id"] for entry in body["libraries"]] == [ALICE_MOVIES, ALICE_SHOWS]
    entry = library(body, ALICE_MOVIES)
    assert "locations" not in entry and "access" not in entry and "suggestedOwners" not in entry
    assert entry["viewers"] == [{"id": CAROL, "name": "Carol"}]
    assert entry["receivesFor"] == [{"id": ALICE, "name": "Alice", "from": None}]
    # Carol owns nothing; the admin owns nothing either.
    assert ok(call(client, "GET", "/me", user=CAROL))["libraries"] == []
    assert ok(call(client, "GET", "/me", user=ADMIN))["libraries"] == []


def test_owners_change_receiving_and_lending(make_service, client, media):
    tmp_path, _ = media
    service = make_service()
    change = {ALICE_MOVIES: {"receive": True, "receiveFrom": [BOB], "lend": True, "lendTo": [BOB]}}
    preview = ok(call(client, "POST", "/me/libraries/preview", json={"libraries": change}))
    assert library(preview, ALICE_MOVIES)["lendsTo"] == [{"id": BOB, "name": "Bob"}]
    assert service.state["libraries"]["revision"] == 0  # a preview saves nothing
    body = ok(call(client, "PUT", "/me/libraries", json={"revision": 0, "libraries": change}))
    assert body["revision"] == 1
    assert library(body, ALICE_MOVIES)["setting"] == {"owners": [ALICE], "receive": True, "receiveFrom": [BOB],
                                                      "lend": True, "lendTo": [BOB]}
    # Owners are kept and the other libraries are unchanged.
    stored = json.loads((tmp_path / "state" / "shares.json").read_text())["libraries"]["settings"]
    assert stored == {**PERSONAL, ALICE_MOVIES: owned_by(ALICE, receiveFrom=[BOB], lend=True, lendTo=[BOB])}
    assert ok(call(client, "GET", "/catalog", user=BOB))["libraries"][0]["id"] == ALICE_MOVIES


def test_users_change_only_what_they_may(make_service, client):
    make_service()
    error(call(client, "PUT", "/me/libraries", json={"revision": 0, "libraries": {BOB_MOVIES: {"lend": True}}}),
          403, "not_owner")
    error(call(client, "PUT", "/me/libraries",
               json={"revision": 0, "libraries": {ALICE_MOVIES: {"owners": [BOB]}}}), 400, "invalid_request")
    error(call(client, "PUT", "/me/libraries",
               json={"revision": 0, "libraries": {ALICE_MOVIES: {"lendTo": [BOB]}}}), 400, "invalid_request")
    error(call(client, "PUT", "/me/libraries", json={"revision": 5, "libraries": {ALICE_MOVIES: {"lend": True}}}),
          409, "conflict")
    # The administrator turns owner editing off.
    body = ok(call(client, "PUT", "/libraries", user=None,
                   json={"revision": 0, "libraries": PERSONAL, "ownerEditing": False}))
    assert body["ownerEditing"] is False
    assert ok(call(client, "GET", "/me"))["canEdit"] is False
    error(call(client, "PUT", "/me/libraries", json={"revision": 1, "libraries": {ALICE_MOVIES: {"lend": True}}}),
          403, "owner_editing_disabled")
    error(call(client, "POST", "/me/libraries/preview", json={"libraries": {ALICE_MOVIES: {"lend": True}}}),
          403, "owner_editing_disabled")
    # Leaving ownerEditing out keeps it.
    body = ok(call(client, "PUT", "/libraries", user=None, json={"revision": 1, "libraries": PERSONAL}))
    assert body["ownerEditing"] is False
    preview = ok(call(client, "POST", "/libraries/preview", user=None,
                      json={"libraries": PERSONAL, "ownerEditing": True}))
    assert preview["ownerEditing"] is True and ok(call(client, "GET", "/me"))["canEdit"] is False


def test_preferences(make_service, client, media):
    tmp_path, _ = media
    service = make_service()
    assert ok(call(client, "GET", "/me/preferences")) == {"showControls": True}
    assert ok(call(client, "PUT", "/me/preferences", json={"showControls": False})) == {"showControls": False}
    assert ok(call(client, "GET", "/me/preferences")) == {"showControls": False}
    assert ok(call(client, "GET", "/me/preferences", user=BOB)) == {"showControls": True}
    assert ok(call(client, "GET", "/me"))["preferences"] == {"showControls": False}
    error(call(client, "PUT", "/me/preferences", json={"showControls": "no"}), 400, "invalid_request")
    error(call(client, "PUT", "/me/preferences", json={"theme": "dark"}), 400, "invalid_request")
    service.close()
    service = make_service()
    assert service.state["preferences"] == {ALICE: {"showControls": False}}
    ok(call(client, "PUT", "/me/preferences", json={"showControls": True}))
    assert service.state["preferences"] == {}
    # Hiding the buttons changes nothing else: Alice is still a recipient.


def test_me_routes_need_a_user_and_the_token(make_service, client):
    make_service()
    for method, path in (("GET", "/me"), ("GET", "/me/preferences"), ("PUT", "/me/preferences")):
        error(call(client, method, path, user=None, json={}), 400, "invalid_request")
        error(client.request(method, "/plugin/v2" + path, headers={"X-Jellyfin-User-Id": ALICE}, json={}),
              401, "unauthorized")
    error(call(client, "GET", "/me", user="9" * 32), 403, "not_lendable")


def test_a_fresh_install_has_default_preferences(make_service, client, media):
    tmp_path, _ = media
    make_service(settings=None)  # no state file
    assert ok(call(client, "GET", "/me/preferences")) == {"showControls": True}
    assert ok(call(client, "GET", "/me")) == {"revision": 0, "canEdit": True, "preferences": {"showControls": True},
                                             "users": ok(call(client, "GET", "/me"))["users"], "libraries": []}
    assert ok(call(client, "PUT", "/me/preferences", json={"showControls": False})) == {"showControls": False}
    assert json.loads((tmp_path / "state" / "shares.json").read_text())["preferences"] == {ALICE: {"showControls": False}}


def test_a_state_from_3_0_gets_preferences(make_service, client, media):
    tmp_path, _ = media
    state = tmp_path / "state" / "shares.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"version": 2, "shares": [], "updates": {},
                                 "libraries": {"format": 3, "revision": 2, "settings": PERSONAL}}))
    make_service(settings=None)
    assert ok(call(client, "GET", "/me"))["preferences"] == {"showControls": True}
    assert ok(call(client, "PUT", "/me/preferences", json={"showControls": False})) == {"showControls": False}
