# Plan: borrowing (status: in progress since 2026-12-09)

Decided 2026-12-09: model A, self-service lending. Today an owner pushes an item to a recipient. Borrowing lets a
recipient pull an item from a library that has been opened to them for lending, without asking each time. The
filesystem result is the same as a share: a link in the borrower's receiving library. No request/approval flow
(model B) in this round. If it comes later, it would be a `lend` mode such as `"ask"`.

Scope: sidecar 2.3.0 (this repo) and plugin 0.7.0.0 (`~/projects/jellyfin-share-plugin`). The Web client
(`app/static/client.js`) lives in this repo, so the borrowing UI is sidecar work. The plugin forwards routes and
edits settings. Everything is additive within API v1.

The points marked **[decide]** were settled on 2026-12-09 with the proposed default. The contract is in
`docs/plugin-api.md` ("Lending" and the catalog, borrows and received routes). Where this plan and that file
differ, the API doc wins. Notable change: the setting is `lend: bool` + optional `lendTo` (mirroring
`receive`/`receiveFrom`), not `lendTo: "everyone"`.

## Concepts

- **Lending library**: a movie or series library whose setting has `lendTo`. Lending is off by default
  (`lendTo` absent), so upgrading changes nothing.
- **Borrower**: an enabled user listed in `lendTo` (or any enabled user with `"lendTo": "everyone"`) who cannot
  already open the library and is not an all-libraries user. Those users never receive, as with shares.
- **Borrow**: a share record created by the borrower. Same link, marker, cleanup, recovery and deletion protection
  as a share. Owners of the lending library see it in their share dialog, with the borrower as a recipient, and can
  revoke it with the existing unshare.
- **Return**: the borrower removes their own borrow.

**[decide] Who enables lending.** Proposed: administrators, in the plugin's library settings, like ownership and
receiving today. Alternative: each library owner from the Web client. That needs an owner-scoped settings route
and UI, and a rule for libraries with several owners. Possible later.

**[decide] Granularity.** Proposed: whole library. Per-item exclusions could come later as a separate list in the
state file.

**[decide] Returning plain shares.** Proposed: "Return" removes any share the user received, not only borrows. It
costs nothing extra and fixes the current gap that a recipient cannot drop an unwanted share. If not, restrict
return to `borrowed` records.

**[decide] Target library for a borrow.** `receiveFrom` filters who may push into a library. A borrow is pulled
by the borrower, so that consent is already given. Proposed: among the borrower's receiving libraries of the kind
(`receive: true`), prefer one whose `receiveFrom` accepts an owner of the lending library (keeps per-sender
routing), else any receiving library, with the usual tie-break (fewest users, then name). No receiving library →
`no_target_library`. Alternative: apply `receiveFrom` strictly as for shares.

## Sidecar (this repo)

### 1. Setting and directory
- `check_setting` / `LibrarySetting`: optional `lendTo`, either `"everyone"` or a sorted list of user IDs (the
  same validation as `receiveFrom`). An empty list means nobody. Deleted or disabled IDs stay and are ignored.
- `build_directory`: compute `lending: user id -> [Library]` (lending libraries the user may borrow from, as
  defined above) and add `lendsTo: [{id, name}]` to each library in the report (the effective borrowers).
- Problems: none new. Lending a library that has no owner is allowed, because the files are still there and no
  owner is needed to create the link. **[decide]** Alternatively, report `no_owner_for_lending` and disable it.
- `GET /plugin/v1/libraries` adds top-level `"features": ["lend"]`, so the plugin can show the control only for
  sidecars that support it. Older sidecars reject `lendTo` with `400 invalid_request`.

### 2. State
- Share records get optional `"borrowed": true`. `owner` stays "the user who created the record", which is the
  borrower for a borrow. `owner` is only validated today, not used for permission checks (`change()` matches on
  `source` + `recipient`), so this is safe. Check again before implementing.
- `load_state` validates `borrowed` as a bool when present. No state version bump: `load_state` checks only known
  fields, so an older sidecar loads the state after a downgrade and treats borrows as ordinary shares (checked
  against 2.2.0, 2026-12-09).

### 3. Catalog
`GET /plugin/v1/catalog?libraryId=&search=&startIndex=&limit=` with `X-Jellyfin-User-Id`.

- Without `libraryId`: `{"libraries": [{id, name, kind, owners: [{id, name}]}]}`, the libraries the user may
  borrow from.
- With `libraryId`: one page of `{"items": [{id, name, year, kind, borrowed}], "total"}` for that library.
- Items come from Jellyfin with the API key and no `userId`
  (`/Items?ParentId=<libraryId>&Recursive=true&IncludeItemTypes=Movie,Series&SearchTerm=&StartIndex=&Limit=&Fields=Path,ProductionYear&SortBy=SortName`).
  The borrower cannot see these items as themself. That is the point, so this route is the one place where items
  outside the acting user's access are read. Restrict it strictly to libraries in `directory.lending[user]`.
- Return only originals: drop items whose path is a share target or a symlink, and items outside the library's
  usable locations. Shares the lending library itself received are not re-lent.
- `borrowed`: `true` when an active or removing record exists from this item's source to this user (borrowed or
  shared).
- Layout is not checked per item (too costly). The borrow route reports `layout_not_shareable` as share does.
- `limit` capped at 100. Errors: `not_lendable` (403) when the library is not lent to the user, plus the usual
  ones.

### 4. Borrow and return
- `PUT /plugin/v1/borrows/{itemId}`: `itemId` is the lending library's item (movie or series; episodes and
  seasons resolve to the series). Look the item up without `userId`, check that it lies in a library lent to the
  user, then reuse `owner_entry`'s path logic (refactor it so the "which roots" part is a parameter instead of
  `directory.roots(user_id)`) and `check_dedicated_entry`. Then `create(...)` with `borrowed=True` and the target
  library chosen as above. Answers `{"itemId", "kind", "borrowed": true, "library": {id, name}}`. Idempotent.
- `DELETE /plugin/v1/borrows/{itemId}`: same item ID (from the catalog). Removes this user's record for that
  source. Idempotent, 200 if nothing to remove. Works even if the library is no longer lent, so a borrow can
  always be returned.
- Return from the borrowed copy's page: `GET /plugin/v1/received/{itemId}` with the item ID **in the borrower's
  library**. Resolves the path to a share `target` and answers `{"itemId", "kind", "from": {id, name},
  "borrowed", "sourceItemId"}`, or `404 not_received`. `DELETE` on the same route returns it (borrows always,
  plain shares per the decision above).
- Serialization: all under `self.lock`, as `change()` does. Timeouts as for share (≥ 60 s).

### 5. Web client (`app/static/client.js`)
- **Entry point [decide]**: proposed: a second floating button, "Borrow", shown on the home page and library
  views when `GET /JellyfinShare/Catalog` lists at least one library. Cache that answer for the session and
  re-check on login. Alternative: an entry in the user menu (harder to inject robustly).
- **Catalog dialog**: library selector (name + owners), search box (debounced), poster grid with paging or
  infinite scroll. Each tile has a Borrow / Return toggle and an error line. Same styling as the share dialog.
  Posters: `Items/{id}/Images/Primary?maxHeight=…` through `client.getUrl`. Verify that Jellyfin 12.4 serves them
  to a user without library access (image routes have historically been anonymous). If not, the plugin proxies
  them (see the plugin section).
- **Item page of a received item**: today the share button shows and then fails with `not_owner`. Call
  `GET /JellyfinShare/Received/{id}` first. If it is received, show "Return" (or "Remove") instead of "Share".
- **Compatibility**: with an older plugin, the new routes answer a 404 **without** `code`. Today the client reads
  that as "plugin not installed" (see the plugin's CLAUDE.md). For the borrow routes, treat any 404 without
  `code` as "borrowing unavailable" and hide the UI, without falling back to anything.

### 6. Docs and release
- `docs/plugin-api.md`: `lendTo`, `lendsTo`, `features`, the catalog, borrows and received routes, and the new
  codes (`not_lendable`, `not_received`). Trust model: the catalog route reads items the user cannot open. The
  sidecar must restrict it to lent libraries, and the plugin must pass the verified user.
- README: a "Borrowing" section under Usage and the settings description.
- Tests (`tests/`): setting validation and preview, directory `lending`/`lendsTo` (excluded users, all-libraries
  users, disabled users), catalog filtering (non-lent library → 403, share targets and symlinks hidden, paging),
  borrow create, idempotence, layout errors and target choice, return via both routes, owner revoke of a borrow,
  `load_state` with `borrowed`. Add `node --check` for the client.
- Release 2.3.0, then the compose examples.

## Plugin (`~/projects/jellyfin-share-plugin`, for its session)

Hand this section to the plugin session. It edits only its own repo.

1. **Forwarding routes** in `JellyfinShareController` via `SidecarClient`, for authenticated users, with the
   verified user ID in `X-Jellyfin-User-Id`, as the item routes do:
   - `GET /JellyfinShare/Catalog` (forward the query string: `libraryId`, `search`, `startIndex`, `limit`)
   - `PUT` / `DELETE /JellyfinShare/Borrows/{itemId}`
   - `GET` / `DELETE /JellyfinShare/Received/{itemId}`

   Use the same error mapping as today: sidecar 401 → 503 `plugin_not_configured`, every 404 with a `code`, and
   `not_found` from an older sidecar passed through so the client hides borrowing.
2. **Settings page** (`configPage.html`): per library, a "Lend to" control (nobody / everyone / chosen users),
   modelled on the `receiveFrom` sender choice, shown only when the `GET` response has `"lend"` in `features`.
   Show `lendsTo` in the preview. Keep `lendTo` when saving: today the page rebuilds each setting from its own
   fields, so an old page would drop `lendTo` (which falls back safely to "not lent"). The new page must send it
   back.
3. **Images, only if needed**: if Jellyfin 12.4 does not serve `Items/{id}/Images/Primary` to a user without
   access to the library, add `GET /JellyfinShare/Catalog/{itemId}/Image`, which checks with the sidecar (a
   route to add then, for example `GET /plugin/v1/catalog/items/{itemId}`) that the item is in a library lent to
   the user, then streams the image through Jellyfin's image services.
4. **Deletion guard**: no change. Borrows are symlink shares in a folder with the `.jellyfin-share` marker. Add a
   test case anyway.
5. **Refresh**: no change. Lending settings live in the sidecar and apply at once.
6. Tests (controller forwarding, config page `lendTo` round trip, feature hiding), e2e borrow → return in
   `tests/e2e/run.sh`, release 0.7.0.0, and manifest.

## Order of work

1. Settle the **[decide]** points and update this file.
2. Sidecar: setting + directory + `features` → `docs/plugin-api.md` (the contract first, so the plugin session
   can start) → catalog → borrow/return → received → client → tests → README → release 2.3.0.
3. Plugin, in parallel once the API doc is merged: routes → settings page → (image proxy if needed) → e2e →
   release.
4. Joint e2e: lend a library to Bob, Bob borrows a movie and a series, Alice sees Bob in her share dialog and
   revokes one, Bob returns the other, and deletion protection holds on the borrowed copy.

## Risks and checks

- **Privacy**: the catalog reveals titles to users who could not see them before. Off by default. Explicit per
  library. Document it in the settings help text.
- **Large libraries**: the catalog is paged and searched in Jellyfin, never loaded in full.
- **Item ID across libraries**: a hardlink or symlink copy gets a new Jellyfin item ID in the borrower's library.
  That is why there are two ways to return: by lending item ID (catalog) and by received item ID (item page).
- **Jellyfin rescans**: after a borrow, the borrower's library gets the existing update notification (as for
  shares), so the item appears after the scan, not instantly. Say so in the UI ("Appears in <library> shortly").

## Progress

- 2026-12-09, sidecar: settings, directory, catalog, borrows, received, client, tests and README done in the
  working tree. Not committed or released yet. Waiting for the plugin e2e.
- 2026-12-09, plugin 0.7.0.0 (from its session): done, not committed. Unit tests, run-libraries.sh, run.sh against
  this working tree on Jellyfin 12.4, browser.mjs with this client.js (borrow from the catalog, return from the
  item page, owner revokes) and run-deletion.sh (a borrowed symlink is protected) all pass. Release order: sidecar
  2.3.0 first, then plugin v0.7.0.0.
- Posters (checked by the plugin session on 12.4): `Items/{id}/Images/Primary` answers 200 without an
  Authorization header, even for a user without access, and 404 with that user's token in the header. The client
  therefore uses a plain `<img src>` built with `ApiClient.getUrl`, never `fetch`. No proxy for now. If a future
  Jellyfin release requires authentication for images, add the proxy (plugin section, point 3).
