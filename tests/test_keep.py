"""Keeping symlink borrows (docs/plugin-api.md, "Keeping")."""

import shutil
from collections import namedtuple

import pytest

from conftest import ALICE, BOB, owned_by, write
from test_borrowing import ALICE_MOVIES, COPY, FILM, call, client, error, library, libraries, ok, save  # noqa: F401


@pytest.fixture
def lending(make_service, media, client):
    """Alice lends her movies to everyone and lets borrowers keep them. Bob's copy of Film would be COPY."""
    def factory(mode="symlink", keep=True):
        _, roots = media
        service = make_service(mode)
        items = service.fake.items
        items[FILM] = {"Type": "Movie", "Name": "Film", "ProductionYear": 2004,
                       "Path": str(write(roots["alice"]["movies"] / "Film" / "Film.mkv", "movie")),
                       "ParentId": "f" * 32}
        write(roots["alice"]["movies"] / "Film" / "extras" / "Trailer.mkv", "trailer")
        items[COPY] = {"Type": "Movie", "Name": "Film", "Path": str(roots["bob"]["movies"] / "Film" / "Film.mkv")}
        save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True, **({"lendKeep": True} if keep else {}))})
        return service, roots
    return factory


def catalog_film(client):
    return ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}"))["items"][0]


def test_lend_keep_needs_lend_and_is_reported_only_when_on(make_service, client):
    make_service()
    revision = libraries(client)["revision"]
    response = call(client, "PUT", "/libraries", user=None,
                    json={"revision": revision, "libraries": {ALICE_MOVIES: owned_by(ALICE, lendKeep=True)}})
    error(response, 400, "invalid_request")
    body = save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True, lendKeep=True)})
    assert library(body, ALICE_MOVIES)["setting"] == {"owners": [ALICE], "receive": True, "lend": True,
                                                      "lendKeep": True}
    body = save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True, lendKeep=False)})
    assert "lendKeep" not in library(body, ALICE_MOVIES)["setting"]


def test_a_kept_borrow_survives_the_original_and_can_be_returned(lending, client):
    service, roots = lending()
    assert catalog_film(client)["canKeep"] is True
    body = ok(call(client, "PUT", f"/borrows/{FILM}/keep"))
    assert body["kept"] == "copying" and body["canKeep"] is False
    target = roots["bob"]["movies"] / "Film"
    assert target.is_symlink()  # still the link until the copy is done
    service.process_keeps()
    film = catalog_film(client)
    assert film["kept"] == "kept" and film["canKeep"] is False
    assert not target.is_symlink() and (target / "Film.mkv").read_text() == "movie"
    assert (target / "extras" / "Trailer.mkv").read_text() == "trailer"
    assert not [p for p in roots["bob"]["movies"].iterdir() if p.name.startswith(".jellyfin-share-")]
    assert ok(call(client, "PUT", f"/borrows/{FILM}/keep"))["kept"] == "kept"  # idempotent
    # Alice deletes the original: the kept copy stays, and the owner sees it as kept.
    write(roots["alice"]["movies"] / "Other.mkv")  # so the cleanup does not take the root for unmounted
    shutil.rmtree(roots["alice"]["movies"] / "Film")
    service.clean_missing()
    assert (target / "Film.mkv").read_text() == "movie"
    received = ok(call(client, "GET", f"/received/{COPY}"))
    assert received["kept"] == "kept" and received["canReturn"] is True
    ok(call(client, "DELETE", f"/received/{COPY}"))
    assert not target.exists() and service.state["shares"] == []


def test_keep_borrows_first_when_needed_and_owner_sees_it(lending, client):
    service, _ = lending()
    ok(call(client, "PUT", f"/borrows/{FILM}/keep"))
    service.process_keeps()
    recipients = ok(call(client, "GET", f"/items/{FILM}", user=ALICE))["recipients"]
    assert [(r["id"], r["borrowed"], r["kept"]) for r in recipients] == [(BOB, True, "kept")]


def test_only_symlink_borrows_of_libraries_that_allow_it_can_be_kept(lending, client):
    service, _ = lending(mode="hardlink")
    assert catalog_film(client)["canKeep"] is False
    error(call(client, "PUT", f"/borrows/{FILM}/keep"), 403, "not_keepable")
    assert service.state["shares"][0]["mode"] == "hardlink"  # the borrow itself happened


def test_keeping_needs_the_library_to_allow_it(lending, client):
    service, _ = lending(keep=False)
    assert catalog_film(client)["canKeep"] is False
    error(call(client, "PUT", f"/borrows/{FILM}/keep"), 403, "not_keepable")
    assert service.state["shares"] == []


def test_keeping_needs_free_space(lending, client, monkeypatch):
    service, _ = lending()
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr("app.main.shutil.disk_usage", lambda path: usage(1 << 40, 0, 1 << 20))
    error(call(client, "PUT", f"/borrows/{FILM}/keep"), 507, "insufficient_space")
    assert "keep" not in service.state["shares"][0]  # the borrow stays a plain symlink


def test_returning_while_copying_cancels_the_copy(lending, client):
    service, roots = lending()
    ok(call(client, "PUT", f"/borrows/{FILM}/keep"))
    ok(call(client, "DELETE", f"/borrows/{FILM}"))
    service.process_keeps()
    assert service.state["shares"] == [] and not (roots["bob"]["movies"] / "Film").exists()
    assert not [p for p in roots["bob"]["movies"].iterdir() if p.name.startswith(".jellyfin-share-")]


def test_a_failed_copy_keeps_the_link_and_can_be_retried(lending, client, monkeypatch):
    service, roots = lending()
    ok(call(client, "PUT", f"/borrows/{FILM}/keep"))
    real = shutil.copy2

    def broken(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("app.main.shutil.copy2", broken)
    service.process_keeps()
    assert catalog_film(client)["kept"] == "failed" and catalog_film(client)["canKeep"] is True
    assert (roots["bob"]["movies"] / "Film").is_symlink()
    monkeypatch.setattr("app.main.shutil.copy2", real)
    assert ok(call(client, "PUT", f"/borrows/{FILM}/keep"))["kept"] == "copying"
    service.process_keeps()
    assert catalog_film(client)["kept"] == "kept"


def test_an_interrupted_publish_finishes_on_the_next_start(lending, client, monkeypatch):
    service, roots = lending()
    ok(call(client, "PUT", f"/borrows/{FILM}/keep"))
    real = service.publish

    def crash(*args):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(service, "publish", crash)
    target = roots["bob"]["movies"] / "Film"
    original = service.publish_keep

    def unlink_then_crash(record):
        target.unlink()  # the symlink is gone, the copy not yet moved in
        original(record)
    monkeypatch.setattr(service, "publish_keep", unlink_then_crash)
    service.process_keeps()
    assert not target.exists() and service.state["shares"][0]["keep"]["state"] == "publishing"
    monkeypatch.setattr(service, "publish", real)
    monkeypatch.setattr(service, "publish_keep", original)
    with service.lock:
        service.recover_keeps()
    assert (target / "Film.mkv").read_text() == "movie" and service.state["shares"][0]["mode"] == "copy"
