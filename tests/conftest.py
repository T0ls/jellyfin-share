import json

import httpx
import pytest

from app import main

ALICE, BOB, ADMIN = "a" * 32, "b" * 32, "c" * 32
PLUGIN_TOKEN = "p" * 40
# Library IDs from FakeJellyfin: Alice Movies 1, Alice Shows 2, Bob Movies 3, Bob Shows 4.
LIBRARIES = {"alice_movies": f"{1:032x}", "alice_shows": f"{2:032x}", "bob_movies": f"{3:032x}",
             "bob_shows": f"{4:032x}"}


def owned_by(user_id, **extra):
    return {"owners": [user_id], "receive": True, "lend": False, **extra}


# Each user owns their personal libraries, which receive from everyone.
PERSONAL = {LIBRARIES["alice_movies"]: owned_by(ALICE), LIBRARIES["alice_shows"]: owned_by(ALICE),
            LIBRARIES["bob_movies"]: owned_by(BOB), LIBRARIES["bob_shows"]: owned_by(BOB)}


class FakeJellyfin:
    """In-memory Jellyfin API: sessions, users, libraries, items, and recorded requests."""

    def __init__(self, roots):
        self.sessions = {"tok-alice": ALICE, "tok-bob": BOB, "tok-admin": ADMIN}
        self.users = {
            ALICE: {"Name": "Alice", "Policy": {"EnabledFolders": []}},
            BOB: {"Name": "Bob", "Policy": {"EnabledFolders": []}},
            ADMIN: {"Name": "Admin", "Policy": {"EnableAllFolders": True, "EnabledFolders": []}},
        }
        self.folders = []
        for index, (user_id, name) in enumerate(((ALICE, "Alice"), (BOB, "Bob"))):
            self.add_library(f"{name} Movies", "movies", [roots[name.lower()]["movies"]], [user_id], index * 2 + 1)
            self.add_library(f"{name} Shows", "tvshows", [roots[name.lower()]["tv"]], [user_id], index * 2 + 2)
        # Library root that parents movies stored in their own folders.
        self.items = {"f" * 32: {"Type": "CollectionFolder", "Path": "/config/root/default/Movies"}}
        self.requests = []
        self.listed = []
        self.hidden = set()  # (user ID, item ID) pairs the user cannot see
        self.refreshed = []
        self.update_status = 204
        self.available = True

    def add_library(self, name, collection_type, locations, user_ids, number):
        folder_id = f"{number:032x}"
        self.folders.append({"Name": name, "CollectionType": collection_type, "ItemId": folder_id,
                             "Locations": [str(location) for location in locations]})
        for user_id in user_ids:
            self.users[user_id]["Policy"]["EnabledFolders"].append(folder_id)
        return folder_id

    def list_items(self, params):
        """GET /Items with the API key, as the user in userId: a page of one library's movies or series."""
        user_id = params.get("userId")
        if user_id not in self.users:
            return httpx.Response(401)
        policy = self.users[user_id]["Policy"]
        folder = next((f for f in self.folders if f["ItemId"] == params.get("ParentId")), None)
        if folder is None or not (policy.get("EnableAllFolders") or folder["ItemId"] in policy["EnabledFolders"]):
            return httpx.Response(404)
        types = params.get("IncludeItemTypes", "").split(",")
        search = params.get("SearchTerm", "").casefold()
        found = []
        for item_id, item in self.items.items():
            path = item.get("Path", "")
            name = item.get("Name", path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
            if (item.get("Type") in types and search in name.casefold()
                    and any(path.startswith(location + "/") for location in folder["Locations"])):
                found.append({"Id": item_id, "Name": name, **item})
        found.sort(key=lambda item: item["Name"].casefold())
        start, limit = int(params.get("StartIndex", 0)), int(params.get("Limit", 100))
        self.listed.append(dict(params))
        return httpx.Response(200, json={"Items": found[start:start + limit], "TotalRecordCount": len(found),
                                         "StartIndex": start})

    def handler(self, request):
        self.requests.append(request)
        if not self.available:
            raise httpx.ConnectError("Jellyfin is down", request=request)
        token = request.headers["authorization"].split('"')[1]
        path = request.url.path
        if path in ("/Users", "/Library/VirtualFolders"):
            if token != "api-key":
                return httpx.Response(401)
            if path == "/Users":
                return httpx.Response(200, json=[{"Id": user_id, **user} for user_id, user in self.users.items()])
            return httpx.Response(200, json=self.folders)
        if path == "/Users/Me":
            if token not in self.sessions:
                return httpx.Response(401)
            user_id = self.sessions[token]
            return httpx.Response(200, json={"Id": user_id, "Name": self.users[user_id]["Name"]})
        if path == "/Items":
            return self.list_items(request.url.params)
        if path.startswith("/Items/") and path.endswith("/Refresh"):
            self.refreshed.append(path.split("/")[2])
            return httpx.Response(204)
        if path.startswith("/Items/"):
            item_id = main.normalize_id(path.split("/")[2]) or path.split("/")[2]
            # With the API key, Jellyfin answers as the user named in userId.
            user_id = request.url.params.get("userId") if token == "api-key" else self.sessions.get(token)
            if user_id not in self.users:
                return httpx.Response(401)
            item = self.items.get(item_id)
            if not item or (user_id, item_id) in self.hidden:
                return httpx.Response(404)
            return httpx.Response(200, json=item)
        if path == "/Library/Refresh":
            self.refreshed.append("library")
            return httpx.Response(204)
        if path == "/Library/Media/Updated":
            return httpx.Response(self.update_status)
        return httpx.Response(404)


@pytest.fixture
def media(tmp_path):
    roots = {user: {kind: tmp_path / "media" / user / kind for kind in ("movies", "tv")} for user in ("alice", "bob")}
    for libraries in roots.values():
        for path in libraries.values():
            path.mkdir(parents=True)
    return tmp_path, roots


@pytest.fixture
def make_service(media, monkeypatch):
    tmp_path, roots = media
    created = []
    fake = FakeJellyfin(roots)

    def factory(mode="hardlink", refresh=True, plugin_token=PLUGIN_TOKEN, settings=PERSONAL):
        """settings: library settings to store before starting (PERSONAL by default), or None for none."""
        monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin:8096")
        monkeypatch.setenv("JELLYFIN_API_KEY", "api-key")
        monkeypatch.setenv("LINK_MODE", mode)
        monkeypatch.setenv("STATE_FILE", str(tmp_path / "state" / "shares.json"))
        monkeypatch.setenv("PLUGIN_TOKEN", plugin_token or "")
        state = tmp_path / "state" / "shares.json"
        if settings is not None and not state.exists():
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps({"version": 2, "shares": [], "updates": {}, "libraries": {
                "format": main.SETTINGS_FORMAT, "revision": 0, "settings": settings}}))
        service = main.ShareService()
        service.http = httpx.Client(transport=httpx.MockTransport(fake.handler))
        service.fake = fake
        created.append(service)
        main.app.state.service = service
        if refresh:
            assert service.refresh()
        return service

    factory.fake = fake
    yield factory
    for service in created:
        if not service.lock_file.closed:
            service.close()


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path
