# Plan: keep a borrowed copy (status: released 2026-12-24 in sidecar 3.4.0 and plugin 0.11.0.0)

Targets sidecar 3.4.0 and plugin 0.11.0.0. The contract is `docs/plugin-api.md` (v2, additive changes only). Where
this file and that one differ, the API doc wins.

## Why

A borrow is a symlink when the borrower's library is on another filesystem (`LINK_MODE=auto`) or when
`LINK_MODE=symlink`. When the owner deletes the original, the sidecar notices after the fact and removes the
borrow, so the borrower loses the film. With hardlinks the borrower already keeps the files.

## Options considered (with the user, 2026-12-24)

- **Copy when the original is deleted** (copy-on-delete). Rejected: the sidecar notices deletions after the files
  are gone. Only deletions through Jellyfin could be intercepted (by the plugin), and they would block until tens of
  GB are copied. Radarr/Sonarr upgrades would trigger useless copies.
- **Keep = copy up front** (chosen). The borrower asks to keep a borrow; the sidecar copies the files into the
  borrower's library and replaces the symlink. Works however the original is deleted. Costs disk space at once.
- **Hardlink reserve on the owner's filesystem**: a hidden hardlink of the original, copied to the borrower only
  after a deletion. No space until then, but it writes into the owner's storage and the owner's space is freed only
  after the copy. Kept for later as an optimisation of the same copy machinery.

## Decisions

- **Borrows only.** Shares stay links. Extend later if needed.
- **The lending library allows it.** New library setting `lendKeep` (default off, only with `lend: true`). Set by
  administrators in the plugin and by owners on their settings page. Turning it off later moves no files: kept
  copies stay.
- **The borrower chooses per item**, with a Keep button on a borrowed item (catalog and item page). `PUT
  /plugin/v2/borrows/{itemId}/keep` borrows first when needed, then starts the copy.
- **Only for symlink borrows.** A hardlink borrow already survives the original: `canKeep` is false and the button
  is hidden.
- **The copy runs in the background.** The route answers at once with `kept: "copying"`. The symlink keeps working
  meanwhile. The copy goes into a stage folder (`.jellyfin-share-<id>`, ignored by Jellyfin), then the symlink is
  removed and the stage moved in its place. A restart starts the copy over. Free space is checked first
  (`507 insufficient_space`). A failed copy keeps the symlink borrow and reports `kept: "failed"`; Keep retries.
- **A kept copy is independent.** Upgrades of the original are not followed: return and borrow again for the new
  version. It is never suspended (that would delete real data); it can still suspend other copies.
- **Removing it.** Before the original is deleted, the owners of the original can still revoke it with unshare.
  After that the record stays as a borrow without original: the borrower and the owners of the library it is in
  return it with the usual routes, which delete its files. It does not become an untracked file, because users
  cannot delete media.
- Record: `mode: "copy"`, with `keep: {"state": "copying"|"failed", "error"}` while not done. Not watched by the
  missing-originals cleanup.

## Work

1. API doc (this repo): setting `lendKeep`, fields `kept` and `canKeep`, route `PUT /borrows/{itemId}/keep`, error
   `insufficient_space`, filesystem conventions.
2. Plugin (its session): forward `PUT JellyfinShare/Borrows/{itemId}/Keep` with the change timeout; settings page
   checkbox "Allow keeping" under lending, sent back as `lendKeep`; e2e: keep a symlink borrow, delete the original,
   the copy stays and plays; return deletes it.
3. Sidecar: setting, record mode `copy`, background copier with cancellation (return or unshare while copying),
   recovery at start, free-space check, never suspend kept copies, fields in responses, client Keep button and
   progress state, owner settings toggle, README (Hardlinks and symlinks table). Tests.

## Progress

- 2026-12-24: plan and API doc.
- 2026-12-24: plugin points 1-3 done in its session (not committed). Sidecar done, not committed: setting, record
  `mode: "copy"` with `keep` state, keeper thread (`process_keeps`, cancelled between files, restarted after a
  restart), `recover_keeps` for an interrupted swap, kept copies never suspended, fields, client Keep button (no
  polling: progress shows when the catalog is reopened) and owner toggle, README. Tests: 182 (tests/test_keep.py).
  Plugin e2e (run-deletion.sh, real Jellyfin 12.4, symlink mode) green. Released as sidecar v3.4.0 and plugin
  v0.11.0.0 (plugin commit 102f6a3).

## To verify while implementing

- Jellyfin 12.4 skips `.jellyfin-share-<hex>` folders while a copy runs in them for minutes (its ignore patterns
  should cover hidden folders).
- Copy files with their metadata (`shutil.copy2`), and a series folder of thousands of files within the lock rules:
  copy without holding the service lock, take it only to publish.
