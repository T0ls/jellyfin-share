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
from http import HTTPStatus
from pathlib import Path
from typing import Literal, NamedTuple
from uuid import uuid4

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

log = logging.getLogger("uvicorn.error")
TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}")
ITEM_ID = re.compile(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})")
PREFIX = "/jellyfin-share"
# Plugin API (docs/plugin-api.md). Not under PREFIX, so the reverse proxy does not expose it.
PLUGIN_PREFIX = "/plugin/v1"
PLUGIN_API_VERSION = 1
PLUGIN_TOKEN_MIN = 32
# Hidden file kept in folders that receive shares. Jellyfin skips library folders that look empty, which
# would leave unshared items listed after the last one is removed.
MARKER = ".jellyfin-share"
MARKER_TEXT = ("Created by jellyfin-share. It keeps Jellyfin scanning this library folder when it holds no other\n"
               "media, so unshared items disappear. Leave it in place while anything is shared into this folder.\n")
# Users and libraries are re-read from Jellyfin this often (seconds).
REFRESH_INTERVAL = 300
# Jellyfin library collection types that can be shared, mapped to share kinds.
COLLECTION_KINDS = {"movies": "movies", "tvshows": "tv"}
KIND_LABELS = {"movies": "movie", "tv": "series"}
# Symlink mode: periodic check for missing originals, also when filesystem events are unavailable.
SWEEP_INTERVAL = 300
# Refuse to remove this many symlink shares of one library at once unless ALLOW_MASS_CLEANUP=1.
MASS_CLEANUP_MIN = 3
# Library notification retries back off exponentially up to this many seconds.
RETRY_MAX = 3600
# Hardlink errors after which LINK_MODE=auto shares the entry as a symlink instead.
HARDLINK_FALLBACK = frozenset((errno.EXDEV, errno.EPERM, errno.EMLINK, errno.EOPNOTSUPP, errno.ENOTSUP))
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


class ApiError(HTTPException):
    """An HTTP error with a stable machine-readable code, reported by the plugin API."""

    def __init__(self, status_code, code, detail, headers=None):
        super().__init__(status_code, detail, headers)
        self.code = code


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


def same_filesystem(first, second):
    return os.stat(first).st_dev == os.stat(second).st_dev


def hardlink_tree(source, destination):
    mode = source.lstat().st_mode
    if stat.S_ISREG(mode):
        os.link(source, destination, follow_symlinks=False)
    elif stat.S_ISDIR(mode):
        destination.mkdir()
        for child in source.iterdir():
            hardlink_tree(child, destination / child.name)
    else:
        raise ApiError(400, "unsupported_media", "Hardlink shares require regular files and directories")


def filesystem_error(exc):
    """Translate an OSError from a share operation into an actionable API error."""
    log.error("Filesystem operation failed: %s", exc)
    code = exc.errno
    if code in (errno.EPERM, errno.EACCES):
        return ApiError(500, "filesystem_error",
                        "The sharing service lacks filesystem permission for this media. Check PUID/PGID, "
                        "file ownership, and the host's fs.protected_hardlinks policy")
    if code == errno.EROFS:
        return ApiError(500, "filesystem_error", "The media filesystem is mounted read-only for the sharing service")
    if code in (errno.ENOSPC, errno.EDQUOT):
        return ApiError(500, "filesystem_error", "The media filesystem is full or over quota")
    if code == errno.EMLINK:
        return ApiError(500, "filesystem_error", "A media file has reached the filesystem's hardlink limit")
    if code in (errno.ENOENT, errno.ENOTDIR):
        return ApiError(409, "conflict", "The media changed during the operation. Try again")
    name = errno.errorcode.get(code, "unknown") if code is not None else "unknown"
    return ApiError(500, "filesystem_error", f"The sharing service hit a filesystem error ({name}). Check its logs")


def normalize_id(value):
    """Return a Jellyfin GUID as 32 lowercase hex digits, or None."""
    if isinstance(value, str) and ITEM_ID.fullmatch(value):
        return value.replace("-", "").lower()
    return None


class Library(NamedTuple):
    name: str
    kind: str
    locations: tuple
    id: str


class Directory:
    """Sharing configuration derived from Jellyfin users, libraries, and access policies."""

    def __init__(self, users, owned, targets):
        self.users = users      # every Jellyfin user: id -> name
        self.owned = owned      # participating user id -> personal libraries
        self.targets = targets  # (participating user id, kind) -> library that receives shares

    @property
    def participants(self):
        return sorted(self.owned, key=lambda user_id: self.users[user_id].casefold())

    def name(self, user_id):
        return self.users.get(user_id, user_id)

    def roots(self, user_id, kind=None):
        return [location for library in self.owned.get(user_id, ()) if kind in (None, library.kind)
                for location in library.locations]

    def all_roots(self):
        return {root for user_id in self.owned for root in self.roots(user_id)}

    def find(self, value):
        """Resolve a user by Jellyfin ID or, for older clients, by name."""
        user_id = normalize_id(value)
        if user_id in self.users:
            return user_id
        matches = [user_id for user_id, name in self.users.items() if name.casefold() == str(value).casefold()]
        return matches[0] if len(matches) == 1 else None

    def signature(self):
        return (sorted(self.users.items()),
                sorted((user_id, [(lib.name, lib.kind, [str(p) for p in lib.locations]) for lib in libraries])
                       for user_id, libraries in self.owned.items()),
                sorted((user_id, kind, library.name) for (user_id, kind), library in self.targets.items()))


def build_directory(users, folders, target_names, notes):
    """Derive personal libraries from Jellyfin. Problems are appended to notes as (level, message)."""
    def note(level, message, *args):
        notes.append((level, message % args))

    names, access = {}, {}
    for user in users:
        user_id, name = normalize_id(user.get("Id")), user.get("Name")
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if not user_id or not isinstance(name, str):
            continue
        names[user_id] = name
        if policy.get("IsDisabled"):
            continue
        if policy.get("EnableAllFolders"):
            note(logging.INFO, "%s can access all libraries, so they neither share nor receive shares", name)
            continue
        access[user_id] = {normalize_id(folder) for folder in policy.get("EnabledFolders") or []}

    libraries = {}
    for folder in folders:
        kind = COLLECTION_KINDS.get(str(folder.get("CollectionType") or "").lower())
        name, folder_id = folder.get("Name"), normalize_id(folder.get("ItemId"))
        if kind is None or not isinstance(name, str) or not folder_id:
            continue
        holders = sorted(user_id for user_id, folders_allowed in access.items() if folder_id in folders_allowed)
        if len(holders) != 1:
            who = ", ".join(names[user_id] for user_id in holders) or "no user"
            note(logging.INFO, 'Library "%s" is accessible to %s, so it is not a personal library and is not used '
                               "for sharing", name, who)
            continue
        locations = []
        for raw in folder.get("Locations") or []:
            path = Path(raw) if isinstance(raw, str) else None
            try:
                usable = path is not None and path.is_absolute() and path.is_dir() and path.resolve() == path
            except OSError:
                usable = False
            if not usable:
                note(logging.ERROR, 'Library "%s" folder %s is not available in this container at the same path. '
                                    "Mount it exactly as it is mounted in Jellyfin", name, raw)
                continue
            locations.append(path)
        if locations:
            libraries.setdefault(holders[0], []).append(
                Library(name, kind, tuple(dict.fromkeys(locations)), folder_id))

    # Folders of different users must not overlap, or ownership of an entry would be ambiguous.
    placed = [(user_id, location) for user_id, owned in libraries.items()
              for library in owned for location in library.locations]
    conflicts = set()
    for index, (first_user, first) in enumerate(placed):
        for second_user, second in placed[index + 1:]:
            if first == second and first_user == second_user:
                continue
            if first.is_relative_to(second) or second.is_relative_to(first):
                conflicts.update((first, second))
    if conflicts:
        note(logging.ERROR, "These library folders overlap and are not used for sharing: %s. "
                            "Give each personal library its own folder", ", ".join(sorted(map(str, conflicts))))

    owned = {}
    for user_id, user_libraries in libraries.items():
        kept = []
        for library in user_libraries:
            locations = tuple(location for location in library.locations if location not in conflicts)
            if locations:
                kept.append(library._replace(locations=locations))
        if kept:
            owned[user_id] = tuple(sorted(kept, key=lambda library: library.name.casefold()))

    wanted = {name.strip().casefold() for name in target_names if name.strip()}
    targets = {}
    for user_id, user_libraries in owned.items():
        for kind in ("movies", "tv"):
            candidates = [library for library in user_libraries if library.kind == kind]
            chosen = [library for library in candidates if library.name.casefold() in wanted]
            pool = chosen or candidates
            if not pool:
                continue
            if len(pool) > 1:
                note(logging.WARNING, '%s has several %s libraries (%s). Shares to them go to "%s". %s',
                     names[user_id], KIND_LABELS[kind], ", ".join(library.name for library in pool), pool[0].name,
                     "List only one of them in TARGET_LIBRARIES" if chosen else
                     "Set TARGET_LIBRARIES to choose another")
            targets[(user_id, kind)] = pool[0]
    personal = {library.name.casefold() for libraries_ in owned.values() for library in libraries_}
    for name in sorted(wanted - personal):
        note(logging.WARNING, 'TARGET_LIBRARIES names "%s", which is not a personal movie or series library', name)
    return Directory(names, owned, targets)


class LibraryEvents(FileSystemEventHandler):
    def __init__(self, service):
        self.service = service

    def on_any_event(self, event):
        if event.event_type in ("deleted", "moved"):
            self.service.schedule_cleanup()


class ShareService:
    def __init__(self):
        self.mode = os.getenv("LINK_MODE", "auto") or "auto"
        if self.mode not in ("auto", "hardlink", "symlink"):
            raise RuntimeError("LINK_MODE must be auto, hardlink, or symlink")
        self.api_key = required("JELLYFIN_API_KEY")
        url = httpx.URL(required("JELLYFIN_URL"))
        if url.scheme not in ("http", "https") or not url.host or url.query or url.fragment:
            raise RuntimeError("JELLYFIN_URL must be an HTTP(S) base URL")
        self.url = str(url).rstrip("/")
        self.target_names = os.getenv("TARGET_LIBRARIES", "").split(",")
        self.plugin_token = os.getenv("PLUGIN_TOKEN") or None
        if self.plugin_token is not None and (len(self.plugin_token) < PLUGIN_TOKEN_MIN
                                              or not TOKEN.fullmatch(self.plugin_token)):
            raise RuntimeError(f"PLUGIN_TOKEN must be {PLUGIN_TOKEN_MIN} to 512 characters from A-Z, a-z, 0-9, "
                               "and ._~+/=-, for example the output of openssl rand -hex 32")
        if os.getenv("USER_CONFIG"):
            log.warning("USER_CONFIG is no longer used. Users and libraries are read from Jellyfin; remove it")
        self.directory = None
        self.directory_key = None
        self.state_file = Path(os.getenv("STATE_FILE", "/data/shares.json")).absolute()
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
        # Set by the plugin when Jellyfin users or libraries change; read by the notification worker.
        self.refresh_requested = threading.Event()
        self.http = httpx.Client(timeout=10, trust_env=False)
        self.observer = None
        self.retries = {}
        self.allow_mass_cleanup = os.getenv("ALLOW_MASS_CLEANUP") == "1"
        self.worker = threading.Thread(target=self.notify, name="library-notifications", daemon=True)

    def load_state(self):
        if not self.state_file.exists():
            return {"version": 2, "shares": [], "updates": {}}
        try:
            state = json.loads(self.state_file.read_text())
            if (state["version"] not in (1, 2) or not isinstance(state["shares"], list)
                    or not isinstance(state["updates"], dict)):
                raise ValueError("unsupported state format")
            for share in state["shares"]:
                source, target = Path(share["source"]), Path(share["target"])
                original = Path(share.get("original", share["source"]))
                if (not source.is_absolute() or not target.is_absolute() or ".." in source.parts
                        or ".." in target.parts or source.name != share["name"] or target.name != share["name"]
                        or not original.is_relative_to(source) or ".." in original.parts
                        or share["kind"] not in ("movies", "tv")
                        or not isinstance(share["owner"], str) or not isinstance(share["recipient"], str)
                        or share["mode"] not in ("symlink", "hardlink")
                        or share["phase"] not in ("creating", "active", "removing")
                        or not isinstance(share["snapshot"], dict)):
                    raise ValueError("invalid share")
            return state
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise RuntimeError(f"Cannot load share state: {exc}") from exc

    def migrate_state(self, directory):
        """Convert version 1 state, which named users, to Jellyfin user IDs. Callers hold the lock."""
        if self.state["version"] == 2:
            return
        registered = self.state.get("users", {})
        for share in self.state["shares"]:
            for field in ("owner", "recipient"):
                value = share[field]
                user_id = registered.get(value) or directory.find(value)
                if user_id:
                    share[field] = user_id
                else:
                    log.error("Cannot match the user %s of the share %s to a Jellyfin account", value, share["target"])
        self.state.pop("users", None)
        self.state["version"] = 2
        self.save()
        log.info("Migrated the share state to Jellyfin user IDs")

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

    @staticmethod
    def paths(share):
        return Path(share["source"]), Path(share["target"])

    def admin_list(self, path):
        response = self.jellyfin("GET", path, self.api_key)
        if response.status_code in (401, 403):
            raise ValueError(f"Jellyfin rejected the API key (HTTP {response.status_code}). Check JELLYFIN_API_KEY")
        if not response.is_success:
            raise ValueError(f"Jellyfin answered {path} with HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ValueError(f"Jellyfin returned invalid JSON for {path}") from exc
        if not isinstance(data, list) or not all(isinstance(element, dict) for element in data):
            raise ValueError(f"Jellyfin returned an unexpected response for {path}")
        return data

    def refresh(self):
        """Reload users and libraries from Jellyfin. Returns whether a configuration is available."""
        try:
            users = self.admin_list("/Users")
            folders = self.admin_list("/Library/VirtualFolders")
        except (HTTPException, ValueError) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else exc
            log.error("Cannot read users and libraries from Jellyfin at %s: %s", self.url, detail)
            return self.directory is not None
        notes = []
        directory = build_directory(users, folders, self.target_names, notes)
        state_dir = self.state_file.parent.resolve()
        if any(state_dir.is_relative_to(root) for root in directory.all_roots()):
            log.error("STATE_FILE %s is inside a media library. Store it outside the libraries", self.state_file)
            return self.directory is not None
        key = (directory.signature(), tuple(notes))
        if key != self.directory_key:
            self.directory_key = key
            for level, message in notes:
                log.log(level, message)
            self.log_directory(directory)
        with self.lock:
            previous = self.directory
            self.directory = directory
            self.migrate_state(directory)
        if (previous is None or previous.all_roots() != directory.all_roots()) and self.uses_symlinks():
            self.restart_observer()
        return True

    @staticmethod
    def log_directory(directory):
        if not directory.owned:
            log.warning("No user has a personal movie or series library, so nothing can be shared. A library is "
                        "personal when exactly one user without access to all libraries can access it")
            return
        for user_id in directory.participants:
            parts = []
            for library in directory.owned[user_id]:
                receives = directory.targets.get((user_id, library.kind)) == library
                parts.append(f'"{library.name}" ({KIND_LABELS[library.kind]}'
                             f'{", receives shares" if receives else ""}): '
                             + ", ".join(map(str, library.locations)))
            log.info("Sharing user %s: %s", directory.name(user_id), "; ".join(parts))

    def ready(self):
        directory = self.directory
        if directory is None:
            raise ApiError(503, "not_ready",
                           "Sharing is not ready: users and libraries could not be read from Jellyfin yet. "
                           "Check the sharing service logs")
        return directory

    def queue_update(self, path, update_type, refresh_library=None):
        self.state["updates"][str(path)] = [update_type, uuid4().hex, refresh_library]
        self.save()
        self.wake.set()

    def jellyfin(self, method, path, token, **kwargs):
        try:
            headers = {"Authorization": f'MediaBrowser Token="{token}"'}
            return self.http.request(method, self.url + path, headers=headers, **kwargs)
        except httpx.RequestError as exc:
            raise ApiError(502, "jellyfin_unavailable", "Cannot reach Jellyfin") from exc

    def notify(self):
        next_sweep = time.monotonic() + SWEEP_INTERVAL
        next_refresh = time.monotonic() + REFRESH_INTERVAL
        while not self.stop.is_set():
            self.wake.wait(15)
            self.wake.clear()
            # Until the first configuration loads, retry on every pass. Refresh requests that arrive
            # during a refresh trigger exactly one more.
            if self.directory is None or self.refresh_requested.is_set() or time.monotonic() >= next_refresh:
                self.refresh_requested.clear()
                next_refresh = time.monotonic() + REFRESH_INTERVAL
                self.refresh()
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
                    if len(update) > 2 and update[2]:
                        # Refreshing only the skipped library does not make Jellyfin re-read it; a library
                        # scan does. The scan is incremental, and only the first share into an empty folder
                        # requests it.
                        response = self.jellyfin("POST", "/Library/Refresh", self.api_key)
                        response.raise_for_status()
                        log.info("Requested a Jellyfin library scan: %s was empty before this share", path)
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

    def user(self, authorization, directory):
        scheme, _, token = (authorization or "").partition(" ")
        # The token is embedded in Jellyfin's quoted Authorization header, so it must be plain.
        if scheme.lower() != "bearer" or not TOKEN.fullmatch(token):
            raise ApiError(401, "unauthorized",
                           "A Jellyfin session token is required", headers={"WWW-Authenticate": "Bearer"})
        if hmac.compare_digest(token.encode(), self.api_key.encode()):
            raise ApiError(401, "unauthorized", "A Jellyfin user session is required")
        response = self.jellyfin("GET", "/Users/Me", token)
        if response.status_code in (401, 403, 404):
            raise ApiError(401, "unauthorized", "Invalid Jellyfin session")
        user_id = normalize_id(self.response_object(response).get("Id"))
        if user_id is None:
            raise ApiError(502, "jellyfin_unavailable", "Jellyfin returned an invalid user")
        self.check_participant(user_id, directory)
        return user_id, token

    @staticmethod
    def check_participant(user_id, directory):
        if user_id not in directory.owned:
            raise ApiError(403, "not_participant",
                           "You have no personal movie or series library, so you cannot share. A library "
                           "is personal when only you can access it")

    def check_plugin_token(self, authorization):
        if self.plugin_token is None:
            raise ApiError(503, "plugin_api_disabled",
                           "The plugin API is disabled. Set PLUGIN_TOKEN on the sharing service")
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), self.plugin_token.encode()):
            raise ApiError(401, "unauthorized", "Invalid plugin token", headers={"WWW-Authenticate": "Bearer"})

    def request_refresh(self):
        """Re-read users and libraries soon, in the background. Concurrent requests coalesce."""
        self.refresh_requested.set()
        self.wake.set()

    def plugin_user(self, user_header, directory):
        """The user the plugin authenticated. Items are then looked up with the API key as this user."""
        user_id = normalize_id(user_header)
        if user_id is None:
            raise ApiError(400, "invalid_request", "X-Jellyfin-User-Id must be a Jellyfin user ID")
        self.check_participant(user_id, directory)
        return user_id, self.api_key

    def recipients(self, owner, kind, source, directory):
        """Users who can receive the entry, then those it is still shared with, and whether it is shared."""
        with self.lock:
            self.check_original(source)
            # An interrupted removal still shows as shared so the owner can retry Unshare.
            shared = {s["recipient"] for s in self.state["shares"]
                      if s["source"] == str(source) and s["phase"] in ("active", "removing")}
        candidates = [user_id for user_id in directory.participants
                      if user_id != owner and (user_id, kind) in directory.targets]
        candidates += sorted(shared - set(candidates), key=lambda user_id: directory.name(user_id).casefold())
        return [{"id": user_id, "name": directory.name(user_id), "shared": user_id in shared}
                for user_id in candidates]

    def change(self, user, item_id, recipient, share, directory, missing_ok=False):
        """Share or unshare an item with a recipient. Returns the owner entry, as owner_entry() does."""
        owner = user[0]
        try:
            # Jellyfin lookups and folder checks do not touch share state, so they run outside the lock.
            found = self.owner_entry(user, item_id, directory, for_share=share)
            kind, source, original, _ = found
            with self.lock:
                self.check_original(source)
                if share:
                    self.create(owner, recipient, kind, source, original, directory)
                    return found
                for record in list(self.state["shares"]):
                    if (record["owner"], record["source"], record["recipient"]) == (owner, str(source), recipient):
                        if record["phase"] == "creating":
                            self.recover_share(record)
                        if any(s is record for s in self.state["shares"]):
                            self.remove(record)
                        return found
                if not missing_ok:
                    raise ApiError(404, "not_shared", f"This item is not shared with {directory.name(recipient)}")
                return found
        except OSError as exc:
            raise filesystem_error(exc) from exc

    @staticmethod
    def response_object(response):
        if not response.is_success:
            raise ApiError(502, "jellyfin_unavailable", "Jellyfin could not complete the request")
        try:
            data = response.json()
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        raise ApiError(502, "jellyfin_unavailable", "Jellyfin returned an invalid response")

    def item(self, user_id, item_id, token):
        if not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id):
            raise ApiError(400, "invalid_request", "Invalid Jellyfin item ID")
        response = self.jellyfin("GET", f"/Items/{item_id}", token, params={"userId": user_id, "Fields": "Path"})
        if response.status_code in (401, 403, 404):
            raise ApiError(404, "item_unavailable", "Item is unavailable to this Jellyfin user")
        return self.response_object(response)

    def owner_entry(self, user, item_id, directory, for_share=False):
        user_id, token = user
        item = self.item(user_id, item_id, token)
        if item.get("Type") in ("Season", "Episode") and item.get("SeriesId"):
            item_id = item["SeriesId"]
            item = self.item(user_id, item_id, token)
            if item.get("Type") != "Series":
                raise ApiError(400, "unsupported_item", "The parent item is not a TV series")
        kind = {"Movie": "movies", "Series": "tv"}.get(item.get("Type"))
        if kind is None:
            raise ApiError(400, "unsupported_item", "Only movies and TV series can be shared")
        raw = item.get("Path")
        path = Path(raw) if isinstance(raw, str) else None
        base = path and next((root for root in directory.roots(user_id, kind)
                              if path != root and path.is_relative_to(root)), None)
        if base is None or ".." in path.parts:
            raise ApiError(403, "not_owner", "The item is outside your personal libraries")
        relative = path.relative_to(base).parts
        source = entry(base, relative[0])
        if path.resolve() != path or source.is_symlink():
            raise ApiError(403, "not_owner", "Only original entries in your personal library can be shared")
        if for_share:
            # The top-level entry is shared as a whole, so it must belong to this item alone.
            self.check_dedicated_entry(user_id, token, item, kind, relative, source)
        return kind, source, path, normalize_id(item_id)

    def check_original(self, source):
        """Reject entries that are themselves shares received from another user. Callers hold the lock."""
        if any(share["target"] == str(source) for share in self.state["shares"]):
            raise ApiError(403, "not_owner", "Only the original owner can share this item")

    def check_dedicated_entry(self, user_id, token, item, kind, relative, source):
        if kind == "tv":
            if len(relative) != 1:
                raise ApiError(400, "layout_not_shareable",
                               "A series must be in its own folder directly inside your TV library")
            return
        if len(relative) == 1:
            return
        if len(relative) != 2:
            raise ApiError(400, "layout_not_shareable",
                           "A movie must be a file or its own folder directly inside your movies library")
        # Jellyfin represents a folder holding several movies as a Folder item that parents them.
        parent_id = item.get("ParentId")
        if not isinstance(parent_id, str) or not ITEM_ID.fullmatch(parent_id):
            raise ApiError(400, "layout_not_shareable", "Cannot verify that the movie folder holds only this movie")
        parent_path = self.item(user_id, parent_id, token).get("Path")
        if isinstance(parent_path, str) and Path(parent_path) == source:
            raise ApiError(400, "layout_not_shareable",
                           "This folder holds several movies. Give each movie its own folder before sharing")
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
                    raise ApiError(400, "layout_not_shareable",
                                   "This folder contains other videos in subfolders. "
                                   "Give each movie its own folder before sharing")
        except OSError as exc:
            raise ApiError(500, "filesystem_error", "Cannot inspect the movie folder") from exc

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
                raise ApiError(409, "conflict", "The recipient library path is unavailable or has changed")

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

    def create(self, owner, recipient, kind, source, original, directory):
        target_library = directory.targets.get((recipient, kind))
        if target_library is None:
            raise ApiError(400, "no_target_library",
                           f"{directory.name(recipient)} has no personal {KIND_LABELS[kind]} library "
                           "to receive this share")
        target_root = target_library.locations[0]
        target = entry(target_root, source.name)
        self.check_target_root(target)
        for share in list(self.state["shares"]):
            if share["target"] == str(target) and share["phase"] != "active":
                self.recover_share(share)
        for share in self.state["shares"]:
            if share["target"] == str(target):
                if share["source"] == str(source) and share["owner"] == owner and share["phase"] == "active":
                    if snapshot(target) == share["snapshot"]:
                        return
                raise ApiError(409, "conflict", "This destination is already tracked")
        if not original.exists():
            raise ApiError(404, "original_missing", "The original media is missing")
        if identity(target) is not None:
            raise ApiError(409, "conflict", "An entry with this name already exists in the recipient library")
        mode = self.mode
        if mode != "symlink" and not same_filesystem(source, target_root):
            if mode == "hardlink":
                raise ApiError(400, "unsupported_media",
                               "Hardlinks cannot span partitions or separate Docker bind mounts (EXDEV)")
            mode = "symlink"
        elif mode == "auto":
            mode = "hardlink"
        share = dict(owner=owner, recipient=recipient, kind=kind, name=source.name,
                     source=str(source), original=str(original), target=str(target), mode=mode,
                     phase="creating", snapshot={}, stage=".jellyfin-share-" + uuid4().hex)
        stage = self.stage_path(share)
        # Jellyfin skips library folders that were empty at its last scan and then ignores path updates
        # inside them, so the first share into an empty folder also requests a library scan.
        was_empty = not any(not child.name.startswith(".") for child in target_root.iterdir())
        with suppress(FileExistsError), open(target_root / MARKER, "x") as marker:
            marker.write(MARKER_TEXT)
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
            if share["mode"] == "hardlink":
                try:
                    hardlink_tree(source, staged)
                except OSError as exc:
                    if self.mode != "auto" or exc.errno not in HARDLINK_FALLBACK:
                        raise
                    log.warning("Cannot hardlink %s (%s); sharing it as a symlink instead", source, exc.strerror)
                    if staged.is_dir() and not staged.is_symlink():
                        shutil.rmtree(staged)
                    else:
                        staged.unlink(missing_ok=True)
                    share["mode"] = "symlink"
            if share["mode"] == "symlink":
                if any(info is None or info[2] not in (stat.S_IFDIR, stat.S_IFREG)
                       for info in snapshot(source).values()):
                    raise ApiError(400, "unsupported_media", "Symlink shares require regular files and directories")
                os.symlink(source, staged, target_is_directory=source.is_dir())
            share["snapshot"] = snapshot(staged)
            self.save()
            self.publish(share, staged, target)
        except (OSError, HTTPException) as exc:
            if stage_created:
                shutil.rmtree(stage)
            self.state["shares"].remove(share)
            self.save()
            if isinstance(exc, OSError) and exc.errno == errno.EXDEV:
                raise ApiError(400, "unsupported_media",
                               "Hardlinks cannot span partitions or separate Docker bind mounts (EXDEV)") from exc
            if isinstance(exc, FileExistsError):
                raise ApiError(409, "conflict",
                               "An entry with this name already exists in the recipient library") from exc
            raise
        stage.rmdir()
        share["phase"] = "active"
        self.queue_update(target, "Created", target_library.id if was_empty else None)
        if share["mode"] == "symlink" and self.observer is None:
            # The first symlink share starts watching for deleted originals.
            self.restart_observer()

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
            raise ApiError(409, "conflict",
                           f"The shared destination was modified ({names}). Restore or move these entries "
                           "before unsharing. If Jellyfin wrote them, mount the media read-only for Jellyfin")
        share["phase"] = "removing"
        self.save()
        if current["."] is not None:
            # Every path is checked against the recorded entry before deletion.
            for relative in sorted(current, key=lambda value: len(Path(value).parts), reverse=True):
                path = target / relative
                if identity(path) != expected[relative]:
                    raise ApiError(409, "conflict", "The shared destination changed during removal")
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
                source, _ = self.paths(share)
                root = source.parent
                tracked[root] = tracked.get(root, 0) + 1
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
        self.refresh()
        if self.uses_symlinks():
            self.schedule_cleanup()
        self.worker.start()
        self.wake.set()

    def uses_symlinks(self):
        return self.mode == "symlink" or any(s["mode"] == "symlink" for s in self.state["shares"])

    def restart_observer(self):
        previous, self.observer = self.observer, None
        if previous and previous.is_alive():
            previous.stop()
            previous.join()
        if not self.stop.is_set():
            self.start_observer()

    def start_observer(self):
        if self.directory is None:
            return
        observer = Observer()
        handler = LibraryEvents(self)
        try:
            for root in sorted(self.directory.all_roots()):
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


# Codes for errors raised without one, such as unknown routes.
DEFAULT_CODES = {400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
                 405: "method_not_allowed", 409: "conflict", 502: "jellyfin_unavailable", 503: "not_ready"}


def plugin_error(status_code, code, message, headers=None):
    return JSONResponse({"code": code, "message": message}, status_code=status_code, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def report_http_error(request: Request, exc: StarletteHTTPException):
    if not request.url.path.startswith(PLUGIN_PREFIX + "/"):
        return await http_exception_handler(request, exc)
    code = getattr(exc, "code", None) or DEFAULT_CODES.get(exc.status_code, "error")
    message = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
    return plugin_error(exc.status_code, code, message, exc.headers)


@app.exception_handler(RequestValidationError)
async def report_invalid_request(request: Request, exc: RequestValidationError):
    if not request.url.path.startswith(PLUGIN_PREFIX + "/"):
        return await request_validation_exception_handler(request, exc)
    return plugin_error(400, "invalid_request", "The request is malformed")


@app.exception_handler(Exception)
async def report_internal_error(request: Request, exc: Exception):
    # Logged and re-raised by Starlette's error middleware; this only shapes the plugin's response.
    if request.url.path.startswith(PLUGIN_PREFIX + "/"):
        return plugin_error(500, "internal_error", "The sharing service hit an unexpected error. Check its logs")
    return PlainTextResponse("Internal Server Error", status_code=500)


@app.middleware("http")
async def protect_session_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith((PREFIX + "/api/", PLUGIN_PREFIX + "/")):
        response.headers["Cache-Control"] = "no-store"
    return response


class ShareChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str
    action: Literal["share", "unshare"]


@app.get("/health")
def health():
    return {"status": "ok"}


# --- Web client API: Jellyfin session tokens, reached through the reverse proxy -------------------

@app.get(PREFIX + "/client.js")
def client():
    return FileResponse(Path(__file__).parent / "static" / "client.js",
                        media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get(PREFIX + "/api/items/{item_id}")
def share_status(item_id: str, authorization: str | None = Header(default=None)):
    service = app.state.service
    directory = service.ready()
    user = service.user(authorization, directory)
    kind, source, _, _ = service.owner_entry(user, item_id, directory)
    return {"recipients": service.recipients(user[0], kind, source, directory)}


@app.post(PREFIX + "/api/items/{item_id}")
def change_share(item_id: str, change: ShareChange, authorization: str | None = Header(default=None)):
    service = app.state.service
    directory = service.ready()
    user = service.user(authorization, directory)
    recipient = directory.find(change.recipient)
    if recipient is None or recipient == user[0]:
        raise ApiError(400, "invalid_recipient", "Choose another Jellyfin user")
    service.change(user, item_id, recipient, change.action == "share", directory)
    return {"shared": change.action == "share"}


# --- Plugin API (docs/plugin-api.md): shared token, user verified by the plugin ------------------

def plugin_context(authorization, user_header):
    service = app.state.service
    service.check_plugin_token(authorization)
    directory = service.ready()
    return service, directory, service.plugin_user(user_header, directory)


def item_state(service, user, found, directory):
    kind, source, _, item_id = found
    return {"itemId": item_id, "kind": KIND_LABELS[kind],
            "recipients": service.recipients(user[0], kind, source, directory)}


def plugin_recipient(value, owner, directory, share):
    recipient = normalize_id(value)
    if recipient is None:
        raise ApiError(400, "invalid_request", "The recipient must be a Jellyfin user ID")
    if recipient == owner or (share and recipient not in directory.users):
        raise ApiError(400, "invalid_recipient", "Choose another Jellyfin user")
    return recipient


@app.get(PLUGIN_PREFIX + "/status")
def plugin_status(authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    return {"apiVersion": PLUGIN_API_VERSION, "ready": service.directory is not None}


@app.post(PLUGIN_PREFIX + "/refresh", status_code=202)
def plugin_refresh(authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    service.request_refresh()
    return {"accepted": True}


@app.get(PLUGIN_PREFIX + "/items/{item_id}")
def plugin_item(item_id: str, authorization: str | None = Header(default=None),
                x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user = plugin_context(authorization, x_jellyfin_user_id)
    return item_state(service, user, service.owner_entry(user, item_id, directory), directory)


@app.put(PLUGIN_PREFIX + "/items/{item_id}/shares/{recipient_id}")
def plugin_share(item_id: str, recipient_id: str, authorization: str | None = Header(default=None),
                 x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user = plugin_context(authorization, x_jellyfin_user_id)
    recipient = plugin_recipient(recipient_id, user[0], directory, share=True)
    return item_state(service, user, service.change(user, item_id, recipient, True, directory), directory)


@app.delete(PLUGIN_PREFIX + "/items/{item_id}/shares/{recipient_id}")
def plugin_unshare(item_id: str, recipient_id: str, authorization: str | None = Header(default=None),
                   x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user = plugin_context(authorization, x_jellyfin_user_id)
    recipient = plugin_recipient(recipient_id, user[0], directory, share=False)
    found = service.change(user, item_id, recipient, False, directory, missing_ok=True)
    return item_state(service, user, found, directory)
