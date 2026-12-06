import json

import httpx
import pytest

from app import main

USERS = ("alice", "bob")


class FakeJellyfin:
    """In-memory Jellyfin API: sessions, items, and recorded requests."""

    def __init__(self):
        self.sessions = {"tok-alice": ("Alice", "a" * 32), "tok-bob": ("Bob", "b" * 32)}
        # Library root that parents movies stored in their own folders.
        self.items = {"f" * 32: {"Type": "CollectionFolder", "Path": "/config/root/default/Movies"}}
        self.requests = []
        self.update_status = 204

    def handler(self, request):
        self.requests.append(request)
        token = request.headers["authorization"].split('"')[1]
        if request.url.path == "/Users/Me":
            if token not in self.sessions:
                return httpx.Response(401)
            name, user_id = self.sessions[token]
            return httpx.Response(200, json={"Name": name, "Id": user_id})
        if request.url.path.startswith("/Items/"):
            item = self.items.get(request.url.path.split("/")[2])
            return httpx.Response(200, json=item) if item else httpx.Response(404)
        if request.url.path == "/Library/Media/Updated":
            return httpx.Response(self.update_status)
        return httpx.Response(404)


@pytest.fixture
def media(tmp_path):
    roots = {user: {kind: tmp_path / "media" / user / kind for kind in ("movies", "tv")} for user in USERS}
    for libraries in roots.values():
        for path in libraries.values():
            path.mkdir(parents=True)
    return tmp_path, roots


@pytest.fixture
def make_service(media, monkeypatch):
    tmp_path, roots = media
    created = []

    def factory(mode="hardlink", jellyfin=None):
        monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin:8096")
        monkeypatch.setenv("JELLYFIN_API_KEY", "api-key")
        monkeypatch.setenv("LINK_MODE", mode)
        monkeypatch.setenv("STATE_FILE", str(tmp_path / "state" / "shares.json"))
        monkeypatch.setenv("USER_CONFIG", json.dumps(
            {user: {kind: str(path) for kind, path in libraries.items()} for user, libraries in roots.items()}))
        service = main.ShareService()
        fake = jellyfin or FakeJellyfin()
        service.http = httpx.Client(transport=httpx.MockTransport(fake.handler))
        service.fake = fake
        created.append(service)
        main.app.state.service = service
        return service

    yield factory
    for service in created:
        if not service.lock_file.closed:
            service.close()


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path
