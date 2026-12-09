# Plugin API (v1)

The API the Jellyfin plugin (`jellyfin-share-plugin`) uses to forward share operations to this sidecar. This repo owns it: the plugin treats this file as the source of truth.

Since sidecar 2.0.0 the plugin is required: the Web client API under `/jellyfin-share/api/` (Jellyfin session tokens, reached through a reverse proxy) is removed, and the plugin is the only client.

## Trust model

- The plugin authenticates the Jellyfin user itself and passes the verified user ID. The sidecar trusts that ID because the request carries the shared token.
- The sidecar still checks everything else itself: that the user owns the item's library (see [Library ownership](#library-ownership)), that the item is an original entry inside it, that the recipient can receive it, and every filesystem invariant. A plugin bug can at most make a user act as another user, or change library settings as an administrator would. It cannot reach paths outside Jellyfin's movie and series libraries.
- The library routes change who may share. The plugin must serve them to Jellyfin administrators only.
- Users, libraries, and item paths are still read from Jellyfin with `JELLYFIN_API_KEY`. Items are looked up as the acting user (`GET /Items/{id}?userId=…`). Jellyfin applies that user's library access to the lookup (verified on 12.4.0), so an item the user cannot see is reported as `item_unavailable`.

## Network and configuration

- Base URL: the plugin's `SidecarUrl`, for example `http://jellyfin-share:8000`. All routes are under `/plugin/v1/`.
- Reach the sidecar only over the internal network. Do not publish its port.
- Shared token: the sidecar reads `PLUGIN_TOKEN`: 32 to 512 characters from `A-Z a-z 0-9 . _ ~ + / = -`, for example `openssl rand -hex 32`. The plugin stores the same value in its configuration. Since sidecar 2.0.0 the token is required: a missing or invalid token stops the sidecar at startup.

## Requests

Every request carries:

| Header | Value |
|---|---|
| `Authorization` | `Bearer <PLUGIN_TOKEN>` |
| `X-Jellyfin-User-Id` | ID of the authenticated Jellyfin user. Item routes only. |

IDs (users, items, and libraries) are Jellyfin GUIDs, accepted as 32 hex digits (`Guid.ToString("N")`) or in the dashed form, in either case. Responses always use 32 lowercase hex digits. A library ID is the library's item ID, `ItemId` in `GET /Library/VirtualFolders`.

Item routes that need a library owner (`/items/…`) answer `403 not_participant` for other users. The borrowing routes (`/catalog…`, `/borrows/…`, `/received/…`) accept any enabled user.

Only `PUT /plugin/v1/libraries` and `POST /plugin/v1/libraries/preview` take a request body, as JSON with `Content-Type: application/json`. Responses are JSON and carry `Cache-Control: no-store`.

Share and unshare operations are serialized in the sidecar and can take a while for large folders (one hardlink per file). Use a timeout of at least 60 seconds for `PUT` and `DELETE`.

## Library ownership

Every movie and series library has a setting, chosen by an administrator in the plugin and stored by the sidecar in its state volume. The sidecar is the only copy: the plugin reads and writes it through the library routes and stores nothing itself. Settings use IDs, so renaming users or libraries changes nothing.

| `mode` | Owners |
|---|---|
| `auto` (default) | The only user who can open the library, if exactly one can. Users with access to all libraries and disabled users do not count. Otherwise nobody |
| `user` | The user in `userId`, who must be enabled and able to open the library (access to all libraries counts) |
| `everyone` | Every enabled user who can open the library |
| `none` | Nobody |

- Owners share and unshare the library's items. Any owner can unshare a share another owner created.
- A setting that cannot apply, such as a `userId` that is deleted, disabled, or has no access, gives the library no owners and a problem in `GET /plugin/v1/libraries`. It never falls back to a broader mode.
- Shares already made stay in place when ownership changes. The new owners manage them. A library without owners keeps its shares until it gets an owner again.

Receiving is separate from owning. A library with `receive: true` receives shares from every user, or, when `receiveFrom` lists user IDs, only from those users. The sender is the acting user who shares, not the item's library owners. A share goes into one library of the recipient's of the same kind: among the libraries the recipient can open that receive from the sender, the one the fewest users can open, then the first by name. Different senders can therefore land in different libraries of the same recipient. Everyone who can open that library sees the shared item.

The recipients of an item are the enabled users with a library that receives from the acting user, except the acting user and anyone who can already open the item's library. Users with access to all libraries are therefore never recipients.

### Lending (since 2.3.0)

Lending is separate from owning and receiving, and off by default. A library with `lend: true` lends to every enabled user, or, when `lendTo` lists user IDs, only to those users. A user may **borrow** from it when they are enabled, cannot open the library, do not have access to all libraries, and have a receiving library of the same kind that the borrow may go into. Borrowing creates the same link as a share, recorded with the borrower as both sender and recipient.

A borrow may go into a receiving library of the borrower's of the same kind only if everyone who can open it, other than users with access to all libraries, may see the item: users the library lends to, and users who can open the lending library (since 2.3.2). So when a library lends to chosen users, a borrow never reaches anyone else through a library the borrower shares with them. When it lends to every user, any receiving library qualifies.

Among those libraries, the borrow goes into one: the libraries whose `receiveFrom` accepts one of the lending library's owners come first (so per-sender routing still applies), then any library with `receive: true` and a `receiveFrom` that is not empty. Among them, the one the fewest users can open, then the first by name. `receiveFrom` does not block a borrow: the borrower asked for it.

Owners of the lending library see the borrower in the item's recipients, with `borrowed: true`, and can remove the borrow with the usual unshare. The borrower can return it, and can also remove shares they received (see [Received items](#get-pluginv1receiveditemid)). Only original entries are lent: shares that the lending library itself received are not listed and cannot be borrowed.

## Endpoints

### `GET /plugin/v1/status`

Checks the token and reports whether the sidecar has loaded users and libraries from Jellyfin. Use it for the plugin's connection test. `GET /health` stays unauthenticated and only reports that the process is running.

```json
{"apiVersion": 1, "ready": true}
```

`ready` is `false` until the sidecar has read users and libraries from Jellyfin. Item routes then answer `503 not_ready`.

### `POST /plugin/v1/refresh`

Asks the sidecar to re-read users and libraries from Jellyfin. Call it after users, their library access, or libraries change. No `X-Jellyfin-User-Id`, no body.

```json
{"accepted": true}
```

The route answers `202` at once and the sidecar re-reads in the background as soon as its worker is free, usually within a second. Requests coalesce: while a re-read runs, any number of new requests trigger one more re-read after it. A failed re-read is logged and retried by the sidecar; the plugin is not told. Debounce bursts of events on the plugin side anyway.

The sidecar still re-reads every 5 minutes, which covers missed events and changes outside Jellyfin. Sidecars older than this route answer `404 not_found`.

### `GET /plugin/v1/libraries`

The movie and series libraries, their settings, and what the sidecar derives from them. For the plugin's settings page. No `X-Jellyfin-User-Id`.

```json
{
  "revision": 7,
  "features": ["lend"],
  "users": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"},
            {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob"}],
  "libraries": [
    {
      "id": "11111111111111111111111111111111",
      "name": "Movies Alice",
      "kind": "movie",
      "locations": ["/media/alice/movies"],
      "setting": {"mode": "auto", "receive": true, "lend": false},
      "access": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice", "allLibraries": false},
                 {"id": "cccccccccccccccccccccccccccccccc", "name": "Admin", "allLibraries": true}],
      "owners": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"}],
      "receivesFor": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice", "from": null}],
      "lendsTo": [],
      "problems": []
    }
  ]
}
```

- `revision`: increases with every saved change. Send it back in `PUT`.
- `users`: every enabled user, sorted by name. Offer these for `receiveFrom`. Sidecars before 2.2.0 send no `users` and reject `receiveFrom` with `400 invalid_request`: hide the sender choice when `users` is missing.
- `features`: optional capabilities. `"lend"` (since 2.3.0) means the sidecar accepts `lend` and `lendTo` and serves the borrowing routes. Show the lending controls only when it is present: older sidecars reject `lend` with `400 invalid_request`.
- `kind`: `movie` or `series`. `locations`: the library folders, as in Jellyfin.
- `setting`: as stored. `userId` is present when `mode` is `user`. `receiveFrom` is present only when the library receives from chosen users, sorted. `lend` is always present since 2.3.0. `lendTo` is present only when the library lends to chosen users, sorted. IDs of users deleted or disabled since stay in these lists and are ignored.
- `access`: the enabled users who can open the library, sorted by name. Offer these for `mode: user`.
- `owners`: who can share from the library now.
- `receivesFor`: the users whose shares of this kind land here. `from` is `null` when every other enabled user's shares land here, or the list of senders whose shares do: senders the library does not accept, or that another library of the recipient takes first, are left out.
- `lendsTo`: the users who can borrow from this library now (see [Lending](#lending-since-230)), sorted by name. Users listed in `lendTo` but missing here have no receiving library of this kind that the borrow may go into (one that only users who may see the item can open), can already open this library, or have access to all libraries.
- `problems`: why the library cannot be used as configured, each `{"code", "message"}`. Codes: `no_single_user` (`auto` with zero or several users), `owner_unavailable` (the `user` is deleted or disabled), `owner_without_access`, `folder_unavailable` (a folder is not mounted in the sidecar at the same path), `folders_overlap` (a folder contains or is inside another library's folder). A library with `folder_unavailable` on all folders or with `folders_overlap` is not used at all.

Libraries are listed by name. A setting for a library that no longer exists is kept but not listed.

### `PUT /plugin/v1/libraries`

Replaces the settings. Answers `200` with the same body as `GET`.

```json
{
  "revision": 7,
  "libraries": {
    "11111111111111111111111111111111": {"mode": "user", "userId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    "22222222222222222222222222222222": {"mode": "everyone", "receive": false},
    "33333333333333333333333333333333": {"mode": "auto", "receiveFrom": ["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]},
    "44444444444444444444444444444444": {"mode": "auto", "lend": true, "lendTo": ["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]}
  }
}
```

- Libraries not listed go back to `{"mode": "auto", "receive": true, "lend": false}`. `receive` defaults to `true`, `lend` to `false`. A settings page that does not know `lend` therefore turns lending off when it saves: send `lend` and `lendTo` back unchanged.
- `receiveFrom` is optional and allowed only with `receive: true`. Leave it out to receive from every user. An empty list receives from nobody, like `receive: false`.
- `lendTo` is optional and allowed only with `lend: true`. Leave it out to lend to every user. An empty list lends to nobody.
- `revision` must equal the current one, or the route answers `409 conflict` without changes: another administrator saved in the meantime. Reload and retry.
- Settings are checked for form only: a malformed ID, an unknown `mode`, a missing or extra `userId`, or a `receiveFrom` or `lendTo` that is not a list of user IDs or comes without `receive: true` or `lend: true` answer `400 invalid_request`. A setting that cannot apply is saved and reported in `problems`.
- The change applies at once: no refresh is needed.

### `POST /plugin/v1/libraries/preview`

Computes the libraries as `PUT /plugin/v1/libraries` would leave them, without saving anything or changing `revision`. For the settings page, to show owners, receivers, and problems while the administrator edits. No `X-Jellyfin-User-Id`.

- Request body: the same as `PUT`. `revision` is optional and not checked: a preview never conflicts.
- Answers `200` with the same body as `GET`. `revision` is the current one, and each `setting` is the previewed one.
- A malformed body answers `400 invalid_request`, as for `PUT`. `not_ready` and the other errors are the same as for `GET`.
- The preview uses the users and libraries the sidecar last read from Jellyfin, so it costs no Jellyfin request and can be called on every change (debounce it).
- Sidecars before 2.1.0 answer `404 not_found`. Show the stored values and note that saving shows the effect.

### `GET /plugin/v1/items/{itemId}`

The share state of an item for the acting user, who must own it. Episodes and seasons resolve to their series.

```json
{
  "itemId": "0123456789abcdef0123456789abcdef",
  "kind": "movie",
  "recipients": [
    {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "Bob", "shared": true, "borrowed": true},
    {"id": "dddddddddddddddddddddddddddddddd", "name": "Carol", "shared": false, "borrowed": false}
  ]
}
```

- `itemId`: the item that is actually shared (the movie, or the series for an episode or season).
- `kind`: `movie` or `series`.
- `recipients`: the users who can receive this item (see [Library ownership](#library-ownership)), sorted by name, then anyone the item is still shared with who no longer qualifies (so it can be unshared). `shared` is also `true` while an interrupted unshare is pending, so the owner can retry it. `borrowed` (since 2.3.0) is `true` when the recipient borrowed the item rather than receiving it from an owner. Unsharing removes a borrow like a share.

An error from this route means the user cannot share the item. Hide or disable the share control according to its `code`.

### `PUT /plugin/v1/items/{itemId}/shares/{recipientId}`

Shares the item with the recipient. Answers `200` with the item state, in the same format as `GET`.

The route is idempotent: sharing an item that is already shared, with an intact destination, succeeds without changes. Since 2.3.1 this holds wherever the recipient's copy is, by a share or a borrow: an item is never linked twice for the same recipient, even after the recipient's receiving library changes. A modified copy answers `409 conflict`.

### `DELETE /plugin/v1/items/{itemId}/shares/{recipientId}`

Removes the share. Answers `200` with the item state.

The route is idempotent: if the item is not shared with the recipient, it answers `200` with the current state. This also holds for a recipient ID that is not a Jellyfin user, so a share with a deleted user can still be removed. Unsharing never checks the folder layout, so items shared before a layout rule existed can still be unshared.

### `GET /plugin/v1/catalog`

Since 2.3.0. The libraries the acting user can borrow from, sorted by name. Empty when nothing is lent to them, so the client can hide borrowing.

```json
{"libraries": [{"id": "11111111111111111111111111111111", "name": "Movies Alice", "kind": "movie",
                "owners": [{"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Alice"}]}]}
```

### `GET /plugin/v1/catalog/{libraryId}`

Since 2.3.0. One page of the movies or series of a library lent to the acting user, sorted by name. Query parameters, all optional: `search` (text, up to 200 characters, matched by Jellyfin), `startIndex` (default 0), `limit` (1 to 100, default 50).

```json
{
  "startIndex": 0,
  "total": 132,
  "items": [{"id": "0123456789abcdef0123456789abcdef", "name": "Film", "year": 2004, "kind": "movie",
             "received": true, "borrowed": true}]
}
```

- `total` and `startIndex` are Jellyfin's. Entries that cannot be lent (shares the library received, entries outside its folders) are left out of the page, so a page can hold fewer than `limit` items. Page with `startIndex + limit` until it reaches `total`.
- `year` is `null` when unknown. `received`: the item is linked into one of the acting user's libraries, by a borrow or a share. `borrowed`: by a borrow.
- Posters: `Items/{id}/Images/Primary` on Jellyfin, as for any item.
- Errors: `403 not_lendable` when the library is not lent to the user, `400 invalid_request` for malformed parameters.

The sidecar reads these items as a user who can open the library, not as the acting user, who cannot. This route and `PUT /plugin/v1/borrows/{itemId}` are the only ones that reveal items outside the acting user's access, and only from libraries lent to them.

### `PUT /plugin/v1/borrows/{itemId}`

Since 2.3.0. Borrows an item from the catalog: `itemId` is the item in the lending library. Episodes and seasons resolve to their series. Answers `200`:

```json
{"itemId": "0123456789abcdef0123456789abcdef", "kind": "movie", "received": true, "borrowed": true,
 "library": {"id": "55555555555555555555555555555555", "name": "Movies Bob"}}
```

`library` is the borrower's library the item went into. Jellyfin lists it there after its next scan of the path, usually within seconds. Idempotent: borrowing an item that is already linked for the user answers the current state without changes, with `borrowed: false` if it came from a share.

Errors as for sharing (`layout_not_shareable`, `unsupported_media`, `original_missing`, `no_target_library`, `conflict`, …), plus `403 not_lendable` when the item is not in a library lent to the user.

### `DELETE /plugin/v1/borrows/{itemId}`

Since 2.3.0. Returns the item: removes its link from the acting user's library, whether it came from a borrow or a share. Same `itemId` as for `PUT`. Answers `200` with the same body, `received: false`, `library: null`. Idempotent. It also works after the library stops lending, as long as the user still has the item.

### `GET /plugin/v1/received/{itemId}`

Since 2.3.0. Whether an item in the acting user's own libraries is a borrow or a share they received. `itemId` is the item as the user sees it (episodes and seasons work too). For the item page: show Return instead of Share.

```json
{"itemId": "fedcba9876543210fedcba9876543210", "kind": "movie", "borrowed": true,
 "from": null, "library": {"id": "11111111111111111111111111111111", "name": "Movies Alice"}}
```

`from` is the user who shared it, or `null` for a borrow. `library` is the library of the original, or `null` if it is no longer in the sidecar's configuration. Answers `404 not_received` when the item is not a share the user received.

### `DELETE /plugin/v1/received/{itemId}`

Since 2.3.0. Returns the item, as `DELETE /plugin/v1/borrows/{itemId}` does, identified by the user's copy. Answers `200` with the body of `GET`. `404 not_received` when nothing is linked there.

## Errors

Every error has the same body:

```json
{"code": "not_owner", "message": "The item is outside the libraries you own"}
```

`code` is stable and meant for code. `message` is English text that can be shown to the user, and it may change.

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `invalid_request` | Malformed item, user, or recipient ID, a missing `X-Jellyfin-User-Id`, or a malformed library settings body |
| 400 | `unsupported_item` | The item is not a movie, series, season, or episode |
| 400 | `layout_not_shareable` | Share only: the item's folder is not dedicated to it (several movies in one folder, a movie nested too deep, a series not directly inside the library) |
| 400 | `invalid_recipient` | The recipient is the acting user, or (share only) not a Jellyfin user or already able to open the item's library |
| 400 | `no_target_library` | The recipient has no library of this kind that receives shares from the acting user |
| 400 | `unsupported_media` | Share only: the item contains entries that cannot be linked (special files, hardlinks across filesystems when `LINK_MODE=hardlink`) |
| 401 | `unauthorized` | Missing or wrong token |
| 403 | `not_participant` | The acting user owns no movie or series library |
| 403 | `not_lendable` | Borrowing only: the library or item is not lent to the acting user |
| 404 | `not_received` | Received routes only: the item is not a share or borrow the user received |
| 403 | `not_owner` | The item is outside the libraries the user owns, or it is a share the user received |
| 404 | `item_unavailable` | The item does not exist or the user cannot see it |
| 404 | `original_missing` | Share only: the original media is gone |
| 405 | `method_not_allowed` | Wrong HTTP method for the route |
| 409 | `conflict` | The destination already exists, was modified, or changed during the operation, or (library settings) the `revision` is stale. `message` says which. Retrying may help after the cause is fixed |
| 500 | `filesystem_error` | A filesystem operation failed (permissions, read-only mount, full disk). `message` says what to check |
| 500 | `internal_error` | Unexpected sidecar error. Details are in the sidecar logs |
| 502 | `jellyfin_unavailable` | The sidecar cannot reach Jellyfin, or Jellyfin answered unexpectedly |
| 503 | `not_ready` | Users and libraries have not been read from Jellyfin yet |
| 503 | `plugin_api_disabled` | Sidecars before 2.0.0 only: `PLUGIN_TOKEN` is not set |

Unknown routes answer `404` with code `not_found`. Treat any other code as a generic error and show its `message`.

## Filesystem conventions

The plugin relies on these, so they are part of the contract and change only with a new major version:

- The first share into a library folder creates a regular file named `.jellyfin-share` directly in that folder. It stays there after the last share is removed.
- A share is created directly inside a library folder of the recipient, under the original entry's name: a symlink to the original in symlink mode, or a folder or file of hardlinks in hardlink mode. So a symlink directly inside a folder holding `.jellyfin-share` is a symlink share.

## Versioning

The version is in the path. Within v1, the sidecar may add routes, fields in responses, and error codes, so ignore unknown fields and treat `404 not_found` on a route as an older sidecar. Removing or changing fields, routes, or codes requires `/plugin/v2/`, served alongside v1 until the plugin moves.

## Not in v1

- Dropping `JELLYFIN_API_KEY`. That would need the plugin to send users, libraries, and item paths, and to notify Jellyfin about new and removed entries itself. It would be a separate version.
