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
from typing import NamedTuple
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
PLUGIN_PREFIX = "/plugin/v2"
PLUGIN_API_VERSION = 2
PLUGIN_TOKEN_MIN = 32
# Hidden file kept in folders that receive shares. Jellyfin skips library folders that look empty, which
# would leave unshared items listed after the last one is removed. The plugin uses its name and location to
# recognize symlink shares (docs/plugin-api.md, "Filesystem conventions"): keep them stable.
MARKER = ".jellyfin-share"
MARKER_TEXT = ("Created by jellyfin-share. It keeps Jellyfin scanning this library folder when it holds no other\n"
               "media, so unshared items disappear. Leave it in place while anything is shared into this folder.\n")
# Users and libraries are re-read from Jellyfin this often (seconds).
REFRESH_INTERVAL = 300
# How long a user reported deleted may still be listed by Jellyfin before the report is dropped.
DELETION_GRACE = 60
# Jellyfin library collection types that can be shared, mapped to share kinds.
COLLECTION_KINDS = {"movies": "movies", "tvshows": "tv"}
KIND_LABELS = {"movies": "movie", "tv": "series"}
# Symlink mode: periodic check for missing originals, also when filesystem events are unavailable.
SWEEP_INTERVAL = 300
# Refuse to remove this many symlink shares of one library at once unless ALLOW_MASS_CLEANUP=1.
MASS_CLEANUP_MIN = 3
# Library notification retries back off exponentially up to this many seconds.
RETRY_MAX = 3600
# Keeping a borrow needs this much free space beyond the item's size (bytes).
KEEP_MARGIN = 1 << 30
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


def tree_size(path):
    if not path.is_dir():
        return path.lstat().st_size
    return sum((Path(folder) / name).lstat().st_size for folder, _, files in os.walk(path) for name in files)


def gib(size):
    return f"{size / (1 << 30):.1f} GiB"


class KeepCancelled(Exception):
    """A copy for keeping a borrow is no longer wanted (returned, removed, or the service is stopping)."""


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
    """A library lent to a user, and the library the user owns that borrows from it land in."""
    info: LibraryInfo
    target: Library


class Directory:
    """Sharing configuration derived from Jellyfin users, libraries, and access, and the library settings."""

    def __init__(self, users, enabled, owned, visible, receiving, report, libraries=None, lending=None):
        self.users = users          # every Jellyfin user: id -> name
        self.enabled = enabled      # enabled user ids, sorted by name
        self.owned = owned          # user id -> libraries the user owns, so shares from
        self.visible = visible      # enabled user id -> folders of the usable libraries the user can open
        self.receiving = receiving  # (owner id, kind) -> [(users who can open it, library, senders or None)]
        self.report = report        # libraries as GET /plugin/v2/libraries lists them
        self.libraries = libraries or {}  # library id -> LibraryInfo, usable libraries only
        self.lending = lending or {}      # user id -> [Loan], libraries the user may borrow from, by name
        self.everything = frozenset()     # enabled users with access to all libraries

    def loan(self, user_id, library_id):
        return next((loan for loan in self.lending.get(user_id, ()) if loan.info.library.id == library_id), None)

    def library_at(self, path):
        """The usable library with a folder that contains the path (not the folder itself), or None."""
        for info in self.libraries.values():
            if any(path != root and path.is_relative_to(root) for root in info.library.locations):
                return info
        return None

    def viewers(self, root):
        """Users who see what is in a library folder, other than users with access to all libraries, by name."""
        return sorted((user_id for user_id, roots in self.visible.items()
                       if root in roots and user_id not in self.everything), key=self.sort_key)

    def borrow_target(self, user_id, kind, lenders):
        """The library the user owns that receives their borrows of this kind from a library owned by lenders.

        Libraries that accept shares from one of the lenders come first, then any library that receives from
        someone. Then the one the fewest users can open, then by name, as for shares. None if there is none.
        """
        options = [(senders is None or bool(senders & set(lenders)), count, library)
                   for count, library, senders in self.receiving.get((user_id, kind), ())
                   if senders is None or senders]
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
        """The library the user owns that receives the sender's shares of this kind, or None.

        Among the receiving libraries that accept the sender: the one the fewest users can open, then by name.
        """
        options = [(count, library) for count, library, senders in self.receiving.get((user_id, kind), ())
                   if senders is None or sender in senders]
        return min(options, key=lambda option: (option[0], option[1].name.casefold(), option[1].id),
                   default=(None, None))[1]

    def receives(self, user_id, kind, library_id, sender=None):
        """Whether the user owns that library and it receives shares (from the sender, if given)."""
        return any(library.id == library_id and (senders is None or (sender in senders if sender else senders))
                   for _, library, senders in self.receiving.get((user_id, kind), ()))

    def sort_key(self, user_id):
        return self.users.get(user_id, user_id).casefold(), user_id

    def name(self, user_id):
        return self.users.get(user_id, f"deleted user {user_id}")

    def person(self, user_id):
        if user_id not in self.users:
            return {"id": user_id, "name": self.name(user_id), "deleted": True}
        return {"id": user_id, "name": self.name(user_id)}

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


SETTING_KEYS = {"owners", "receive", "receiveFrom", "lend", "lendTo", "lendKeep", "lendUnlisted"}
DEFAULT_PREFERENCES = {"showControls": True}


def check_preferences(value):
    """Stored preferences of a user (only values that differ from the defaults), or None if malformed."""
    if (not isinstance(value, dict) or not set(value) <= set(DEFAULT_PREFERENCES)
            or not all(isinstance(item, bool) for item in value.values())):
        return None
    return value
SETTINGS_FORMAT = 3  # library settings with explicit owners (plugin API v2, sidecar 3.0.0)
LEGACY_SETTING_KEYS = {"mode", "userId", "receive", "receiveFrom", "lend", "lendTo"}
LEGACY_MODES = ("auto", "user", "everyone", "none")


def id_list(value):
    """Sorted unique user IDs, or None if the value is not a list of Jellyfin IDs."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    ids = [normalize_id(item) for item in value]
    return None if None in ids else sorted(set(ids))


def check_setting(value):
    """A library setting in canonical form, or None if it is malformed."""
    if not isinstance(value, dict) or not set(value) <= SETTING_KEYS or "owners" not in value:
        return None
    owners, receive, lend = id_list(value["owners"]), value.get("receive", True), value.get("lend", False)
    if owners is None or not isinstance(receive, bool) or not isinstance(lend, bool):
        return None
    setting = {"owners": owners, "receive": receive, "lend": lend}
    for key, enabled in (("receiveFrom", receive), ("lendTo", lend)):
        if key in value:
            ids = id_list(value[key])
            if not enabled or ids is None:
                return None
            setting[key] = ids
    for key in ("lendKeep", "lendUnlisted"):
        flag = value.get(key, False)
        if not isinstance(flag, bool) or (flag and not lend):
            return None
        if flag:
            setting[key] = True
    return {key: setting[key] for key in ("owners", "receive", "receiveFrom", "lend", "lendTo", "lendKeep",
                                          "lendUnlisted") if key in setting}


def check_legacy_setting(value):
    """A library setting stored before 3.0.0 (with a mode), or None if it is malformed."""
    if not isinstance(value, dict) or not set(value) <= LEGACY_SETTING_KEYS:
        return None
    mode = value.get("mode")
    if mode not in LEGACY_MODES or ("userId" in value) != (mode == "user"):
        return None
    if mode == "user" and normalize_id(value["userId"]) is None:
        return None
    rest = {key: item for key, item in value.items() if key not in ("mode", "userId")}
    return value if check_setting({"owners": [], **rest}) is not None else None


def nested(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def read_users(users):
    """Names of all users, and library access of enabled users: id -> folder ids, or None for all libraries."""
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
    return names, access, everything


def holders_of(library_id, access, names):
    return sorted((user_id for user_id, allowed in access.items() if allowed is None or library_id in allowed),
                  key=lambda user_id: (names[user_id].casefold(), user_id))


def build_directory(users, folders, settings):
    """Derive owners, receiving, and lending from Jellyfin and the library settings (see docs/plugin-api.md)."""
    names, access, everything = read_users(users)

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

    owned, visible, candidates, report, infos, lent = {}, {}, {}, [], {}, []
    for entry_ in sorted(entries, key=lambda e: (e["name"].casefold(), e["id"])):
        library_id, kind = entry_["id"], entry_["kind"]
        holders = holders_of(library_id, access, names)
        regular = [user_id for user_id in holders if user_id not in everything]
        setting = settings.get(library_id)
        problems = entry_["problems"]
        owners = []
        if setting is None:
            problems.append({"code": "unconfigured",
                             "message": "This library is not configured yet, so it does not share, receive, or "
                                        "lend. Choose its owners"})
        else:
            for owner in setting["owners"]:
                if owner not in access:
                    problems.append({"code": "owner_unavailable",
                                     "message": f"The owner {names.get(owner, owner)} is deleted or disabled. "
                                                "Remove them from the owners"})
                elif owner not in holders:
                    problems.append({"code": "owner_without_access",
                                     "message": f"{names[owner]} cannot open this library. Give them access or "
                                                "remove them from the owners"})
                else:
                    owners.append(owner)
            owners.sort(key=lambda user_id: (names[user_id].casefold(), user_id))
        locations = tuple(entry_["usable"])
        library = Library(entry_["name"], kind, locations, library_id) if locations else None
        if library:
            infos[library_id] = LibraryInfo(
                library, tuple(sorted(holders, key=lambda user_id: user_id not in everything)), tuple(owners))
            for user_id in owners:
                owned.setdefault(user_id, []).append(library)
            for user_id in holders:
                visible.setdefault(user_id, set()).update(locations)
            if setting is not None and setting["receive"]:
                senders = frozenset(setting["receiveFrom"]) if "receiveFrom" in setting else None
                # Users with access to all libraries already see every original, so they never receive.
                for user_id in owners:
                    if user_id not in everything:
                        candidates.setdefault((user_id, kind), []).append((len(regular), library, senders))
            if setting is not None and setting["lend"]:
                lent.append((library, setting.get("lendTo")))
        report.append({
            "id": library_id, "name": entry_["name"], "kind": KIND_LABELS[kind], "locations": entry_["raw"],
            "setting": setting,
            "suggestedOwners": regular if setting is None and len(regular) == 1 else [],
            "access": [{**person(user_id), "allLibraries": user_id in everything} for user_id in holders],
            "owners": [person(user_id) for user_id in owners] if library else [],
            "viewers": [person(user_id) for user_id in regular if user_id not in owners],
            "receivesFor": [], "senders": [], "borrowers": [], "lendsTo": [], "problems": problems,
        })

    enabled = sorted(access, key=lambda user_id: (names[user_id].casefold(), user_id))
    directory = Directory(names, enabled, {user_id: tuple(libraries) for user_id, libraries in owned.items()},
                          {user_id: frozenset(roots) for user_id, roots in visible.items()}, candidates, report,
                          infos)
    directory.everything = frozenset(everything)
    by_id = {entry_["id"]: entry_ for entry_ in report}
    for entry_ in report:
        info = infos.get(entry_["id"])
        kind = {label: kind for kind, label in KIND_LABELS.items()}[entry_["kind"]]
        for user_id in enabled:
            owns = any(library.kind == kind for library in directory.owned.get(user_id, ()))
            entry_["senders"].append({**person(user_id), "eligible": owns, "reason": None if owns else "owns_no_library"})
            if user_id in everything:
                reason = "all_libraries"
            elif info is not None and user_id in info.holders:
                reason = "opens_library"
            elif info is None or directory.borrow_target(user_id, kind, info.owners) is None:
                reason = "no_receiving_library"
            else:
                reason = None
            entry_["borrowers"].append({**person(user_id), "eligible": reason is None, "reason": reason})
    # Borrowers: eligible users allowed by the setting. Libraries nobody can open cannot be read.
    for library, borrowers in lent:
        info = infos[library.id]
        if not info.holders:
            continue
        for candidate in by_id[library.id]["borrowers"]:
            user_id = candidate["id"]
            if candidate["eligible"] and (borrowers is None or user_id in borrowers):
                directory.lending.setdefault(user_id, []).append(
                    Loan(info, directory.borrow_target(user_id, library.kind, info.owners)))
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


def follow_moved_libraries(folders, settings, locations):
    """Move the settings of libraries that Jellyfin gave a new ID to that ID, matched by their folders.

    Jellyfin derives a library's ID from its name, so renaming a library, or removing it and adding it again under
    another name, changes the ID. settings and locations (library ID -> sorted folders, of configured libraries)
    are updated in place. Returns (name, old ID, new ID) for each move.
    """
    current, names = {}, {}
    for folder in folders:
        folder_id = normalize_id(folder.get("ItemId"))
        if folder_id:
            current[folder_id] = sorted({raw for raw in folder.get("Locations") or [] if isinstance(raw, str)})
            names[folder_id] = folder.get("Name")
    unclaimed = {folder_id: found for folder_id, found in current.items() if folder_id not in settings and found}
    moves = []
    for old_id in [library_id for library_id in settings if library_id not in current and locations.get(library_id)]:
        matches = [new_id for new_id, found in unclaimed.items() if found == locations[old_id]]
        if len(matches) != 1:
            continue
        new_id = matches[0]
        settings[new_id] = settings.pop(old_id)
        del unclaimed[new_id]
        moves.append((names[new_id], old_id, new_id))
    remembered = {library_id: locations.get(library_id) for library_id in settings}
    for _, old_id, new_id in moves:
        remembered[new_id] = locations[old_id]
    locations.clear()
    # Libraries missing from Jellyfin keep their last known folders, so they can still be matched later.
    locations.update({library_id: current.get(library_id) or found for library_id, found in remembered.items()
                      if current.get(library_id) or found})
    return moves


def migrate_settings(users, folders, legacy):
    """Convert library settings stored before 3.0.0 (modes) to explicit owners. Returns (settings, log lines)."""
    names, access, everything = read_users(users)
    kinds = {normalize_id(folder.get("ItemId")): folder.get("Name") for folder in folders
             if COLLECTION_KINDS.get(str(folder.get("CollectionType") or "").lower())}
    settings, notes = {}, []
    for library_id in sorted(set(kinds) | set(legacy), key=str):
        if library_id is None:
            continue
        old = legacy.get(library_id, {"mode": "auto", "receive": True})
        label = f'Library "{kinds[library_id]}"' if library_id in kinds else f"Library {library_id}"
        holders = holders_of(library_id, access, names) if library_id in kinds else []
        regular = [user_id for user_id in holders if user_id not in everything]
        mode = old["mode"]
        if mode == "auto" and len(regular) != 1:
            notes.append(f"{label}: automatic ownership had {len(regular)} users, so it is now not configured. "
                         "Choose its owners in the plugin settings")
            continue
        owners = {"auto": regular, "user": [normalize_id(old.get("userId", ""))], "everyone": holders,
                  "none": []}[mode]
        rest = {key: value for key, value in old.items() if key not in ("mode", "userId")}
        settings[library_id] = check_setting({"owners": owners, **rest})
        notes.append(f"{label}: {mode} ownership is now owners: "
                     + (", ".join(names.get(user_id, user_id) for user_id in owners) or "nobody"))
    return settings, notes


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
        # Users the plugin reported deleted: id -> monotonic time of the report. Handled after the next read.
        self.deleted_users = {}
        self.library_ids = None  # Jellyfin library IDs at the last rebuild, to notice removed libraries
        self.last_read = None
        self.worker = threading.Thread(target=self.notify, name="library-notifications", daemon=True)
        self.keep_wake = threading.Event()
        self.keeper = threading.Thread(target=self.keep_loop, name="keep-copies", daemon=True)

    def load_state(self):
        if not self.state_file.exists():
            return {"version": 2, "shares": [], "updates": {}, "preferences": {},
                    "libraries": {"format": SETTINGS_FORMAT, "revision": 0, "settings": {}}}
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
                        or share["mode"] not in ("symlink", "hardlink", "copy")
                        or share["phase"] not in ("creating", "active", "removing", "suspended")
                        or not isinstance(share["snapshot"], dict)
                        or not isinstance(share.get("borrowed", False), bool)):
                    raise ValueError("invalid share")
                keep = share.get("keep")
                if keep is not None and (not isinstance(keep, dict)
                                         or keep.get("state") not in ("copying", "publishing", "failed")
                                         or not re.fullmatch(r"\.jellyfin-share-[a-f0-9]{32}", str(keep.get("stage")))):
                    raise ValueError("invalid keep state")
            libraries = state.setdefault("libraries", {"revision": 0, "settings": {}})
            preferences = state.setdefault("preferences", {})
            if (not isinstance(libraries.get("ownerEditing", True), bool) or not isinstance(preferences, dict)
                    or any(normalize_id(key) != key or check_preferences(value) != value
                           for key, value in preferences.items())):
                raise ValueError("invalid preferences")
            # Settings stored before 3.0.0 have modes. They are converted once Jellyfin has been read.
            check = check_setting if libraries.get("format") == SETTINGS_FORMAT else check_legacy_setting
            locations = libraries.get("locations", {})
            if not isinstance(locations, dict) or any(
                    normalize_id(key) != key or not isinstance(value, list)
                    or not all(isinstance(raw, str) for raw in value) for key, value in locations.items()):
                raise ValueError("invalid library locations")
            if (not isinstance(libraries.get("revision"), int) or not isinstance(libraries.get("settings"), dict)
                    or libraries.get("format", SETTINGS_FORMAT - 1) not in (SETTINGS_FORMAT - 1, SETTINGS_FORMAT)
                    or any(normalize_id(key) != key or check(value) != value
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
        started = time.monotonic()
        try:
            users = self.admin_list("/Users")
            folders = self.admin_list("/Library/VirtualFolders")
        except (HTTPException, ValueError) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else exc
            log.error("Cannot read users and libraries from Jellyfin at %s: %s", self.url, detail)
            return self.directory is not None
        with self.lock:
            self.jellyfin_data = users, folders
        available = self.rebuild()
        self.last_read = started
        return available

    def rebuild(self):
        """Apply the last Jellyfin data and the library settings. Returns whether a configuration is available."""
        with self.lock:
            if self.jellyfin_data is None:
                return False
            previous = self.directory
            self.migrate_settings()
            self.follow_moved_libraries()
            directory = build_directory(*self.jellyfin_data, self.state["libraries"]["settings"])
            state_dir = self.state_file.parent.resolve()
            if any(state_dir.is_relative_to(root) for root in directory.all_roots()):
                log.error("STATE_FILE %s is inside a media library. Store it outside the libraries", self.state_file)
                return previous is not None
            changed = directory.signature() != self.directory_key
            if changed:
                self.directory_key = directory.signature()
                self.log_directory(directory)
            self.directory = directory
            self.migrate_state(directory)
            if changed:
                self.audit(directory)
        if (previous is None or previous.all_roots() != directory.all_roots()) and self.uses_symlinks():
            self.restart_observer()
        return True

    def migrate_settings(self):
        """Convert library settings stored before 3.0.0 to explicit owners, once. Callers hold the lock."""
        libraries = self.state["libraries"]
        if libraries.get("format") == SETTINGS_FORMAT:
            return
        settings, notes = migrate_settings(*self.jellyfin_data, libraries["settings"])
        libraries.update(format=SETTINGS_FORMAT, settings=settings, revision=libraries["revision"] + 1)
        self.save()
        for note in notes:
            log.warning("Library settings converted for plugin API v2: %s", note)

    def follow_moved_libraries(self):
        """Keep library settings when Jellyfin changes a library's ID. Callers hold the lock."""
        libraries = self.state["libraries"]
        locations = libraries.setdefault("locations", {})
        before = dict(locations)
        moves = follow_moved_libraries(self.jellyfin_data[1], libraries["settings"], locations)
        if moves:
            libraries["revision"] += 1
        if moves or locations != before:
            self.save()
        for name, old_id, new_id in moves:
            log.warning('Library "%s" has a new Jellyfin ID (%s, was %s), probably because it was renamed or added '
                        "again: its settings now apply to it", name, new_id, old_id)
        current = {normalize_id(folder.get("ItemId")) for folder in self.jellyfin_data[1]} - {None}
        if self.library_ids is not None:
            for library_id in sorted((self.library_ids - current) & set(libraries["settings"])):
                self.log_removed_library(library_id, locations.get(library_id) or [])
        self.library_ids = current

    def log_removed_library(self, library_id, folders):
        """Say what a library removed from Jellyfin leaves behind. Files are never touched. Callers hold the lock."""
        roots = set(folders)
        left = sum(str(Path(r["target"]).parent) in roots for r in self.state["shares"] if r["phase"] != "suspended")
        shared = sum(str(Path(r["source"]).parent) in roots for r in self.state["shares"] if r["phase"] != "suspended")
        log.warning("The configured library %s (%s) was removed from Jellyfin. Nothing was deleted: %d shares and "
                    "borrows received there stay on disk, where nobody sees them; the owners of the originals can "
                    "unshare them. %d copies of its items stay with their recipients, who can return them. Its "
                    "settings apply again if a library with the same folders is added",
                    library_id, ", ".join(folders) or "folders unknown", left, shared)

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
                log.warning('Library "%s": %s', library["name"], problem["message"])
        if not directory.owned:
            log.warning("No library has an owner, so nothing can be shared. Choose owners in the Jellyfin Share "
                        "plugin settings")

    def library_settings(self):
        return self.libraries_body(self.ready())

    def owner_editing(self):
        return self.state["libraries"].get("ownerEditing", True)

    def libraries_body(self, directory, owner_editing=None):
        return {"revision": self.state["libraries"]["revision"],
                "ownerEditing": self.owner_editing() if owner_editing is None else owner_editing,
                "users": [{"id": user_id, "name": directory.name(user_id)} for user_id in directory.enabled],
                "libraries": directory.report}

    def preview_library_settings(self, settings, owner_editing=None):
        """The libraries as save_library_settings() would leave them, without saving."""
        self.ready()
        with self.lock:
            return self.libraries_body(build_directory(*self.jellyfin_data, settings), owner_editing)

    def save_library_settings(self, revision, settings, owner_editing=None):
        with self.lock:
            libraries = self.state["libraries"]
            if revision != libraries["revision"]:
                raise ApiError(409, "conflict", "The library settings changed in the meantime. Reload and retry")
            libraries["settings"] = settings
            if owner_editing is not None:
                libraries["ownerEditing"] = owner_editing
            libraries["revision"] += 1
            self.save()
            log.info("Library settings changed (revision %d)", libraries["revision"])
            self.rebuild()
        return self.library_settings()

    # --- The acting user's own settings (GET /plugin/v2/me and friends) -----------------------------

    def preferences(self, user_id):
        return {**DEFAULT_PREFERENCES, **self.state["preferences"].get(user_id, {})}

    def save_preferences(self, user_id, changes):
        with self.lock:
            stored = {**self.state["preferences"].get(user_id, {}), **changes}
            stored = {key: value for key, value in stored.items() if value != DEFAULT_PREFERENCES[key]}
            if stored:
                self.state["preferences"][user_id] = stored
            else:
                self.state["preferences"].pop(user_id, None)
            self.save()
            return self.preferences(user_id)

    def me_body(self, user_id, directory):
        libraries = [{key: value for key, value in entry.items() if key not in ("locations", "access", "suggestedOwners")}
                     for entry in directory.report
                     if entry["setting"] is not None and any(owner["id"] == user_id for owner in entry["owners"])]
        return {"revision": self.state["libraries"]["revision"], "canEdit": self.owner_editing(),
                "preferences": self.preferences(user_id),
                "users": [directory.person(user) for user in directory.enabled], "libraries": libraries}

    def merged_settings(self, user_id, changes, directory):
        """The stored settings with the user's changes to libraries they own. Callers hold the lock."""
        owned = {library.id for library in directory.owned.get(user_id, ())}
        settings = dict(self.state["libraries"]["settings"])
        for library_id, change in changes.items():
            if library_id not in owned or library_id not in settings:
                raise ApiError(403, "not_owner", "You can change only the libraries you own")
            settings[library_id] = check_setting({"owners": settings[library_id]["owners"], **change})
        return settings

    def preview_my_libraries(self, user_id, changes):
        directory = self.ready()
        with self.lock:
            if not self.owner_editing():
                raise ApiError(403, "owner_editing_disabled", "An administrator manages your libraries' settings")
            settings = self.merged_settings(user_id, changes, directory)
            return self.me_body(user_id, build_directory(*self.jellyfin_data, settings))

    def save_my_libraries(self, user_id, revision, changes):
        directory = self.ready()
        with self.lock:
            if not self.owner_editing():
                raise ApiError(403, "owner_editing_disabled", "An administrator manages your libraries' settings")
            settings = self.merged_settings(user_id, changes, directory)
            libraries = self.state["libraries"]
            if revision != libraries["revision"]:
                raise ApiError(409, "conflict", "The library settings changed in the meantime. Reload and retry")
            libraries["settings"] = settings
            libraries["revision"] += 1
            self.save()
            log.info("%s changed the settings of their libraries (revision %d)", directory.name(user_id),
                     libraries["revision"])
            self.rebuild()
            return self.me_body(user_id, self.directory)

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
                self.clean_deleted_users()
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

    def report_deleted_user(self, user_id):
        """The plugin saw Jellyfin delete a user: clean up after the next read of users."""
        with self.lock:
            self.deleted_users.setdefault(user_id, time.monotonic())
        self.request_refresh()

    def clean_deleted_users(self):
        """Remove copies of reported deleted users that nobody else sees, once a read confirms the deletion."""
        with self.lock:
            directory = self.directory
            if directory is None or self.last_read is None:
                return
            due = [user_id for user_id, reported in self.deleted_users.items() if reported <= self.last_read]
            for user_id in due:
                if user_id in directory.users:
                    # Jellyfin may raise the event before the deletion is saved: wait for a later read.
                    if time.monotonic() - self.deleted_users[user_id] < DELETION_GRACE:
                        continue
                    del self.deleted_users[user_id]
                    log.info("Ignored the deletion of %s reported by the plugin: the user still exists in Jellyfin",
                             directory.name(user_id))
                    continue
                del self.deleted_users[user_id]
                for record in [r for r in self.state["shares"] if r["recipient"] == user_id]:
                    if not any(r is record for r in self.state["shares"]):
                        continue  # closed while restoring another copy
                    viewers = [] if record["phase"] == "suspended" else directory.viewers(self.root_of(record))
                    if viewers:
                        log.info("Kept the copy %s of %s, who was deleted: %s still see it. Its owners can unshare it",
                                 record["target"], user_id, ", ".join(directory.name(v) for v in viewers))
                        continue
                    try:
                        self.drop(record, directory)
                        log.info("Removed the copy %s of %s, who was deleted: nobody else sees it",
                                 record["target"], user_id)
                    except (OSError, HTTPException) as exc:
                        detail = exc.detail if isinstance(exc, HTTPException) else exc
                        log.warning("Could not remove the copy %s of %s, who was deleted: %s. Unshare it later",
                                    record["target"], user_id, detail)

    def plugin_user(self, user_header, directory):
        """The user the plugin authenticated. Items are then looked up with the API key as this user."""
        user_id = normalize_id(user_header)
        if user_id is None:
            raise ApiError(400, "invalid_request", "X-Jellyfin-User-Id must be a Jellyfin user ID")
        self.check_participant(user_id, directory)
        return user_id, self.api_key

    def recipients(self, owner, kind, source, directory):
        """Users who can receive the entry, then those who still have a copy, with what each of them sees."""
        with self.lock:
            self.check_original(source)
            # An interrupted removal still shows as shared so the owner can retry Unshare.
            records = {s["recipient"]: s for s in self.state["shares"] if s["source"] == str(source)}
            # Users who can already open the item's library would only get a duplicate.
            candidates = [user_id for user_id in directory.receivers
                          if user_id != owner and directory.target(user_id, kind, owner)
                          and not directory.can_access(user_id, source.parent)]
            candidates += sorted(set(records) - set(candidates), key=directory.sort_key)
            result = []
            for user_id in candidates:
                own = records.get(user_id)
                visible = self.visible_copies(user_id, source, directory)
                via = None if own and own["phase"] != "suspended" else next(
                    (copy["recipient"] for copy in visible if copy["recipient"] != user_id), None)
                if own is not None and own["phase"] != "suspended":
                    root = self.root_of(own)
                else:
                    library = directory.target(user_id, kind, owner)
                    root = library.locations[0] if library else None
                viewers = directory.viewers(root) if root else []
                viewers = [user_id] + [viewer for viewer in viewers if viewer != user_id]
                result.append({**directory.person(user_id), "shared": own is not None,
                               "borrowed": bool(own and own.get("borrowed")),
                               "suspended": bool(own and own["phase"] == "suspended"),
                               "kept": self.kept(own),
                               "via": directory.person(via) if via else None,
                               "viewers": [directory.person(viewer) for viewer in viewers]})
            return result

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
                # Any owner of the original manages its copies, whoever created them.
                record = self.own_copy(recipient, source)
                if record is not None:
                    self.drop(record, directory)
                elif not missing_ok:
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
                              for loan in directory.lending.get(user_id, ())
                              if not self.lends_unlisted(loan.info.library.id)]}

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
        if not loan or self.lends_unlisted(library_id):
            raise ApiError(403, "not_lendable", "This library is not lent to you")
        library = loan.info.library
        params = {"userId": loan.info.holders[0], "ParentId": library.id, "Recursive": "true",
                  "IncludeItemTypes": "Movie" if library.kind == "movies" else "Series",
                  "Fields": "Path,ProductionYear", "SortBy": "SortName", "SortOrder": "Ascending",
                  "StartIndex": start_index, "Limit": limit, "EnableImages": "false", "EnableUserData": "false",
                  # A box set has no file to link, so grouping into collections would drop its movies.
                  "CollapseBoxSetItems": "false"}
        if search:
            params["SearchTerm"] = search
        data = self.response_object(self.jellyfin("GET", "/Items", self.api_key, params=params))
        raw_items, total = data.get("Items"), data.get("TotalRecordCount")
        if not isinstance(raw_items, list) or not isinstance(total, int):
            raise ApiError(502, "jellyfin_unavailable", "Jellyfin returned an invalid response")
        items = []
        with self.lock:
            for raw in raw_items:
                item_id = normalize_id(raw.get("Id")) if isinstance(raw, dict) else None
                path, name = raw.get("Path") if item_id else None, raw.get("Name") if item_id else None
                if not isinstance(path, str) or not isinstance(name, str):
                    continue
                source = self.lent_original(loan.info, Path(path))
                if source is None:
                    continue
                year = raw.get("ProductionYear")
                state = self.copy_state(user_id, source, directory)
                del state["library"]
                items.append({"id": item_id, "name": name, "year": year if isinstance(year, int) else None,
                              "kind": KIND_LABELS[library.kind], **state})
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
                continue  # folders and other items are not lent: reported like unknown IDs
            raw = item.get("Path")
            path = Path(raw) if isinstance(raw, str) else None
            for candidate in infos:
                if path and candidate.library.kind == kind and any(
                        path != root and path.is_relative_to(root) for root in candidate.library.locations):
                    return candidate, holder, item, kind, path, normalize_id(item_id)
        return None

    def borrow_state(self, user_id, item_id, kind, source, directory):
        """Callers hold the lock."""
        return {"itemId": item_id, "kind": KIND_LABELS[kind], **self.copy_state(user_id, source, directory)}

    def borrow_info(self, user_id, item_id, directory):
        """Whether the user can borrow an item reached by a direct link, with its name and year."""
        found = self.lent_item(item_id, [loan.info for loan in directory.lending.get(user_id, ())])
        if found is None:
            raise ApiError(403, "not_lendable", "This item is not in a library lent to you")
        info, _, item, kind, path, item_id = found
        with self.lock:
            source = self.lent_original(info, path)
            if source is None:
                raise ApiError(403, "not_lendable", "Only original entries can be borrowed")
            name, year = item.get("Name"), item.get("ProductionYear")
            return {**self.borrow_state(user_id, item_id, kind, source, directory),
                    "name": name if isinstance(name, str) else source.name,
                    "year": year if isinstance(year, int) else None}

    def borrow(self, user_id, item_id, directory, keep=False):
        loans = directory.lending.get(user_id, ())
        found = self.lent_item(item_id, [loan.info for loan in loans])
        if found is None:
            raise ApiError(403, "not_lendable", "This item is not in a library lent to you")
        info, holder, item, kind, path, item_id = found
        loan = directory.loan(user_id, info.library.id)
        if keep and not self.lends_keep(info.library.id):
            raise ApiError(403, "not_keepable", "This library does not let borrowers keep its items")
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
                self.create(user_id, user_id, kind, source, path, directory, loan.target, borrowed=True)
                if keep:
                    self.start_keep(self.own_copy(user_id, source))
                return self.borrow_state(user_id, item_id, kind, source, directory)
        except OSError as exc:
            raise filesystem_error(exc) from exc

    def give_back(self, user_id, records, directory):
        """Remove the copies the user may remove, or refuse if there is one they may not. Callers hold the lock."""
        if any(not self.may_remove(user_id, record, directory) for record in records):
            raise ApiError(403, "not_owner", "Only the owners of the library this copy is in can remove it")
        for record in records:
            if any(r is record for r in self.state["shares"]):
                self.drop(record, directory)
                log.info("%s returned %s", directory.name(user_id), record["target"])

    def return_borrow(self, user_id, item_id, directory):
        with self.lock:
            sources = [s["source"] for s in self.state["shares"]
                       if s["recipient"] == user_id or directory.can_access(user_id, self.root_of(s))]
        infos = {loan.info.library.id: loan.info for loan in directory.lending.get(user_id, ())}
        for source in sources:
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
                copies = self.visible_copies(user_id, source, directory)
                own = self.own_copy(user_id, source)
                if own is not None and own not in copies:
                    copies.append(own)
                self.give_back(user_id, copies, directory)
                return self.borrow_state(user_id, item_id, kind, source, directory)
        except OSError as exc:
            raise filesystem_error(exc) from exc

    def received(self, user_id, item_id, directory, give_back=False):
        """A copy in a library the user can open, found by the user's view of the item."""
        item = self.item(user_id, item_id, self.api_key)
        raw = item.get("Path")
        path = Path(raw) if isinstance(raw, str) else None
        try:
            with self.lock:
                record = path and next((s for s in self.state["shares"]
                                        if s["phase"] in ("active", "removing", "creating")
                                        and (path == Path(s["target"]) or path.is_relative_to(s["target"]))
                                        and directory.can_access(user_id, self.root_of(s))), None)
                if not record:
                    raise ApiError(404, "not_received", "This item is not a share or borrow")
                borrowed = bool(record.get("borrowed"))
                body = {"itemId": normalize_id(item_id), "kind": KIND_LABELS[record["kind"]], "borrowed": borrowed,
                        "from": None if borrowed else directory.person(record["owner"]),
                        "by": directory.person(record["recipient"]),
                        "canReturn": self.may_remove(user_id, record, directory),
                        "kept": self.kept(record),
                        "library": self.library_ref(directory.library_at(Path(record["source"])))}
                if give_back:
                    self.give_back(user_id, [record], directory)
                return body
        except OSError as exc:
            raise filesystem_error(exc) from exc

    # --- Keeping borrowed copies (docs/plugin-api.md, "Keeping") ----------------------------------------

    @staticmethod
    def kept(record):
        if record is None:
            return None
        if record["mode"] == "copy":
            return "kept"
        return {"copying": "copying", "publishing": "copying", "failed": "failed"}.get(
            record.get("keep", {}).get("state"))

    def lends_keep(self, library_id):
        return bool(self.state["libraries"]["settings"].get(library_id, {}).get("lendKeep"))

    def lends_unlisted(self, library_id):
        return bool(self.state["libraries"]["settings"].get(library_id, {}).get("lendUnlisted"))

    def can_keep(self, user_id, source, own, directory):
        """Whether the user may keep the source now: their symlink borrow, or a borrow that would be one."""
        lender = directory.library_at(source)
        loan = lender and directory.loan(user_id, lender.library.id)
        if not loan or not self.lends_keep(lender.library.id):
            return False
        if own is not None:
            return (bool(own.get("borrowed")) and own["phase"] == "active" and own["mode"] == "symlink"
                    and self.kept(own) in (None, "failed"))
        if self.mode != "auto":
            return self.mode == "symlink"
        try:
            return not same_filesystem(source, loan.target.locations[0])
        except OSError:
            return False

    def start_keep(self, record):
        """Queue the copy that replaces a symlink borrow. Callers hold the lock."""
        if record is None:
            raise ApiError(403, "not_keepable", "You can keep only your own borrows")
        if self.kept(record) in ("kept", "copying"):
            return
        if not record.get("borrowed") or record["phase"] != "active":
            raise ApiError(403, "not_keepable", "You can keep only your own borrows")
        if record["mode"] != "symlink":
            raise ApiError(403, "not_keepable", "This borrow keeps its files already when the original is deleted")
        source, target = self.paths(record)
        needed = tree_size(source) + KEEP_MARGIN
        free = shutil.disk_usage(target.parent).free
        if free < needed:
            raise ApiError(507, "insufficient_space", f"Keeping this item needs {gib(needed)} free in your library, "
                                                      f"and {gib(free)} is free")
        record["keep"] = {"state": "copying", "stage": ".jellyfin-share-" + uuid4().hex}
        self.save()
        log.info("Keeping %s: copying it from %s", target, source)
        self.keep_wake.set()

    def keep_loop(self):
        while not self.stop.is_set():
            self.process_keeps()
            self.keep_wake.wait(60)
            self.keep_wake.clear()

    def process_keeps(self):
        """Copy the borrows waiting to be kept, one at a time. Tests call it directly instead of the thread."""
        while not self.stop.is_set():
            with self.lock:
                record = next((r for r in self.state["shares"] if r.get("keep", {}).get("state") == "copying"), None)
            if record is None:
                return
            self.run_keep(record)

    def run_keep(self, record):
        keep = record["keep"]
        source, target = self.paths(record)
        stage = entry(target.parent, keep["stage"])
        staged = stage / "entry"

        def wanted():
            return (not self.stop.is_set() and record.get("keep") is keep
                    and any(r is record for r in self.state["shares"]))

        def copy_file(origin, destination, **kwargs):
            if not wanted():
                raise KeepCancelled
            return shutil.copy2(origin, destination, **kwargs)

        try:
            with self.lock:
                if not wanted():
                    return
                if identity(stage) is not None:
                    shutil.rmtree(stage)  # left by an interrupted copy: start over
                stage.mkdir(mode=0o700)
            # The copy runs without the lock; wanted() stops it between files.
            if source.is_dir():
                shutil.copytree(source, staged, symlinks=True, copy_function=copy_file)
            else:
                copy_file(source, staged)
            with self.lock:
                if not wanted():
                    raise KeepCancelled
                if snapshot(target) != record["snapshot"]:
                    raise ApiError(409, "conflict", "The borrowed copy changed while it was being copied")
                keep["state"], keep["snapshot"] = "publishing", snapshot(staged)
                self.save()
                self.publish_keep(record)
        except (KeepCancelled, OSError, HTTPException) as exc:
            with self.lock:
                if keep["state"] == "publishing":
                    log.error("Could not finish keeping %s: %s. It is retried on the next start", target, exc)
                    return
                shutil.rmtree(stage, ignore_errors=True)
                if isinstance(exc, KeepCancelled) or not wanted():
                    return  # removed meanwhile, or stopping: an unfinished copy starts over on the next start
                detail = exc.detail if isinstance(exc, HTTPException) else exc
                keep.update(state="failed", error=str(detail))
                with suppress(OSError):
                    self.save()
                log.warning("Could not keep %s: %s. It stays a link to the original", target, detail)

    def publish_keep(self, record):
        """Replace the symlink with the finished copy. Callers hold the lock; the keep state is publishing."""
        keep = record["keep"]
        _, target = self.paths(record)
        stage = entry(target.parent, keep["stage"])
        current = identity(target)
        if current is not None and current != keep["snapshot"]["."]:
            if record.get("placeholder") and current[2] == stat.S_IFDIR:
                target.rmdir()  # empty placeholder of an interrupted publish
            elif current == record["snapshot"]["."]:
                target.unlink()  # the symlink being replaced
            else:
                raise ApiError(409, "conflict", f"{target} changed while it was being kept")
        if identity(target) is None:
            self.publish(record, stage / "entry", target)
        record["mode"], record["snapshot"] = "copy", keep["snapshot"]
        record.pop("placeholder", None)
        del record["keep"]
        self.save()
        with suppress(OSError):
            stage.rmdir()
        self.queue_update(target, "Modified")
        log.info("Kept %s: it no longer depends on the original", target)

    def recover_keeps(self):
        """Finish copies interrupted while replacing their symlink. Callers hold the lock."""
        for record in [r for r in self.state["shares"] if r.get("keep", {}).get("state") == "publishing"]:
            try:
                self.publish_keep(record)
            except (OSError, HTTPException) as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else exc
                log.error("Could not finish keeping %s: %s. It is retried on the next start", record["target"], detail)

    # --- Copies: who sees them, who may remove them, suspension and restore ----------------------------

    @staticmethod
    def root_of(record):
        return Path(record["target"]).parent

    def visible_copies(self, user_id, source, directory):
        """Active copies of the source in libraries the user can open, the user's own first. Callers hold the lock."""
        copies = [record for record in self.state["shares"]
                  if record["source"] == str(source) and record["phase"] in ("active", "removing", "creating")
                  and directory.can_access(user_id, self.root_of(record))]
        return sorted(copies, key=lambda record: record["recipient"] != user_id)

    def own_copy(self, user_id, source):
        return next((record for record in self.state["shares"]
                     if record["source"] == str(source) and record["recipient"] == user_id), None)

    def may_remove(self, user_id, record, directory):
        info = directory.library_at(Path(record["target"]))
        return record["recipient"] == user_id or bool(info and user_id in info.owners)

    def copy_state(self, user_id, source, directory):
        """What the user sees of the source's copies: received, borrowed, via, canReturn, library."""
        copies = self.visible_copies(user_id, source, directory)
        record = copies[0] if copies else None
        own = record if record and record["recipient"] == user_id else None
        info = directory.library_at(Path(record["target"])) if record else None
        return {"received": record is not None, "borrowed": bool(record and record.get("borrowed")),
                "via": directory.person(record["recipient"]) if record and record["recipient"] != user_id else None,
                "canReturn": any(self.may_remove(user_id, copy, directory) for copy in copies),
                "kept": self.kept(own),
                "canKeep": (record is None or own is not None) and self.can_keep(user_id, source, own, directory),
                "library": self.library_ref(info)}

    def covered(self, record, source, directory, active):
        """Whether every viewer of the record's library sees another active copy, or the original."""
        viewers = directory.viewers(self.root_of(record))
        return bool(viewers) and all(
            directory.can_access(user_id, source.parent)
            or any(other is not record and directory.can_access(user_id, self.root_of(other)) for other in active)
            for user_id in viewers)

    def suspend_redundant(self, source, directory, keep):
        """Suspend the source's copies that a new copy made redundant. Callers hold the lock."""
        for record in [r for r in self.state["shares"] if r["source"] == str(source) and r["phase"] == "active"]:
            active = [r for r in self.state["shares"] if r["source"] == str(source) and r["phase"] == "active"]
            if record is keep or "keep" in record or record["mode"] == "copy":
                continue  # suspending a kept copy would delete real data
            if not self.covered(record, source, directory, active):
                continue
            try:
                self.unlink_copy(record)
            except (OSError, HTTPException) as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else exc
                log.warning("Could not suspend the copy %s for %s, so its viewers see the item twice: %s",
                            record["target"], directory.name(record["recipient"]), detail)
                continue
            record["phase"] = "suspended"
            self.save()
            log.info("Suspended the copy %s for %s: everyone who can open it sees another copy",
                     record["target"], directory.name(record["recipient"]))

    def drop(self, record, directory):
        """Remove a copy, or close a suspended one, then restore copies it covered. Callers hold the lock."""
        source = Path(record["source"])
        if record["phase"] == "creating":
            self.recover_share(record)
        if record["phase"] == "suspended":
            self.state["shares"].remove(record)
            self.save()
        elif any(r is record for r in self.state["shares"]):
            self.remove(record)
        self.restore_suspended(source, directory)

    def restore_suspended(self, source, directory):
        """Restore the source's suspended copies that are no longer covered, if still allowed. Callers hold the lock."""
        for record in [r for r in self.state["shares"] if r["source"] == str(source) and r["phase"] == "suspended"]:
            active = [r for r in self.state["shares"] if r["source"] == str(source) and r["phase"] == "active"]
            if self.covered(record, source, directory, active):
                continue
            recipient, kind = record["recipient"], record["kind"]
            info = directory.library_at(Path(record["target"]))
            if record.get("borrowed"):
                lender = directory.library_at(source)
                allowed = bool(lender and directory.loan(recipient, lender.library.id))
                sender = None
            else:
                allowed = any(source.parent == root for root in directory.roots(record["owner"], kind))
                sender = record["owner"]
            allowed = allowed and info is not None and directory.receives(recipient, kind, info.library.id, sender)
            self.state["shares"].remove(record)
            self.save()
            if not allowed:
                log.warning("Closed the suspended copy %s for %s instead of restoring it: it is no longer allowed",
                            record["target"], directory.name(recipient))
                continue
            try:
                self.create(record["owner"], recipient, kind, source, Path(record.get("original", record["source"])),
                            directory, info.library, record.get("borrowed", False), restoring=True)
                log.info("Restored the copy %s for %s", record["target"], directory.name(recipient))
            except (OSError, HTTPException) as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else exc
                log.warning("Could not restore the copy %s for %s: %s", record["target"], directory.name(recipient),
                            detail)

    def unlink_copy(self, share):
        """Delete a copy's files after checking them against its snapshot. Callers hold the lock."""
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
        self.queue_update(target, "Deleted")

    def audit(self, directory):
        """Log copies that break the rules, items users see twice, and symlinks the service did not create."""
        with self.lock:
            records = [r for r in self.state["shares"] if r["phase"] == "active"]
            for record in records:
                info = directory.library_at(Path(record["target"]))
                who = directory.name(record["recipient"])
                if info is None:
                    log.warning("The copy %s for %s is outside the configured libraries", record["target"], who)
                elif record["recipient"] not in info.owners:
                    log.warning('The copy %s for %s is in "%s", which %s does not own', record["target"], who,
                                info.library.name, who)
            by_source = {}
            for record in records:
                by_source.setdefault(record["source"], []).append(record)
            for source, copies in by_source.items():
                for user_id in directory.enabled:
                    if user_id in directory.everything:
                        continue
                    places = [r["target"] for r in copies if directory.can_access(user_id, self.root_of(r))]
                    if directory.can_access(user_id, Path(source).parent):
                        places.append(source)
                    if len(places) > 1:
                        log.warning("%s sees %s more than once: %s", directory.name(user_id), Path(source).name,
                                    ", ".join(places))
            targets = {r["target"] for r in self.state["shares"]}
        for root in sorted(directory.all_roots()):
            try:
                children = list(root.iterdir())
            except OSError:
                continue
            for child in sorted(children):
                if child.is_symlink() and str(child) not in targets and not child.name.startswith(".jellyfin-share"):
                    log.warning("The symlink %s was not created by the sharing service. Remove it or check that it "
                                "does not duplicate a share", child)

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

    def create(self, owner, recipient, kind, source, original, directory, target_library=None, borrowed=False,
               restoring=False):
        """Link the source for the recipient. Callers hold the lock.

        Never links an item twice for a user: a recipient who has a copy keeps it, and one who sees another
        user's copy gets nothing (already_visible). A new copy suspends copies it makes redundant.
        """
        if directory.can_access(recipient, source.parent):
            raise ApiError(400, "invalid_recipient", f"{directory.name(recipient)} can already open this item")
        for share in list(self.state["shares"]):
            if (share["source"] == str(source) and share["recipient"] == recipient
                    and share["phase"] in ("creating", "removing")):
                self.recover_share(share)
        own = self.own_copy(recipient, source)
        if own is not None and own["phase"] == "active":
            if snapshot(Path(own["target"])) == own["snapshot"]:
                return
            raise ApiError(409, "conflict", f"This item is already linked for {directory.name(recipient)}, but "
                                            "the copy was modified. Restore it or unshare it first")
        others = [copy for copy in self.visible_copies(recipient, source, directory) if copy is not own]
        if others and not restoring:
            info = directory.library_at(Path(others[0]["target"]))
            where = f'"{info.library.name}"' if info else "another library"
            raise ApiError(409, "already_visible", f"{directory.name(recipient)} already sees this item in {where}, "
                                                   f"through the copy of {directory.name(others[0]['recipient'])}")
        if own is not None:
            # A suspended copy for a recipient who no longer sees another one: it is restored below.
            self.state["shares"].remove(own)
            self.save()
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
            if share["target"] == str(target) and share["phase"] in ("creating", "removing"):
                self.recover_share(share)
        # A suspended copy has no files, so its path is free. Its restore fails later and is logged.
        for share in self.state["shares"]:
            if share["target"] == str(target) and share["phase"] != "suspended":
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
        if not restoring:
            self.suspend_redundant(source, directory, share)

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
        self.unlink_copy(share)
        self.state["shares"].remove(share)
        self.save()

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
                        continue
                    # The original is gone, so suspended copies of it can never be restored.
                    for record in [r for r in self.state["shares"]
                                   if r["source"] == share["source"] and r["phase"] == "suspended"]:
                        self.state["shares"].remove(record)
                        self.save()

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
        with self.lock:
            self.recover_keeps()
        self.keeper.start()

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
        self.keep_wake.set()
        if self.keeper.is_alive():
            # A copy stops between files; an unfinished one starts over on the next start.
            self.keeper.join(5)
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
    if not request.url.path.startswith(("/plugin/v1/", PLUGIN_PREFIX + "/")):
        return await http_exception_handler(request, exc)
    code = getattr(exc, "code", None) or DEFAULT_CODES.get(exc.status_code, "error")
    message = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
    return plugin_error(exc.status_code, code, message, exc.headers)


@app.exception_handler(RequestValidationError)
async def report_invalid_request(request: Request, exc: RequestValidationError):
    if not request.url.path.startswith(("/plugin/v1/", PLUGIN_PREFIX + "/")):
        return await request_validation_exception_handler(request, exc)
    return plugin_error(400, "invalid_request", "The request is malformed")


@app.exception_handler(Exception)
async def report_internal_error(request: Request, exc: Exception):
    # Logged and re-raised by Starlette's error middleware; this only shapes the plugin's response.
    if request.url.path.startswith(("/plugin/v1/", PLUGIN_PREFIX + "/")):
        return plugin_error(500, "internal_error", "The sharing service hit an unexpected error. Check its logs")
    return PlainTextResponse("Internal Server Error", status_code=500)


@app.middleware("http")
async def protect_session_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/plugin/v1/", PLUGIN_PREFIX + "/")):
        response.headers["Cache-Control"] = "no-store"
    return response


class LibrarySetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    owners: list[str]
    receive: bool = True
    receiveFrom: list[str] | None = None
    lend: bool = False
    lendTo: list[str] | None = None
    lendKeep: bool | None = None
    lendUnlisted: bool | None = None


class LibrarySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    libraries: dict[str, LibrarySetting]
    ownerEditing: bool | None = None


class MyLibrarySetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    receive: bool = True
    receiveFrom: list[str] | None = None
    lend: bool = False
    lendTo: list[str] | None = None
    lendKeep: bool | None = None
    lendUnlisted: bool | None = None


class MyLibrarySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    libraries: dict[str, MyLibrarySetting]


class MyLibraryPreview(MyLibrarySettings):
    revision: int | None = None  # accepted for symmetry with PUT, never checked


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    showControls: bool | None = None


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


@app.post(PLUGIN_PREFIX + "/users/{user_id}/deleted", status_code=202)
def plugin_user_deleted(user_id: str, authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    deleted = normalize_id(user_id)
    if deleted is None:
        raise ApiError(400, "invalid_request", "The user must be a Jellyfin user ID")
    service.report_deleted_user(deleted)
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
    return service.save_library_settings(body.revision, library_settings(body), body.ownerEditing)


@app.post(PLUGIN_PREFIX + "/libraries/preview")
def plugin_preview_libraries(body: LibraryPreview, authorization: str | None = Header(default=None)):
    service = app.state.service
    service.check_plugin_token(authorization)
    return service.preview_library_settings(library_settings(body), body.ownerEditing)


def my_changes(body):
    changes = {}
    for key, value in body.libraries.items():
        library_id = normalize_id(key)
        change = value.model_dump(exclude_none=True)
        if library_id is None or library_id in changes or check_setting({"owners": [], **change}) is None:
            raise ApiError(400, "invalid_request", f"Invalid setting for library {key}. Library and user IDs must "
                                                   "be Jellyfin IDs, receiveFrom needs receive, and lendTo, "
                                                   "lendKeep, and lendUnlisted need lend")
        changes[library_id] = change
    return changes


@app.get(PLUGIN_PREFIX + "/me")
def plugin_me(authorization: str | None = Header(default=None),
              x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    with service.lock:
        return service.me_body(user_id, directory)


@app.put(PLUGIN_PREFIX + "/me/libraries")
def plugin_save_my_libraries(body: MyLibrarySettings, authorization: str | None = Header(default=None),
                             x_jellyfin_user_id: str | None = Header(default=None)):
    service, _, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.save_my_libraries(user_id, body.revision, my_changes(body))


@app.post(PLUGIN_PREFIX + "/me/libraries/preview")
def plugin_preview_my_libraries(body: MyLibraryPreview, authorization: str | None = Header(default=None),
                                x_jellyfin_user_id: str | None = Header(default=None)):
    service, _, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.preview_my_libraries(user_id, my_changes(body))


@app.get(PLUGIN_PREFIX + "/me/preferences")
def plugin_preferences(authorization: str | None = Header(default=None),
                       x_jellyfin_user_id: str | None = Header(default=None)):
    service, _, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.preferences(user_id)


@app.put(PLUGIN_PREFIX + "/me/preferences")
def plugin_save_preferences(body: Preferences, authorization: str | None = Header(default=None),
                            x_jellyfin_user_id: str | None = Header(default=None)):
    service, _, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.save_preferences(user_id, body.model_dump(exclude_none=True))


def library_settings(body):
    settings = {}
    for key, value in body.libraries.items():
        library_id = normalize_id(key)
        setting = check_setting(value.model_dump(exclude_none=True))
        if library_id is None or setting is None or library_id in settings:
            raise ApiError(400, "invalid_request", f"Invalid setting for library {key}. Library and user IDs must "
                                                   "be Jellyfin IDs, receiveFrom needs receive, and lendTo, "
                                                   "lendKeep, and lendUnlisted need lend")
        settings[library_id] = setting
    return settings


@app.api_route("/plugin/v1/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
def plugin_v1_gone(rest: str):
    raise ApiError(410, "api_version_unsupported",
                   "This sharing service speaks plugin API v2. Update the Jellyfin Share plugin to 0.8.0.0 or later")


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


@app.get(PLUGIN_PREFIX + "/borrows/{item_id}")
def plugin_borrow_info(item_id: str, authorization: str | None = Header(default=None),
                       x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.borrow_info(user_id, item_id, directory)


@app.put(PLUGIN_PREFIX + "/borrows/{item_id}")
def plugin_borrow(item_id: str, authorization: str | None = Header(default=None),
                  x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.borrow(user_id, item_id, directory)


@app.put(PLUGIN_PREFIX + "/borrows/{item_id}/keep")
def plugin_keep(item_id: str, authorization: str | None = Header(default=None),
                x_jellyfin_user_id: str | None = Header(default=None)):
    service, directory, user_id = member_context(authorization, x_jellyfin_user_id)
    return service.borrow(user_id, item_id, directory, keep=True)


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
