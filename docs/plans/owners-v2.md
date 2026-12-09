# Plan: explicit owners and plugin API v2 (status: released 2026-12-09 in sidecar 3.0.0)

Targets sidecar 3.0.0 and plugin 0.8.0.0. The contract is `docs/plugin-api.md` (v2). Where this file and that one
differ, the API doc wins.

## Why

The scenario that started it: Giulio lends, Samu owns a library, and tmp only views Samu's library. Copies were
tracked per user while visibility is per library, so tmp could "borrow" a film he already saw (a silent no-op that
answered "Returned"). Samu could not remove what tmp borrowed into his library, and giving a user access to
someone's library could stop the owner from borrowing.

## Decisions (with the user, 2026-12-09)

- **Owners and viewers.** Not who can open a library, but who owns it. Owners share from it, receive, and borrow into
  it. Viewers see everything in it, including what owners received or borrowed, and change nothing. Giving Carol
  access to Bob's library makes her a viewer and never takes anything from Bob.
- **No automatic mode.** Every library must be configured, with an explicit owner list (several owners allowed,
  all-library users allowed). A new library is inert until configured. The settings page suggests an owner when
  exactly one user can open it. Upgrading converts the old modes once (see the API doc).
- **Shares and borrows only into owned libraries.** A user who owns no receiving library of the kind receives
  nothing. The share dialog shows, as stacked avatars (GitHub style, spreading out on hover), everyone who will see
  the copy.
- **Settings lists.** "Receives from" and "Lends to" list every user. Ineligible users are shown disabled with the
  reason (`owns_no_library`, `opens_library`, `all_libraries`, `no_receiving_library`).
- **No duplicates.** Nobody gets an item they already see (`409 already_visible`). When a new copy makes another
  copy redundant, because every viewer of that copy's library sees the new one, the other copy is suspended (link
  removed, record kept). It is restored when the covering copy goes away, if it would still be allowed then.
  Otherwise it is closed and logged. It is suspended only when every viewer of its library is covered.
- **Only operations move files.** Share, borrow, unshare, and return suspend and restore. Changes to settings,
  users, or access never do: rule-breaking copies are logged instead (at startup and after each changed re-read),
  together with duplicates and symlinks the sidecar did not create. Hardlinks made by hand are not detected, which
  would need a scan of every file.
- **Removing copies.** The copy's recipient and the owners of the library it is in can return it. The owners of the
  original revoke it with unshare. Viewers cannot.
- **Existing installs** are left as they are. The administrator fixes what the log reports.
- **API v2.** The settings shape changes incompatibly, so the routes move to `/plugin/v2/`. Sidecar 3 answers
  `/plugin/v1/*` with `410 api_version_unsupported`.

## Progress

- Sidecar 3.0.0, released 2026-12-09: model, migration, suspension and restore, audit, v2 routes, client (viewer
  stacks, via and paused states, Return only when allowed, larger Borrow dialog, search icon, light theme), tests
  (152, including a fake-DOM smoke test of the client).
- Plugin 0.8.0.0 (its session): v2 paths, settings page with owner checkboxes, unconfigured state and suggestion,
  eligibility lists with reasons. Full e2e green against this sidecar, including suspension and restore, in both
  themes. Released as v0.8.0.0 (plugin commit 17c8961) after a rerun against sidecar v3.0.0.

## User settings (sidecar 3.1.0, plugin 0.9.0.0), decided and released 2026-12-09

- A Jellyfin Share entry in each user's preferences menu (added by client.js to `#myPreferencesMenuPage`'s first
  `.verticalSection`, after `.lnkControlsPreferences`. Jellyfin 12.4 re-creates the page on every visit, so the
  client re-adds it on every route change).
- Owners change receiving and lending (not owners) of the libraries they own, with a live summary (owners,
  viewers, receives shares for, can borrow) from a preview. The admin can turn this off (`ownerEditing`, default on).
  Several owners may edit; a stale revision is a conflict.
- Anyone can hide the Share and Borrow buttons (`showControls`). This only changes the UI: they still receive.
- The README warns against libraries with several users.
