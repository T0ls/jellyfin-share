import errno
import logging
import os
import shutil
import time

import pytest
from fastapi import HTTPException

from app import main
from conftest import ADMIN, ALICE, BOB, write

ALICE_USER = (ALICE, "tok-alice")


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
        assert service.owner_entry(ALICE_USER, item_id(n), service.directory, for_share=True)[1].name == name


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
        service.owner_entry(ALICE_USER, item_id(1), service.directory, for_share=True)
    assert caught.value.status_code == 400 and message in caught.value.detail
    # Status and unshare still resolve the entry, so earlier over-shares can be revoked.
    service.owner_entry(ALICE_USER, item_id(1), service.directory)


# --- Share, unshare, and API behavior -----------------------------------------------------------

@pytest.mark.parametrize("mode", ["hardlink", "symlink"])
def test_share_and_unshare_round_trip(make_service, media, mode):
    _, roots = media
    service = make_service(mode)
    movie(service, 1, write(roots["alice"]["movies"] / "Film" / "Film.mkv"))
    target = roots["bob"]["movies"] / "Film"
    assert change(1, "bob", "share") == {"shared": True}
    assert target.is_symlink() if mode == "symlink" else (target / "Film.mkv").stat().st_nlink == 2
    assert main.share_status(item_id(1), "Bearer tok-alice")["recipients"] == [
        {"id": BOB, "name": "Bob", "shared": True}]
    assert change(1, "bob", "unshare") == {"shared": False}
    assert not os.path.lexists(target)
    assert [update[0] for update in service.state["updates"].values()] == ["Deleted"]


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
    service.create(ALICE, BOB, "movies", source, original, service.directory)
    share = service.state["shares"][0]
    assert main.identity(roots["bob"]["movies"] / name) == share["snapshot"]["."]
    assert sorted(p.name for p in roots["bob"]["movies"].iterdir()) == [main.MARKER, name]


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
        service.create(ALICE, BOB, "movies", source, source / "R.mkv", service.directory)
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
        service.create(ALICE, BOB, "movies", original, original, service.directory)
    service.close()
    service = make_service()
    service.start()
    assert [s["phase"] for s in service.state["shares"]] == ["active"]
    assert sorted(p.name for p in roots["bob"]["movies"].iterdir()) == [main.MARKER, "Crash.mkv"]


# --- M1 / M7: authentication --------------------------------------------------------------------

def test_standard_authorization_header_and_route(make_service, media):
    _, roots = media
    service = make_service()
    assert service.user("Bearer tok-alice", service.directory)[0] == ALICE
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
        service.user(header, service.directory)
    assert caught.value.status_code == 401


# --- M2 / M4: symlink cleanup safeguards ---------------------------------------------------------

def test_symlink_cleanup_safeguards(make_service, media, tmp_path):
    _, roots = media
    service = make_service("symlink")
    movies = roots["alice"]["movies"]
    for i in range(4):
        write(movies / f"S{i}" / f"S{i}.mkv")
        service.create(ALICE, BOB, "movies", movies / f"S{i}", movies / f"S{i}" / f"S{i}.mkv", service.directory)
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


# --- Auto-configuration from Jellyfin ------------------------------------------------------------

def test_personal_libraries_are_discovered(make_service, media):
    _, roots = media
    service = make_service()
    directory = service.directory
    assert directory.participants == [ALICE, BOB]  # the all-libraries admin is excluded
    assert directory.targets[(BOB, "movies")].locations[0] == roots["bob"]["movies"]
    assert directory.targets[(ALICE, "tv")].locations[0] == roots["alice"]["tv"]
    with pytest.raises(HTTPException) as caught:
        service.user("Bearer tok-admin", directory)
    assert caught.value.status_code == 403


def test_library_shared_by_two_users_is_not_personal(make_service, media, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    tmp_path, _ = media
    common = tmp_path / "media" / "common"
    common.mkdir()
    make_service.fake.add_library("Family", "movies", [common], [ALICE, BOB], 9)
    service = make_service()
    assert common not in service.directory.all_roots()
    assert 'Library "Family" is accessible to Alice, Bob' in caplog.text


def test_unmounted_and_overlapping_folders_are_reported(make_service, media, caplog):
    tmp_path, roots = media
    fake = make_service.fake
    fake.add_library("Alice Missing", "movies", [tmp_path / "not-mounted"], [ALICE], 9)
    fake.add_library("Bob Nested", "movies", [roots["alice"]["movies"] / "nested"], [BOB], 10)
    (roots["alice"]["movies"] / "nested").mkdir()
    service = make_service()
    assert "is not available in this container at the same path" in caplog.text
    assert "overlap" in caplog.text
    # Overlapping folders are dropped for both users; Bob still receives in his own library.
    assert roots["alice"]["movies"] not in service.directory.all_roots()
    assert service.directory.targets[(BOB, "movies")].locations[0] == roots["bob"]["movies"]


@pytest.mark.parametrize("targets, expected", [("", "Alice 4K"), ("alice movies", "Alice Movies")])
def test_target_library_selection(make_service, media, caplog, targets, expected):
    tmp_path, roots = media
    uhd = tmp_path / "media" / "alice" / "4k"
    uhd.mkdir()
    make_service.fake.add_library("Alice 4K", "movies", [uhd], [ALICE], 9)
    service = make_service(targets=targets)
    folder = {"Alice 4K": uhd, "Alice Movies": roots["alice"]["movies"]}[expected]
    assert service.directory.targets[(ALICE, "movies")].locations[0] == folder
    assert ("Set TARGET_LIBRARIES" in caplog.text) == (targets == "")
    # Owners can still share from any of their libraries.
    assert set(service.directory.roots(ALICE, "movies")) == {uhd, roots["alice"]["movies"]}


def test_unknown_target_library_is_reported(make_service, caplog):
    make_service(targets="Nope")
    assert 'TARGET_LIBRARIES names "nope"' in caplog.text


def test_not_ready_until_jellyfin_answers(make_service, media):
    _, roots = media
    make_service.fake.available = False
    service = make_service(refresh=False)
    assert service.refresh() is False
    with pytest.raises(HTTPException) as caught:
        main.share_status(item_id(1), "Bearer tok-alice")
    assert caught.value.status_code == 503
    make_service.fake.available = True
    assert service.refresh()
    movie(service, 1, write(roots["alice"]["movies"] / "Film.mkv"))
    assert main.share_status(item_id(1), "Bearer tok-alice")["recipients"][0]["id"] == BOB


def test_new_user_is_picked_up_on_refresh(make_service, media, tmp_path):
    service = make_service()
    carol = "d" * 32
    folder = tmp_path / "media" / "carol"
    folder.mkdir()
    make_service.fake.users[carol] = {"Name": "Carol", "Policy": {"EnabledFolders": []}}
    make_service.fake.add_library("Carol Movies", "movies", [folder], [carol], 9)
    assert carol not in service.directory.owned
    service.refresh()
    assert service.directory.targets[(carol, "movies")].locations[0] == folder


def test_version_1_state_is_migrated(make_service, media):
    tmp_path, roots = media
    source = roots["alice"]["movies"] / "Film"
    target = roots["bob"]["movies"] / "Film"
    write(source / "Film.mkv")
    service = make_service()
    service.create(ALICE, BOB, "movies", source, source / "Film.mkv", service.directory)
    share = service.state["shares"][0]
    share.update(owner="alice", recipient="bob")
    service.state.update(version=1, users={"alice": ALICE})
    service.save()
    service.close()
    service = make_service()
    assert service.state["version"] == 2 and "users" not in service.state
    assert (service.state["shares"][0]["owner"], service.state["shares"][0]["recipient"]) == (ALICE, BOB)
    assert target.exists()


def test_recipient_resolved_by_id(make_service, media):
    _, roots = media
    make_service()
    movie(main.app.state.service, 1, write(roots["alice"]["movies"] / "Film.mkv"))
    assert change(1, BOB, "share") == {"shared": True}
    with pytest.raises(HTTPException) as caught:
        change(1, ADMIN, "share")
    assert caught.value.status_code == 400


def test_first_share_into_empty_library_requests_scan(make_service, media):
    _, roots = media
    service = make_service()
    first = write(roots["alice"]["movies"] / "First.mkv")
    second = write(roots["alice"]["movies"] / "Second.mkv")
    service.create(ALICE, BOB, "movies", first, first, service.directory)
    service.create(ALICE, BOB, "movies", second, second, service.directory)
    library = service.directory.targets[(BOB, "movies")].id
    refreshes = [update[2] for update in service.state["updates"].values()]
    assert sorted(refreshes, key=str) == sorted([library, None], key=str)
    service.worker.start()
    service.wake.set()
    deadline = time.monotonic() + 5
    while service.state["updates"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert service.fake.refreshed == ["library"]


def test_recipient_folder_keeps_marker_after_last_unshare(make_service, media):
    _, roots = media
    service = make_service()
    movie(service, 1, write(roots["alice"]["movies"] / "Film.mkv"))
    change(1, "bob", "share")
    change(1, "bob", "unshare")
    assert [p.name for p in roots["bob"]["movies"].iterdir()] == [main.MARKER]


# --- LINK_MODE=auto ------------------------------------------------------------------------------

def share_film(service, roots):
    source = roots["alice"]["movies"] / "Film"
    write(source / "Film.mkv")
    service.create(ALICE, BOB, "movies", source, source / "Film.mkv", service.directory)
    return service.state["shares"][-1], roots["bob"]["movies"] / "Film"


def test_auto_is_the_default(make_service):
    assert make_service(mode="").mode == "auto"  # an empty LINK_MODE, as Compose passes it unset


def test_auto_hardlinks_on_one_filesystem(make_service, media):
    _, roots = media
    service = make_service(mode="auto")
    share, target = share_film(service, roots)
    assert share["mode"] == "hardlink" and not target.is_symlink()
    assert (target / "Film.mkv").stat().st_nlink == 2
    assert service.observer is None


def test_auto_symlinks_across_filesystems(make_service, media, monkeypatch):
    _, roots = media
    monkeypatch.setattr(main, "same_filesystem", lambda *_: False)
    service = make_service(mode="auto")
    share, target = share_film(service, roots)
    assert share["mode"] == "symlink" and target.is_symlink()
    assert service.observer is not None  # the first symlink share starts watching originals


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM])
def test_auto_falls_back_when_hardlinks_fail(make_service, media, monkeypatch, caplog, code):
    _, roots = media

    def failing(source, destination):
        destination.mkdir()  # leave a partial tree behind, as a real failure would
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(main, "hardlink_tree", failing)
    service = make_service(mode="auto")
    share, target = share_film(service, roots)
    assert share["mode"] == "symlink" and target.is_symlink()
    assert "sharing it as a symlink instead" in caplog.text
    assert main.identity(target) == share["snapshot"]["."]


def test_explicit_hardlink_mode_still_refuses_other_filesystems(make_service, media, monkeypatch):
    _, roots = media
    monkeypatch.setattr(main, "same_filesystem", lambda *_: False)
    service = make_service(mode="hardlink")
    with pytest.raises(HTTPException) as caught:
        share_film(service, roots)
    assert caught.value.status_code == 400 and "EXDEV" in caught.value.detail
