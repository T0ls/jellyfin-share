"""Jellyfin authentication, filesystem sharing, and library notifications."""

import ctypes
import errno
import fcntl
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
from contextlib import asynccontextmanager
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
ITEM_ID = re.compile(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})")
PREFIX = "/jellyfin-share"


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
            return {"version": 1, "shares": [], "updates": {}}
        try:
            state = json.loads(self.state_file.read_text())
            if state["version"] != 1 or not isinstance(state["shares"], list) or not isinstance(state["updates"], dict):
                raise ValueError("unsupported state format")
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
            return self.http.request(method, self.url + path, headers={"X-Emby-Token": token}, **kwargs)
        except httpx.RequestError as exc:
            raise HTTPException(502, "Cannot reach Jellyfin") from exc

    def notify(self):
        while not self.stop.is_set():
            self.wake.wait(15)
            self.wake.clear()
            with self.lock:
                updates = dict(self.state["updates"])
            for path, update in updates.items():
                if self.stop.is_set():
                    return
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
                except (HTTPException, httpx.HTTPStatusError, OSError):
                    log.warning("Jellyfin library notification failed and will be retried")

    def user(self, authorization):
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token or any(c.isspace() for c in token):
            raise HTTPException(401, "A Jellyfin session token is required", headers={"WWW-Authenticate": "Bearer"})
        if token == self.api_key:
            raise HTTPException(401, "A Jellyfin user session is required")
        response = self.jellyfin("GET", "/Users/Me", token)
        if response.status_code in (401, 403, 404):
            raise HTTPException(401, "Invalid Jellyfin session")
        user = self.response_object(response)
        name, user_id = user.get("Name"), user.get("Id")
        if not isinstance(name, str) or not isinstance(user_id, str) or not ITEM_ID.fullmatch(user_id):
            raise HTTPException(502, "Jellyfin returned an invalid user")
        if name.lower() not in self.roots:
            raise HTTPException(403, "This Jellyfin user is not configured for sharing")
        return name.lower(), user_id, token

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
        response = self.jellyfin("GET", f"/Users/{user_id}/Items/{item_id}", token, params={"Fields": "Path"})
        if response.status_code in (401, 403, 404):
            raise HTTPException(404, "Item is unavailable to this Jellyfin user")
        return self.response_object(response)

    def owner_entry(self, user, item_id):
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
        source = entry(base, path.relative_to(base).parts[0])
        if any(share["target"] == str(source) for share in self.state["shares"]):
            raise HTTPException(403, "Only the original owner can share this item")
        if path.resolve() != path or source.is_symlink():
            raise HTTPException(403, "Only original entries in your personal library can be shared")
        return kind, source, path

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

    def recover(self):
        for share in list(self.state["shares"]):
            _, target = self.paths(share)
            if share["phase"] == "creating":
                self.check_target_root(target)
                stage = self.stage_path(share)
                staged_entry = identity(stage / "entry")
                target_entry = identity(target)
                if identity(stage) is not None:
                    shutil.rmtree(stage)
                if staged_entry is None and target_entry is not None and target_entry == share["snapshot"].get("."):
                    share["phase"] = "active"
                    self.queue_update(target, "Created")
                else:
                    self.state["shares"].remove(share)
                    self.save()
            elif share["phase"] == "removing":
                self.remove(share)
        self.clean_missing()

    def create(self, owner, recipient, kind, source, original):
        target = entry(self.roots[recipient][kind], source.name)
        self.check_target_root(target)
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
            # Linux renameat2 provides atomic publication without replacing an existing entry.
            rename_exclusive(staged, target)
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

    def remove(self, share):
        _, target = self.paths(share)
        self.check_target_root(target)
        expected = share["snapshot"]
        current = snapshot(target)
        if current["."] is not None and any(expected.get(path) != value for path, value in current.items()):
            raise HTTPException(409, "The shared destination was modified. Restore or move it before unsharing")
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
            for share in list(self.state["shares"]):
                if share["mode"] != "symlink" or share["phase"] != "active":
                    continue
                source, _ = self.paths(share)
                try:
                    original = Path(share.get("original", str(source)))
                    if not original.exists() or original.resolve() != original:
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
        if self.mode == "symlink" or any(s["mode"] == "symlink" for s in self.state["shares"]):
            self.observer = Observer()
            handler = LibraryEvents(self)
            for libraries in self.roots.values():
                for root in libraries.values():
                    self.observer.schedule(handler, str(root), recursive=True)
            self.observer.start()
            self.schedule_cleanup()
        self.worker.start()
        self.wake.set()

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
    result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)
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
    with service.lock:
        _, source, _ = service.owner_entry(user, item_id)
        return {"recipients": [
            {"name": name, "shared": any(s["source"] == str(source) and s["recipient"] == name
                                         and s["phase"] == "active" for s in service.state["shares"])}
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
    with service.lock:
        kind, source, original = service.owner_entry(user, item_id)
        if change.action == "share":
            service.create(owner, recipient, kind, source, original)
        else:
            for share in service.state["shares"]:
                if share["owner"] == owner and share["source"] == str(source) and share["recipient"] == recipient:
                    service.remove(share)
                    break
    return {"shared": change.action == "share"}
