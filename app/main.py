"""Jellyfin authentication, filesystem sharing, and library notifications."""

import ctypes
import errno
import fcntl
import hmac
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

log = logging.getLogger("uvicorn.error")
TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}")
ITEM_ID = re.compile(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})")
PREFIX = "/jellyfin-share"
# Symlink mode: periodic check for missing originals, also when filesystem events are unavailable.
SWEEP_INTERVAL = 300
# Refuse to remove this many symlink shares of one library at once unless ALLOW_MASS_CLEANUP=1.
MASS_CLEANUP_MIN = 3
# Library notification retries back off exponentially up to this many seconds.
RETRY_MAX = 3600
# renameat2 errors meaning the kernel, filesystem, or libc lacks RENAME_NOREPLACE.
NOREPLACE_UNSUPPORTED = frozenset((errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP))
# Jellyfin's video extensions and extras folder names (Emby.Naming defaults).
VIDEO_EXTENSIONS = frozenset((
    ".3g2", ".3gp", ".asf", ".avi", ".divx", ".dvr-ms", ".f4v", ".flv", ".img", ".iso", ".m2t",
    ".m2ts", ".m2v", ".m4v", ".mk3d", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".mts", ".ogg",
    ".ogm", ".ogv", ".rec", ".rmvb", ".ts", ".vob", ".webm", ".wmv", ".wtv", ".xvid",
))
EXTRAS_FOLDERS = frozenset((
    "behind the scenes", "deleted scenes", "interviews", "scenes", "samples", "shorts",
    "featurettes", "clips", "other", "extras", "trailers", "backdrops", "theme-music",
))


def required(name):
    value = os.getenv(name)
    if not value or not value.strip():
        raise RuntimeError(f"{name} is required")
    return value


def entry(base, name):
    candidate = base / name
    if name in ("", ".", "..") or candidate.parent != base or candidate.name != name:
        raise ValueError("Invalid media entry name")
    return candidate


def identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)]


def snapshot(path):
    result = {".": identity(path)}

    def visit(directory):
        for child in directory.iterdir():
            key = str(child.relative_to(path))
            result[key] = info = identity(child)
            if info is not None and info[2] == stat.S_IFDIR:
                visit(child)

    if result["."] is not None and result["."][2] == stat.S_IFDIR:
        visit(path)
    return result


def hardlink_tree(source, destination):
    mode = source.lstat().st_mode
    if stat.S_ISREG(mode):
        os.link(source, destination, follow_symlinks=False)
    elif stat.S_ISDIR(mode):
        destination.mkdir()
        for child in source.iterdir():
            hardlink_tree(child, destination / child.name)
    else:
        raise HTTPException(400, "Hardlink shares require regular files and directories")


def filesystem_error(exc):
    """Translate an OSError from a share operation into an actionable API error."""
    log.error("Filesystem operation failed: %s", exc)
    code = exc.errno
    if code in (errno.EPERM, errno.EACCES):
        return HTTPException(500, "The sharing service lacks filesystem permission for this media. Check PUID/PGID, "
                                  "file ownership, and the host's fs.protected_hardlinks policy")
    if code == errno.EROFS:
        return HTTPException(500, "The media filesystem is mounted read-only for the sharing service")
    if code in (errno.ENOSPC, errno.EDQUOT):
        return HTTPException(500, "The media filesystem is full or over quota")
    if code == errno.EMLINK:
        return HTTPException(500, "A media file has reached the filesystem's hardlink limit")
    if code in (errno.ENOENT, errno.ENOTDIR):
        return HTTPException(409, "The media changed during the operation. Try again")
    name = errno.errorcode.get(code, "unknown") if code is not None else "unknown"
    return HTTPException(500, f"The sharing service hit a filesystem error ({name}). Check its logs")


class LibraryEvents(FileSystemEventHandler):
    def __init__(self, service):
        self.service = service

    def on_any_event(self, event):
        if event.event_type in ("deleted", "moved"):
            self.service.schedule_cleanup()


class ShareService:
    def __init__(self):
        self.mode = os.getenv("LINK_MODE", "hardlink")
        if self.mode not in ("hardlink", "symlink"):
            raise RuntimeError("LINK_MODE must be either hardlink or symlink")
        self.api_key = required("JELLYFIN_API_KEY")
        url = httpx.URL(required("JELLYFIN_URL"))
        if url.scheme not in ("http", "https") or not url.host or url.query or url.fragment:
            raise RuntimeError("JELLYFIN_URL must be an HTTP(S) base URL")
        self.url = str(url).rstrip("/")
        self.roots = self.load_roots()
        self.state_file = Path(os.getenv("STATE_FILE", "/data/shares.json")).absolute()
        if any(self.state_file.resolve().is_relative_to(root)
               for libraries in self.roots.values() for root in libraries.values()):
            raise RuntimeError("STATE_FILE must be outside the media libraries")
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.lock_file = self.state_file.with_name(self.state_file.name + ".lock").open("a")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.state = self.load_state()
        except BaseException:
            self.lock_file.close()
            raise
        self.lock = threading.RLock()
        self.timer_lock = threading.Lock()
        self.timer = None
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.http = httpx.Client(timeout=10, trust_env=False)
        self.observer = None
        self.retries = {}
        self.allow_mass_cleanup = os.getenv("ALLOW_MASS_CLEANUP") == "1"
        self.worker = threading.Thread(target=self.notify, name="library-notifications", daemon=True)

    @staticmethod
    def load_roots():
        try:
            config = json.loads(required("USER_CONFIG"))
            if not isinstance(config, dict) or not config:
                raise ValueError("expected a nonempty object")
            roots = {}
            all_roots = []
            for name, libraries in config.items():
                if not name.strip() or name != name.lower() or name != name.strip():
                    raise ValueError("usernames must be lowercase and trimmed")
                if not isinstance(libraries, dict) or set(libraries) != {"movies", "tv"}:
                    raise ValueError(f"{name} must have movies and tv directories")
                roots[name] = {}
                for kind, location in libraries.items():
                    path = Path(location)
                    if not path.is_absolute() or path != path.resolve() or not path.is_dir():
                        raise ValueError(f"{location} must be an existing absolute, canonical directory")
                    if any(path.is_relative_to(root) or root.is_relative_to(path) for root in all_roots):
                        raise ValueError("library directories must be distinct and non-overlapping")
                    roots[name][kind] = path
                    all_roots.append(path)
            return roots
        except (ValueError, TypeError, OSError) as exc:
            raise RuntimeError(f"Invalid USER_CONFIG: {exc}") from exc

    def load_state(self):
        if not self.state_file.exists():
            return {"version": 1, "shares": [], "updates": {}, "users": {}}
        try:
            state = json.loads(self.state_file.read_text())
            if state["version"] != 1 or not isinstance(state["shares"], list) or not isinstance(state["updates"], dict):
                raise ValueError("unsupported state format")
            users = state.setdefault("users", {})
            if not isinstance(users, dict) or not all(
                    isinstance(v, str) and re.fullmatch(r"[a-f0-9]{32}", v) for v in users.values()):
                raise ValueError("invalid user registrations")
            for share in state["shares"]:
                source, target = self.paths(share)
                original = Path(share.get("original", str(source)))
                if not original.is_relative_to(source) or ".." in original.parts:
                    raise ValueError("invalid original media path")
                if (str(source) != share["source"] or str(target) != share["target"]
                        or share["mode"] not in ("symlink", "hardlink")
                        or share["phase"] not in ("creating", "active", "removing")
                        or not isinstance(share["snapshot"], dict)):
                    raise ValueError("invalid share or library configuration changed")
            return state
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise RuntimeError(f"Cannot load share state: {exc}") from exc

    def save(self):
        with tempfile.NamedTemporaryFile(mode="w", dir=self.state_file.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                json.dump(self.state, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, self.state_file)
                directory = os.open(self.state_file.parent, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temporary.unlink(missing_ok=True)

    def paths(self, share):
        return (
            entry(self.roots[share["owner"]][share["kind"]], share["name"]),
            entry(self.roots[share["recipient"]][share["kind"]], share["name"]),
        )

    def queue_update(self, path, update_type):
        self.state["updates"][str(path)] = [update_type, uuid4().hex]
        self.save()
        self.wake.set()

    def jellyfin(self, method, path, token, **kwargs):
        try:
            headers = {"Authorization": f'MediaBrowser Token="{token}"'}
            return self.http.request(method, self.url + path, headers=headers, **kwargs)
        except httpx.RequestError as exc:
            raise HTTPException(502, "Cannot reach Jellyfin") from exc

    def notify(self):
        next_sweep = time.monotonic() + SWEEP_INTERVAL
        while not self.stop.is_set():
            self.wake.wait(15)
            self.wake.clear()
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_INTERVAL
                if self.uses_symlinks():
                    self.clean_missing()
            with self.lock:
                updates = dict(self.state["updates"])
            now = time.monotonic()
            # Forget backoff for delivered or superseded updates.
            self.retries = {path: retry for path, retry in self.retries.items()
                            if updates.get(path) == retry[0]}
            for path, update in updates.items():
                if self.stop.is_set():
                    return
                retry = self.retries.get(path)
                if retry and now < retry[2]:
                    continue
                try:
                    response = self.jellyfin("POST", "/Library/Media/Updated", self.api_key,
                                             json={"Updates": [{"Path": path, "UpdateType": update[0]}]})
                    response.raise_for_status()
                    with self.lock:
                        if self.state["updates"].get(path) == update:
                            del self.state["updates"][path]
                            try:
                                self.save()
                            except OSError:
                                self.state["updates"][path] = update
                                raise
                    self.retries.pop(path, None)
                except (HTTPException, httpx.HTTPStatusError, OSError) as exc:
                    attempts = retry[1] + 1 if retry else 1
                    delay = min(15 * 2 ** (attempts - 1), RETRY_MAX)
                    self.retries[path] = (update, attempts, time.monotonic() + delay)
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    if status in (401, 403):
                        log.error("Jellyfin rejected the library notification for %s (HTTP %s). "
                                  "Check JELLYFIN_API_KEY. Retrying in %d seconds", path, status, delay)
                    elif attempts == 1 or attempts % 5 == 0:
                        log.warning("Jellyfin library notification for %s failed (%s, attempt %d). "
                                    "Retrying in %d seconds", path, status or exc, attempts, delay)

    def user(self, authorization):
        scheme, _, token = (authorization or "").partition(" ")
        # The token is embedded in Jellyfin's quoted Authorization header, so it must be plain.
        if scheme.lower() != "bearer" or not TOKEN.fullmatch(token):
            raise HTTPException(401, "A Jellyfin session token is required", headers={"WWW-Authenticate": "Bearer"})
        if hmac.compare_digest(token.encode(), self.api_key.encode()):
            raise HTTPException(401, "A Jellyfin user session is required")
        response = self.jellyfin("GET", "/Users/Me", token)
        if response.status_code in (401, 403, 404):
            raise HTTPException(401, "Invalid Jellyfin session")
        user = self.response_object(response)
        name, user_id = user.get("Name"), user.get("Id")
        if not isinstance(name, str) or not isinstance(user_id, str) or not ITEM_ID.fullmatch(user_id):
            raise HTTPException(502, "Jellyfin returned an invalid user")
        name = name.lower()
        if name not in self.roots:
            raise HTTPException(403, "This Jellyfin user is not configured for sharing")
        account = user_id.replace("-", "").lower()
        with self.lock:
            known = self.state.setdefault("users", {})
            if known.get(name) is None:
                known[name] = account
                try:
                    self.save()
                except OSError:
                    del known[name]
                    raise
            elif known[name] != account:
                log.error("Jellyfin account %s presented the username %s, which belongs to account %s",
                          account, name, known[name])
                raise HTTPException(403, "This Jellyfin account does not match the account registered for "
                                         "this username. Ask the operator to review the sharing configuration")
        return name, user_id, token

    @staticmethod
    def response_object(response):
        if not response.is_success:
            raise HTTPException(502, "Jellyfin could not complete the request")
        try:
            data = response.json()
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        raise HTTPException(502, "Jellyfin returned an invalid response")

    def item(self, user_id, item_id, token):
        if not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id):
            raise HTTPException(400, "Invalid Jellyfin item ID")
        response = self.jellyfin("GET", f"/Items/{item_id}", token, params={"userId": user_id, "Fields": "Path"})
        if response.status_code in (401, 403, 404):
            raise HTTPException(404, "Item is unavailable to this Jellyfin user")
        return self.response_object(response)

    def owner_entry(self, user, item_id, for_share=False):
        owner, user_id, token = user
        item = self.item(user_id, item_id, token)
        if item.get("Type") in ("Season", "Episode") and item.get("SeriesId"):
            item = self.item(user_id, item["SeriesId"], token)
            if item.get("Type") != "Series":
                raise HTTPException(400, "The parent item is not a TV series")
        kind = {"Movie": "movies", "Series": "tv"}.get(item.get("Type"))
        if kind is None:
            raise HTTPException(400, "Only movies and TV series can be shared")
        base = self.roots[owner][kind]
        raw = item.get("Path")
        if not isinstance(raw, str):
            raise HTTPException(403, "The item is outside your personal library")
        path = Path(raw)
        if not path.is_relative_to(base) or path == base or ".." in path.parts:
            raise HTTPException(403, "The item is outside your personal library")
        relative = path.relative_to(base).parts
        source = entry(base, relative[0])
        if path.resolve() != path or source.is_symlink():
            raise HTTPException(403, "Only original entries in your personal library can be shared")
        if for_share:
            # The top-level entry is shared as a whole, so it must belong to this item alone.
            self.check_dedicated_entry(user_id, token, item, kind, relative, source)
        return kind, source, path

    def check_original(self, source):
        """Reject entries that are themselves shares received from another user. Callers hold the lock."""
        if any(share["target"] == str(source) for share in self.state["shares"]):
            raise HTTPException(403, "Only the original owner can share this item")

    def check_dedicated_entry(self, user_id, token, item, kind, relative, source):
        if kind == "tv":
            if len(relative) != 1:
                raise HTTPException(400, "A series must be in its own folder directly inside your TV library")
            return
        if len(relative) == 1:
            return
        if len(relative) != 2:
            raise HTTPException(400, "A movie must be a file or its own folder directly inside your movies library")
        # Jellyfin represents a folder holding several movies as a Folder item that parents them.
        parent_id = item.get("ParentId")
        if not isinstance(parent_id, str) or not ITEM_ID.fullmatch(parent_id):
            raise HTTPException(400, "Cannot verify that the movie folder holds only this movie")
        parent_path = self.item(user_id, parent_id, token).get("Path")
        if isinstance(parent_path, str) and Path(parent_path) == source:
            raise HTTPException(400, "This folder holds several movies. Give each movie its own folder before sharing")
        # Also reject videos in non-extras subfolders, such as nested movies Jellyfin has not indexed yet.
        def fail(exc):
            raise exc
        try:
            for directory, subdirectories, files in os.walk(source, onerror=fail):
                inner = Path(directory).relative_to(source)
                if not inner.parts:
                    continue
                if inner.parts[0].lower() in EXTRAS_FOLDERS:
                    subdirectories.clear()
                    continue
                if any(name.upper() in ("VIDEO_TS", "BDMV") for name in subdirectories) or any(
                        Path(name).suffix.lower() in VIDEO_EXTENSIONS for name in files):
                    raise HTTPException(400, "This folder contains other videos in subfolders. "
                                             "Give each movie its own folder before sharing")
        except OSError as exc:
            raise HTTPException(403, "Cannot inspect the movie folder") from exc

    def stage_path(self, share):
        _, target = self.paths(share)
        stage = share["stage"]
        if not re.fullmatch(r"\.jellyfin-share-[a-f0-9]{32}", stage):
            raise RuntimeError("Invalid staging directory in share state")
        return entry(target.parent, stage)

    @staticmethod
    def check_target_root(target):
        for parent in (target.parent, *target.parent.parents):
            info = identity(parent)
            if info is None or info[2] != stat.S_IFDIR:
                raise HTTPException(409, "The recipient library path is unavailable or has changed")

    def recover_share(self, share):
        """Finish an interrupted create or remove. Callers hold the lock, so the share is stale."""
        _, target = self.paths(share)
        if share["phase"] == "creating":
            self.check_target_root(target)
            stage = self.stage_path(share)
            staged_entry = identity(stage / "entry")
            target_entry = identity(target)
            # After the link() fallback, the staged name may remain beside an already published target.
            published = target_entry is not None and target_entry == share["snapshot"].get(".")
            if not published and staged_entry is not None and share.get("placeholder"):
                # Remove the fallback placeholder; rmdir() only succeeds while it is still empty.
                with suppress(OSError):
                    target.rmdir()
            if identity(stage) is not None:
                shutil.rmtree(stage)
            if published:
                share["phase"] = "active"
                self.queue_update(target, "Created")
            else:
                self.state["shares"].remove(share)
                self.save()
        elif share["phase"] == "removing":
            self.remove(share)

    def recover(self):
        # One unrecoverable share must not stop the service; it stays tracked and is retried
        # on the next start or when its owner shares or unshares it again.
        for share in list(self.state["shares"]):
            if share["phase"] == "active":
                continue
            try:
                self.recover_share(share)
            except (OSError, HTTPException, RuntimeError) as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else exc
                log.error("Could not recover the %s share of %s for %s: %s. It will be retried",
                          share["phase"], share["source"], share["recipient"], detail)
        self.clean_missing()

    def create(self, owner, recipient, kind, source, original):
        target = entry(self.roots[recipient][kind], source.name)
        self.check_target_root(target)
        for share in list(self.state["shares"]):
            if share["target"] == str(target) and share["phase"] != "active":
                self.recover_share(share)
        for share in self.state["shares"]:
            if share["target"] == str(target):
                if share["source"] == str(source) and share["owner"] == owner and share["phase"] == "active":
                    if snapshot(target) == share["snapshot"]:
                        return
                raise HTTPException(409, "This destination is already tracked")
        if not original.exists():
            raise HTTPException(404, "The original media is missing")
        if identity(target) is not None:
            raise HTTPException(409, "An entry with this name already exists in the recipient library")
        if self.mode == "hardlink" and os.stat(source).st_dev != os.stat(target.parent).st_dev:
            raise HTTPException(400, "Hardlinks cannot span partitions or separate Docker bind mounts (EXDEV)")
        share = dict(owner=owner, recipient=recipient, kind=kind, name=source.name,
                     source=str(source), original=str(original), target=str(target), mode=self.mode,
                     phase="creating", snapshot={}, stage=".jellyfin-share-" + uuid4().hex)
        stage = self.stage_path(share)
        self.state["shares"].append(share)
        try:
            self.save()
        except OSError:
            self.state["shares"].remove(share)
            raise
        stage_created = False
        try:
            stage.mkdir(mode=0o700)
            stage_created = True
            staged = stage / "entry"
            if self.mode == "symlink":
                if any(info is None or info[2] not in (stat.S_IFDIR, stat.S_IFREG)
                       for info in snapshot(source).values()):
                    raise HTTPException(400, "Symlink shares require regular files and directories")
                os.symlink(source, staged, target_is_directory=source.is_dir())
            else:
                hardlink_tree(source, staged)
            share["snapshot"] = snapshot(staged)
            self.save()
            self.publish(share, staged, target)
        except (OSError, HTTPException) as exc:
            if stage_created:
                shutil.rmtree(stage)
            self.state["shares"].remove(share)
            self.save()
            if isinstance(exc, OSError) and exc.errno == errno.EXDEV:
                raise HTTPException(400, "Hardlinks cannot span partitions or separate Docker bind mounts (EXDEV)") from exc
            if isinstance(exc, FileExistsError):
                raise HTTPException(409, "An entry with this name already exists in the recipient library") from exc
            raise
        stage.rmdir()
        share["phase"] = "active"
        self.queue_update(target, "Created")

    def publish(self, share, staged, target):
        """Move the staged entry to the target without ever replacing an existing entry."""
        try:
            # Linux renameat2(RENAME_NOREPLACE) is atomic, but not every filesystem supports it.
            rename_exclusive(staged, target)
            return
        except OSError as exc:
            if exc.errno not in NOREPLACE_UNSUPPORTED:
                raise
        log.info("Filesystem lacks RENAME_NOREPLACE; publishing %s with the fallback method", target)
        if stat.S_ISDIR(staged.lstat().st_mode):
            # mkdir claims the name atomically. rename() may then replace only an empty directory,
            # so a concurrent writer causes an error instead of losing data.
            share["placeholder"] = True
            self.save()
            os.mkdir(target)
            try:
                os.rename(staged, target)
            except OSError as exc:
                with suppress(OSError):
                    target.rmdir()
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
                    raise FileExistsError(exc.errno, exc.strerror) from exc
                raise
        else:
            # link() never replaces an existing entry and keeps the inode recorded in the snapshot.
            os.link(staged, target, follow_symlinks=False)
            staged.unlink()

    def remove(self, share):
        _, target = self.paths(share)
        self.check_target_root(target)
        expected = share["snapshot"]
        current = snapshot(target)
        unexpected = sorted(path for path, value in current.items() if expected.get(path) != value)
        if current["."] is not None and unexpected:
            names = ", ".join(unexpected[:3]) + (f" and {len(unexpected) - 3} more" if len(unexpected) > 3 else "")
            raise HTTPException(409, f"The shared destination was modified ({names}). Restore or move these entries "
                                     "before unsharing. If Jellyfin wrote them, mount the media read-only for Jellyfin")
        share["phase"] = "removing"
        self.save()
        if current["."] is not None:
            # Every path is checked against the recorded entry before deletion.
            for relative in sorted(current, key=lambda value: len(Path(value).parts), reverse=True):
                path = target / relative
                if identity(path) != expected[relative]:
                    raise HTTPException(409, "The shared destination changed during removal")
                if expected[relative][2] == stat.S_IFDIR:
                    path.rmdir()
                else:
                    path.unlink()
        self.state["shares"].remove(share)
        self.queue_update(target, "Deleted")

    def clean_missing(self):
        with self.lock:
            tracked, missing = {}, {}
            for share in self.state["shares"]:
                if share["mode"] != "symlink" or share["phase"] != "active":
                    continue
                root = self.roots[share["owner"]][share["kind"]]
                tracked[root] = tracked.get(root, 0) + 1
                source, _ = self.paths(share)
                try:
                    original = Path(share.get("original", str(source)))
                    if not original.exists() or original.resolve() != original:
                        missing.setdefault(root, []).append(share)
                except OSError:
                    log.exception("Could not check the original of a symlink share")
            for root, shares in missing.items():
                # An empty root or many simultaneous losses usually mean unmounted storage, not deletions.
                try:
                    empty = not any(root.iterdir())
                except OSError:
                    empty = True
                mass = len(shares) >= MASS_CLEANUP_MIN and 2 * len(shares) > tracked[root]
                if (empty or mass) and not self.allow_mass_cleanup:
                    log.error("%d of %d shared originals under %s are missing%s. Skipping cleanup in case the "
                              "storage is not mounted. If they were deleted on purpose, restart once with "
                              "ALLOW_MASS_CLEANUP=1", len(shares), tracked[root], root,
                              " and the library root is empty or unreadable" if empty else "")
                    continue
                for share in shares:
                    try:
                        self.remove(share)
                    except (OSError, HTTPException):
                        log.exception("Could not clean up a stale symlink share")

    def schedule_cleanup(self):
        with self.timer_lock:
            if self.stop.is_set():
                return
            if self.timer:
                self.timer.cancel()
            self.timer = threading.Timer(1.5, self.clean_missing)
            self.timer.daemon = True
            self.timer.start()

    def start(self):
        self.recover()
        if self.uses_symlinks():
            self.start_observer()
            self.schedule_cleanup()
        self.worker.start()
        self.wake.set()

    def uses_symlinks(self):
        return self.mode == "symlink" or any(s["mode"] == "symlink" for s in self.state["shares"])

    def start_observer(self):
        observer = Observer()
        handler = LibraryEvents(self)
        try:
            for libraries in self.roots.values():
                for root in libraries.values():
                    observer.schedule(handler, str(root), recursive=True)
            observer.start()
        except OSError as exc:
            # Typically ENOSPC from fs.inotify.max_user_watches on large libraries.
            log.warning("Filesystem events are unavailable (%s). Missing originals are checked every %d seconds; "
                        "raise fs.inotify.max_user_watches on the host for faster cleanup", exc, SWEEP_INTERVAL)
            with suppress(Exception):
                observer.stop()
            return
        self.observer = observer

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.observer and self.observer.is_alive():
            self.observer.stop()
            self.observer.join()
        with self.timer_lock:
            timer = self.timer
            if timer:
                timer.cancel()
        if timer:
            timer.join()
        if self.worker.is_alive():
            self.worker.join()
        self.http.close()
        self.lock_file.close()


def rename_exclusive(source, target):
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = libc.renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable") from exc
    result = renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


@asynccontextmanager
async def lifespan(app):
    service = ShareService()
    try:
        service.start()
        app.state.service = service
        yield
    finally:
        service.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def protect_session_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(PREFIX + "/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


class ShareChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str
    action: Literal["share", "unshare"]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get(PREFIX + "/client.js")
def client():
    return FileResponse(Path(__file__).parent / "static" / "client.js",
                        media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get(PREFIX + "/api/items/{item_id}")
def share_status(item_id: str, authorization: str | None = Header(default=None)):
    service = app.state.service
    user = service.user(authorization)
    _, source, _ = service.owner_entry(user, item_id)
    with service.lock:
        service.check_original(source)
        return {"recipients": [
            # An interrupted removal still shows as shared so the owner can retry Unshare.
            {"name": name, "shared": any(s["source"] == str(source) and s["recipient"] == name
                                         and s["phase"] in ("active", "removing") for s in service.state["shares"])}
            for name in sorted(service.roots) if name != user[0]
        ]}


@app.post(PREFIX + "/api/items/{item_id}")
def change_share(item_id: str, change: ShareChange, authorization: str | None = Header(default=None)):
    service = app.state.service
    user = service.user(authorization)
    owner = user[0]
    recipient = change.recipient.lower()
    if recipient == owner or recipient not in service.roots:
        raise HTTPException(400, "Choose another configured Jellyfin user")
    try:
        # Jellyfin lookups and folder checks do not touch share state, so they run outside the lock.
        kind, source, original = service.owner_entry(user, item_id, for_share=change.action == "share")
        with service.lock:
            service.check_original(source)
            if change.action == "share":
                service.create(owner, recipient, kind, source, original)
            else:
                for share in list(service.state["shares"]):
                    if share["owner"] == owner and share["source"] == str(source) and share["recipient"] == recipient:
                        if share["phase"] == "creating":
                            service.recover_share(share)
                        if any(s is share for s in service.state["shares"]):
                            service.remove(share)
                        break
                else:
                    raise HTTPException(404, f"This item is not shared with {recipient}")
    except OSError as exc:
        raise filesystem_error(exc) from exc
    return {"shared": change.action == "share"}
