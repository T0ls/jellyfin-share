# jellyfin-share

Share individual movies and TV series between users’ libraries in Jellyfin.

Jellyfin can only give a user access to a whole library. jellyfin-share lets you share one movie or series with another user, without giving them the rest of your library.

<p align="center">
  <img src="https://img.shields.io/github/last-commit/T0ls/jellyfin-share/master?logo=semantic-release&logoColor=white&label=Last%20Updated&labelColor=black&color=AA5CC3&cacheSeconds=3600" alt="Last Updated">
  <img src="https://img.shields.io/github/v/release/T0ls/jellyfin-share?logo=github&label=Release&labelColor=black&color=00A4DC&cacheSeconds=3600" alt="Latest Release">
  <img src="https://img.shields.io/badge/Jellyfin%20Version-12.4-AA5CC3?logo=jellyfin&logoColor=00A4DC&labelColor=black" alt="Jellyfin Version">
  <br><br>
  <img src="https://img.shields.io/docker/pulls/t01s/jellyfin-share?logo=docker&logoColor=white&label=Docker%20Pulls&labelColor=black&color=00A4DC&cacheSeconds=600" alt="Docker Pulls">
  <img src="https://img.shields.io/github/license/T0ls/jellyfin-share?label=License&labelColor=black&color=AA5CC3" alt="License">
  <br><br>
  <img alt="Jellyfin Share" src="https://raw.githubusercontent.com/T0ls/jellyfin-share/master/images/jellyfin-share.png" width="80%">
</p>

Each user keeps their own library. From a movie or series page, the library’s owner selects **Manage sharing** and shares it with another user. jellyfin-share places a filesystem link to the item in the recipient’s library and tells Jellyfin to pick it up, so the recipient plays it from their own library, in any Jellyfin app. Unsharing removes the link. Opening a season or an episode shares the whole series.

The image runs on `linux/amd64` and `linux/arm64`, next to Jellyfin.

<p align="center">
  <img alt="The Manage sharing dialog on a movie page" src="https://raw.githubusercontent.com/T0ls/jellyfin-share/master/images/manage-sharing.png" width="49%">
  <img alt="The Borrow catalog of a library lent to the user" src="https://raw.githubusercontent.com/T0ls/jellyfin-share/master/images/borrow-catalog.png" width="49%">
</p>

## Features

- **Share one title at a time**: from a movie or series page, share it with a user or unshare it, in one click.
- **Plays everywhere**: shared items sit in the recipient’s own library, so they play in any Jellyfin app.
- **Borrowing**: administrators can let a library lend, so other users browse it and borrow titles themselves, then return them.
- **No copies**: shares are hardlinks or symlinks, so they take no extra disk space. A borrower can choose to keep a real copy where the lending library allows it.
- **Owners and viewers**: administrators choose who owns each library; owners choose who their libraries receive from and lend to.
- **Safe for your files**: Jellyfin can keep media read-only, the container runs read-only with no capabilities, and deleting a shared item never deletes the owner’s files.
- **In your language**: English, Italian, Spanish, and Simplified Chinese.

## How it works

- **jellyfin-share** (this container) is the only component that writes to media folders. It creates and removes links, and reads users and libraries from Jellyfin with an API key. Jellyfin itself can mount media read-only, which is recommended.
- **The [Jellyfin Share plugin](https://github.com/T0ls/jellyfin-share-plugin)** runs inside Jellyfin and is required. It adds the **Manage sharing** button to Jellyfin Web, checks who is signed in, and forwards share requests to jellyfin-share over the internal Docker network, authenticated with a shared token. Its settings page sets who owns each library. It also tells jellyfin-share right away when users or libraries change.

jellyfin-share has no public port: only Jellyfin talks to it.

## Requirements

- Jellyfin 12.4 or later in Docker, with the Jellyfin Share plugin 0.8.0.0 or later (plugin API v2). The users' own settings page (Profile → Settings → Jellyfin Share) needs plugin 0.9.0.0 or later, removing the shares of users deleted in Jellyfin needs plugin 0.10.0.0 or later, keeping borrows needs plugin 0.11.0.0 or later, and borrowing from links needs plugin 0.12.0.0 or later.
- Media on Linux-local storage that both containers can mount.
- Movie and series libraries laid out as described in [Library layout](#library-layout).

## Quick start

### 1. Compose file

Create a directory with this `compose.yaml`. Replace `/srv/media` with your media folder and `1000:1000` with the user and group that own it.

```yaml
services:
  jellyfin:
    image: jellyfin/jellyfin:12.4
    user: "1000:1000"
    restart: unless-stopped
    ports:
      - "8096:8096"
    volumes:
      - ./jellyfin-config:/config
      - ./jellyfin-cache:/cache
      - /srv/media:/media:ro

  jellyfin-share:
    image: t01s/jellyfin-share:3.5.1
    user: "1000:1000"
    restart: unless-stopped
    depends_on:
      jellyfin:
        condition: service_healthy
    environment:
      JELLYFIN_URL: http://jellyfin:8096
      JELLYFIN_API_KEY: ${JELLYFIN_API_KEY}
      PLUGIN_TOKEN: ${PLUGIN_TOKEN}
      TZ: Europe/Rome              # your time zone, for log timestamps
    volumes:
      - ./share-data:/data
      - /srv/media:/media
    read_only: true
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
```

Do not publish a port for jellyfin-share. Jellyfin reaches it at `http://jellyfin-share:8000` on the Compose network.

### 2. Set up Jellyfin

```sh
mkdir -p jellyfin-config jellyfin-cache share-data
echo "PLUGIN_TOKEN=$(openssl rand -hex 32)" > .env
chmod 600 .env
docker compose up -d jellyfin
```

1. Open `http://<server>:8096` and complete the Jellyfin setup.
2. Create the users and their libraries. See [Library owners](#library-owners).
3. Under **Dashboard → API Keys**, create a key for jellyfin-share and add it to `.env`:

   ```sh
   echo 'JELLYFIN_API_KEY=<your key>' >> .env
   ```

### 3. Start jellyfin-share

```sh
docker compose up -d jellyfin-share
docker compose logs jellyfin-share
```

The log lists each library with its owners and the users it receives shares for, and explains why any library cannot be used.

### 4. Install the plugin

1. In **Dashboard → Plugins → Repositories**, add a repository with the URL:

   ```text
   https://github.com/T0ls/jellyfin-share-plugin/releases/latest/download/manifest.json
   ```
2. In **Dashboard → Plugins → Catalog**, install **Jellyfin Share**, then restart Jellyfin.
3. In **Dashboard → Plugins → Jellyfin Share**, set:
   - **Sidecar URL**: `http://jellyfin-share:8000`
   - **Plugin token**: the `PLUGIN_TOKEN` value from `.env`

   Save, then select **Test connection**. It must report that the sidecar is reachable and ready.
4. In the same settings page, choose the owners of each library and fix any problem it reports. See [Library owners](#library-owners).
5. Reload Jellyfin Web with Ctrl+F5, open a movie you own, and look for **Manage sharing** in the bottom-right corner.

Third-party plugins run with the full privileges of the Jellyfin server. The plugin is open source; review it before installing.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `JELLYFIN_URL` | Required | Jellyfin’s address on the Docker network, including its base path if you set one |
| `JELLYFIN_API_KEY` | Required | Jellyfin API key, used to read users and libraries and to notify Jellyfin of changes |
| `PLUGIN_TOKEN` | Required | Token shared with the plugin: 32 to 512 characters, for example `openssl rand -hex 32` |
| `LINK_MODE` | `auto` | `auto` uses hardlinks on one filesystem and symlinks otherwise. `hardlink` or `symlink` forces one kind |
| `STATE_FILE` | `/data/shares.json` | Share state. Keep it on a volume outside the media folders |
| `TZ` | `UTC` | Time zone of log timestamps, for example `Europe/Rome` |
| `ALLOW_MASS_CLEANUP` | Empty | Set to `1` for one restart to allow removing many symlink shares at once. See [Symlinks](#symlinks) |

| Path | Description |
| --- | --- |
| `/data` | State directory: shares and library settings. Back it up: active shares depend on it for safe removal |
| Media folders | Mounted read-write, at exactly the same paths as in Jellyfin |

Anyone with `PLUGIN_TOKEN` can act as any user towards jellyfin-share and change library owners, so keep it private and keep port 8000 off public networks.

Run the container as the user that owns the media. The image needs no capabilities and works with a read-only root filesystem. On SELinux hosts such as Fedora and RHEL, add `:z` to the bind mounts, for example `./share-data:/data:z`. Unshare items before moving library folders.

`GET /health` on port 8000 answers `{"status": "ok"}` while the service runs.

## Library layout

jellyfin-share reads users, libraries, and access rights from Jellyfin. With the plugin, changes made in Jellyfin apply within seconds. Without it, or for changes outside Jellyfin, within 5 minutes or at the next restart.

### Library owners

In **Dashboard → Plugins → Jellyfin Share**, an administrator configures every movie and series library. A new library is **not configured**: it does nothing until its settings are saved. When only one user can access it, that user is suggested as its owner.

> [!WARNING]
> Prefer **one personal library per user**, and share between them, over libraries that several users access. A library with several users is harder to reason about and easier to get wrong:
> - Everyone who can access it sees everything shared or lent into it, even if you lent a library to only one of them.
> - With several owners, any owner can share and unshare its items, and change its receiving and lending, also what another owner set up.
> - A user who views your library cannot borrow or receive into it, only into a library of their own; users who only view others' libraries cannot receive at all.
> - Giving someone access later does not move anything: shares already made stay where they are, and the log reports the ones that no longer follow the rules.
> - With writable media, any of these users who may delete media can delete files through shares in it. Mount media read-only for Jellyfin, and disable media deletion for users.

- **Owners**: among the users who can access the library, the administrator marks its owners. Owners share the library's items, unshare them (also what another owner shared), and receive shares and borrows into it. Users with access who are not owners are **viewers**: they see everything in the library, including what its owners receive or borrow, and change nothing.
- **Owners can change their libraries** (on by default): owners change receiving and lending of the libraries they own themselves, in their own settings (see [Usage](#usage)). Only administrators choose owners. Turn it off in the plugin settings to manage everything yourself.
- **Receives shares** sets whether the library receives shares for its owners, from everyone or only from chosen users. You can share only with users who **own** a library that receives from you, and the share goes there: the one the fewest users can access, then the first by name. **Manage sharing** shows, next to each user, everyone who will see the item.
- **Lends** (off by default) lets users borrow from the library themselves, everyone or only chosen users. Borrowers see the library's titles and posters in a catalog. A user can borrow only into a library they own that receives. Users who can already access the library, and users with **Enable access to all libraries**, never borrow or receive. Turn lending on only for libraries whose titles you are happy for those users to see.
- **Borrowers can keep a copy** (off by default, with **Lends**) lets borrowers keep a symlink borrow: jellyfin-share copies the files into their library, so they keep the title when the original is deleted. The copy uses their disk space. It does not follow later changes to the original, such as an upgraded file. Hardlink borrows keep their files anyway.
- **Only through links** (off by default, with **Lends**) lends the library without listing it in the **Borrow** catalog: users can borrow a title only by opening its page from a direct link, such as Jellyseerr's **Play on Jellyfin**. Useful for libraries that Jellyseerr fills, so users get what they look for without browsing others' libraries.
- **No duplicates**: nobody gets an item they already see, through their own library or one they view. When a new share or borrow makes another user's copy unnecessary (everyone who sees it now sees the new one), that copy is paused, and it comes back when the new one is removed.
- Settings refer to users and libraries by ID, so renaming users changes nothing. Renaming a library gives it a new ID in Jellyfin: jellyfin-share recognizes it by its folders and keeps its settings. An owner who was deleted or lost access is ignored, and the settings page shows why.
- Removing a library in Jellyfin deletes no file, and neither does jellyfin-share: shares in it stay on disk, and the log says what is left. Add a library with the same folders to get it back with its settings.
- When you delete a user in Jellyfin, the shares and borrows they received that nobody else sees are removed. Those that other users still see stay, shown as **Deleted user**, and the owners of the original can unshare them.
- In **Dashboard → Users → Access**, disable media deletion for users.
- A folder must belong to one library only, and library folders must not be inside each other.
- The first share into a folder adds a hidden `.jellyfin-share` file there. It keeps Jellyfin scanning the folder after the last share is removed. Leave it in place.
- The log reports shares that break these rules after a settings or access change (for example, in a library the recipient no longer owns), items a user sees twice, and symlinks in library folders that jellyfin-share did not create. Changes to settings or access never move files.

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
- Received items cannot be shared again. When ownership changes, the new owners manage existing shares.
- Mounting media read-only for Jellyfin is recommended. If Jellyfin can write to media:
  - Jellyfin may write metadata into shared folders, and unsharing then refuses to remove files it did not create. Disable **Save artwork into media folders**, NFO saving, and saving trickplay images, subtitles, and lyrics next to media in every library.
  - Deleting a received item in Jellyfin could delete the owner’s files through a symlink share. The plugin, version 0.6.0.0 or later, refuses deletions of items reached through a symlink share.

## Hardlinks and symlinks

With `LINK_MODE=auto`, each share uses a hardlink when the owner’s and the recipient’s folders are on the same filesystem, and a symlink otherwise. If a hardlink fails anyway, the share falls back to a symlink and the log says so.

| | Hardlinks | Symlinks |
| --- | --- | --- |
| Storage | One filesystem | Any local filesystems |
| Mounts | One mount of the common parent folder | One mount per user folder, identical in both containers |
| Episodes added after sharing | Not shared: unshare and share again | Appear automatically |
| Original deleted | The recipient keeps the files | The share is removed automatically, unless the borrower kept a copy |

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

## Usage

Sign in to Jellyfin Web, open a movie or series you own, select **Manage sharing**, and choose **Share** or **Unshare** next to a user. Jellyfin may take a moment to show the change in the recipient’s library.

If a library is lent to you, select **Borrow** on the home page or a library view, pick the library, and choose **Borrow** next to a title. It appears in your library shortly. Choose **Return** there, or on the item’s page under the same button, to remove it again. Where the library allows it, **Keep** next to a symlink borrow copies it into your library, so it stays when the original is deleted; it stays playable while it copies, and **Return** deletes the copy. With one Jellyseerr for everyone, a title another user already has shows as available and cannot be requested. Choose **Play on Jellyfin** there: if the title is in a library lent to you, Jellyfin offers to borrow it. Owners of the library a share or borrow is in can return it; viewers cannot. Owners of the original see borrowers in **Manage sharing** and can remove a borrow with **Unshare**.

Your own settings are under your profile, **Settings → Jellyfin Share**: whether to show the **Manage sharing** and **Borrow** buttons, and, for the libraries you own, whether they receive shares and lend, and from or to whom. A summary shows its effect as you change it: owners, viewers, who receives into each library, and who can borrow from it. Hiding the buttons changes nothing else: you still receive shares.

Sharing is managed from Jellyfin Web in a browser. Recipients can watch shared items in any Jellyfin app.

The controls follow the display language set in Jellyfin: English, Italian, Spanish, or Simplified Chinese, with English for any other language. Some detailed error messages, such as those about library layout or the filesystem, stay in English. The plugin's administrator settings are in English. Corrections and new languages are welcome: the translations are in `app/static/client.js`.

## Upgrading from 2.x

Version 3 uses plugin API v2: update the plugin to 0.8.0.0 or later together with jellyfin-share. Plugin 0.8.0.0 does not work with jellyfin-share 2.x (its connection test asks you to update jellyfin-share, and sharing is hidden), so stay on plugin 0.7.0.0 until you update both.

- **Automatic** ownership is gone. On its first start, jellyfin-share converts the settings and logs each conversion: a library that one user could access is owned by that user, **A user** and **Nobody** keep their owner, and **Everyone with access** makes everyone who could access the library an owner. Libraries that several users accessed automatically are not configured: choose their owners.
- Shares and borrows now go only into libraries their recipients own. A user who only views someone else's library can no longer receive: make them an owner of a library of their own.
- Existing shares stay where they are. Check the log for shares that break the new rules.

## Upgrading from 1.x

Version 2 requires the plugin, version 0.4.0.0 or later for the library settings.

- The reverse proxy and the script loaded into Jellyfin Web (JavaScript Injector or a patched `index.html`) are no longer used. Remove them and install the plugin.
- `PLUGIN_TOKEN` is required.
- `TARGET_LIBRARIES` is replaced by **Receives shares** in the plugin settings. Remove it.
- Existing shares are kept. Libraries keep their 1.x behavior until you change their owner: **Automatic** is the old rule.

## Troubleshooting

| Problem | What to check |
| --- | --- |
| No **Manage sharing** button | **Test connection** must succeed and **Load the sharing client in Jellyfin Web** must be enabled in the plugin settings. Then reload with Ctrl+F5. The button appears only on movie, series, season, and episode pages. |
| **Test connection** fails | The sidecar URL must be `http://jellyfin-share:8000` with both containers on the same Compose network, and the token must match `PLUGIN_TOKEN` exactly. Restart jellyfin-share after changing `.env`. |
| “Sharing is not ready” | jellyfin-share cannot read users and libraries from Jellyfin. The log says why, usually a wrong `JELLYFIN_URL` or `JELLYFIN_API_KEY`. It retries every 15 seconds. |
| A user cannot share | The plugin settings list each library’s owners and any problem. The library’s folders must be mounted in jellyfin-share at the same path as in Jellyfin. |
| A user is not offered as a recipient | They can already access the item’s library, or none of their libraries of that type receives shares from you. |
| Filesystem permission error | Run jellyfin-share as the user that owns the media. With the host setting `fs.protected_hardlinks=1`, hardlinks require owning the file. |
| `EXDEV` error | Hardlinks across filesystems or separate mounts. Use `LINK_MODE=auto`, or mount the common parent folder once. |
| Conflict when sharing | The recipient already has an item with that name. |
| Unsharing lists unexpected files | Something, often Jellyfin metadata, wrote into the shared folder. Move those files away, mount media read-only for Jellyfin or disable the options in [Other rules](#other-rules), and unshare again. |
| Shared item missing in Jellyfin | Check the recipient’s library access, file permissions, and that symlink targets exist at the same path inside the Jellyfin container. Run a library scan. |
| Symlink cleanup skipped | Check that the owner’s storage is mounted. See [Symlinks](#symlinks). |
| Container does not start | Read the log. Common causes: missing variables, an invalid `PLUGIN_TOKEN`, an unmounted media folder, or another jellyfin-share instance using the same state file. Do not edit the state file by hand. |

## License

MIT
