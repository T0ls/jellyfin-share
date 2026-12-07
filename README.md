# jellyfin-share

Share individual movies and TV series between separate personal libraries in Jellyfin. Users with a personal library can manage shares from an item’s details page using their existing Jellyfin session. Opening a season or episode shares its parent series.

jellyfin-share runs as a Linux Docker sidecar on amd64 and arm64. It places filesystem links in the recipient’s library and tells Jellyfin to refresh the affected path. The recipient plays the item from their own library.

## 1. Prepare your libraries

### Jellyfin libraries and users

The sidecar reads users, libraries, and access rights from Jellyfin with the API key. There is no list of users or paths to maintain: set up libraries and access in Jellyfin, and the sidecar follows within 5 minutes, or immediately after a restart.

- A Movies or Shows library is **personal** when exactly one user can access it. Personal libraries are the only ones that can be shared from or into. Folder and library names are free.
- In **Dashboard → Users → Access**, give each sharing user access to their own libraries only, and disable media deletion for these accounts.
- Users with **Enable access to all libraries**, typically administrators, already see everything. They neither share nor receive shares.
- A library that several users can access, such as a family library, is not personal. Its items cannot be shared, and do not need to be. Sharing an item with someone who can already see the owner’s library would make it appear twice for them.
- Folders of different users must not overlap. Overlapping folders are excluded and reported in the logs.
- Shares into a user go to their personal library of the matching type. If a user has several personal movie or series libraries, set `TARGET_LIBRARIES` to the comma-separated names of the libraries that receive shares. Without it, the alphabetically first library is used and the logs say so. Owners can share from all of their personal libraries.
- Every library folder must be mounted in the sidecar at the same path as in Jellyfin. Folders that are missing are reported in the logs.
- The first share into a folder adds a hidden `.jellyfin-share` file there. Jellyfin skips library folders that look empty, and the file keeps it scanning the folder, so unsharing the last item also removes it from Jellyfin. Leave the file in place.

### Movies

Each movie must sit **directly** in the movies folder, either as a single file or in a folder of its own. Everything in that folder goes to the recipient, so keep private files elsewhere.

```text
movies/
  Standalone Film (2020).mkv            ✅ single file in the root
  Inception (2010)/                     ✅ folder dedicated to one movie
    Inception (2010).mkv
    Inception (2010) - 4K.mkv           ✅ alternate versions of the same movie
    Inception (2010).en.srt             ✅ subtitles, NFO, artwork
    extras/                             ✅ special features
      Making of.mkv
```

Inside a movie folder, additional videos are allowed only in Jellyfin’s extras folders: `extras`, `trailers`, `featurettes`, `behind the scenes`, `deleted scenes`, `interviews`, `scenes`, `samples`, `shorts`, `clips`, `other`, `backdrops`, and `theme-music`. These layouts are rejected, because sharing them would expose other movies:

```text
movies/
  Star Wars/                            ❌ one folder holding several movies
    Episode IV.mkv
    Episode V.mkv
  Collection/                           ❌ movie nested one level deeper
    The Matrix (1999)/
      The Matrix (1999).mkv
  Film (2020)/
    Film (2020).mkv
    Sequel/                             ❌ video in a subfolder that is not an extras folder
      Sequel.mkv
```

Give each movie its own folder directly in the movies folder, and group movies with Jellyfin **Collections** instead of folders.

### Series

Each series must have its own folder **directly** in the series folder, with seasons inside. Sharing a season or an episode shares the whole series.

```text
tv/
  Breaking Bad/                         ✅
    Season 01/
      Breaking Bad S01E01.mkv
  Anime/                                ❌ series nested in a container folder
    One Piece/
      Season 01/
```

### Rules for every shared entry

- Shared entries may contain only regular files and folders, no symbolic links.
- The recipient must not already have an entry with the same name.
- Only the original owner can share or unshare an entry. Received items cannot be shared onward.
- The paths configured in Jellyfin must match the sidecar’s paths exactly.
- Give the sidecar account read and search access to original media, write and search access to library folders, and write access to its state directory. For hardlinks on Linux, use the media owner’s UID or grant the access required by the host’s protected-hardlink policy. Keep direct write access to these directories limited to trusted operators and media managers.
- Mount media read-only for Jellyfin, as the example does. In symlink mode Jellyfin would otherwise write the recipient’s metadata into the owner’s folder, and in hardlink mode files Jellyfin adds to a shared folder block unsharing. If you cannot, disable **Save artwork into media folders**, the NFO metadata saver, and saving trickplay images next to media for every library.
- On SELinux hosts such as Fedora and RHEL, add `:z` to the bind mounts.

### Hardlinks or symlinks

With the default `LINK_MODE=auto`, the sidecar decides for each share. It uses a hardlink when the owner’s and the recipient’s folders are on one filesystem, and a symlink otherwise, for example across disks, partitions, or separate ZFS datasets. If a hardlink fails anyway, for example between two separate bind mounts of one disk, or because of the host’s protected-hardlink policy, the share falls back to a symlink and the logs say so. Each share keeps the kind it was created with.

Set `LINK_MODE=hardlink` or `LINK_MODE=symlink` only to force one kind. With `hardlink`, shares across filesystems fail with an `EXDEV` error instead of falling back.

| | Hardlinks | Symlinks |
| --- | --- | --- |
| Storage | One filesystem | Any local filesystems |
| Mounts | One bind mount of the common parent | One bind mount per user folder, identical in both containers |
| Episodes added after sharing | Not shared; unshare and share again | Appear automatically |
| Original deleted | Recipient keeps the files | Share is removed automatically |

### Hardlinks on one filesystem

Bind mount the common parent directory at `/media` in both containers. Use one bind mount for the sidecar’s whole media tree. Each link is another name for the same file inode. Unsharing removes the recipient’s links. Removing the original leaves the recipient’s links intact. New files and replacements made by rename require unsharing and sharing again. In-place writes affect both names.

### Several filesystems

Between filesystems, shares are symlinks. Mount each user’s folder in **both** Jellyfin and the sidecar at the same path, so Jellyfin can follow links that point into another user’s folder. Mounting at the host path keeps the links valid on the host too. For example, with two users on separate ZFS datasets:

```text
/tank/giulio/{movies,series}            dataset 1
/tank/samu/{movies,series}              dataset 2
```

```yaml
  jellyfin:
    volumes:
      - /tank/giulio:/tank/giulio:ro
      - /tank/samu:/tank/samu:ro
  jellyfin-share:
    volumes:
      - /tank/giulio:/tank/giulio
      - /tank/samu:/tank/samu
```

Point the Jellyfin libraries at the same four paths and give each user access to their own two libraries.

A series directory symlink reflects changes to the episodes inside it. Removing or moving the original entry triggers cleanup after a roughly 1.5-second debounce. For a folder-based movie, cleanup also checks the original movie file. A restart, and a periodic check every 5 minutes, also look for missing originals, which covers changes made remotely to a network filesystem. Use Linux-local storage for timely filesystem events. Watching large libraries needs one inotify watch per directory; if the host limit is reached, the sidecar logs a warning and relies on the periodic check until you raise `fs.inotify.max_user_watches`.

As a safeguard against unmounted storage, cleanup skips a library root that is empty or unreadable, or where at least 3 shares and more than half of its shares lost their originals at once. The sidecar logs an error instead. If the originals were deleted on purpose, restart once with `ALLOW_MASS_CLEANUP=1` in the sidecar environment, then remove it.

## 2. Start the services

Copy the example configuration and create the local data directories as the account that will run the containers. Set `PUID` and `PGID` to the numeric IDs for that account.

```sh
cp .env.example .env
chmod 600 .env
mkdir -p jellyfin-config jellyfin-cache share-data
docker compose -f docker-compose.example.yml up -d jellyfin proxy
```

Create the media roots for the layout you selected before starting Compose. Visit `http://127.0.0.1:8096` from the Docker host, complete Jellyfin setup, and create the libraries and users. Give each user access to their own libraries. Generate an API key under **Dashboard → API Keys**, then add it to `.env`.

The example Compose network uses `COMPOSE_SUBNET` and gives the proxy the fixed address `PROXY_IP`. Add that address under **Dashboard → Networking → Known proxies** and restart Jellyfin. Otherwise Jellyfin sees every client as the proxy’s private address and treats remote users as local, bypassing remote-access and bitrate limits. Change both values if the subnet is already used on the host.

| Variable | Default | Purpose |
| --- | --- | --- |
| `JELLYFIN_URL` | Required | Internal HTTP(S) URL, including a Jellyfin base path if configured |
| `JELLYFIN_API_KEY` | Required | Key used to read users and libraries and to send library change notifications |
| `TARGET_LIBRARIES` | Empty | Comma-separated names of the libraries that receive shares, for users with several personal libraries of one type |
| `LINK_MODE` | `auto` | `auto` picks hardlinks on one filesystem and symlinks otherwise; `hardlink` or `symlink` forces one kind |
| `STATE_FILE` | `/data/shares.json` | Persistent JSON state, outside the media libraries |
| `PLUGIN_TOKEN` | Empty | Shared token for the Jellyfin plugin, at least 32 characters (`openssl rand -hex 32`). Empty disables the plugin API |

Run one sidecar instance per set of libraries. Back up the state directory with your deployment configuration. Active shares depend on it for ownership and safe removal. Unshare entries before moving library folders. Users are identified by their Jellyfin account ID, so renaming a user is safe. State files from earlier versions, which named users, are converted automatically on the first start.

Until the sidecar can read users and libraries from Jellyfin, the sharing dialog reports that sharing is not ready, and the logs show the reason. The sidecar retries every 15 seconds.

Build locally with the default `SHARE_IMAGE`.

```sh
docker compose -f docker-compose.example.yml up -d --build jellyfin-share
```

To use a published image, set `SHARE_IMAGE` to `<dockerhub-user>/jellyfin-share:<version>` in `.env`, then run:

```sh
docker compose -f docker-compose.example.yml pull jellyfin-share
docker compose -f docker-compose.example.yml up -d --no-build jellyfin-share
```

Pin both image versions for deployments. The sidecar authenticates with the standard `Authorization: MediaBrowser Token="…"` header and the `/Items/{id}` route, so it works when Jellyfin’s legacy authorization is disabled. It requires Jellyfin 10.9 or later and is tested with Jellyfin 12.4. The example Caddy proxy listens on the host loopback interface over HTTP. For remote users, route the web client and `/jellyfin-share/*` through the same HTTPS origin. With an existing proxy, send that prefix to the sidecar on port 8000, preserving the prefix and the Authorization header. Keep the sidecar on the private network.

## 3. Inject the Web client

The **Manage sharing** button is a script that must run inside Jellyfin Web. Load it with one of the two methods below, not both. Either way, the page must be opened through the proxy that routes `/jellyfin-share/*` to the sidecar, and `client.js` must load from that same origin.

Only inject scripts you trust. They run with the privileges of the user’s Jellyfin Web session. If a Content Security Policy is present, allow the same-origin script and requests.

### Option A: JavaScript Injector plugin (recommended)

This method survives Jellyfin upgrades and needs no files mounted into the Jellyfin container. It requires two third-party plugins:

- **JavaScript Injector** runs custom JavaScript in Jellyfin Web.
- **File Transformation** lets JavaScript Injector serve that code without modifying `index.html` on disk. Without it, JavaScript Injector falls back to editing `index.html`, which fails in the official Docker image because the Web files belong to root and Jellyfin runs as another user.

Third-party plugins run with the full privileges of the Jellyfin server. Review them before installing.

1. Check your Jellyfin version in **Dashboard → About**.
2. In **Dashboard → Plugins → Repositories**, add both plugin repositories:

   | Plugin | Repository URL |
   | --- | --- |
   | File Transformation | `https://www.iamparadox.dev/jellyfin/plugins/manifest.json` |
   | JavaScript Injector (Jellyfin 12.x) | `https://raw.githubusercontent.com/n00bcodr/jellyfin-plugins/main/12/manifest.json` |

   For other Jellyfin versions, use the manifest listed in the [JavaScript Injector repository](https://github.com/n00bcodr/Jellyfin-JavaScript-Injector).
3. In **Dashboard → Plugins → Catalog**, install **File Transformation** and **JavaScript Injector**, then restart Jellyfin.

   ```sh
   docker compose -f docker-compose.example.yml restart jellyfin
   ```
4. Open the **JavaScript Injector** settings, add a script with the loader below, enable it, and save.

   ```js
   (() => {
       const src = '/jellyfin-share/client.js';
       if (document.querySelector(`script[src="${src}"]`)) return;
       const script = document.createElement('script');
       script.src = src;
       script.defer = true;
       document.head.appendChild(script);
   })();
   ```

   Paste this loader, not the contents of `client.js`. The client derives its API address from its own URL, `/jellyfin-share/client.js`. Code executed by the plugin would carry the plugin’s URL instead, so API requests would go to the wrong path.
5. Reload Jellyfin Web with a hard refresh (Ctrl+F5) to bypass its cache.

Remove the `web-index.html` bind mount from Option B if you added it earlier. The loader and the client both ignore a second copy, but one method is enough.

### Option B: Patch `index.html`

Use this method when you cannot install plugins. The patched file must be redone after **every** Jellyfin upgrade. A stale `index.html` references Web assets that no longer exist, and Jellyfin Web stops loading. Pin the Jellyfin image version and exclude it from automatic updaters such as Watchtower.

1. Export the index from the running Jellyfin container. The path below is for the official Jellyfin Docker image.

   ```sh
   docker compose -f docker-compose.example.yml cp jellyfin:/jellyfin/jellyfin-web/index.html ./web-index.html
   ```
2. Add the script tag immediately before the closing `</body>`, and check that it appears once.

   ```sh
   grep -c '</body>' web-index.html    # must print 1
   sed -i 's|</body>|<script defer src="/jellyfin-share/client.js"></script></body>|' web-index.html
   grep -c 'jellyfin-share/client.js' web-index.html    # must print 1
   ```
3. Uncomment the `web-index.html` bind mount in the Compose file and recreate Jellyfin. Create the file before enabling the mount: if the source file is missing, Docker creates a directory in its place and Jellyfin Web breaks.

   ```sh
   docker compose -f docker-compose.example.yml up -d jellyfin
   ```

To upgrade Jellyfin, comment out the mount, recreate Jellyfin on the new version, and repeat these steps.

### Verify

```sh
curl -s http://127.0.0.1:8096/jellyfin-share/client.js | head -1
```

The response must be `/* Add share controls to Jellyfin Web item details pages. */`. HTML or an empty response means the proxy does not route `/jellyfin-share/*` to the sidecar. Then sign in as an owner, open one of their movies or series, and look for **Manage sharing** in the bottom-right corner.

## 4. Share and unshare

Sign in to Jellyfin Web as an owner. Open a movie or series details page, select **Manage sharing**, and choose **Share** or **Unshare** beside a recipient. Jellyfin may take time to process the path update. To verify the result, sign in as the recipient in a separate browser profile and open their library.

The injected client uses Jellyfin Web’s active API client where available, with a fallback to the session stored by Jellyfin Web. Web upgrades can change these interfaces or the details route. The **Manage sharing** button appears only on movie, series, season, and episode pages when Jellyfin Web’s API client can report the item type. Otherwise it appears on every details page and the sidecar rejects other item types. Native apps can play shared items from their libraries. Sharing controls are provided in the injected Web client.

## Operations and troubleshooting

| Symptom | What to check |
| --- | --- |
| Hardlink request returns `EXDEV` | Use one common parent mount on one filesystem. Distinct Docker mounts can produce `EXDEV` even when their device IDs match. Use symlinks across filesystems. |
| Item falls outside the personal library | Check that the item’s library is personal, that is accessible to that user only, and that its folders are mounted in the sidecar. The startup logs list each sharing user with their libraries. Shared items are reserved for the original owner to manage. |
| A user cannot share or receive | The user needs a personal library, and must not have access to all libraries. The logs explain why each library is not used. |
| Share or unshare returns a conflict | Check whether a destination already exists or has been modified. Move unfamiliar files to a safe location before retrying. |
| Share succeeded but the item is missing in Jellyfin | Confirm library access, filesystem permissions, and absolute symlink paths in the Jellyfin container. Check sidecar logs for update retries and run a library scan if needed. |
| No sharing button | Verify that `/jellyfin-share/client.js` returns JavaScript from the address you opened Jellyfin with. Check that the JavaScript Injector script is enabled, or that the patched index includes the script tag. Hard-refresh the page and open a movie or series details page. On other item types the button is hidden. |
| Original hardlinked item is gone | The recipient still has independent filesystem links. If the owner’s item is no longer available in Jellyfin, restore the original path and reindex before unsharing, or have the operator move the recipient’s entry aside. |
| Sharing reports a filesystem permission error | Run the sidecar with the UID that owns the media, or grant it read and write access. With `fs.protected_hardlinks=1`, hardlinks require ownership of the file or read and write access to it. |
| Unsharing names unexpected entries | Something wrote into the shared folder, often Jellyfin metadata. Move those entries away, mount media read-only for Jellyfin, and unshare again. |
| Symlink cleanup is skipped | Check that the owner’s storage is mounted. See the safeguard in the symlink section. |
| Sidecar refuses to start with `Permission denied` on `/data` or `/media` | On SELinux hosts such as Fedora and RHEL, add `:z` to the sidecar’s and Jellyfin’s bind mounts, for example `./share-data:/data:z`. |
| Sidecar refuses to start | Check the environment, mounted roots, state file, and whether another sidecar holds the state lock. Inspect errors before editing or removing any state. |

`GET /health` is a process health check on the internal sidecar port. Share status and changes use `GET` and `POST` on `/jellyfin-share/api/items/{item_id}` with the user’s Jellyfin session in `Authorization: Bearer <token>`. POST takes a JSON body such as `{"recipient":"bob","action":"share"}`. Use `unshare` to remove a share; unsharing an item that is not shared with that recipient returns 404. The API key reads users, libraries, and items, and sends `POST /Library/Media/Updated`; the UI uses session tokens. [Jellyfin’s library update endpoint](https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/LibraryController.cs)

The Jellyfin plugin uses a separate API under `/plugin/v1/`, authenticated with `PLUGIN_TOKEN` and described in [docs/plugin-api.md](docs/plugin-api.md). The example proxy does not forward it; only Jellyfin needs to reach it on the private network. When the plugin is installed, the Web client sends share requests to the plugin’s `JellyfinShare/` endpoints on the Jellyfin server, which forward them here. Without the plugin, it falls back to `/jellyfin-share/api/` as long as it was loaded from `/jellyfin-share/client.js`.

Failed library notifications are retried with exponential backoff, up to one hour between attempts. HTTP 401 or 403 from Jellyfin is logged as an error that points to `JELLYFIN_API_KEY`.

## Development

Base images, GitHub Actions, and Python dependencies are pinned. `requirements.in` lists the direct dependencies and `requirements.txt` locks every resolved version for the image. To update them, install `requirements.in` in a clean Python 3.12 environment and write `pip freeze` to `requirements.txt`.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The tests use temporary directories and a fake Jellyfin API, so they need neither Docker nor a Jellyfin server. The workflow runs them, plus a syntax check of `client.js`, on every pull request and before each publication.

## Publish to Docker Hub

1. Create the public Docker Hub repository `jellyfin-share` under your account or organization.
2. Add `DOCKERHUB_USERNAME` as a GitHub Actions repository variable and `DOCKERHUB_TOKEN` as a repository secret with push access.
3. Push to the default `master` branch to publish the `master` image. Push a SemVer tag such as `v1.0.0` to publish `1.0.0`, `1.0`, and `latest`. Prereleases receive their version tag.

The workflow builds a manifest for `linux/amd64` and `linux/arm64`. Consumers can pull a release with `docker pull <dockerhub-user>/jellyfin-share:1.0.0`. Releases use the [MIT License](LICENSE).
