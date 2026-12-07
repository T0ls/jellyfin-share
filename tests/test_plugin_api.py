import time

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import ADMIN, ALICE, BOB, PLUGIN_TOKEN, write

AUTH = {"Authorization": f"Bearer {PLUGIN_TOKEN}"}


def item_id(n):
    return f"{n:032x}"


def dashed(value):
    return f"{value[:8]}-{value[8:12]}-{value[12:16]}-{value[16:20]}-{value[20:]}".upper()


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def call(client, method, path, user=ALICE, headers=AUTH):
    headers = dict(headers)
    if user is not None:
        headers["X-Jellyfin-User-Id"] = user
    return client.request(method, "/plugin/v1" + path, headers=headers)


def error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code and isinstance(body["message"], str) and body["message"]
    return body


@pytest.fixture
def film(make_service, media):
    _, roots = media
    service = make_service()
    service.fake.items[item_id(1)] = {"Type": "Movie", "Path": str(write(roots["alice"]["movies"] / "Film.mkv")),
                                      "ParentId": "f" * 32}
    return service, roots["bob"]["movies"] / "Film.mkv"


# --- Authentication and status ---------------------------------------------------------------

def test_status_reports_version_and_readiness(make_service, client):
    make_service()
    response = call(client, "GET", "/status", user=None)
    assert response.json() == {"apiVersion": 1, "ready": True}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": PLUGIN_TOKEN},
                                     {"Authorization": "Bearer tok-alice"}])
def test_wrong_token_is_rejected(make_service, client, headers):
    make_service()
    for method, path in (("GET", "/status"), ("GET", f"/items/{item_id(1)}"),
                         ("PUT", f"/items/{item_id(1)}/shares/{BOB}"), ("DELETE", f"/items/{item_id(1)}/shares/{BOB}")):
        response = call(client, method, path, headers=headers)
        error(response, 401, "unauthorized")
        assert response.headers["www-authenticate"] == "Bearer"


def test_api_is_disabled_without_token(make_service, client):
    make_service(plugin_token="")
    error(call(client, "GET", "/status", user=None), 503, "plugin_api_disabled")
    error(call(client, "GET", f"/items/{item_id(1)}"), 503, "plugin_api_disabled")
    error(call(client, "POST", "/refresh", user=None), 503, "plugin_api_disabled")


@pytest.mark.parametrize("token", ["short", "x" * 31, "p" * 32 + " spaces"])
def test_invalid_token_stops_startup(make_service, token):
    with pytest.raises(RuntimeError, match="PLUGIN_TOKEN"):
        make_service(plugin_token=token)


def test_not_ready_until_jellyfin_answers(make_service, client):
    make_service(refresh=False)
    assert call(client, "GET", "/status", user=None).json() == {"apiVersion": 1, "ready": False}
    error(call(client, "GET", f"/items/{item_id(1)}"), 503, "not_ready")


# --- Share state, share, and unshare ---------------------------------------------------------

def test_share_round_trip(film, client):
    service, target = film
    state = call(client, "GET", f"/items/{item_id(1)}").json()
    assert state == {"itemId": item_id(1), "kind": "movie",
                     "recipients": [{"id": BOB, "name": "Bob", "shared": False}]}

    response = call(client, "PUT", f"/items/{item_id(1)}/shares/{BOB}")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["recipients"] == [{"id": BOB, "name": "Bob", "shared": True}]
    assert target.exists()
    # Sharing again is a no-op.
    assert call(client, "PUT", f"/items/{item_id(1)}/shares/{BOB}").json()["recipients"][0]["shared"]

    response = call(client, "DELETE", f"/items/{item_id(1)}/shares/{BOB}")
    assert response.status_code == 200 and not response.json()["recipients"][0]["shared"]
    assert not target.exists()
    # Unsharing again is a no-op too.
    response = call(client, "DELETE", f"/items/{item_id(1)}/shares/{BOB}")
    assert response.status_code == 200 and not response.json()["recipients"][0]["shared"]


def test_items_are_looked_up_as_the_plugin_user(film, client):
    service, _ = film
    service.fake.requests.clear()
    call(client, "GET", f"/items/{item_id(1)}")
    lookups = [r for r in service.fake.requests if r.url.path.startswith("/Items/")]
    assert lookups and all(r.url.params["userId"] == ALICE and 'Token="api-key"' in r.headers["authorization"]
                           for r in lookups)

    service.fake.hidden.add((ALICE, item_id(1)))
    error(call(client, "GET", f"/items/{item_id(1)}"), 404, "item_unavailable")
    error(call(client, "PUT", f"/items/{item_id(1)}/shares/{BOB}"), 404, "item_unavailable")


def test_dashed_and_uppercase_ids_are_accepted(film, client):
    _, target = film
    response = call(client, "PUT", f"/items/{dashed(item_id(1))}/shares/{dashed(BOB)}", user=dashed(ALICE))
    assert response.status_code == 200
    assert response.json()["itemId"] == item_id(1) and response.json()["recipients"][0]["id"] == BOB
    assert target.exists()


def test_episode_resolves_to_series(make_service, media, client):
    _, roots = media
    service = make_service()
    show = roots["alice"]["tv"] / "Show"
    write(show / "Season 01" / "E01.mkv")
    service.fake.items[item_id(7)] = {"Type": "Series", "Path": str(show)}
    service.fake.items[item_id(8)] = {"Type": "Episode", "SeriesId": dashed(item_id(7)),
                                      "Path": str(show / "Season 01" / "E01.mkv")}
    response = call(client, "PUT", f"/items/{item_id(8)}/shares/{BOB}")
    assert response.json()["itemId"] == item_id(7) and response.json()["kind"] == "series"
    assert (roots["bob"]["tv"] / "Show" / "Season 01" / "E01.mkv").exists()


def test_web_client_sees_plugin_shares(film, client):
    call(client, "PUT", f"/items/{item_id(1)}/shares/{BOB}")
    response = client.get(f"/jellyfin-share/api/items/{item_id(1)}", headers={"Authorization": "Bearer tok-alice"})
    assert response.json() == {"recipients": [{"id": BOB, "name": "Bob", "shared": True}]}


# --- Errors ----------------------------------------------------------------------------------

@pytest.mark.parametrize("user", [None, "", "alice", "not-a-guid"])
def test_missing_or_malformed_user(film, client, user):
    headers = dict(AUTH, **({"X-Jellyfin-User-Id": user} if user is not None else {}))
    response = client.get(f"/plugin/v1/items/{item_id(1)}", headers=headers)
    error(response, 400, "invalid_request")


def test_user_without_personal_library(film, client):
    error(call(client, "GET", f"/items/{item_id(1)}", user=ADMIN), 403, "not_participant")
    error(call(client, "GET", f"/items/{item_id(1)}", user="9" * 32), 403, "not_participant")


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize("recipient, status, code", [
    ("bob", 400, "invalid_request"),
    (ALICE, 400, "invalid_recipient"),
])
def test_invalid_recipients(film, client, method, recipient, status, code):
    error(call(client, method, f"/items/{item_id(1)}/shares/{recipient}"), status, code)


def test_unknown_recipient(film, client):
    error(call(client, "PUT", f"/items/{item_id(1)}/shares/{'9' * 32}"), 400, "invalid_recipient")
    # Nothing to unshare, so the idempotent delete succeeds.
    assert call(client, "DELETE", f"/items/{item_id(1)}/shares/{'9' * 32}").status_code == 200
    error(call(client, "PUT", f"/items/{item_id(1)}/shares/{ADMIN}"), 400, "no_target_library")


def test_ownership_errors(film, client):
    service, target = film
    error(call(client, "GET", f"/items/{item_id(1)}", user=BOB), 403, "not_owner")
    call(client, "PUT", f"/items/{item_id(1)}/shares/{BOB}")
    # The share Bob received is not his to share.
    service.fake.items[item_id(2)] = {"Type": "Movie", "Path": str(target), "ParentId": "f" * 32}
    error(call(client, "PUT", f"/items/{item_id(2)}/shares/{ALICE}", user=BOB), 403, "not_owner")


def test_item_errors(make_service, media, client):
    _, roots = media
    service = make_service()
    movies = roots["alice"]["movies"]
    service.fake.items[item_id(1)] = {"Type": "Audio", "Path": str(write(movies / "song.mp3"))}
    write(movies / "Saga" / "Two.mkv")
    service.fake.items["e" * 32] = {"Type": "Folder", "Path": str(movies / "Saga")}
    service.fake.items[item_id(2)] = {"Type": "Movie", "Path": str(write(movies / "Saga" / "One.mkv")),
                                      "ParentId": "e" * 32}
    error(call(client, "GET", "/items/nope"), 400, "invalid_request")
    error(call(client, "GET", f"/items/{item_id(1)}"), 400, "unsupported_item")
    error(call(client, "PUT", f"/items/{item_id(2)}/shares/{BOB}"), 400, "layout_not_shareable")
    # Status does not check the layout, so an earlier over-share can still be undone.
    assert call(client, "GET", f"/items/{item_id(2)}").status_code == 200


def test_existing_entry_is_a_conflict(film, client):
    _, target = film
    write(target, "Bob's own file")
    error(call(client, "PUT", f"/items/{item_id(1)}/shares/{BOB}"), 409, "conflict")
    assert target.read_text() == "Bob's own file"


def test_jellyfin_unreachable(film, client):
    service, _ = film
    service.fake.available = False
    error(call(client, "GET", f"/items/{item_id(1)}"), 502, "jellyfin_unavailable")


def test_unknown_route_uses_error_format(make_service, client):
    make_service()
    error(call(client, "GET", "/nothing"), 404, "not_found")
    error(call(client, "POST", f"/items/{item_id(1)}"), 405, "method_not_allowed")


def test_web_client_errors_keep_their_format(film, client):
    response = client.get(f"/jellyfin-share/api/items/{item_id(1)}", headers={"Authorization": "Bearer tok-bob"})
    assert response.status_code == 403 and response.json() == {"detail": "The item is outside your personal libraries"}
    response = client.get(f"/jellyfin-share/api/items/{item_id(1)}", headers=AUTH)
    assert response.status_code == 401 and "detail" in response.json()


# --- Refresh requests ------------------------------------------------------------------------

def test_refresh_request_rereads_jellyfin_in_background(make_service, client, tmp_path):
    service = make_service()
    carol = "d" * 32
    folder = tmp_path / "media" / "carol"
    folder.mkdir()
    service.fake.users[carol] = {"Name": "Carol", "Policy": {"EnabledFolders": []}}
    service.fake.add_library("Carol Movies", "movies", [folder], [carol], 9)
    service.worker.start()

    response = call(client, "POST", "/refresh", user=None)
    assert response.status_code == 202 and response.json() == {"accepted": True}
    assert response.headers["cache-control"] == "no-store"
    deadline = time.monotonic() + 5
    while carol not in service.directory.owned and time.monotonic() < deadline:
        time.sleep(0.02)
    assert carol in service.directory.owned
    assert not service.refresh_requested.is_set()


def test_refresh_requests_coalesce(make_service, client):
    service = make_service()
    service.fake.requests.clear()
    for _ in range(5):
        assert call(client, "POST", "/refresh", user=None).status_code == 202
    # The worker is not running: requests only mark a refresh as due, without contacting Jellyfin.
    assert service.refresh_requested.is_set() and service.fake.requests == []


def test_refresh_request_errors(make_service, client):
    make_service()
    error(call(client, "POST", "/refresh", user=None, headers={}), 401, "unauthorized")
    error(call(client, "GET", "/refresh", user=None), 405, "method_not_allowed")
