# Plugin API (v2)

The API the Jellyfin plugin (`jellyfin-share-plugin`) uses to forward share operations to this sidecar. This repo owns it: the plugin treats this file as the source of truth.

Since sidecar 2.0.0 the plugin is required and is the only client. Since sidecar 3.0.0 the API is v2, under `/plugin/v2/`. It replaces v1: library settings name their owners explicitly, a library without settings is inert, and shares and borrows go only into libraries their recipients own. Sidecar 3.0.0 answers every `/plugin/v1/` route with `410 api_version_unsupported`; the plugin must then ask the administrator to update it. A plugin that speaks v2 and gets `404 not_found` from `/plugin/v2/status` must ask for sidecar 3.0.0 or later.

## Trust model

- The plugin authenticates the Jellyfin user itself and passes the verified user ID. The sidecar trusts that ID because the request carries the shared token.
- The sidecar still checks everything else itself: that the user owns the item's library (see [Libraries](#libraries)), that the item is an original entry inside it, that the recipient can receive it, and every filesystem invariant. A plugin bug can at most make a user act as another user, or change library settings as an administrator would. It cannot reach paths outside Jellyfin's movie and series libraries.
- The library routes change who may share. The plugin must serve them to Jellyfin administrators only.
- Users, libraries, and item paths are still read from Jellyfin with `JELLYFIN_API_KEY`. Items are looked up as the acting user (`GET /Items/{id}?userId=…`). Jellyfin applies that user's library access to the lookup (verified on 12.4.0), so an item the user cannot see is reported as `item_unavailable`. The catalog and borrow routes are the exception: see [Lending](#lending).

## Network and configuration

- Base URL: the plugin's `SidecarUrl`, for example `http://jellyfin-share:8000`. All routes are under `/plugin/v2/`.
- Reach the sidecar only over the internal network. Do not publish its port.
- Shared token: the sidecar reads `PLUGIN_TOKEN`: 32 to 512 characters from `A-Z a-z 0-9 . _ ~ + / = -`, for example `openssl rand -hex 32`. The plugin stores the same value in its configuration. A missing or invalid token stops the sidecar at startup.

## Requests

Every request carries:

| Header | Value |
|---|---|
| `Authorization` | `Bearer <PLUGIN_TOKEN>` |
| `X-Jellyfin-User-Id` | ID of the authenticated Jellyfin user. Item, catalog, borrow, and received routes. |

IDs (users, items, and libraries) are Jellyfin GUIDs, accepted as 32 hex digits (`Guid.ToString("N")`) or in the dashed form, in either case. Responses always use 32 lowercase hex digits. A library ID is the library's item ID, `ItemId` in `GET /Library/VirtualFolders`.

Users appear in responses as `{"id", "name"}`. A user who is no longer a Jellyfin user, for example the recipient of a copy whose account was deleted, appears as `{"id", "name": "deleted user <id>", "deleted": true}` (since 3.3.0). Show a translated label instead of `name` then, and no avatar image. `deleted` is absent for existing users, disabled ones included.

Item routes (`/items/…`) answer `403 not_participant` for users who own no library. The catalog, borrow, received, and `/me` routes accept any enabled user.

Only `PUT /plugin/v2/libraries`, `POST /plugin/v2/libraries/preview`, `PUT /plugin/v2/me/libraries`, `POST /plugin/v2/me/libraries/preview`, and `PUT /plugin/v2/me/preferences` take a request body, as JSON with `Content-Type: application/json`. Responses are JSON and carry `Cache-Control: no-store`.

Share, unshare, borrow, and return operations are serialized in the sidecar and can take a while for large folders (one hardlink per file). Use a timeout of at least 60 seconds for `PUT` and `DELETE`.

Users with access to all libraries are called **all-library users** below. They see every original already, so they never receive, borrow, or count as a viewer of a copy.

## Libraries

Every movie and series library is configured by an administrator in the plugin. The sidecar stores the settings in its state volume and is the only copy: the plugin reads and writes them through the library routes and stores nothing itself. Settings use IDs, so renaming users changes nothing. Jellyfin gives a library a new ID when it is renamed, or removed and added again under another name: when a configured library disappears and a library that is not configured appears with exactly the same folders, the sidecar moves the setting to the new ID, increases `revision`, and logs it (since 3.3.0).

- **Not configured**: a library without a setting. It is inert: nobody shares from it, it receives nothing, and it lends nothing. `GET /plugin/v2/libraries` reports it with the problem `unconfigured` and `suggestedOwners`: the only user who can open it, if exactly one non-all-library user can, else empty. New libraries start here.
- **Owners** (`owners`): the users the administrator marks as owners, among those who can open the library (all-library users included). Owners share the library's items, unshare them (any owner can unshare what another owner shared), and receive into it. Everyone else who can open the library is a **viewer**: they see everything in it, including what its owners received or borrowed, and change nothing. An empty list is allowed: the library is configured but has no owner.
- An owner who is deleted, disabled, or has no access is ignored and reported as a problem. The other owners still count.
- **Owner editing** (since 3.1.0): unless the administrator turns it off (`ownerEditing: false`), owners can change receiving and lending of the libraries they own themselves, through the `/me` routes. Only administrators choose owners.
- Shares already made stay in place when settings change. The current owners manage them.

**Receiving.** A library with `receive: true` receives shares for its owners: from every user, or, when `receiveFrom` lists user IDs, only from those users. The sender is the acting user who shares. A share for a recipient goes into a library of the same kind that the recipient **owns** and that receives from the sender: the one the fewest users can open, then the first by name. Users who own no such library cannot receive from that sender. Everyone who can open the target library sees the share: the dialog shows them (`viewers`).

**Recipients.** The recipients of an item are the enabled users, other than all-library users, who own a library that receives from the acting user, except the acting user and anyone who can open the item's library.

### Lending

Lending is off by default. A library with `lend: true` lends to every enabled user, or, when `lendTo` lists user IDs, only to those users. A user may **borrow** from it when they are enabled, not an all-library user, cannot open the library, are allowed by `lendTo`, and own a library of the same kind with `receive: true` and a `receiveFrom` that is not empty. A borrow goes into one of those libraries: the ones whose `receiveFrom` accepts an owner of the lending library come first, then the one the fewest users can open, then the first by name. `receiveFrom` does not block a borrow: the borrower asked for it.

`lendTo` decides who may borrow, not who sees the borrow: viewers of the borrower's library see it too.

**Unlisted lending** (since 3.5.0). A library with `lend: true` and `lendUnlisted: true` lends without appearing in the catalog: `GET /plugin/v2/catalog` leaves it out and `GET /plugin/v2/catalog/{libraryId}` answers `403 not_lendable`. Its items can still be borrowed, kept, and returned by item ID, for example from a direct link to the item such as Seerr's "Play on Jellyfin" button, through `GET /plugin/v2/borrows/{itemId}`. Who may borrow is decided as for any lending library.

The catalog and borrow routes read items of the lending library as a user who can open it, not as the acting user, who cannot. They are the only routes that reveal items outside the acting user's access, and only from libraries lent to them. Only original entries are lent: shares the lending library itself received are not listed and cannot be borrowed.

Owners of the lending library see the borrower among the item's recipients, with `borrowed: true`, and can remove the borrow with the usual unshare.

### Keeping

Since 3.4.0. A borrow that is a symlink disappears when its original is deleted. A library with `lend: true` and `lendKeep: true` lets borrowers **keep** what they borrow from it: the sidecar copies the files into the borrower's library and replaces the symlink with the copy, so the borrower still has the item after the original is deleted. The copy takes disk space in the borrower's library.

- Only symlink borrows can be kept. A hardlink borrow already keeps its files when the original is deleted: it reports `canKeep: false`.
- The borrower asks with `PUT /plugin/v2/borrows/{itemId}/keep`. The copy runs in the background, and the symlink keeps working until the copy replaces it. Progress is in `kept`: `null` (not kept), `"copying"`, `"failed"` (the borrow is still a symlink, and keeping again retries), or `"kept"`.
- A kept copy is independent of the original: later changes to the original, such as an upgraded file, are not copied. It is never suspended, though it can make other copies redundant.
- It is removed like any copy: the owners of the original can unshare it while the original exists, and the borrower and the owners of the library it is in can return it. Removing it deletes its files. After the original is deleted it stays a borrow, so it can still be returned.
- Turning `lendKeep` off keeps the copies already kept, and lets copies in progress finish.

### Copies, duplicates, and suspension

A **copy** is the link a share or a borrow creates. It belongs to its recipient (the borrower, for a borrow). A user **sees** a copy when they can open the library it is in.

- **No duplicates for the requester.** A share or borrow for a user who already sees a copy of the item, their own or another user's, creates nothing. For their own copy the route succeeds without changes. For another user's copy it answers `409 already_visible`.
- **Suspension.** When a new copy goes into a library, other copies of the same item may become redundant: a copy is redundant when every non-all-library user who can open its library also sees another copy or can open the original's library. The sidecar then **suspends** it: it removes the link and keeps the record, with `suspended: true`. For example, Carol owns a library that holds her borrow of a film, and also views Bob's library. When Bob borrows the same film, Carol's link is suspended, because she sees Bob's copy.
- **Restore.** When a copy is removed (unshare, return, or a deleted original), the sidecar restores each suspended copy of the item that is no longer redundant, into the same library, if it would still be allowed now (the library still lends to the borrower, or the sharer still owns the original; the recipient still owns the target library and it still receives). Otherwise the record is closed and logged. Removing a suspended copy (unshare, return) closes its record without touching files.
- Only these operations suspend and restore. Changes to users, access, or settings never move files: copies that break the rules after such a change stay where they are and are reported in the sidecar log.

**Removing a copy.** The owners of the library a copy is in, and its recipient, can return it (`DELETE /plugin/v2/borrows/…` or `/received/…`). The owners of the original remove it with unshare. Viewers cannot remove it.

## Endpoints

### `GET /plugin/v2/status`

Checks the token and reports whether the sidecar has loaded users and libraries from Jellyfin. Use it for the plugin's connection test. `GET /health` stays unauthenticated and only reports that the process is running.

```json
{"apiVersion": 2, "ready": true}
```

`ready` is `false` until the sidecar has read users and libraries from Jellyfin. Item routes then answer `503 not_ready`.

### `POST /plugin/v2/refresh`

Asks the sidecar to re-read users and libraries from Jellyfin. Call it after users, their library access, or libraries change. No `X-Jellyfin-User-Id`, no body.

```json
{"accepted": true}
```

The route answers `202` at once and the sidecar re-reads in the background as soon as its worker is free, usually within a second. Requests coalesce: while a re-read runs, any number of new requests trigger one more re-read after it. A failed re-read is logged and retried by the sidecar; the plugin is not told. Debounce bursts of events on the plugin side anyway.

The sidecar still re-reads every 5 minutes, which covers missed events and changes outside Jellyfin.

### `POST /plugin/v2/users/{userId}/deleted`

Since 3.3.0. Tells the sidecar that Jellyfin deleted a user, so it can remove the copies nobody uses any more. Call it from Jellyfin's user deletion event, in addition to `/refresh`. No `X-Jellyfin-User-Id`, no body.

```json
{"accepted": true}
```

The route answers `202` at once. The sidecar then re-reads users from Jellyfin and acts only if the user is really gone. A user Jellyfin still lists a minute after the request is left alone and logged. For a deleted user it:

- removes each copy the user received (share or borrow) that no other user sees: no enabled, non-all-library user other than the deleted one can open its library. It removes the copy as unshare does, with the same checks, and may restore suspended copies;
- closes the user's suspended copies, without touching files;
- keeps the copies that other users still see, and logs them. They show up with `deleted: true` and their owners can remove them with unshare.

Copies the deleted user shared from their own libraries are not touched: the libraries' other owners manage them. A modified copy is kept and logged, as for unshare. The request is not stored: if the sidecar restarts before the re-read, nothing is removed, and the leftover copies are reported in the log as copies their recipient does not own. A malformed ID answers `400 invalid_request`. Older sidecars answer `404 not_found`: ignore it.

### `GET /plugin/v2/libraries`

The movie and series libraries, their settings, and what the sidecar derives from them. For the plugin's settings page. No `X-Jellyfin-User-Id`.

```json
{
  "revision": 7,
  "ownerEditing": true,
  "users": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"},
            {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"}],
  "libraries": [
    {
      "id": "11111111111111111111111111111111",
      "name": "Movies Alice",
      "kind": "movie",
      "locations": ["/media/alice/movies"],
      "setting": {"owners": ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], "receive": true, "lend": true},
      "suggestedOwners": [],
      "access": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice", "allLibraries": false},
                 {"id": "cccccccccccccccccccccccccccccccc", "name": "Admin", "allLibraries": true}],
      "owners": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"}],
      "viewers": [],
      "receivesFor": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice", "from": null}],
      "senders": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice", "eligible": true, "reason": null},
                  {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob", "eligible": true, "reason": null}],
      "borrowers": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice", "eligible": false, "reason": "opens_library"},
                    {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob", "eligible": true, "reason": null}],
      "lendsTo": [{"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"}],
      "problems": []
    }
  ]
}
```

- `revision`: increases with every saved change. Send it back in `PUT`.
- `users`: every enabled user, sorted by name.
- `ownerEditing` (since 3.1.0): whether owners may change receiving and lending of their libraries (see [Libraries](#libraries)). Default `true`.
- `kind`: `movie` or `series`. `locations`: the library folders, as in Jellyfin.
- `setting`: as stored, or `null` when the library is not configured. `owners` is always present, sorted. `receive` and `lend` are always present. `receiveFrom` and `lendTo` are present only when the library receives from or lends to chosen users, sorted. `lendKeep` is present only when `true` (since 3.4.0), and so is `lendUnlisted` (since 3.5.0). IDs of users deleted or disabled since stay in these lists and are ignored.
- `suggestedOwners`: for a library that is not configured, the owner to preselect (see [Libraries](#libraries)). Empty when configured.
- `access`: the enabled users who can open the library, sorted by name. Offer these as owners. The others are viewers.
- `owners`: the effective owners now.
- `viewers` (since 3.1.0): the users who can open the library and are neither owners nor all-library users, sorted by name.
- `receivesFor`: the owners whose shares of this kind land here. `from` is `null` when every other enabled user's shares land here, or the list of senders whose shares do.
- `senders`: every enabled user, sorted by name, for the "Receives from" choice. `eligible` is `false` with `reason: "owns_no_library"` for users who own no usable library of this kind, so cannot share anything that would land here. Show them disabled with the reason.
- `borrowers`: every enabled user, sorted by name, for the "Lends to" choice: whether they could borrow from this library if it lent to them. Reasons when not eligible: `opens_library` (they can open this library), `all_libraries`, `no_receiving_library` (they own no library of this kind that receives). Show them disabled with the reason.
- `lendsTo`: the users who can borrow from this library now: eligible, and allowed by `lend` and `lendTo`.
- `problems`: why the library cannot be used as configured, each `{"code", "message"}`. Codes: `unconfigured`, `owner_unavailable` (an owner is deleted or disabled), `owner_without_access`, `folder_unavailable` (a folder is not mounted in the sidecar at the same path), `folders_overlap` (a folder contains or is inside another library's folder). A library with `folder_unavailable` on all folders or with `folders_overlap` is not used at all.

Libraries are listed by name. A setting for a library that no longer exists is kept but not listed, and applies again when a library with the same folders appears. Removing a library never touches files: copies in it stay on disk, and the sidecar logs what is left.

### `PUT /plugin/v2/libraries`

Replaces the settings. Answers `200` with the same body as `GET`.

```json
{
  "revision": 7,
  "libraries": {
    "11111111111111111111111111111111": {"owners": ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], "lend": true},
    "22222222222222222222222222222222": {"owners": [], "receive": false},
    "33333333333333333333333333333333": {"owners": ["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],
                                         "receiveFrom": ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]}
  }
}
```

- `ownerEditing` is optional (since 3.1.0): a boolean that turns owner editing on or off. Leave it out to keep the current value.
- Each listed library is configured. Libraries not listed become **not configured**. To keep a library configured, send its setting back.
- `owners` is required: a list of user IDs, possibly empty. `receive` defaults to `true`, `lend` to `false`.
- `receiveFrom` is optional and allowed only with `receive: true`. Leave it out to receive from every user. An empty list receives from nobody, like `receive: false`.
- `lendTo` is optional and allowed only with `lend: true`. Leave it out to lend to every user. An empty list lends to nobody.
- `lendKeep` is optional (since 3.4.0) and allowed only with `lend: true`: a boolean that lets borrowers keep what they borrow (see [Keeping](#keeping)). Default `false`. Send it back like the other keys: a setting sent without it turns keeping off.
- `lendUnlisted` is optional (since 3.5.0) and allowed only with `lend: true`: a boolean that keeps the library out of the catalog (see [Lending](#lending)). Default `false`. Send it back like `lendKeep`.
- `revision` must equal the current one, or the route answers `409 conflict` without changes: another administrator saved in the meantime. Reload and retry.
- Settings are checked for form only: a malformed ID, a missing `owners`, an unknown key, a `receiveFrom` or `lendTo` that is not a list of user IDs or comes without `receive: true` or `lend: true`, or a `lendKeep` or `lendUnlisted` that is not a boolean or comes without `lend: true` answer `400 invalid_request`. A setting that cannot apply is saved and reported in `problems`.
- The change applies at once: no refresh is needed. It never moves files.

### `POST /plugin/v2/libraries/preview`

Computes the libraries as `PUT /plugin/v2/libraries` would leave them, without saving anything or changing `revision`. For the settings page, to show owners, receivers, borrowers, and problems while the administrator edits. No `X-Jellyfin-User-Id`.

- Request body: the same as `PUT`. `revision` is optional and not checked: a preview never conflicts.
- Answers `200` with the same body as `GET`. `revision` is the current one, and each `setting` is the previewed one.
- A malformed body answers `400 invalid_request`, as for `PUT`.
- The preview uses the users and libraries the sidecar last read from Jellyfin, so it costs no Jellyfin request and can be called on every change (debounce it).

### `GET /plugin/v2/me`

Since 3.1.0. The acting user's Jellyfin Share settings, for the settings page in the user's own preferences: their preferences and the libraries they own, with the same derived fields as `GET /plugin/v2/libraries`.

```json
{
  "revision": 7,
  "canEdit": true,
  "preferences": {"showControls": true},
  "users": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"}],
  "libraries": [{"id": "11111111111111111111111111111111", "name": "Movies Alice", "kind": "movie",
                 "setting": {"owners": ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], "receive": true, "lend": false},
                 "owners": [], "viewers": [], "receivesFor": [], "senders": [], "borrowers": [], "lendsTo": [],
                 "problems": []}]
}
```

- `revision`: the settings revision, shared with the administrator's routes. Send it back in `PUT`.
- `canEdit`: whether the user may change their libraries (`ownerEditing`). When `false`, show the libraries read-only.
- `libraries`: the configured, usable libraries the user owns, by name, each as in `GET /plugin/v2/libraries` without `locations`, `access`, and `suggestedOwners`. Empty for users who own nothing.
- `preferences.showControls`: whether the Web client shows the Share and Borrow buttons for this user. Default `true`.

### `PUT /plugin/v2/me/libraries`

Since 3.1.0. Changes receiving and lending of libraries the acting user owns. Answers `200` with the body of `GET /plugin/v2/me`.

```json
{"revision": 7, "libraries": {"11111111111111111111111111111111": {"receive": true, "lend": true,
                                                                  "lendTo": ["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]}}}
```

- Each listed library's `receive`, `receiveFrom`, `lend`, `lendTo`, `lendKeep`, and `lendUnlisted` replace the stored ones, with the same rules and defaults as in `PUT /plugin/v2/libraries`. `owners` is not accepted. Libraries not listed are unchanged.
- `403 not_owner` when a listed library is not one the user owns, `403 owner_editing_disabled` when `canEdit` is `false`, `409 conflict` for a stale `revision`, `400 invalid_request` for a malformed body. Nothing is saved then.

### `POST /plugin/v2/me/libraries/preview`

Since 3.1.0. Computes `GET /plugin/v2/me` as `PUT /plugin/v2/me/libraries` would leave it, without saving. Same body, `revision` optional and not checked. Same errors except `409`. For the summary while the user edits (debounce it).

### `GET /plugin/v2/me/preferences` and `PUT /plugin/v2/me/preferences`

Since 3.1.0. The acting user's preferences: `{"showControls": true}`. `PUT` takes the same object (every key optional, unknown keys rejected with `400 invalid_request`) and answers the stored preferences. The `GET` is cheap: the Web client calls it on load to decide whether to show its buttons. Hiding the buttons changes nothing else: the user still receives shares and is still offered as a recipient.

### `GET /plugin/v2/items/{itemId}`

The share state of an item for the acting user, who must own it. Episodes and seasons resolve to their series.

```json
{
  "itemId": "0123456789abcdef0123456789abcdef",
  "kind": "movie",
  "recipients": [
    {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob", "shared": true, "borrowed": true, "suspended": false,
     "kept": null, "via": null,
     "viewers": [{"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"},
                 {"id": "dddddddddddddddddddddddddddddddd", "name": "Carol"}]},
    {"id": "dddddddddddddddddddddddddddddddd", "name": "Carol", "shared": false, "borrowed": false,
     "suspended": false, "kept": null, "via": {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"},
     "viewers": [{"id": "dddddddddddddddddddddddddddddddd", "name": "Carol"}]}
  ]
}
```

- `itemId`: the item that is actually shared (the movie, or the series for an episode or season).
- `kind`: `movie` or `series`.
- `recipients`: the users who can receive this item (see [Libraries](#libraries)), sorted by name, then anyone the item is still shared with who no longer qualifies (so it can be unshared).
- `shared`: the recipient has their own copy, active, suspended, or with an interrupted unshare pending. Unshare removes it. `borrowed`: that copy is a borrow. `suspended`: that copy is suspended. `kept` (since 3.4.0): that copy's [keeping](#keeping) state, `null` when not kept.
- `via`: when the recipient sees another user's copy and has no active copy of their own, that user. Offer no Share then: it would answer `409 already_visible`.
- `viewers`: everyone who sees, or would see, the recipient's copy: the non-all-library users who can open the library it is in, or would go into. The recipient first, then by name. Show them as stacked avatars.

An error from this route means the user cannot share the item. Hide or disable the share control according to its `code`.

### `PUT /plugin/v2/items/{itemId}/shares/{recipientId}`

Shares the item with the recipient. Answers `200` with the item state, in the same format as `GET`. Idempotent: sharing an item the recipient already has, with an intact copy, succeeds without changes. A modified copy answers `409 conflict`. A recipient who sees another user's copy answers `409 already_visible`. May suspend other copies (see [Copies](#copies-duplicates-and-suspension)).

### `DELETE /plugin/v2/items/{itemId}/shares/{recipientId}`

Removes the recipient's copy, whether a share or a borrow. Answers `200` with the item state. May restore suspended copies. Idempotent: if the item is not shared with the recipient, it answers `200` with the current state. This also holds for a recipient ID that is not a Jellyfin user, so a share with a deleted user can still be removed. Unsharing never checks the folder layout.

### `GET /plugin/v2/catalog`

The libraries the acting user can borrow from, sorted by name, except unlisted ones. Empty when nothing listed is lent to them, so the client can hide the catalog.

```json
{"libraries": [{"id": "11111111111111111111111111111111", "name": "Movies Alice", "kind": "movie",
                "owners": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"}]}]}
```

### `GET /plugin/v2/catalog/{libraryId}`

One page of the movies or series of a library lent to the acting user, sorted by name. Query parameters, all optional: `search` (text, up to 200 characters, matched by Jellyfin), `startIndex` (default 0), `limit` (1 to 100, default 50).

```json
{
  "startIndex": 0,
  "total": 132,
  "items": [{"id": "0123456789abcdef0123456789abcdef", "name": "Film", "year": 2004, "kind": "movie",
             "received": true, "borrowed": true, "via": {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"},
             "canReturn": false, "kept": null, "canKeep": false}]
}
```

- `total` and `startIndex` are Jellyfin's. Entries that cannot be lent are left out of the page, so a page can hold fewer than `limit` items. Page with `startIndex + limit` until it reaches `total`.
- `year` is `null` when unknown.
- `received`: the user sees a copy of the item. `borrowed`: that copy is a borrow. `via`: `null` for the user's own copy, else the user whose copy they see. `canReturn`: the user may remove that copy (see [Copies](#copies-duplicates-and-suspension)).
- `kept` and `canKeep` (since 3.4.0): the [keeping](#keeping) state of the user's own copy, and whether the user may keep the item now: the library allows keeping, and the user has no copy or has a symlink borrow that is not kept or copying. A user who sees another user's copy cannot keep it.
- Posters: `Items/{id}/Images/Primary` on Jellyfin, as a plain `<img src>` (Jellyfin 12.4 serves it without an `Authorization` header, but answers 404 with the token of a user without access).
- Errors: `403 not_lendable` when the library is not lent to the user or is unlisted, `400 invalid_request` for malformed parameters.

### `GET /plugin/v2/borrows/{itemId}`

Since 3.5.0. Whether the acting user can borrow an item, and its state, for an item the user reached by a direct link without being able to open it (for example from Seerr). `itemId` is the item in the lending library; episodes and seasons resolve to their series. Works for listed and unlisted lending libraries alike. Answers `200`:

```json
{"itemId": "0123456789abcdef0123456789abcdef", "kind": "movie", "name": "Film", "year": 2004,
 "received": false, "borrowed": false, "via": null, "canReturn": false, "kept": null, "canKeep": true,
 "library": null}
```

The fields are those of `PUT /plugin/v2/borrows/{itemId}`, plus `name` and `year` (`null` when unknown). Errors: `403 not_lendable` when the item does not exist, is not in a library lent to the user, or is not an original entry (they are not told apart), `400 invalid_request` for a malformed ID. Show nothing on errors. It does not check the folder layout: `PUT` may still answer `layout_not_shareable`.

### `PUT /plugin/v2/borrows/{itemId}`

Borrows an item from the catalog: `itemId` is the item in the lending library. Episodes and seasons resolve to their series. Answers `200`:

```json
{"itemId": "0123456789abcdef0123456789abcdef", "kind": "movie", "received": true, "borrowed": true, "via": null,
 "canReturn": true, "kept": null, "canKeep": true,
 "library": {"id": "55555555555555555555555555555555", "name": "Movies Bob"}}
```

`library` is the library the visible copy is in. Jellyfin lists a new copy there after its next scan of the path, usually within seconds. Idempotent for the user's own copy. May suspend other copies.

Errors as for sharing (`layout_not_shareable`, `unsupported_media`, `original_missing`, `conflict`, …), plus `403 not_lendable` when the item is not in a library lent to the user, and `409 already_visible` when the user sees another user's copy.

### `DELETE /plugin/v2/borrows/{itemId}`

Returns the item: removes the copies the user sees and may remove (see [Copies](#copies-duplicates-and-suspension)), whether borrows or shares, kept copies included. Same `itemId` as for `PUT`. Answers `200` with the same body. May restore suspended copies. Idempotent. `403 not_owner` when the user sees a copy they may not remove. It also works after the library stops lending.

### `PUT /plugin/v2/borrows/{itemId}/keep`

Since 3.4.0. Keeps the item (see [Keeping](#keeping)). Same `itemId` as for `PUT /plugin/v2/borrows/{itemId}`. Borrows the item first when the user has no copy, with the same checks and errors. Then starts the copy and answers `200` at once with the body of `PUT /plugin/v2/borrows/{itemId}`, with `kept: "copying"`, or `"kept"` when there was nothing to do. Idempotent while copying or kept. Call `GET /plugin/v2/catalog/{libraryId}` or `GET /plugin/v2/received/{itemId}` again to follow the progress.

Errors, besides those of borrowing: `403 not_keepable` when the library does not allow keeping, the user's copy is a hardlink borrow or a share, or the user sees another user's copy; `507 insufficient_space` when the borrower's library has less free space than the item's size plus 1 GiB. Older sidecars answer `404 not_found`: hide Keep then.

### `GET /plugin/v2/received/{itemId}`

Whether an item in a library the acting user can open is a copy. `itemId` is the item as the user sees it (episodes and seasons work too). For the item page: show Return instead of Share.

```json
{"itemId": "fedcba9876543210fedcba9876543210", "kind": "movie", "borrowed": true,
 "from": null, "by": {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"}, "canReturn": true,
 "kept": null,
 "library": {"id": "11111111111111111111111111111111", "name": "Movies Alice"}}
```

`from` is the user who shared it, or `null` for a borrow. `by` is the copy's recipient. `library` is the library of the original, or `null` if it is no longer in the sidecar's configuration. `kept` (since 3.4.0): this copy's [keeping](#keeping) state. Keep is offered in the catalog only. Answers `404 not_received` when the item is not a copy.

### `DELETE /plugin/v2/received/{itemId}`

Removes the copy, identified by the user's view of it. Answers `200` with the body of `GET`. May restore suspended copies. `403 not_owner` when the user may not remove it, `404 not_received` when nothing is linked there.

## Errors

Every error has the same body:

```json
{"code": "not_owner", "message": "The item is outside the libraries you own"}
```

`code` is stable and meant for code. `message` is English text that can be shown to the user, and it may change.

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `invalid_request` | Malformed item, user, or recipient ID, a missing `X-Jellyfin-User-Id`, malformed query parameters, or a malformed library settings body |
| 400 | `unsupported_item` | The item is not a movie, series, season, or episode |
| 400 | `layout_not_shareable` | Share and borrow: the item's folder is not dedicated to it (several movies in one folder, a movie nested too deep, a series not directly inside the library) |
| 400 | `invalid_recipient` | The recipient is the acting user, or (share only) not a Jellyfin user or already able to open the item's library |
| 400 | `no_target_library` | The recipient owns no library of this kind that receives shares from the acting user |
| 400 | `unsupported_media` | Share and borrow: the item contains entries that cannot be linked (special files, hardlinks across filesystems when `LINK_MODE=hardlink`) |
| 401 | `unauthorized` | Missing or wrong token |
| 403 | `not_participant` | Item routes: the acting user owns no movie or series library |
| 403 | `not_owner` | The item is outside the libraries the user owns, or it is a copy the user received, or (return) a copy the user may not remove |
| 403 | `owner_editing_disabled` | `/me/libraries`: the administrator turned owner editing off |
| 403 | `not_keepable` | Keeping: the library does not allow keeping, or the copy cannot be kept (see [Keeping](#keeping)) |
| 403 | `not_lendable` | Borrowing: the library or item is not lent to the acting user |
| 404 | `item_unavailable` | The item does not exist or the user cannot see it |
| 404 | `original_missing` | Share and borrow: the original media is gone |
| 404 | `not_received` | Received routes: the item is not a copy |
| 405 | `method_not_allowed` | Wrong HTTP method for the route |
| 409 | `already_visible` | Share and borrow: the recipient already sees another user's copy of the item |
| 409 | `conflict` | The destination already exists, was modified, or changed during the operation, or (library settings) the `revision` is stale. `message` says which. Retrying may help after the cause is fixed |
| 410 | `api_version_unsupported` | A `/plugin/v1/` route: update the plugin |
| 500 | `filesystem_error` | A filesystem operation failed (permissions, read-only mount, full disk). `message` says what to check |
| 500 | `internal_error` | Unexpected sidecar error. Details are in the sidecar logs |
| 502 | `jellyfin_unavailable` | The sidecar cannot reach Jellyfin, or Jellyfin answered unexpectedly |
| 503 | `not_ready` | Users and libraries have not been read from Jellyfin yet |
| 507 | `insufficient_space` | Keeping: not enough free space in the borrower's library. `message` says how much is needed |

Unknown routes answer `404` with code `not_found`. Treat any other code as a generic error and show its `message`.

## Filesystem conventions

The plugin relies on these, so they are part of the contract and change only with a new major version:

- The first share into a library folder creates a regular file named `.jellyfin-share` directly in that folder. It stays there after the last share is removed.
- A copy is created directly inside a library folder of its recipient, under the original entry's name: a symlink to the original in symlink mode, or a folder or file of hardlinks in hardlink mode. So a symlink directly inside a folder holding `.jellyfin-share` is a symlink copy. A kept copy (since 3.4.0) is a folder or file of regular files there, like a hardlink copy.
- Work in progress (staged links, copies being kept) lives in folders named `.jellyfin-share-<hex>` directly inside the library folder. Jellyfin ignores them.

## Upgrading settings from v1

On its first start, sidecar 3.0.0 converts v1 settings once and logs each conversion:

| v1 setting | v2 setting |
|---|---|
| `auto` (also libraries without a setting) with exactly one non-all-library user | `owners: [that user]` |
| `auto` with zero or several users | not configured |
| `user` | `owners: [userId]` |
| `everyone` | `owners`: everyone who could open the library at that moment |
| `none` | `owners: []` |

`receive`, `receiveFrom`, `lend`, and `lendTo` are kept. Copies are never moved. Copies that break the v2 rules (for example a share in a library its recipient does not own, or an item a user sees twice) are reported in the log at startup and after every re-read that changes users or libraries, together with symlinks inside library folders that the sidecar did not create.

## Versioning

The version is in the path. Within v2, the sidecar may add routes, fields in responses, and error codes, so ignore unknown fields and treat `404 not_found` on a route as an older sidecar. Removing or changing fields, routes, or codes requires `/plugin/v3/`.
