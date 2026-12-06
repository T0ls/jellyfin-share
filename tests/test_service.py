import errno
import os
import shutil
import time

import pytest
from fastapi import HTTPException

from app import main
from conftest import write

ALICE = ("alice", "a" * 32, "tok-alice")


def item_id(n):
    return f"{n:032x}"


def movie(service, n, path, parent=None):
    service.fake.items[item_id(n)] = {"Type": "Movie", "Path": str(path), "ParentId": parent or "f" * 32}
    return item_id(n)


def change(n, recipient, action, token="tok-alice"):
    return main.change_share(item_id(n), main.ShareChange(recipient=recipient, action=action), f"Bearer {token}")


# --- C1: only entries dedicated to one item are shared ---------------------------------------

def test_dedicated_layouts_are_shareable(make_service, media):
    _, roots = media
    service = make_service()
    movies, tv = roots["alice"]["movies"], roots["alice"]["tv"]
    movie(service, 1, write(movies / "Solo.mkv"))
    movie(service, 2, write(movies / "Film" / "Film.mkv"))
    write(movies / "Film" / "extras" / "making.mkv")
    write(tv / "Show" / "Season 01" / "E01.mkv")
    service.fake.items[item_id(3)] = {"Type": "Series", "Path": str(tv / "Show")}
    for n, name in ((1, "Solo.mkv"), (2, "Film"), (3, "Show")):
        assert service.owner_entry(ALICE, item_id(n), for_share=True)[1].name == name


@pytest.mark.parametrize("layout, message", [
    ("mixed", "several movies"),
    ("nested-video", "other videos"),
    ("deep", "directly inside your movies"),
    ("nested-series", "directly inside your TV"),
])
def test_shared_containers_are_rejected(make_service, media, layout, message):
    _, roots = media
    service = make_service()
    movies, tv = roots["alice"]["movies"], roots["alice"]["tv"]
    if layout == "mixed":
        write(movies / "Saga" / "Film2.mkv")
        service.fake.items["e" * 32] = {"Type": "Folder", "Path": str(movies / "Saga")}
        movie(service, 1, write(movies / "Saga" / "Film1.mkv"), parent="e" * 32)
    elif layout == "nested-video":
        write(movies / "Coll" / "Part2" / "Part2.mkv")
        movie(service, 1, write(movies / "Coll" / "Part1.mkv"))
    elif layout == "deep":
        movie(service, 1, write(movies / "Deep" / "Film" / "Film.mkv"))
    else:
        write(tv / "Anime" / "Show" / "E01.mkv")
        service.fake.items[item_id(1)] = {"Type": "Series", "Path": str(tv / "Anime" / "Show")}
    with pytest.raises(HTTPException) as caught:
        service.owner_entry(ALICE, item_id(1), for_share=True)
    assert caught.value.status_code == 400 and message in caught.value.detail
    # Status and unshare still resolve the entry, so earlier over-shares can be revoked.
    service.owner_entry(ALICE, item_id(1))


# --- Share, unshare, and API behavior -----------------------------------------------------------

@pytest.mark.parametrize("mode", ["hardlink", "symlink"])
def test_share_and_unshare_round_trip(make_service, media, mode):
    _, roots = media
    service = make_service(mode)
    movie(service, 1, write(roots["alice"]["movies"] / "Film" / "Film.mkv"))
    target = roots["bob"]["movies"] / "Film"
    assert change(1, "bob", "share") == {"shared": True}
    assert target.is_symlink() if mode == "symlink" else (target / "Film.mkv").stat().st_nlink == 2
    assert main.share_status(item_id(1), "Bearer tok-alice")["recipients"] == [{"name": "bob", "shared": True}]
    assert change(1, "bob", "unshare") == {"shared": False}
    assert not os.path.lexists(target)
    assert [u for u, _ in service.state["updates"].values()] == ["Deleted"]


def test_unshare_without_share_is_reported(make_service, media):
    _, roots = media
    service = make_service()
    movie(service, 1, write(roots["alice"]["movies"] / "Film.mkv"))
    with pytest.raises(HTTPException) as caught:
        change(1, "bob", "unshare")
    assert caught.value.status_code == 404


def test_recipient_cannot_reshare(make_service, media):
    _, roots = media
    service = make_service()
    movie(service, 1, write(roots["alice"]["movies"] / "Film.mkv"))
    change(1, "bob", "share")
    service.fake.items[item_id(2)] = {"Type": "Movie", "Path": str(roots["bob"]["movies"] / "Film.mkv")}
    with pytest.raises(HTTPException) as caught:
        change(2, "alice", "share", token="tok-bob")
    assert caught.value.status_code == 403


# --- C2: startup survives unrecoverable shares --------------------------------------------------

def test_startup_survives_interrupted_removal(make_service, media):
    _, roots = media
    service = make_service()
    movie(service, 1, write(roots["alice"]["movies"] / "A" / "A.mkv"))
    change(1, "bob", "share")
    service.state["shares"][0]["phase"] = "removing"
    service.save()
    intruder = write(roots["bob"]["movies"] / "A" / "intruder.txt")
    service.close()

    service = make_service()
    movie(service, 1, roots["alice"]["movies"] / "A" / "A.mkv")
    service.start()
    assert service.state["shares"][0]["phase"] == "removing"
    assert main.share_status(item_id(1), "Bearer tok-alice")["recipients"][0]["shared"] is True
    with pytest.raises(HTTPException) as caught:
        change(1, "bob", "unshare")
    assert caught.value.status_code == 409 and "intruder.txt" in caught.value.detail  # M3
    intruder.unlink()
    assert change(1, "bob", "unshare") == {"shared": False}
    assert service.state["shares"] == []


# --- C3: publication without RENAME_NOREPLACE --------------------------------------------------

@pytest.mark.parametrize("mode", ["hardlink", "symlink"])
@pytest.mark.parametrize("name", ["Film", "Solo.mkv"])
def test_fallback_publication(make_service, media, monkeypatch, mode, name):
    _, roots = media
    monkeypatch.setattr(main, "rename_exclusive",
                        lambda *_: (_ for _ in ()).throw(OSError(errno.EINVAL, "Invalid argument")))
    service = make_service(mode)
    source = roots["alice"]["movies"] / name
    original = write(source / "Film.mkv") if name == "Film" else write(source)
    service.create("alice", "bob", "movies", source, original)
    share = service.state["shares"][0]
    assert main.identity(roots["bob"]["movies"] / name) == share["snapshot"]["."]
    assert sorted(p.name for p in roots["bob"]["movies"].iterdir()) == [name]


def test_fallback_never_replaces_concurrent_entry(make_service, media, monkeypatch):
    _, roots = media
    monkeypatch.setattr(main, "rename_exclusive",
                        lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSYS, "unsupported")))
    service = make_service()
    source = roots["alice"]["movies"] / "Race"
    write(source / "R.mkv")
    publish = service.publish

    def racing(share, staged, target):
        write(target / "theirs.txt", "keep")
        return publish(share, staged, target)

    service.publish = racing
    with pytest.raises(HTTPException) as caught:
        service.create("alice", "bob", "movies", source, source / "R.mkv")
    assert caught.value.status_code == 409
    assert (roots["bob"]["movies"] / "Race" / "theirs.txt").read_text() == "keep"
    assert service.state["shares"] == []


def test_crash_after_link_recovers_as_active(make_service, media, monkeypatch):
    _, roots = media
    service = make_service()
    original = write(roots["alice"]["movies"] / "Crash.mkv")

    def crash(share, staged, target):
        os.link(staged, target, follow_symlinks=False)
        raise KeyboardInterrupt

    service.publish = crash
    with pytest.raises(KeyboardInterrupt):
        service.create("alice", "bob", "movies", original, original)
    service.close()
    service = make_service()
    service.start()
    assert [s["phase"] for s in service.state["shares"]] == ["active"]
    assert [p.name for p in roots["bob"]["movies"].iterdir()] == ["Crash.mkv"]


# --- M1 / M7: authentication --------------------------------------------------------------------

def test_standard_authorization_header_and_route(make_service, media):
    _, roots = media
    service = make_service()
    assert service.user("Bearer tok-alice")[0] == "alice"
    request = service.fake.requests[-1]
    assert request.headers["authorization"] == 'MediaBrowser Token="tok-alice"'
    assert "x-emby-token" not in request.headers
    movie(service, 1, write(roots["alice"]["movies"] / "Film.mkv"))
    service.item("a" * 32, item_id(1), "tok-alice")
    assert service.fake.requests[-1].url.path == f"/Items/{item_id(1)}"
    assert service.fake.requests[-1].url.params["userId"] == "a" * 32


@pytest.mark.parametrize("header", [None, "Bearer", 'Bearer a"b', "Bearer a,b", "Basic tok-alice",
                                    "Bearer api-key"])
def test_invalid_credentials_are_rejected(make_service, header):
    service = make_service()
    with pytest.raises(HTTPException) as caught:
        service.user(header)
    assert caught.value.status_code == 401


def test_username_is_bound_to_first_account(make_service):
    service = make_service()
    service.user("Bearer tok-alice")
    service.fake.sessions["tok-impostor"] = ("ALICE", "e" * 32)
    with pytest.raises(HTTPException) as caught:
        service.user("Bearer tok-impostor")
    assert caught.value.status_code == 403
    service.close()
    assert make_service().state["users"] == {"alice": "a" * 32}


# --- M2 / M4: symlink cleanup safeguards ---------------------------------------------------------

def test_symlink_cleanup_safeguards(make_service, media, tmp_path):
    _, roots = media
    service = make_service("symlink")
    movies = roots["alice"]["movies"]
    for i in range(4):
        write(movies / f"S{i}" / f"S{i}.mkv")
        service.create("alice", "bob", "movies", movies / f"S{i}", movies / f"S{i}" / f"S{i}.mkv")
    # Unmounted storage: the root is empty.
    shutil.move(movies, tmp_path / "hidden")
    movies.mkdir()
    service.clean_missing()
    assert len(service.state["shares"]) == 4
    movies.rmdir()
    shutil.move(tmp_path / "hidden", movies)
    # Mass loss: 3 of 4 originals gone at once.
    for i in range(3):
        shutil.rmtree(movies / f"S{i}")
    service.clean_missing()
    assert len(service.state["shares"]) == 4
    service.allow_mass_cleanup = True
    service.clean_missing()
    assert [s["name"] for s in service.state["shares"]] == ["S3"]
    # A single deletion is cleaned up normally while the root still holds other media.
    service.allow_mass_cleanup = False
    write(movies / "Other.mkv")
    shutil.rmtree(movies / "S3")
    service.clean_missing()
    assert service.state["shares"] == []


def test_observer_failure_is_not_fatal(make_service, monkeypatch):
    class Failing(main.Observer):
        def start(self):
            raise OSError(errno.ENOSPC, "inotify watch limit reached")

    monkeypatch.setattr(main, "Observer", Failing)
    service = make_service("symlink")
    service.start()
    assert service.observer is None and service.worker.is_alive()


# --- M6: filesystem errors -------------------------------------------------------------------------

@pytest.mark.parametrize("code, status, text", [
    (errno.EPERM, 500, "protected_hardlinks"),
    (errno.EROFS, 500, "read-only"),
    (errno.EMLINK, 500, "hardlink limit"),
    (errno.ENOENT, 409, "changed"),
    (errno.EIO, 500, "EIO"),
])
def test_filesystem_errors_are_actionable(code, status, text):
    error = main.filesystem_error(OSError(code, os.strerror(code)))
    assert error.status_code == status and text in error.detail


# --- Notification backoff ----------------------------------------------------------------------------

def test_notifications_back_off_and_recover(make_service, media):
    _, roots = media
    service = make_service()
    service.fake.update_status = 500
    service.state["updates"]["/media/x"] = ["Created", "1" * 32]
    service.worker.start()
    service.wake.set()
    deadline = time.monotonic() + 5
    while "/media/x" not in service.retries and time.monotonic() < deadline:
        time.sleep(0.05)
    calls = sum(r.url.path == "/Library/Media/Updated" for r in service.fake.requests)
    assert calls == 1 and service.retries["/media/x"][1] == 1
    service.wake.set()  # A wake before the backoff expires must not retry.
    time.sleep(0.3)
    assert sum(r.url.path == "/Library/Media/Updated" for r in service.fake.requests) == calls
    service.fake.update_status = 204
    service.retries["/media/x"] = (service.retries["/media/x"][0], 1, 0)
    service.wake.set()
    deadline = time.monotonic() + 5
    while service.state["updates"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert service.state["updates"] == {} and service.retries == {}
