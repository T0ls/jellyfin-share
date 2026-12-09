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
from fastapi import FastAPI, Header, HTTPException, Query, Request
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
# Plugin API (docs/plugin-api.md), reached only by the Jellyfin plugin on the internal network.
PLUGIN_PREFIX = "/plugin/v1"
PLUGIN_API_VERSION = 1
PLUGIN_TOKEN_MIN = 32
# Hidden file kept in folders that receive shares. Jellyfin skips library folders that look empty, which
# would leave unshared items listed after the last one is removed. The plugin uses its name and location to
# recognize symlink shares (docs/plugin-api.md, "Filesystem conventions"): keep them stable.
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


class LibraryInfo(NamedTuple):
    library: Library
    holders: tuple  # enabled users who can open the library, users with access to all libraries first
    owners: tuple


class Loan(NamedTuple):
    """A library lent to a user, and the user's library that borrows from it land in."""
    info: LibraryInfo
    target: Library


class Directory:
    """Sharing configuration derived from Jellyfin users, libraries, and access, and the library settings."""

    def __init__(self, users, enabled, owned, visible, receiving, report, libraries=None, lending=None):
        self.users = users          # every Jellyfin user: id -> name
        self.enabled = enabled      # enabled user ids, sorted by name
        self.owned = owned          # user id -> libraries the user owns, so shares from
        self.visible = visible      # enabled user id -> folders of the usable libraries the user can open
        self.receiving = receiving  # (user id, kind) -> [(users who can open it, library, senders or None)]
        self.report = report        # libraries as GET /plugin/v1/libraries lists them
        self.libraries = libraries or {}  # library id -> LibraryInfo, usable libraries only
        self.lending = lending or {}      # user id -> [Loan], libraries the user may borrow from, by name
        self.regular = {}                 # library id -> users who can open it, without all-libraries users

    def loan(self, user_id, library_id):
        return next((loan for loan in self.lending.get(user_id, ()) if loan.info.library.id == library_id), None)

    def library_at(self, path):
        """The usable library with a folder that contains the path (not the folder itself), or None."""
        for info in self.libraries.values():
            if any(path != root and path.is_relative_to(root) for root in info.library.locations):
                return info
        return None

    def borrow_target(self, user_id, kind, lenders, audience=None):
        """The library that receives the user's borrows of this kind from a library owned by lenders, or None.

        With an audience (a set of user IDs), only libraries whose users, other than those with access to all
        libraries, all belong to it: a borrow must not reach users the library is not lent to. Libraries that
        accept shares from one of the lenders come first, then any library that receives from someone. Then the
        one the fewest users can open, then by name, as for shares.
        """
        options = [(senders is None or bool(senders & set(lenders)), count, library)
                   for count, library, senders in self.receiving.get((user_id, kind), ())
                   if (senders is None or senders)
                   and (audience is None or self.regular.get(library.id, frozenset()) <= audience)]
        preferred = [option for option in options if option[0]] or options
        return min(((count, library) for _, count, library in preferred),
                   key=lambda option: (option[0], option[1].name.casefold(), option[1].id),
                   default=(None, None))[1]

    @property
    def participants(self):
        return sorted(self.owned, key=self.sort_key)

    @property
    def receivers(self):
        return sorted({user_id for user_id, _ in self.receiving}, key=self.sort_key)

    def target(self, user_id, kind, sender):
        """The library that receives the sender's shares of this kind for the user, or None.

        Among the receiving libraries that accept the sender: the one the fewest users can open, then by name.
        """
        options = [(count, library) for count, library, senders in self.receiving.get((user_id, kind), ())
                   if senders is None or sender in senders]
        return min(options, key=lambda option: (option[0], option[1].name.casefold(), option[1].id),
                   default=(None, None))[1]

    def sort_key(self, user_id):
        return self.users[user_id].casefold(), user_id

    def name(self, user_id):
        return self.users.get(user_id, user_id)

    def roots(self, user_id, kind=None):
        return [location for library in self.owned.get(user_id, ()) if kind in (None, library.kind)
                for location in library.locations]

    def all_roots(self):
        return {root for roots in self.visible.values() for root in roots}

    def can_access(self, user_id, root):
        return root in self.visible.get(user_id, ())

    def find(self, value):
        """Resolve a user by Jellyfin ID or, for state written by version 1, by name."""
        user_id = normalize_id(value)
        if user_id in self.users:
            return user_id
        matches = [user_id for user_id, name in self.users.items() if name.casefold() == str(value).casefold()]
        return matches[0] if len(matches) == 1 else None

    def signature(self):
        return json.dumps([sorted(self.users.items()), self.report], sort_keys=True)


DEFAULT_SETTING = {"mode": "auto", "receive": True}
SETTING_KEYS = {"mode", "userId", "receive", "receiveFrom", "lend", "lendTo"}
LIBRARY_MODES = ("auto", "user", "everyone", "none")


def check_setting(value):
    """A library setting in canonical form, or None if it is malformed."""
    if not isinstance(value, dict) or not set(value) <= SETTING_KEYS:
        return None
    mode, receive = value.get("mode"), value.get("receive", True)
    user_id = normalize_id(value["userId"]) if isinstance(value.get("userId"), str) else None
    if mode not in LIBRARY_MODES or not isinstance(receive, bool) or ("userId" in value) != (mode == "user"):
        return None
    if mode == "user" and user_id is None:
        return None
    setting = {"mode": mode, **({"userId": user_id} if mode == "user" else {}), "receive": receive}
    if "receiveFrom" in value:
        senders = value["receiveFrom"]
        if not receive or not isinstance(senders, list) or not all(isinstance(item, str) for item in senders):
            return None
        ids = [normalize_id(item) for item in senders]
        if None in ids:
            return None
        setting["receiveFrom"] = sorted(set(ids))
    # Lending is off by default, so "lend" is stored only when true. State written before 2.3.0 stays canonical.
    lend = value.get("lend", False)
    if not isinstance(lend, bool):
        return None
    if lend:
        setting["lend"] = True
    if "lendTo" in value:
        borrowers = value["lendTo"]
        if not lend or not isinstance(borrowers, list) or not all(isinstance(item, str) for item in borrowers):
            return None
        ids = [normalize_id(item) for item in borrowers]
        if None in ids:
            return None
        setting["lendTo"] = sorted(set(ids))
    return setting


def nested(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def build_directory(users, folders, settings):
    """Derive owners and receiving libraries from Jellyfin and the library settings (see docs/plugin-api.md)."""
    names, access, everything = {}, {}, set()
    for user in users:
        user_id, name = normalize_id(user.get("Id")), user.get("Name")
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if not user_id or not isinstance(name, str):
            continue
        names[user_id] = name
        if policy.get("IsDisabled"):
            continue
        if policy.get("EnableAllFolders"):
            everything.add(user_id)
            access[user_id] = None
        else:
            access[user_id] = {normalize_id(folder) for folder in policy.get("EnabledFolders") or []}

    def person(user_id):
        return {"id": user_id, "name": names[user_id]}

    entries = []
    for folder in folders:
        kind = COLLECTION_KINDS.get(str(folder.get("CollectionType") or "").lower())
        name, folder_id = folder.get("Name"), normalize_id(folder.get("ItemId"))
        if kind is None or not isinstance(name, str) or not folder_id:
            continue
        raw_locations = [raw for raw in folder.get("Locations") or [] if isinstance(raw, str)]
        usable, problems = [], []
        for raw in raw_locations:
            path = Path(raw)
            try:
                ok = path.is_absolute() and path.is_dir() and path.resolve() == path
            except OSError:
                ok = False
            if ok:
                usable.append(path)
            else:
                problems.append({"code": "folder_unavailable",
                                 "message": f"The folder {raw} is not available in the sharing service at the "
                                            "same path. Mount it exactly as it is mounted in Jellyfin"})
        entries.append({"id": folder_id, "name": name, "kind": kind, "raw": raw_locations,
                        "usable": list(dict.fromkeys(usable)), "problems": problems})

    # A folder may belong to one library only, or the owner of an entry would be ambiguous.
    placed = [(entry_["id"], location) for entry_ in entries for location in entry_["usable"]]
    overlapping = {}
    for index, (first_id, first) in enumerate(placed):
        for second_id, second in placed[index + 1:]:
            if nested(first, second):
                overlapping.setdefault(first_id, set()).add(second)
                overlapping.setdefault(second_id, set()).add(first)
    for entry_ in entries:
        if entry_["id"] in overlapping:
            others = ", ".join(sorted(map(str, overlapping[entry_["id"]])))
            entry_["problems"].append({"code": "folders_overlap",
                                       "message": f"A folder of this library contains or is inside {others}. "
                                                  "Give each library its own folders"})
            entry_["usable"] = []

    owned, visible, candidates, report, infos, lent, regulars = {}, {}, {}, [], {}, [], {}
    for entry_ in sorted(entries, key=lambda e: (e["name"].casefold(), e["id"])):
        library_id, kind = entry_["id"], entry_["kind"]
        holders = sorted((user_id for user_id, allowed in access.items() if allowed is None or library_id in allowed),
                         key=lambda user_id: (names[user_id].casefold(), user_id))
        regular = [user_id for user_id in holders if user_id not in everything]
        setting = {**DEFAULT_SETTING, **settings.get(library_id, {})}
        problems = entry_["problems"]
        owners = []
        if setting["mode"] == "auto":
            if len(regular) == 1:
                owners = regular
            else:
                who = ", ".join(names[user_id] for user_id in regular) or "no user"
                problems.append({"code": "no_single_user",
                                 "message": f"Automatic ownership needs exactly one user with access, not "
                                            f"{who}. Choose an owner"})
        elif setting["mode"] == "user":
            owner = setting["userId"]
            if owner not in access:
                problems.append({"code": "owner_unavailable",
                                 "message": "The chosen owner is deleted or disabled. Choose another owner"})
            elif owner not in holders:
                problems.append({"code": "owner_without_access",
                                 "message": f"{names[owner]} cannot open this library. Give them access or "
                                            "choose another owner"})
            else:
                owners = [owner]
        elif setting["mode"] == "everyone":
            owners = holders
        locations = tuple(entry_["usable"])
        library = Library(entry_["name"], kind, locations, library_id) if locations else None
        if library:
            regulars[library_id] = frozenset(regular)
            infos[library_id] = LibraryInfo(library, tuple(sorted(holders, key=lambda user_id: user_id not in everything)),
                                            tuple(owners))
            if setting.get("lend"):
                lent.append((library, holders, setting.get("lendTo")))
            for user_id in owners:
                owned.setdefault(user_id, []).append(library)
            for user_id in holders:
                visible.setdefault(user_id, set()).update(locations)
            if setting["receive"]:
                senders = frozenset(setting["receiveFrom"]) if "receiveFrom" in setting else None
                # Users with access to all libraries already see every original, so they never receive.
                for user_id in regular:
                    candidates.setdefault((user_id, kind), []).append((len(regular), library, senders))
        report.append({
            "id": library_id, "name": entry_["name"], "kind": KIND_LABELS[kind], "locations": entry_["raw"],
            "setting": {**setting, "lend": setting.get("lend", False)},
            "access": [{**person(user_id), "allLibraries": user_id in everything} for user_id in holders],
            "owners": [person(user_id) for user_id in owners] if library else [],
            "receivesFor": [], "lendsTo": [], "problems": problems,
        })

    enabled = sorted(access, key=lambda user_id: (names[user_id].casefold(), user_id))
    directory = Directory(names, enabled, {user_id: tuple(libraries) for user_id, libraries in owned.items()},
                          {user_id: frozenset(roots) for user_id, roots in visible.items()}, candidates, report,
                          infos)
    directory.regular = regulars
    # Borrowers: enabled users without access to all libraries, who cannot open the lending library, are allowed
    # by its setting, and have a library to receive the borrow that only users who may see the item can open:
    # those allowed to borrow and those who can open the lending library. Libraries nobody can open cannot be read.
    by_id = {entry_["id"]: entry_ for entry_ in report}
    for library, holders, borrowers in lent:
        info = infos[library.id]
        audience = None if borrowers is None else frozenset(borrowers) | frozenset(holders)
        for user_id in enabled:
            if (user_id in everything or user_id in holders or not holders
                    or (borrowers is not None and user_id not in borrowers)):
                continue
            target = directory.borrow_target(user_id, library.kind, info.owners, audience)
            if target:
                directory.lending.setdefault(user_id, []).append(Loan(info, target))
                by_id[library.id]["lendsTo"].append(person(user_id))
    # For each recipient, the senders whose shares land in each library. "from" is None for every other user.
    for user_id, kind in sorted(candidates, key=lambda key: (names[key[0]].casefold(), key)):
        others = [sender for sender in enabled if sender != user_id]
        landing = {}
        for sender in others:
            library = directory.target(user_id, kind, sender)
            if library:
                landing.setdefault(library.id, []).append(sender)
        for library_id, senders in landing.items():
            by_id[library_id]["receivesFor"].append(
                {**person(user_id), "from": None if senders == others else [person(sender) for sender in senders]})
    return directory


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
        self.plugin_token = os.getenv("PLUGIN_TOKEN", "")
        if len(self.plugin_token) < PLUGIN_TOKEN_MIN or not TOKEN.fullmatch(self.plugin_token):
            raise RuntimeError(f"PLUGIN_TOKEN must be {PLUGIN_TOKEN_MIN} to 512 characters from A-Z, a-z, 0-9, "
                               "and ._~+/=-, for example the output of openssl rand -hex 32")
        for name, replacement in (("USER_CONFIG", "Users and libraries are read from Jellyfin"),
                                  ("TARGET_LIBRARIES", "Choose receiving libraries in the plugin settings")):
            if os.getenv(name):
                log.warning("%s is no longer used. %s; remove it", name, replacement)
        self.jellyfin_data = None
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
            return {"version": 2, "shares": [], "updates": {}, "libraries": {"revision": 0, "settings": {}}}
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
                        or not isinstance(share["snapshot"], dict)
                        or not isinstance(share.get("borrowed", False), bool)):
                    raise ValueError("invalid share")
            libraries = state.setdefault("libraries", {"revision": 0, "settings": {}})
            if (not isinstance(libraries.get("revision"), int) or not isinstance(libraries.get("settings"), dict)
                    or any(normalize_id(key) != key or check_setting(value) != value
                           for key, value in libraries["settings"].items())):
                raise ValueError("invalid library settings")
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
        with self.lock:
            self.jellyfin_data = users, folders
        return self.rebuild()

    def rebuild(self):
        """Apply the last Jellyfin data and the library settings. Returns whether a configuration is available."""
        with self.lock:
            if self.jellyfin_data is None:
                return False
            previous = self.directory
            directory = build_directory(*self.jellyfin_data, self.state["libraries"]["settings"])
            state_dir = self.state_file.parent.resolve()
            if any(state_dir.is_relative_to(root) for root in directory.all_roots()):
                log.error("STATE_FILE %s is inside a media library. Store it outside the libraries", self.state_file)
                return previous is not None
            if directory.signature() != self.directory_key:
                self.directory_key = directory.signature()
                self.log_directory(directory)
            self.directory = directory
            self.migrate_state(directory)
        if (previous is None or previous.all_roots() != directory.all_roots()) and self.uses_symlinks():
            self.restart_observer()
        return True

    @staticmethod
    def log_directory(directory):
        for library in directory.report:
            owners = ", ".join(owner["name"] for owner in library["owners"]) or "nobody"
            receives = ", ".join(user["name"] + ("" if user["from"] is None else
                                                 " (from " + (", ".join(s["name"] for s in user["from"])) + ")")
                                 for user in library["receivesFor"]) or "nobody"
            log.info('Library "%s" (%s): owned by %s, receives shares for %s', library["name"], library["kind"],
                     owners, receives)
            for problem in library["problems"]:
                level = logging.INFO if problem["code"] == "no_single_user" else logging.WARNING
                log.log(level, 'Library "%s": %s', library["name"], problem["message"])
        if not directory.owned:
            log.warning("No library has an owner, so nothing can be shared. Choose owners in the Jellyfin Share "
                        "plugin settings")

    def library_settings(self):
        return self.libraries_body(self.ready())

    def libraries_body(self, directory):
        return {"revision": self.state["libraries"]["revision"], "features": ["lend"],
                "users": [{"id": user_id, "name": directory.name(user_id)} for user_id in directory.enabled],
                "libraries": directory.report}

    def preview_library_settings(self, settings):
        """The libraries as save_library_settings() would leave them, without saving."""
        self.ready()
        with self.lock:
            return self.libraries_body(build_directory(*self.jellyfin_data, settings))

    def save_library_settings(self, revision, settings):
        with self.lock:
            libraries = self.state["libraries"]
            if revision != libraries["revision"]:
                raise ApiError(409, "conflict", "The library settings changed in the meantime. Reload and retry")
            libraries["settings"] = {key: value for key, value in settings.items() if value != DEFAULT_SETTING}
            libraries["revision"] += 1
            self.save()
            log.info("Library settings changed (revision %d)", libraries["revision"])
            self.rebuild()
        return self.library_settings()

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

    @staticmethod
    def check_participant(user_id, directory):
        if user_id not in directory.owned:
            raise ApiError(403, "not_participant",
                           "You own no movie or series library, so you cannot share. An administrator chooses "
                           "library owners in the Jellyfin Share plugin settings")

    def check_plugin_token(self, authorization):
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
            records = {s["recipient"]: s for s in self.state["shares"]
                       if s["source"] == str(source) and s["phase"] in ("active", "removing")}
            shared = set(records)
        # Users who can already open the item's library would only get a duplicate.
        candidates = [user_id for user_id in directory.receivers
                      if user_id != owner and directory.target(user_id, kind, owner)
                      and not directory.can_access(user_id, source.parent)]
        candidates += sorted(shared - set(candidates), key=lambda user_id: directory.name(user_id).casefold())
        return [{"id": user_id, "name": directory.name(user_id), "shared": user_id in shared,
                 "borrowed": bool(records.get(user_id, {}).get("borrowed"))}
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
                    # With open sharing, everyone who can open the original manages its shares.
                    if (record["source"], record["recipient"]) == (str(source), recipient):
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
            raise ApiError(403, "not_owner", "The item is outside the libraries you own")
        relative = path.relative_to(base).parts
        source = entry(base, relative[0])
        if path.resolve() != path or source.is_symlink():
            raise ApiError(403, "not_owner", "Only original entries in libraries you own can be shared")
        if for_share:
            # The top-level entry is shared as a whole, so it must belong to this item alone.
            self.check_dedicated_entry(user_id, token, item, kind, relative, source)
        return kind, source, path, normalize_id(item_id)

    # --- Borrowing (docs/plugin-api.md, "Lending") ---------------------------------------------------

    def plugin_member(self, user_header, directory):
        """The user the plugin authenticated, for routes open to every enabled user."""
        user_id = normalize_id(user_header)
        if user_id is None:
            raise ApiError(400, "invalid_request", "X-Jellyfin-User-Id must be a Jellyfin user ID")
        if user_id not in directory.enabled:
            raise ApiError(403, "not_lendable", "Your account cannot borrow")
        return user_id

    @staticmethod
    def library_ref(info):
        return {"id": info.library.id, "name": info.library.name} if info else None

    def catalog_libraries(self, user_id, directory):
        return {"libraries": [{"id": loan.info.library.id, "name": loan.info.library.name,
                               "kind": KIND_LABELS[loan.info.library.kind],
                               "owners": [{"id": owner, "name": directory.name(owner)} for owner in loan.info.owners]}
                              for loan in directory.lending.get(user_id, ())]}

    def lent_original(self, info, path):
        """The top-level original entry of the library that holds path, or None if it cannot be lent.

        Callers hold the lock. Shares the library received and entries reached through links are not originals.
        """
        root = next((root for root in info.library.locations if path != root and path.is_relative_to(root)), None)
        if root is None or ".." in path.parts:
            return None
        source = entry(root, path.relative_to(root).parts[0])
        try:
            if source.is_symlink() or path.resolve() != path:
                return None
        except OSError:
            return None
        if any(share["target"] == str(source) for share in self.state["shares"]):
            return None
        return source

    def catalog_items(self, user_id, library_id, search, start_index, limit, directory):
        library_id = normalize_id(library_id)
        loan = library_id and directory.loan(user_id, library_id)
        if not loan:
            raise ApiError(403, "not_lendable", "This library is not lent to you")
        library = loan.info.library
        params = {"userId": loan.info.holders[0], "ParentId": library.id, "Recursive": "true",
                  "IncludeItemTypes": "Movie" if library.kind == "movies" else "Series",
                  "Fields": "Path,ProductionYear", "SortBy": "SortName", "SortOrder": "Ascending",
                  "StartIndex": start_index, "Limit": limit, "EnableImages": "false", "EnableUserData": "false"}
        if search:
            params["SearchTerm"] = search
        data = self.response_object(self.jellyfin("GET", "/Items", self.api_key, params=params))
        raw_items, total = data.get("Items"), data.get("TotalRecordCount")
        if not isinstance(raw_items, list) or not isinstance(total, int):
            raise ApiError(502, "jellyfin_unavailable", "Jellyfin returned an invalid response")
        items = []
        with self.lock:
            received = {s["source"]: s for s in self.state["shares"]
                        if s["recipient"] == user_id and s["phase"] in ("active", "removing")}
            for raw in raw_items:
                item_id = normalize_id(raw.get("Id")) if isinstance(raw, dict) else None
                path, name = raw.get("Path") if item_id else None, raw.get("Name") if item_id else None
                if not isinstance(path, str) or not isinstance(name, str):
                    continue
                source = self.lent_original(loan.info, Path(path))
                if source is None:
                    continue
                year = raw.get("ProductionYear")
                record = received.get(str(source))
                items.append({"id": item_id, "name": name, "year": year if isinstance(year, int) else None,
                              "kind": KIND_LABELS[library.kind], "received": record is not None,
                              "borrowed": bool(record and record.get("borrowed"))})
        start = data.get("StartIndex")
        return {"startIndex": start if isinstance(start, int) else start_index, "total": total, "items": items}

    def lent_item(self, item_id, infos):
        """Find an item in one of the libraries, looked up as users who can open them.

        Returns (info, holder, item, kind, source, path), or None. Episodes and seasons resolve to their series.
        """
        if not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id):
            raise ApiError(400, "invalid_request", "Invalid Jellyfin item ID")
        tried = set()
        for info in infos:
            holder = info.holders[0] if info.holders else None
            if holder is None or holder in tried:
                continue
            tried.add(holder)
            try:
                item = self.item(holder, item_id, self.api_key)
                if item.get("Type") in ("Season", "Episode") and item.get("SeriesId"):
                    item_id = item["SeriesId"]
                    item = self.item(holder, item_id, self.api_key)
            except ApiError as exc:
                if exc.code == "item_unavailable":
                    continue
                raise
            kind = {"Movie": "movies", "Series": "tv"}.get(item.get("Type"))
            if kind is None:
                raise ApiError(400, "unsupported_item", "Only movies and TV series can be borrowed")
            raw = item.get("Path")
            path = Path(raw) if isinstance(raw, str) else None
            for candidate in infos:
                if path and candidate.library.kind == kind and any(
                        path != root and path.is_relative_to(root) for root in candidate.library.locations):
                    return candidate, holder, item, kind, path, normalize_id(item_id)
        return None

    def borrow_state(self, user_id, item_id, kind, source, directory):
        """Callers hold the lock."""
        record = next((s for s in self.state["shares"] if s["source"] == str(source) and s["recipient"] == user_id
                       and s["phase"] in ("active", "removing")), None)
        target = directory.library_at(Path(record["target"])) if record else None
        return {"itemId": item_id, "kind": KIND_LABELS[kind], "received": record is not None,
                "borrowed": bool(record and record.get("borrowed")), "library": self.library_ref(target)}

    def borrow(self, user_id, item_id, directory):
        loans = directory.lending.get(user_id, ())
        found = self.lent_item(item_id, [loan.info for loan in loans])
        if found is None:
            raise ApiError(403, "not_lendable", "This item is not in a library lent to you")
        info, holder, item, kind, path, item_id = found
        loan = directory.loan(user_id, info.library.id)
        try:
            with self.lock:
                source = self.lent_original(info, path)
            if source is None:
                raise ApiError(403, "not_lendable", "Only original entries can be borrowed")
            root = next(root for root in info.library.locations if path.is_relative_to(root))
            # Jellyfin lookups and folder checks do not touch share state, so they run outside the lock.
            self.check_dedicated_entry(holder, self.api_key, item, kind, path.relative_to(root).parts, source)
            with self.lock:
                if self.lent_original(info, path) is None:
                    raise ApiError(403, "not_lendable", "Only original entries can be borrowed")
                for record in list(self.state["shares"]):
                    if record["source"] == str(source) and record["recipient"] == user_id and record["phase"] != "active":
                        self.recover_share(record)
                if not any(s["source"] == str(source) and s["recipient"] == user_id for s in self.state["shares"]):
                    self.create(user_id, user_id, kind, source, path, directory, loan.target, borrowed=True)
                return self.borrow_state(user_id, item_id, kind, source, directory)
        except OSError as exc:
            raise filesystem_error(exc) from exc

    def give_back(self, user_id, record):
        """Remove a share the user received. Callers hold the lock."""
        if record["phase"] == "creating":
            self.recover_share(record)
        if any(s is record for s in self.state["shares"]):
            self.remove(record)
        log.info("%s returned %s", record["recipient"], record["target"])

    def return_borrow(self, user_id, item_id, directory):
        with self.lock:
            received = [s["source"] for s in self.state["shares"] if s["recipient"] == user_id]
        infos = {loan.info.library.id: loan.info for loan in directory.lending.get(user_id, ())}
        for source in received:
            info = directory.library_at(Path(source))
            if info:
                infos.setdefault(info.library.id, info)
        found = self.lent_item(item_id, list(infos.values()))
        if found is None:
            raise ApiError(404, "item_unavailable", "This item is not in a library you borrowed from")
        info, _, _, kind, path, item_id = found
        root = next(root for root in info.library.locations if path.is_relative_to(root))
        source = entry(root, path.relative_to(root).parts[0])
        try:
            with self.lock:
                for record in list(self.state["shares"]):
                    if record["source"] == str(source) and record["recipient"] == user_id:
                        self.give_back(user_id, record)
                return self.borrow_state(user_id, item_id, kind, source, directory)
        except OSError as exc:
            raise filesystem_error(exc) from exc

    def received(self, user_id, item_id, directory, give_back=False):
        """A share or borrow the user received, found by the user's own copy of the item."""
        item = self.item(user_id, item_id, self.api_key)
        raw = item.get("Path")
        path = Path(raw) if isinstance(raw, str) else None
        try:
            with self.lock:
                record = path and next((s for s in self.state["shares"] if s["recipient"] == user_id
                                        and s["phase"] in ("active", "removing", "creating")
                                        and (path == Path(s["target"]) or path.is_relative_to(s["target"]))), None)
                if not record:
                    raise ApiError(404, "not_received", "This item is not a share or borrow you received")
                borrowed = bool(record.get("borrowed"))
                body = {"itemId": normalize_id(item_id), "kind": KIND_LABELS[record["kind"]], "borrowed": borrowed,
                        "from": None if borrowed else {"id": record["owner"], "name": directory.name(record["owner"])},
                        "library": self.library_ref(directory.library_at(Path(record["source"])))}
                if give_back:
                    self.give_back(user_id, record)
                return body
        except OSError as exc:
            raise filesystem_error(exc) from exc

    def check_original(self, source):
        """Reject entries that are themselves shares received from another user. Callers hold the lock."""
        if any(share["target"] == str(source) for share in self.state["shares"]):
            raise ApiError(403, "not_owner", "Only the original owner can share this item")

    def check_dedicated_entry(self, user_id, token, item, kind, relative, source):
        if kind == "tv":
            if len(relative) != 1:
                raise ApiError(400, "layout_not_shareable",
                               "A series must be in its own folder directly inside the TV library")
            return
        if len(relative) == 1:
            return
        if len(relative) != 2:
            raise ApiError(400, "layout_not_shareable",
                           "A movie must be a file or its own folder directly inside the movies library")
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

    def create(self, owner, recipient, kind, source, original, directory, target_library=None, borrowed=False):
        if directory.can_access(recipient, source.parent):
            raise ApiError(400, "invalid_recipient", f"{directory.name(recipient)} can already open this item")
        # The recipient already has this entry, by a share or a borrow, maybe in a library that no longer
        # receives it: never link it a second time.
        for share in list(self.state["shares"]):
            if share["source"] == str(source) and share["recipient"] == recipient and share["phase"] != "active":
                self.recover_share(share)
        for share in self.state["shares"]:
            if share["source"] == str(source) and share["recipient"] == recipient:
                if snapshot(Path(share["target"])) == share["snapshot"]:
                    return
                raise ApiError(409, "conflict", f"This item is already linked for {directory.name(recipient)}, but "
                                                "the copy was modified. Restore it or unshare it first")
        if target_library is None:
            target_library = directory.target(recipient, kind, owner)
        if target_library is None:
            raise ApiError(400, "no_target_library",
                           f"{directory.name(recipient)} has no {KIND_LABELS[kind]} library that receives "
                           "shares from you")
        target_root = target_library.locations[0]
        target = entry(target_root, source.name)
        self.check_target_root(target)
        for share in list(self.state["shares"]):
            if share["target"] == str(target) and share["phase"] != "active":
                self.recover_share(share)
        for share in self.state["shares"]:
            if share["target"] == str(target):
                if share["source"] == str(source) and share["phase"] == "active":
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
                     phase="creating", snapshot={}, stage=".jellyfin-share-" + uuid4().hex,
                     **({"borrowed": True} if borrowed else {}))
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
    if request.url.path.startswith(PLUGIN_PREFIX + "/"):
        response.headers["Cache-Control"] = "no-store"
    return response


class LibrarySetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal[LIBRARY_MODES]
    userId: str | None = None
    receive: bool = True
    receiveFrom: list[str] | None = None
    lend: bool = False
    lendTo: list[str] | None = None


class LibrarySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    libraries: dict[str, LibrarySetting]


class LibraryPreview(LibrarySettings):
    revision: int | None = None  # accepted for symmetry with PUT, never checked


@app.get("/health")
def health():
    return {"status": "ok"}


# --- Web client script, which the plugin serves to Jellyfin Web ----------------------------------

@app.get(PREFIX + "/client.js")
def client():
    return FileResponse(Path(__file__).parent / "static" / "client.js",
                        media_type="text/javascript", headers={"Cache-Control": "no-cache"})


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


@app.get(PLUGIN_PREFIX + "/libraries")
def plugin_libraries(authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    return service.library_settings()


@app.put(PLUGIN_PREFIX + "/libraries")
def plugin_save_libraries(body: LibrarySettings, authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    return service.save_library_settings(body.revision, library_settings(body))


@app.post(PLUGIN_PREFIX + "/libraries/preview")
def plugin_preview_libraries(body: LibraryPreview, authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    return service.preview_library_settings(library_settings(body))


def library_settings(body):
    settings = {}
    for key, value in body.libraries.items():
        library_id = normalize_id(key)
        setting = check_setting(value.model_dump(exclude_none=True))
        if library_id is None or setting is None or library_id in settings:
            raise ApiError(400, "invalid_request", f"Invalid setting for library {key}. Library IDs must be "
                                                   "Jellyfin IDs, and userId is required exactly when mode is user")
        settings[library_id] = setting
    return settings


def member_context(authorization, user_header):
    service = app.state.service
    service.check_plugin_token(authorization)
    directory = service.ready()
    return service, directory, service.plugin_member(user_header, directory)


@app.get(PLUGIN_PREFIX + "/catalog")
def plugin_catalog(authorization: str | None = Header(default=None),
                   x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.catalog_libraries(user_id, directory)


@app.get(PLUGIN_PREFIX + "/catalog/{library_id}")
def plugin_catalog_items(library_id: str, search: str = Query(default="", max_length=200),
                         startIndex: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
                         authorization: str | None = Header(default=None),
                         x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.catalog_items(user_id, library_id, search.strip(), startIndex, limit, directory)


@app.put(PLUGIN_PREFIX + "/borrows/{item_id}")
def plugin_borrow(item_id: str, authorization: str | None = Header(default=None),
                  x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.borrow(user_id, item_id, directory)


@app.delete(PLUGIN_PREFIX + "/borrows/{item_id}")
def plugin_return(item_id: str, authorization: str | None = Header(default=None),
                  x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.return_borrow(user_id, item_id, directory)


@app.get(PLUGIN_PREFIX + "/received/{item_id}")
def plugin_received(item_id: str, authorization: str | None = Header(default=None),
                    x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.received(user_id, item_id, directory)


@app.delete(PLUGIN_PREFIX + "/received/{item_id}")
def plugin_give_back(item_id: str, authorization: str | None = Header(default=None),
                     x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.received(user_id, item_id, directory, give_back=True)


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
