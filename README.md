# icloud-linux

Mount iCloud Drive on Linux as a fast local-first FUSE filesystem with persistent caching, selective hydration, and on-demand sync.

## What This Is

`icloud-linux` makes your iCloud Drive show up like a normal folder on Linux.

It is designed to feel much more local than a naive network mount:

- folders and filenames are cached on disk
- file contents are downloaded into a local mirror on demand or in the background
- reads usually come from local storage, not from iCloud on every access
- local changes are written immediately and synced back on the next sync pass
- remote changes are pulled in by the sync engine on demand or on a timer

In practice, that means `find`, editors, shells, and normal file browsing work against a persistent local cache instead of blocking on iCloud for every operation.

## How It Works

There are three main pieces:

- Metadata crawl: the first run scans your iCloud Drive and builds a local index.
- Hydration: file contents are downloaded into the local cache — either on demand when a file is opened (lazy mode) or proactively in the background (background mode).
- Sync engine: local edits upload and remote changes are refreshed either automatically on a timer or on demand via `icloudctl sync`, which uploads pending local changes and then checks iCloud for changes.

Important behavior:

- The mount is local-first.
- Restarts reuse the existing cache instead of starting from zero.
- If you open a file before it has finished hydrating, that file is downloaded first and then served locally.
- Failed warmup downloads are retried automatically with backoff.
- If a file or folder is deleted in iCloud while it has local changes that have not been uploaded yet, those changes are kept and uploaded. A deleted folder is created again to hold them; anything in it without local changes is removed.
- If a path changed both locally and remotely, the local version is preserved as a conflict copy instead of being silently overwritten.
- With `auto_sync: false`, the driver starts and mounts immediately without spawning background polling threads. Run `icloudctl sync` when you want to upload your local changes and then pull the latest changes from iCloud.

## Who This Is For

This project is for people who want:

- a normal folder they can browse on Linux
- Apple ID + 2FA support
- a persistent local cache
- control over which folders are hydrated vs stub-only
- on-demand syncing instead of constant background polling

If you want a quick setup and do not care about the internal details, use `./icloudctl quickstart`.

## Requirements

You need:

- Linux
- Python 3 with `venv`
- FUSE
- `systemctl --user`

### Debian / Ubuntu

```bash
sudo apt-get update
sudo apt-get install -y fuse libfuse-dev pkg-config python3-venv
```

### Fedora

```bash
sudo dnf install python3-devel fuse fuse-libs fuse-devel gcc make
```

## Fast Setup

```bash
git clone https://github.com/IsmaeelAkram/icloud-linux.git
cd icloud-linux
./icloudctl quickstart ~/iCloud
```

This will:

1. create the Python virtual environment
2. install dependencies
3. create the config and user service
4. ask for your Apple ID email and password
5. run the one-time interactive authentication flow
6. start the background service

After setup, your files will be mounted at `~/iCloud` unless you chose another path.

## Simple Setup, Step By Step

If you prefer to do setup one step at a time:

```bash
./icloudctl init ~/iCloud
./icloudctl configure
./icloudctl auth
./icloudctl start
```

## Why Authentication Is Split Into Two Steps

Systemd user services are non-interactive. They cannot pause and wait for a 2FA code.

So this project uses:

- `./icloudctl auth` for the interactive one-time Apple login and 2FA flow
- a generated user service that reuses the saved session cookies in the background

If Apple expires your session, run:

```bash
./icloudctl reauth
```

`reauth` stops the service while you sign in, so the running service cannot overwrite the new session with its old one, and starts it again afterwards if it was running. It takes the same options as `auth`.

If Apple reports that updated terms of service must be accepted, run:

```bash
./icloudctl reauth --accept-terms
```

### iOS 26 Beta 2FA Workaround

iOS 26 beta may deliver a push notification popup instead of a numeric 2FA code. If this happens, use the `--force-sms` flag to bypass the push path and request an SMS code directly:

```bash
./icloudctl auth --force-sms
```

Use `--debug` to see Apple's reported auth mode and diagnose delivery issues:

```bash
./icloudctl auth --debug
```

Once the service is set up, pass these flags to `./icloudctl reauth` instead, for example `./icloudctl reauth --force-sms`, so the service is stopped while you sign in.

## Everyday Commands

```bash
./icloudctl start
./icloudctl stop
./icloudctl restart
./icloudctl reauth
./icloudctl refresh
./icloudctl status
./icloudctl logs
./icloudctl doctor
./icloudctl hydrate [--dry-run] [--verbose]
./icloudctl sync [--timeout SECONDS] [--quiet]
./icloudctl clear-cache
./icloudctl uninstall
```

What they do:

- `start`: starts the background user service
- `stop`: stops the service and unmounts the folder
- `restart`: restarts the service cleanly
- `refresh`: asks the running service to upload pending local changes and then check iCloud for changes, and returns immediately
- `status`: shows what iCloud Drive is doing (up to date, syncing, sign-in needed, ...) and whether the service is running; see [Status file](#status-file)
- `reauth`: signs in again (same options as `auth`) with the service stopped, then starts the service again if it was running
- `logs`: tails the service logs
- `doctor`: checks common setup issues
- `hydrate`: blocks until all eligible files (per `sync_paths` / `exclude_paths`) are fully downloaded locally. Use this before copying files to ensure nothing triggers a mid-copy download. `--dry-run` shows what would be downloaded without actually downloading.
- `sync`: uploads pending local changes, then checks iCloud for changes, and waits for the result (sends SIGUSR1 to the running driver). If something failed it prints the reason (for example `not signed in`, or how many folders in iCloud could not be listed) and exits non-zero. Useful when `auto_sync: false` is set.
- `clear-cache`: deletes the local mirror and sync database, then rebuilds them on next start
- `uninstall`: removes the generated user service (and the menu bar icon, if it is on)
- `tray enable|disable|status|logs|run|demo`: the optional menu bar icon; see [Menu bar icon](#menu-bar-icon)

## Menu Bar Icon

An optional icon in the top bar shows what iCloud Drive is doing: up to date, syncing, stopped, sign-in needed, offline, and so on. Its menu says what's going on, which files are moving, and offers what helps:

```
Syncing 107 items
Signed in · last checked 14 min ago
──
105 downloads waiting · 12 done · 1 change waiting to upload
Checking iCloud for changes (you asked): 340 of ~2,030 folders
Problems (1) ▸
    Couldn't download big.mov — Videos · iCloud didn't respond · 4 tries since 10:05
──
Activity
In Progress · ↑ Uploading budget.xlsx — Documents/Finance · 12 s
In Progress · ↓ Downloading IMG_0042.jpg — Photos/2025 · 3 s
↓ slides.key — Work · an app is waiting for this file
↑ Uploaded report.pdf — Documents · 2 min ago
↓ Downloaded 12 files — latest IMG_0042.jpg · 9 min ago
All Activity ▸
──
Open iCloud Drive Folder
Checking for Changes…
View Log…
Restart iCloud Drive
──
Quit iCloud Sync
```

When something needs doing, the fix comes right under the headline: for example **Reconnect** and **Sign In Again…** after the iCloud session expired.

What the rows in the middle mean (none of them can be clicked, so the menu never starts a download):

- **The queue line:** downloads waiting, background downloads done, and local changes waiting to upload. If nothing goes on because iCloud asked for fewer requests, the first two lines say so, and when it does.
- **The check line:** shows while a check you asked for runs, with an estimate from the last check's folder count. Scheduled checks show in the first two lines instead.
- **The folder line:** the folder you opened last is checked against iCloud (with `revalidate_on_open: true`): "Checking Photos…", then "Checked Photos · just now".
- **Problems:** up to eight items that failed, with the reason and how often it was tried. A change that can't be sent stays there until it is sent or not needed any more, also while it waits up to an hour for the next try. For uploads, your copy on this computer is safe. While a sign-in, network, iCloud or disk problem explains every failure, the menu says that instead of listing files.
- **Activity:** five rows, with files being synced first. Up to three are listed, marked "In Progress" once they are moving; a download that waits says why: an app opened the file, or it waits behind another download (downloads run one at a time). The other rows are the latest uploads, downloads, deletes, moves and changes found on iCloud. When iCloud Drive is stopped, it shows the last known activity and how many changes will upload when it starts.
- **All Activity:** shown when there is more: up to ten files being synced and the last 30 that finished.

The actions:

- **Open iCloud Drive Folder** (also a middle-click on the icon) opens the folder in your file manager.
- **Check iCloud for Changes Now** does what `./icloudctl refresh` does: uploads pending changes, then checks iCloud.
- **Restart** / **Start iCloud Drive** restarts or starts `icloud.service`. **Reconnect** is a restart, which usually renews an expired session without 2FA.
- **Sign In Again…** and **View Log…** open a terminal running `./icloudctl reauth` or `./icloudctl logs`.
- **Quit iCloud Sync** stops `icloud.service` and then the icon. The iCloud Drive folder isn't available until it runs again; changes that haven't uploaded are kept and upload then. Both come back after a reboot, or run `./icloudctl start` and `./icloudctl tray enable`. Logging out and in brings back the icon, but may leave iCloud Drive stopped (if lingering is on for your user); choose **Start iCloud Drive** in its menu. To hide only the icon, run `./icloudctl tray disable`.

Notifications: the icon also tells you, once, when something needs you and iCloud Drive can't fix it by itself. Its buttons do what the same menu items do.

| When | Notification | Buttons |
|---|---|---|
| The iCloud session expired (and stayed expired for a minute) | iCloud session expired | Reconnect, Sign In Again… |
| It started without a valid session | iCloud Drive is read-only | Sign In Again… |
| Apple changed its terms | Apple updated the iCloud terms | Review and Accept… |
| Apple didn't accept the Apple ID or password | Apple ID or password not accepted | Sign In Again… |
| The Apple Account is locked | Your Apple Account is locked | Sign In Again… |
| It started offline, and the network has been back for a while | iCloud Drive started offline | Reconnect |
| The service keeps crashing (and is down again) | iCloud Drive keeps stopping | View Log…, Restart |
| The service stopped with an error | iCloud Drive stopped with an error | View Log…, Start |
| The service hasn't answered for 2 minutes | iCloud Drive isn't responding | Restart |
| Its program files were moved or changed while it ran | iCloud Drive needs a restart | Restart |

- Each problem notifies once, and once more after you log in again if it is still there. When the problem goes away, the notification is withdrawn; there is no "fixed" message, the icon shows it. A sign-in notification is also withdrawn while the service is stopped, starting or restarting, when its buttons can't work, and comes back only if the problem is still there once it runs again.
- There is nothing in the first 2 minutes after login (20 s for sign-in problems), nothing new within 3 minutes after you restart, start or sign in from the menu or a notification, and at most one new notification every 30 seconds.
- Stops and restarts you asked for, network blips, slow or partial checks, and single files that fail never notify; the menu shows those.
- They use normal urgency, so with Do Not Disturb on they wait quietly in the notification list.
- To turn them off: `./icloudctl tray enable --no-notifications` (plain `./icloudctl tray enable` turns them back on). `./icloudctl tray demo session-expired` (or any one state) shows that state's notification; its buttons only log what they would do.

Turn it on (Ubuntu 24.04; everything else it needs is already installed):

```bash
sudo apt install gir1.2-ayatanaappindicator3-0.1
./icloudctl tray enable
```

The icon appears right away and at every login. Other commands:

```bash
./icloudctl tray enable --no-notifications   # the icon without notifications
./icloudctl tray disable        # remove the icon and its files
./icloudctl tray status         # enabled? running? can a panel show it? dependencies? what iCloud Drive is doing
./icloudctl tray logs           # follow the icon's log
./icloudctl tray demo [NAME]    # show every state (or one) without a running driver; clicks do nothing
./icloudctl tray run            # run it in this terminal to debug (the background copy is stopped meanwhile)
```

`make tray-enable` and `make tray-disable` do the same as the first two. `./icloudctl tray demo --list` lists the demo states.

How it runs: `tray enable` writes `~/.config/autostart/icloud-linux-tray.desktop` and a user unit, `~/.config/systemd/user/icloud-tray.service`, which runs `tray.py` with `/usr/bin/python3` (set `ICLOUD_TRAY_PYTHON` to use another Python that has PyGObject). At login the desktop runs the autostart entry, which starts the unit; systemd restarts the icon if it crashes and keeps its log. The autostart entry is the on/off switch, so turning it off in your desktop's startup applications settings turns the icon off too. The icon reads the [status file](#status-file) and asks systemd about `icloud.service`; it never touches the mounted folder itself. If you move this checkout, run `./icloudctl init` (or `./icloudctl tray enable`) again from the new place.

Where it works:

| Desktop | Icon and menu | What to do |
|---|---|---|
| Ubuntu 24.04 GNOME, X11 and Wayland (22.04 expected) | yes; Ubuntu's AppIndicator extension is on by default | `sudo apt install gir1.2-ayatanaappindicator3-0.1` |
| Debian 12/13 GNOME | yes, with the AppIndicator extension | `sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 gnome-shell-extension-appindicator`, log out and back in, then turn on "AppIndicator and KStatusNotifierItem Support" in the Extensions app |
| Fedora GNOME | yes, with the extension; a left click may wait out a possible double-click | `sudo dnf install python3-gobject gtk3 libayatana-appindicator-gtk3 gnome-shell-extension-appindicator`, log out and back in, then `gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com` |
| Arch GNOME | same as Fedora | `sudo pacman -S python-gobject gtk3 libayatana-appindicator gnome-shell-extension-appindicator`, then the same steps |
| openSUSE | as above for its desktop | `sudo zypper install python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0 typelib-1_0-AyatanaAppIndicator3-0_1` |
| KDE Plasma 5/6 | yes | the packages only |
| Xfce (with the status tray plugin), MATE, Cinnamon, LXQt, Budgie, COSMIC | yes | the packages only |
| sway, Hyprland or niri with waybar's tray | yes | niri runs the autostart entry. In sway add `exec <shim>`, in Hyprland `exec-once = <shim>`, where `<shim>` is the `sh -c "…"` command from the autostart entry's `Exec=` line |
| swaybar | icon only, no menu | use waybar's tray |
| X11 window managers with a legacy tray (i3bar, polybar, tint2) | probably; untested | the packages only |
| GNOME without the extension, bare window managers | no | `./icloudctl status` still works |

If something is missing, `./icloudctl tray enable` and `./icloudctl tray status` say what to install for your distribution.

Troubleshooting:

- **No icon.** Run `./icloudctl tray status`. "Panel support: NOT FOUND" means nothing in your session can show tray icons; on GNOME it prints how to install or turn on the AppIndicator extension. After installing the extension, log out and back in. The icon shows up by itself once a panel appears; no restart needed.
- **The icon and the folder disappeared after Quit.** Quit iCloud Sync stops both. They come back after a reboot, or run `./icloudctl start` and `./icloudctl tray enable` now.
- **A left click takes a moment** on Fedora and Arch: newer libayatana versions wait to see whether it was a double click.
- **It says "Status icon hit an error".** See `./icloudctl tray logs`; the icon keeps running and recovers on its own when it can.
- **No notifications.** `./icloudctl tray status` says whether they are off and whether a notification server is running (bare window managers need one, such as mako or dunst). Without buttons in your notification server, the notification names the menu item to choose instead.
- `./icloudctl doctor` also checks the icon: whether it is on, its dependencies, the panel, and that both units point at this checkout.

Privacy: the menu shows iCloud file names (files being synced, problems and recent activity), so keep that in mind when you share your screen. Notifications never contain file names or your Apple ID, but GNOME can show them on the lock screen. The icon reads only `status.json` and systemd's view of the service; it never reads `config.yaml`, your cookies or the log.

## Status File

While it runs, the driver writes what it is doing to a small JSON file, `status.json`, about once a second (and at least every 5 seconds). `./icloudctl status` reads it and prints a summary before the usual service status:

```
iCloud Drive: Syncing 3 items
  Signed in · last checked 4 min ago
  ↑ Uploading budget.xlsx — Documents/Finance · 12 s
  2 downloads waiting
```

Where it is (the first that applies):

1. `$ICLOUD_STATUS_PATH`, if set (the driver doesn't change the mode of an existing directory there, unless it is named `icloud-linux`)
2. `$XDG_RUNTIME_DIR/icloud-linux/status.json` (normally `/run/user/<uid>/...`, cleared at reboot)
3. `~/.local/state/icloud-linux/status.json`

The file is mode 600 in a directory with mode 700, and only the driver writes it. It contains iCloud file names (relative to iCloud Drive), counts, the driver's phase and one-line error summaries. It never contains your Apple ID, password, cookies or tokens. It is kept after the service stops, as the last known state; `./icloudctl uninstall --purge` removes it. To stop writing it, set `status_file: false` in `config.yaml`.

Other programs (status bars, scripts) may read it. Use `icloud_status.py` from this repository: `read_snapshot()` checks the file (owner, mode, size) and fills in every field, and `derive_state()` combines it with systemd's view of `icloud.service` into one headline. Some details of the format (`schema_version` 1):

- A snapshot is trusted only while the service runs, its `pid` is the service's main PID, and `heartbeat_mono` (`CLOCK_MONOTONIC` seconds) is at most 30 seconds old.
- Times are Unix-epoch seconds, except `*_mono` fields. Paths start with `/` at the top of iCloud Drive.
- `phase` is `starting`, `signing_in`, `preparing`, `mounting`, `running`, `stopping` or `stopped`.
- `auth.state` is `unknown`, `ok`, `expired` or `signed_out`, with a `reason` such as `session_expired`, `reauth_required`, `terms_required` or `offline_at_startup`.
- `transfers`, `activity` (newest first) and `problems` are capped lists; `transfers_total` and `problems_total` give the full counts. Per-file problems are left out while a sign-in, network, server or environment problem explains them.
- New fields may be added without changing `schema_version`; ignore keys you don't know.

## What Happens After You Start It

On the first run:

- the service crawls your iCloud Drive metadata
- it mounts the folder
- if `warmup_mode: background`, it starts downloading file contents into the local cache
- if `warmup_mode: lazy`, file contents download only when each file is first opened

On later runs:

- it reuses the cache stored on disk
- if `auto_sync: true`, it refreshes remote metadata and uploads local changes on a timer
- if `auto_sync: false`, it mounts immediately with no background polling; run `icloudctl sync` on demand to upload local changes and then check iCloud for changes

## Controlling the Synchronization Boundary

By default all of iCloud Drive is indexed (stubs created everywhere), and the
mount permits mutations throughout the drive. Configure `sync_paths` to make
selective sync a hard boundary: only allowlisted paths can be hydrated or
mutated through the mount.

**`sync_paths`** — allow-list. Only paths in this list have file contents
downloaded or may be created, written, truncated, renamed, moved, or deleted
through the mount. Operations outside the allowlist fail with `EACCES` and are
never queued for upload. An empty or omitted value retains unrestricted
behavior.

**`exclude_paths`** — deny-list. Paths matching these prefixes are never
hydrated or mutated through the mount, even if they fall under a `sync_path`.
The deny-list is evaluated first.

Example config:

```yaml
# Only hydrate /Downloads
sync_paths:
  - /Downloads

# But skip this large subfolder for now
exclude_paths:
  - /Downloads/Large Archive
```

With this config:

- `/Downloads/*` → file contents downloaded and mutations permitted
- `/Downloads/Large Archive/*` → stubs only; mutations rejected
- Everything else on iCloud → stubs only; mutations rejected

A stub shows a file's name, size and date. Opening one fails with `EACCES`,
since its contents are never downloaded. Folders outside `sync_paths` are not
checked for changes either: they keep showing what was in them when they last
were.

For a rename or move, both the source and destination must be permitted. A
folder that has something excluded in it can't be renamed, moved or trashed.
When you're ready to synchronize an excluded folder, remove it from
`exclude_paths` and restart the service.

## Auto-Sync vs On-Demand Sync

**`auto_sync: true`** (default) — background threads poll iCloud on the configured `upload_interval_seconds` and `remote_refresh_interval_seconds` schedules. Good for setups where files change frequently.

**`auto_sync: false`** — no polling threads start. The driver mounts and waits, and local changes stay queued until you sync. Use `icloudctl sync` when you need to: it uploads pending local changes and then pulls the latest remote changes. Good for low-churn libraries where constant polling is wasteful and you want predictable resource usage.

When `auto_sync: false`, the recommended workflow is:

```bash
icloudctl sync          # upload local changes, then pull latest metadata from iCloud
icloudctl hydrate       # download file contents for all eligible paths
# now copy from mirror: ~/.cache/icloud-linux/mirror/Downloads/
```

## Copying Files to Another Location

Once files are hydrated, copy from the local mirror rather than from the FUSE mount:

```bash
cp -r ~/.cache/icloud-linux/mirror/Downloads/ ~/Desktop/intake/
```

The mirror is a plain directory on disk — reads are instant, no network involved. Copying from the FUSE mount works too but may trigger downloads for any files not yet hydrated.

## Editing Files

Saving a file uploads it as a new version of the same iCloud file. iCloud keeps the old version until the new one has arrived, so a failed upload loses nothing. This also holds for programs that save by writing a temporary file and renaming it over the original.

A file is uploaded once the program that writes it has closed it or has not written to it for a minute. While it is being written for longer than that, for example by a large copy, it is uploaded every 10 minutes.

If iCloud refuses a change, for example because the storage is full, it is sent again in the next upload pass, and then after 1, 2, 4 and so on up to 60 minutes. When iCloud answers that there were too many requests, uploads pause, or background downloads if it was one of those, for a minute at first and for up to half an hour if that goes on. What was refused that way, or ended with a network error, is sent again after everything else. `icloudctl sync` sends everything at once.

If the file was changed on another device since the last check, both versions are kept: yours gets `.local-conflict-<time>` added to its name. That also holds if two computers with this driver save it at the same moment. If a file or folder was renamed or moved on both, the name and place that it got here are kept.

If another device has used a name that you give to a file here, and that wasn't noticed yet, iCloud adds a number to the name of yours (`report 2.pdf`). The next check gives it that name here too, and adds the other file.

## Deleting Files And The Trash

Deletes made through the mount (`rm`, Shift+Delete, or "Move to Trash" in a file manager) are sent to iCloud Drive's **Recently Deleted**, the same place deletes from a Mac or iCloud.com go. They can be recovered there for about 30 days. What another device has added to a folder goes there with it, also if that wasn't noticed here yet. If a folder's name was used again before its delete was sent, for example by a folder you moved some of its contents to, you may find it there as `name (replaced <date>)`.

File managers such as GNOME Files, Dolphin and Thunar keep their trash in a `.Trash-<uid>` (or `.Trash`) folder at the top of the mount. That folder is **local-only**:

- It is never uploaded, and a `.Trash-*` folder in iCloud Drive is ignored.
- Moving a file to the trash deletes it from iCloud Drive (into Recently Deleted) and keeps a copy in the local trash, so "Restore" in the file manager works as usual. A restored file is uploaded again as a new file.
- You can undo a delete at any time, even while it is still being sent to iCloud. In that case iCloud has already moved its copy to Recently Deleted, and yours is uploaded again as a new file.
- Emptying the trash only frees local disk space; it causes no network traffic.
- If a file had not been downloaded yet, it is downloaded before it is moved to the trash, so the local copy is complete.
- The local trash is per machine and is removed by `icloudctl clear-cache`. Recently Deleted in iCloud still has the files.

## Local Cache And Sync State

The project keeps its local state here:

- Config: `~/.config/icloud-linux/config.yaml`
- Session cookies: `~/.config/icloud-linux/cookies`
- Service env: `~/.config/icloud-linux/icloud.env`
- User service: `~/.config/systemd/user/icloud.service`
- Local cache root: `~/.cache/icloud-linux`
- Local mirror: `~/.cache/icloud-linux/mirror`
- Sync state database: `~/.cache/icloud-linux/state.sqlite3`
- Logs: `~/.local/state/icloud-linux/icloud.log`
- On-demand sync marker: `~/.local/state/icloud-linux/sync_done`

## What "Sync Engine" Means Here

This repo is not just a read-only mount and it is not only a foreground downloader.

The sync engine:

- tracks local dirty files and directories
- uploads local changes (on a timer when `auto_sync: true`, and first on every `icloudctl sync`)
- refreshes remote metadata (on a timer when `auto_sync: true`, and after the uploads on every `icloudctl sync`)
- hydrates missing file contents on demand or in the background
- preserves local conflict copies when local and remote diverge

That makes it closer to a real cached sync client than a simple network filesystem wrapper.

## Troubleshooting

### The service will not start

Run:

```bash
./icloudctl status
./icloudctl doctor
./icloudctl logs
```

### Authentication expired

When Apple ends the web session, the log shows one warning like this:

```text
iCloud session expired (Authentication required for Account. (421) during download /Documents/report.pdf): downloads and uploads are paused until it is valid again. Run './icloudctl reauth'.
```

Files that are already downloaded stay readable. Run:

```bash
./icloudctl reauth
```

Downloads and uploads also resume by themselves if a later request to iCloud succeeds; with `auto_sync: true` the scheduled refresh keeps checking. With `auto_sync: false` nothing checks on a timer, so they resume after a successful open of a file that isn't downloaded yet, `icloudctl sync`, or a restart.

### Service starts but auth fails silently (unauthenticated mode)

When running under systemd (no TTY), a failed auth parks the service in unauthenticated mode instead of crashing — this prevents the service from crash-looping and triggering Apple's account lockout. Files that are already downloaded stay readable. You will see `UNAUTHENTICATED mode` in the logs, followed by the reason and the fix:

- couldn't reach iCloud at startup: run `./icloudctl restart` once the network is back
- Apple's iCloud terms changed: run `./icloudctl reauth --accept-terms`
- the Apple Account is locked: unlock it at iforgot.apple.com, then run `./icloudctl reauth`
- Apple did not accept the Apple ID or password: correct `username` or `password` in `~/.config/icloud-linux/config.yaml` if needed, then run `./icloudctl reauth`. A failure of Apple's sign-in service can look the same; the `Failed to connect to iCloud` error just before says what Apple returned.
- Apple's servers returned an error: try `./icloudctl restart` later
- this program's files are missing or changed: run `./icloudctl restart`; if the checkout was moved, run `./icloudctl init` from its new location first
- anything else: see the `Failed to connect to iCloud` error just before; if it persists, run `./icloudctl reauth`

At boot the service often starts before the network is up, so it keeps trying to reach iCloud for up to 2 minutes (logging `Can't reach iCloud yet`) before it gives up and mounts the files that are already downloaded, read-only. Until then nothing is mounted, so the folder is empty. Don't save anything in it yet: that would be hidden once iCloud Drive is mounted over it.

### I want to rebuild everything locally

Run:

```bash
./icloudctl clear-cache
```

That removes the local mirror and sync database. The next start will rebuild them from iCloud.

### I want to confirm it is using the local cache

After the service has had time to hydrate files:

```bash
find ~/iCloud -type f | head
```

You can watch logs in another terminal:

```bash
./icloudctl logs
```

Normal activity with `auto_sync: false` will show the reconcile pass at startup and then go quiet until you run `icloudctl sync`.

### I want to check hydration progress

```bash
./icloudctl hydrate --dry-run
```

This reports how many files are already local vs need downloading, without downloading anything.

### The logs say "Remote crawl incomplete"

Some folders could not be listed during a remote refresh, for example because of a network error or a timeout. Changes found in the folders that were listed are still applied, but remote deletions are skipped until a refresh lists every folder, so a failed listing never removes files from the local cache. If the failure was temporary, nothing needs to be done: the next complete refresh applies any deletions that were held back. `icloudctl sync` reports such a refresh as a failure and says how many folders could not be listed.

If the warning appears on every refresh, a folder fails to list every time. The `Failed to enumerate` or `Timed out enumerating` lines name it, and so does the `Remote metadata crawl incomplete` line. Until that folder can be listed, files deleted on other devices stay in the local cache. Folders under `exclude_paths` are still listed, so an excluded folder can cause this too.

## Notes

- Warmup downloads are intentionally conservative because iCloud file downloads are sensitive to aggressive parallelism.
- The generated systemd unit is created by `./icloudctl`; the repo does not rely on checked-in service files anymore.
- This project currently targets a user-level systemd service, not a system-wide root service.
- SIGUSR1 makes the running driver upload pending local changes and then check iCloud for changes, whatever `auto_sync` is set to. `icloudctl sync` sends that signal and waits for the result; `icloudctl refresh` sends it and returns immediately.
