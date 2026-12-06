# jellyfin-share

Share individual movies and TV series between separate personal libraries in Jellyfin. Configured users can manage shares from an item’s details page using their existing Jellyfin session. Opening a season or episode shares its parent series.

jellyfin-share runs as a Linux Docker sidecar on amd64 and arm64. It places filesystem links in the recipient’s library and tells Jellyfin to refresh the affected path. The recipient plays the item from their own library.

## 1. Prepare your libraries

Create a Movies library and a Shows library for each user. Give each non-admin user access only to their own libraries in **Dashboard → Users → Access**. Disable media deletion for these accounts. The example mounts Jellyfin’s media read-only so Jellyfin cannot modify media or write metadata alongside it. Keep it read-only: in symlink mode Jellyfin would otherwise write the recipient’s metadata into the owner’s folder, and in hardlink mode files Jellyfin adds to a shared folder block unsharing. If you cannot mount it read-only, disable **Save artwork into media folders**, the NFO metadata saver, and saving trickplay images next to media for every library.

Use one top-level directory per movie or series. A standalone movie file directly under the movies root also works. Every file in a shared directory, including subtitles and extras, becomes available to the recipient.

```text
/srv/media/
  alice/
    movies/
      Example Film (2025)/
        Example Film (2025).mkv
    tv/
      Example Show/
        Season 01/
          Example Show S01E01.mkv
  bob/
    movies/
    tv/
```

The paths configured in Jellyfin must match the sidecar’s paths exactly. Give the sidecar account read and search access to original media, write and search access to library roots, and write access to its state directory. For hardlinks on Linux, use the media owner’s UID or grant the access required by the host’s protected-hardlink policy. Keep direct write access to these directories limited to trusted operators and media managers.

### Hardlinks on one filesystem

Bind mount the common parent directory at `/media` in both containers. Use one bind mount for the sidecar’s whole media tree. Each link is another name for the same file inode. Unsharing removes the recipient’s links. Removing the original leaves the recipient’s links intact. New files and replacements made by rename require unsharing and sharing again. In-place writes affect both names.

### Symlinks across partitions

In both Compose services, replace the `/srv/media:/media` bind mount with the commented per-user bind mounts. Set `LINK_MODE=symlink`. Use the same absolute paths inside Jellyfin and the sidecar so Jellyfin can follow the links.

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

Create the media roots for the layout you selected before starting Compose. Visit `http://127.0.0.1:8096` from the Docker host, complete Jellyfin setup, and create the libraries and users. Generate an API key under **Dashboard → API Keys**, then add it to `.env`. Configure both library paths for every participating user.

The example Compose network uses `COMPOSE_SUBNET` and gives the proxy the fixed address `PROXY_IP`. Add that address under **Dashboard → Networking → Known proxies** and restart Jellyfin. Otherwise Jellyfin sees every client as the proxy’s private address and treats remote users as local, bypassing remote-access and bitrate limits. Change both values if the subnet is already used on the host.

| Variable | Default | Purpose |
| --- | --- | --- |
| `JELLYFIN_URL` | Required | Internal HTTP(S) URL, including a Jellyfin base path if configured |
| `JELLYFIN_API_KEY` | Required | Key used to send library change notifications |
| `USER_CONFIG` | Required | JSON object keyed by lowercase Jellyfin usernames, each with absolute `movies` and `tv` directories |
| `LINK_MODE` | `hardlink` | Set to `hardlink` or `symlink` |
| `STATE_FILE` | `/data/shares.json` | Persistent JSON state, outside the media libraries |

Run one sidecar instance per set of libraries. Back up the state directory with your deployment configuration. Active shares depend on it for ownership and safe removal. Unshare entries before renaming users or moving configured library roots.

The first time a configured username signs in, the sidecar records that Jellyfin account ID in the state file. A different account presenting the same username later, for example after a rename, is refused. If you deliberately recreate a user, stop the sidecar and remove that name from `users` in the state file.

Build locally with the default `SHARE_IMAGE`.

```sh
docker compose -f docker-compose.example.yml up -d --build jellyfin-share
```

To use a published image, set `SHARE_IMAGE` to `<dockerhub-user>/jellyfin-share:<version>` in `.env`, then run:

```sh
docker compose -f docker-compose.example.yml pull jellyfin-share
docker compose -f docker-compose.example.yml up -d --no-build jellyfin-share
```

Pin both image versions for deployments. The sidecar authenticates with the standard `Authorization: MediaBrowser Token="…"` header and the `/Items/{id}` route, so it works when Jellyfin’s legacy authorization is disabled. It requires Jellyfin 10.9 or later. The example Caddy proxy listens on the host loopback interface over HTTP. For remote users, route the web client and `/jellyfin-share/*` through the same HTTPS origin. With an existing proxy, send that prefix to the sidecar on port 8000, preserving the prefix and the Authorization header. Keep the sidecar on the private network.

## 3. Inject the Web client

Export the index from the running Jellyfin container. The path below is for the official Jellyfin Docker image.

```sh
docker compose -f docker-compose.example.yml cp jellyfin:/jellyfin/jellyfin-web/index.html ./web-index.html
```

Add this tag immediately before the closing `</body>` in `web-index.html`.

```html
<script defer src="/jellyfin-share/client.js"></script>
```

Uncomment the `web-index.html` bind mount in the Compose file and recreate Jellyfin.

```sh
docker compose -f docker-compose.example.yml up -d jellyfin
```

For an existing Jellyfin deployment, use the equivalent bind mount or your existing Web script injection mechanism. A Jellyfin plugin that injects custom JavaScript into Jellyfin Web avoids patching `index.html` and survives upgrades; point it at the same script tag. If a CSP is present, allow the same-origin script and requests. Re-export and patch the index after each Jellyfin upgrade so it references the matching Web assets. Only inject scripts you trust. They run with the privileges of the user’s Jellyfin Web session.

## 4. Share and unshare

Sign in to Jellyfin Web as an owner. Open a movie or series details page, select **Manage sharing**, and choose **Share** or **Unshare** beside a recipient. Jellyfin may take time to process the path update. To verify the result, sign in as the recipient in a separate browser profile and open their library.

The injected client uses Jellyfin Web’s active API client where available, with a fallback to the session stored by Jellyfin Web. Web upgrades can change these interfaces or the details route. The **Manage sharing** button appears only on movie, series, season, and episode pages when Jellyfin Web’s API client can report the item type. Otherwise it appears on every details page and the sidecar rejects other item types. Native apps can play shared items from their libraries. Sharing controls are provided in the injected Web client.

## Operations and troubleshooting

| Symptom | What to check |
| --- | --- |
| Hardlink request returns `EXDEV` | Use one common parent mount on one filesystem. Distinct Docker mounts can produce `EXDEV` even when their device IDs match. Use symlinks across filesystems. |
| Item falls outside the personal library | Verify the item path in Jellyfin and the paths in `USER_CONFIG`. Shared items are reserved for the original owner to manage. |
| Share or unshare returns a conflict | Check whether a destination already exists or has been modified. Move unfamiliar files to a safe location before retrying. |
| Share succeeded but the item is missing in Jellyfin | Confirm library access, filesystem permissions, and absolute symlink paths in the Jellyfin container. Check sidecar logs for update retries and run a library scan if needed. |
| No sharing button | In your browser, verify that the patched index includes the script and that `/jellyfin-share/client.js` returns JavaScript. Reload and open an item’s details page. |
| Original hardlinked item is gone | The recipient still has independent filesystem links. If the owner’s item is no longer available in Jellyfin, restore the original path and reindex before unsharing, or have the operator move the recipient’s entry aside. |
| Sharing reports a filesystem permission error | Run the sidecar with the UID that owns the media, or grant it read and write access. With `fs.protected_hardlinks=1`, hardlinks require ownership of the file or read and write access to it. |
| Unsharing names unexpected entries | Something wrote into the shared folder, often Jellyfin metadata. Move those entries away, mount media read-only for Jellyfin, and unshare again. |
| Symlink cleanup is skipped | Check that the owner’s storage is mounted. See the safeguard in the symlink section. |
| Sidecar refuses to start with `Permission denied` on `/data` or `/media` | On SELinux hosts such as Fedora and RHEL, add `:z` to the sidecar’s and Jellyfin’s bind mounts, for example `./share-data:/data:z`. |
| Sidecar refuses to start | Check the environment, mounted roots, state file, and whether another sidecar holds the state lock. Inspect errors before editing or removing any state. |

`GET /health` is a process health check on the internal sidecar port. Share status and changes use `GET` and `POST` on `/jellyfin-share/api/items/{item_id}` with the user’s Jellyfin session in `Authorization: Bearer <token>`. POST takes a JSON body such as `{"recipient":"bob","action":"share"}`. Use `unshare` to remove a share; unsharing an item that is not shared with that recipient returns 404. The API key is reserved for `POST /Library/Media/Updated`; the UI uses session tokens. [Jellyfin’s library update endpoint](https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/LibraryController.cs)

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
