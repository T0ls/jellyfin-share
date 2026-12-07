# jellyfin-share

Share individual movies and TV series between personal libraries in Jellyfin.

Each user keeps their own library. From a movie or series page, its owner selects **Manage sharing** and shares it with another user. jellyfin-share places a filesystem link to the item in the recipient’s library and tells Jellyfin to pick it up, so the recipient plays it from their own library, in any Jellyfin app. Unsharing removes the link. Opening a season or an episode shares the whole series.

The image runs on `linux/amd64` and `linux/arm64`, next to Jellyfin.

## How it works

- **jellyfin-share** (this container) is the only component that writes to media folders. It creates and removes links, and reads users and libraries from Jellyfin with an API key.
- **A reverse proxy** serves Jellyfin and jellyfin-share on the same address, so Jellyfin Web can reach `/jellyfin-share/*`.
- **A small script** in Jellyfin Web adds the **Manage sharing** button. It is loaded with a Jellyfin plugin or a patched `index.html`.

Jellyfin itself mounts media read-only.

## Requirements

- Jellyfin 10.9 or later in Docker. Tested with 12.4.
- Media on Linux-local storage that both containers can mount.
- One personal library per user and type, as described in [Library layout](#library-layout).

## Quick start

### 1. Compose file

Create a directory with this `compose.yaml`. Replace `/srv/media` with your media folder and `1000:1000` with the user and group that own it.

```yaml
services:
  jellyfin:
    image: jellyfin/jellyfin:12.4
    user: "1000:1000"
    restart: unless-stopped
    volumes:
      - ./jellyfin-config:/config
      - ./jellyfin-cache:/cache
      - /srv/media:/media:ro

  jellyfin-share:
    image: t01s/jellyfin-share:latest
    user: "1000:1000"
    restart: unless-stopped
    depends_on:
      jellyfin:
        condition: service_healthy
    environment:
      JELLYFIN_URL: http://jellyfin:8096
      JELLYFIN_API_KEY: ${JELLYFIN_API_KEY}
    volumes:
      - ./share-data:/data
      - /srv/media:/media
    read_only: true
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true

  proxy:
    image: caddy:2.11.9-alpine
    restart: unless-stopped
    depends_on:
      jellyfin:
        condition: service_healthy
    ports:
      - "127.0.0.1:8096:8080"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
    networks:
      default:
        ipv4_address: 172.30.0.10

networks:
  default:
    ipam:
      config:
        - subnet: 172.30.0.0/24
```

Next to it, create `Caddyfile`:

```caddyfile
:8080 {
    handle /jellyfin-share/* {
        reverse_proxy jellyfin-share:8000
    }

    handle {
        reverse_proxy jellyfin:8096
    }
}
```

With an existing proxy, use the same routing: `/jellyfin-share/*` to `jellyfin-share:8000`, keeping the path and the `Authorization` header, and everything else to Jellyfin. Do not publish port 8000 of jellyfin-share.

The example listens on `127.0.0.1:8096` over HTTP. For remote access, put HTTPS in front of the proxy and serve Jellyfin and `/jellyfin-share/*` from the same address.

### 2. Set up Jellyfin

```sh
mkdir -p jellyfin-config jellyfin-cache share-data
docker compose up -d jellyfin proxy
```

1. Open `http://127.0.0.1:8096` and complete the Jellyfin setup.
2. Create the users and their personal libraries. See [Library layout](#library-layout).
3. Under **Dashboard → Networking → Known proxies**, add `172.30.0.10`, the proxy’s address, then restart Jellyfin. Without it, Jellyfin sees every client as the proxy and treats remote users as local. If `172.30.0.0/24` is already in use on your host, change the subnet and the address in both places.
4. Under **Dashboard → API Keys**, create a key for jellyfin-share.

### 3. Start jellyfin-share

Put the API key in a `.env` file next to `compose.yaml`:

```sh
echo 'JELLYFIN_API_KEY=<your key>' > .env
chmod 600 .env
docker compose up -d jellyfin-share
docker compose logs jellyfin-share
```

The log lists each user who can share and their libraries, and explains why any library is not used.

### 4. Add the button to Jellyfin Web

Load the script with one of the two methods in [Web client](#web-client), then open a movie you own and look for **Manage sharing** in the bottom-right corner.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `JELLYFIN_URL` | Required | Jellyfin’s address on the Docker network, including its base path if you set one |
| `JELLYFIN_API_KEY` | Required | Jellyfin API key, used to read users and libraries and to notify Jellyfin of changes |
| `LINK_MODE` | `auto` | `auto` uses hardlinks on one filesystem and symlinks otherwise. `hardlink` or `symlink` forces one kind |
| `TARGET_LIBRARIES` | Empty | For users with several personal libraries of one type: comma-separated names of the libraries that receive shares |
| `STATE_FILE` | `/data/shares.json` | Share state. Keep it on a volume outside the media folders |
| `ALLOW_MASS_CLEANUP` | Empty | Set to `1` for one restart to allow removing many symlink shares at once. See [Symlinks](#symlinks) |
| `PLUGIN_TOKEN` | Empty | Shared token for the upcoming jellyfin-share Jellyfin plugin. Leave empty |

| Path | Description |
| --- | --- |
| `/data` | State directory. Back it up: active shares depend on it for safe removal |
| Media folders | Mounted read-write, at exactly the same paths as in Jellyfin |

Run the container as the user that owns the media. The image needs no capabilities and works with a read-only root filesystem. On SELinux hosts such as Fedora and RHEL, add `:z` to the bind mounts, for example `./share-data:/data:z`. Unshare items before moving library folders.

`GET /health` on port 8000 answers `{"status": "ok"}` while the service runs.

## Library layout

jellyfin-share reads users, libraries, and access rights from Jellyfin. Changes made in Jellyfin are picked up within 5 minutes, or at the next restart.

### Personal libraries

- A movie or series library is **personal** when exactly one user can access it. Items can be shared only from and into personal libraries.
- In **Dashboard → Users → Access**, give each user access to their own libraries only, and disable media deletion.
- Users with **Enable access to all libraries**, usually administrators, already see everything. They neither share nor receive.
- A library several users can access, such as a family library, is not personal and is not used.
- Shares go into the recipient’s personal library of the same type. If they have several, set `TARGET_LIBRARIES`. Otherwise the first one alphabetically is used.
- Folders of different users must not overlap.
- The first share into a folder adds a hidden `.jellyfin-share` file there. It keeps Jellyfin scanning the folder after the last share is removed. Leave it in place.

### Movies

Each movie must be **directly** inside the movies folder, as a single file or in its own folder. Everything in that folder is shared.

```text
movies/
  Standalone Film (2020).mkv            ✅ single file
  Inception (2010)/                     ✅ folder for one movie
    Inception (2010).mkv
    Inception (2010) - 4K.mkv           ✅ other versions of the same movie
    Inception (2010).en.srt             ✅ subtitles, NFO, artwork
    extras/                             ✅ special features
      Making of.mkv
```

Other videos inside a movie folder are allowed only in Jellyfin’s extras folders: `extras`, `trailers`, `featurettes`, `behind the scenes`, `deleted scenes`, `interviews`, `scenes`, `samples`, `shorts`, `clips`, `other`, `backdrops`, and `theme-music`. These layouts are rejected, because sharing them would share other movies too:

```text
movies/
  Star Wars/                            ❌ several movies in one folder
    Episode IV.mkv
    Episode V.mkv
  Collection/                           ❌ movie one level too deep
    The Matrix (1999)/
      The Matrix (1999).mkv
  Film (2020)/
    Film (2020).mkv
    Sequel/                             ❌ video in a folder that is not an extras folder
      Sequel.mkv
```

Group movies with Jellyfin **Collections** instead of folders.

### Series

Each series must have its own folder **directly** inside the series folder.

```text
tv/
  Breaking Bad/                         ✅
    Season 01/
      Breaking Bad S01E01.mkv
  Anime/                                ❌ series inside another folder
    One Piece/
      Season 01/
```

### Other rules

- Shared items may contain only regular files and folders, no symbolic links.
- The recipient must not already have an item with the same file or folder name.
- Only the original owner can share or unshare an item. Received items cannot be shared again.
- Keep media read-only for Jellyfin. Otherwise Jellyfin writes metadata into shared folders, and unsharing refuses to remove files it did not create. If you cannot, disable **Save artwork into media folders**, NFO saving, and saving trickplay images next to media in every library.

## Hardlinks and symlinks

With `LINK_MODE=auto`, each share uses a hardlink when the owner’s and the recipient’s folders are on the same filesystem, and a symlink otherwise. If a hardlink fails anyway, the share falls back to a symlink and the log says so.

| | Hardlinks | Symlinks |
| --- | --- | --- |
| Storage | One filesystem | Any local filesystems |
| Mounts | One mount of the common parent folder | One mount per user folder, identical in both containers |
| Episodes added after sharing | Not shared: unshare and share again | Appear automatically |
| Original deleted | The recipient keeps the files | The share is removed automatically |

### Hardlinks

Mount the parent folder of all libraries once, at the same path in both containers, as in the quick start. Separate mounts of one disk count as different filesystems for hardlinks.

### Symlinks

When users’ media are on different disks or datasets, mount each user’s folder in **both** containers at the same path, so Jellyfin can follow links into another user’s folder. Mounting at the host path keeps links valid on the host too:

```yaml
  jellyfin:
    volumes:
      - /mnt/disk1/alice:/mnt/disk1/alice:ro
      - /mnt/disk2/bob:/mnt/disk2/bob:ro
  jellyfin-share:
    volumes:
      - /mnt/disk1/alice:/mnt/disk1/alice
      - /mnt/disk2/bob:/mnt/disk2/bob
```

Point the Jellyfin libraries at the same paths.

When an original is moved or deleted, its symlink shares are removed within seconds, or within 5 minutes on network filesystems. As a safeguard against unmounted storage, nothing is removed from a library folder that is empty or unreadable, or that lost more than half of its shared items at once (at least 3). The log reports it instead. If the originals were really deleted, restart once with `ALLOW_MASS_CLEANUP=1`, then remove it.

Large libraries may exceed the host’s inotify limit. The log then says so, and removals fall back to the 5-minute check until you raise `fs.inotify.max_user_watches`.

## Web client

The **Manage sharing** button is a script served by jellyfin-share at `/jellyfin-share/client.js`. Load it into Jellyfin Web with one of these methods, not both. Only load scripts you trust: they run with the user’s Jellyfin session.

### Option A: JavaScript Injector (recommended)

This survives Jellyfin upgrades. It needs two third-party Jellyfin plugins, which run with the server’s full privileges.

1. In **Dashboard → Plugins → Repositories**, add:

   | Plugin | Repository URL |
   | --- | --- |
   | File Transformation | `https://www.iamparadox.dev/jellyfin/plugins/manifest.json` |
   | JavaScript Injector (Jellyfin 12.x) | `https://raw.githubusercontent.com/n00bcodr/jellyfin-plugins/main/12/manifest.json` |

   For other Jellyfin versions, use the manifest listed in the [JavaScript Injector repository](https://github.com/n00bcodr/Jellyfin-JavaScript-Injector).
2. In **Dashboard → Plugins → Catalog**, install both, then restart Jellyfin.
3. In the **JavaScript Injector** settings, add this script, enable it, and save:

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

   Paste this loader, not the contents of `client.js`. The script must load from `/jellyfin-share/client.js` to find jellyfin-share.
4. Reload Jellyfin Web with Ctrl+F5.

### Option B: Patch `index.html`

Use this if you cannot install plugins. Redo it after **every** Jellyfin upgrade: an outdated `index.html` breaks Jellyfin Web. Pin the Jellyfin image version.

1. Copy the page out of the running container:

   ```sh
   docker compose cp jellyfin:/jellyfin/jellyfin-web/index.html ./web-index.html
   ```
2. Add the script before `</body>`:

   ```sh
   sed -i 's|</body>|<script defer src="/jellyfin-share/client.js"></script></body>|' web-index.html
   grep -c 'jellyfin-share/client.js' web-index.html    # must print 1
   ```
3. Add `- ./web-index.html:/jellyfin/jellyfin-web/index.html:ro` to Jellyfin’s volumes and run `docker compose up -d jellyfin`.

### Check

```sh
curl -s http://127.0.0.1:8096/jellyfin-share/client.js | head -1
```

It must print `/* Add share controls to Jellyfin Web item details pages. */`. HTML or nothing means the proxy does not route `/jellyfin-share/*` to jellyfin-share.

## Usage

Sign in to Jellyfin Web, open a movie or series you own, select **Manage sharing**, and choose **Share** or **Unshare** next to a user. Jellyfin may take a moment to show the change in the recipient’s library.

Sharing is managed from Jellyfin Web in a browser. Recipients can watch shared items in any Jellyfin app.

## Troubleshooting

| Problem | What to check |
| --- | --- |
| No **Manage sharing** button | `/jellyfin-share/client.js` must load from the address you open Jellyfin with (see [Check](#check)). Check that the script is enabled, then reload with Ctrl+F5. The button appears only on movie, series, season, and episode pages. |
| “Sharing is not ready” | jellyfin-share cannot read users and libraries from Jellyfin. The log says why, usually a wrong `JELLYFIN_URL` or `JELLYFIN_API_KEY`. It retries every 15 seconds. |
| A user cannot share or receive | The user needs a personal library and must not have access to all libraries. The log explains why each library is not used. |
| “The item is outside your personal libraries” | The library must be accessible to that user only, and its folders mounted in jellyfin-share at the same path as in Jellyfin. |
| Filesystem permission error | Run jellyfin-share as the user that owns the media. With the host setting `fs.protected_hardlinks=1`, hardlinks require owning the file. |
| `EXDEV` error | Hardlinks across filesystems or separate mounts. Use `LINK_MODE=auto`, or mount the common parent folder once. |
| Conflict when sharing | The recipient already has an item with that name. |
| Unsharing lists unexpected files | Something, often Jellyfin metadata, wrote into the shared folder. Move those files away, mount media read-only for Jellyfin, and unshare again. |
| Shared item missing in Jellyfin | Check the recipient’s library access, file permissions, and that symlink targets exist at the same path inside the Jellyfin container. Run a library scan. |
| Symlink cleanup skipped | Check that the owner’s storage is mounted. See [Symlinks](#symlinks). |
| Container does not start | Read the log. Common causes: missing variables, an unmounted media folder, or another jellyfin-share instance using the same state file. Do not edit the state file by hand. |

## License

[MIT](LICENSE)
