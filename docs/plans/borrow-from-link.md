# Plan: borrow from a link, and unlisted lending (status: released 2026-12-24 in sidecar 3.5.0 and plugin 0.12.0.0)

Targets sidecar 3.5.0 and plugin 0.12.0.0. The contract is `docs/plugin-api.md` (v2, additive changes only). Where
this file and that one differ, the API doc wins.

## Why

With one Jellyseerr (Seerr) instance, availability is global: Seerr scans every enabled Jellyfin library with its
admin account and marks a title available whoever owns it (`server/lib/scanners/baseScanner.ts`, one Media row per
tmdbId). When Bob opens a film Alice already has, he cannot request it, and "Play on Jellyfin" opens a page he
cannot see.

## Options considered (with the user, 2026-12-24)

- **Intercept the request in Seerr.** Not possible: Seerr shows no Request button on available titles, its webhooks
  have no event for that, and it has no plugins.
- **Give any title of any library to whoever asks.** Rejected: personal libraries hold more than downloads (home
  videos), the sidecar cannot tell what came from Seerr, and owners would lose the choice of lending.
- **A: lend as today.** Works with this feature, but lending shows the whole library in the catalog.
- **B: unlisted lending** (chosen). A library can lend without appearing in the catalog: borrowing works only from a
  direct link to an item, such as Seerr's Play button.

## Decisions

- **The link.** Seerr's Play URL is `<host>/web/index.html#!/details?id=<jellyfinMediaId>&context=home&serverId=…`
  (`server/entity/Media.ts`, `setPlexUrls()`), the ID of the original. client.js recognizes the details page of an
  item the user cannot open and asks the sidecar whether it can be borrowed. If so it shows a dialog with Borrow
  (and Keep). Otherwise nothing changes: Jellyfin's own behavior.
- **Permission is unchanged.** Only libraries lent to the user (`lend`, `lendTo`), listed or not. Libraries that do
  not lend stay closed to links too. The link mode only decides how the copy is made; Keep applies as usual.
- **`lendUnlisted`** (default off, only with `lend: true`): the library lends but is left out of `GET /catalog`, and
  `GET /catalog/{id}` answers `403 not_lendable`. Borrow, keep, and return by item ID work as for listed libraries.
- **New `GET /plugin/v2/borrows/{itemId}`**: the borrow state of one item, with its name and year, or the borrow
  errors. For the dialog.

## Work

1. Verify on Jellyfin 12.4 (plugin session): what Jellyfin Web does on the details page of an item the user cannot
   open (including Seerr's `index.html#!/` form), and a reliable signal for client.js.
2. API doc (this repo).
3. Plugin: forward `GET JellyfinShare/Borrows/{itemId}`; settings page checkbox "Only through links" under lending,
   sent as `lendUnlisted`; e2e: unlisted library hidden from the catalog, borrow through the details link.
4. Sidecar: setting, catalog filter, new route, client detection and dialog, owner toggle, README (Seerr section).

## Progress

- 2026-12-24: plan. Seerr source checked (URL format, global availability). Plugin session verified on Jellyfin
  12.4: an inaccessible or unknown item gives an empty details page, getItem rejects with status 404, and the
  `#!/` link is rewritten to `#/details`. Sidecar: 186 tests (tests/test_link.py). Plugin e2e found a same-tab case
  (Jellyfin rewrites back to the URL already open, so the route check forces a run on `#!/` hash changes) and folder
  IDs answering 400; both fixed, run.sh green (plugin commit fd08ce8).

