# Sidestash

Sidestash hosts your iOS apps as an AltStore source. Upload an IPA you already
have, or connect a GitHub Actions workflow to build and publish new versions.
Uploading an existing IPA needs only Sidestash and a dashboard password.

![Sidestash dashboard showing three example apps and the source URL](docs/dashboard.png)

- **Public:** `/source.json` (AltStore v2 format, with the flat legacy fields
  most signer apps also read), `/ipa/...` downloads, and a small landing page at `/`.
- **Private:** `/admin` dashboard. Drop an .ipa and it reads the version, build,
  minimum iOS, entitlements and privacy strings out of the file, pulls the
  matching GitHub release notes, and adds the App Store "What's New" text when
  the IPA is built on the current App Store version.
- **Builds:** run an app's GitHub Actions workflow in your fork, with its
  inputs read from the workflow file, and watch it go from started to published.
  The server downloads the artifact and adds it to the source. Each app also has
  a listing editor with a live preview and its version history.

## Why builds run on GitHub, not on Unraid

Packaging an iOS tweak usually needs macOS (`xcrun`, codesigning, or a job on
`macos-latest`). A Linux container can't do that, so the server orchestrates and
GitHub builds. Check the runner availability and Actions limits for your
build repository. Your Mac stays the fallback (see below).

## 1. Try it on your Mac

1. `brew install uv` (runs the app with the right Python version; no Docker needed).
2. In this folder, run `./run-local.sh`. The first time, it creates `.env` and stops.
3. Edit `.env`: set `ADMIN_PASSWORD`, and set `PUBLIC_URL` to your Mac's LAN
   address (e.g. `http://192.168.1.50:8686`) so your iPhone can reach it.
4. Run `./run-local.sh` again and open http://localhost:8686/admin. Sign in with
   `ADMIN_USER` and `ADMIN_PASSWORD`; your password manager can save them.
   If macOS asks whether Python may accept incoming connections, allow it.
5. Open **Add app**, drop an .ipa you can distribute, and open
   `http://localhost:8686/` to see the published listing.

Use a unique password for setup. If it contains spaces, `$`, or `#`,
put it in single quotes in `.env` (for example, `ADMIN_PASSWORD='your own passphrase'`).
An empty password or the old sample value `change-me` leaves dashboard sign-in disabled
until you set a valid password or restore your saved password file.

Stop it with Ctrl-C. Everything it stores goes in `./data`.

To test the source on your iPhone, add `http://<mac-ip>:8686/source.json` while
on the same Wi-Fi. If your signer requires HTTPS, use an HTTPS address on a
reverse proxy or tunnel. You can run GitHub builds from your Mac too. If
GitHub needs to fetch a build input hosted by Sidestash, expose the
[`/base/` download path](#3-expose-only-the-public-part) at your public address.

Prefer Docker? With Docker Desktop or OrbStack running, copy `.env.example` to
`.env` if you haven't already, fill in `ADMIN_PASSWORD` and `PUBLIC_URL`, then run
`docker compose up --build`. Open the same dashboard at http://localhost:8686/admin.
Docker Compose stores data in `./data` by default.

## 2. Move it to Unraid

**Compose Manager plugin (simplest):** copy this folder to
`/mnt/user/appdata/sidestash-src`, then in `.env` set
`DATA_PATH=/mnt/user/appdata/sidestash` and `PUBLIC_URL` to the public address.
Compose Up builds the image. To bring your test data along, copy the Mac's
`data` folder to `/mnt/user/appdata/sidestash`, then update `PUBLIC_URL`.

**Or the Unraid template:** the included workflow publishes
`ghcr.io/<you>/sidestash:latest` on every push to `main` (make the package
public, or log Unraid into GHCR). Copy [`unraid/sidestash.xml`](unraid/sidestash.xml)
to `/boot/config/plugins/dockerMan/templates-user/my-sidestash.xml`, then
Docker › Add Container › Template: sidestash. It maps port 8686, `/data` to
`/mnt/user/appdata/sidestash`, and has a field for each variable below. In a fork,
change the image name and the URLs in it to your own. The workflow tests both
components before publishing. Each image is also tagged with its commit SHA.
To pin a deployment, use that tag in the template's Repository field instead
of `latest`. Keep a data backup from the same version for rolling back.

| Variable | What it's for |
|---|---|
| `PUBLIC_URL` | The address of the source as your phone sees it. Download links are built from it, so change it when you move servers. |
| `ADMIN_USER` | Username for the dashboard (default `admin`). |
| `ADMIN_PASSWORD` | Password for your first sign-in. Then choose your own under **Source › Password**, and remove this one: it isn't used any more, and anyone who can see the container's settings can read it. |
| `ADMIN_TOKEN` | Optional. Long random string for `scripts/upload.sh`. It can only upload apps. |
| `PORT` | Port the server listens on inside the container (default `8686`). Only matters with host or custom networking. |
| `GITHUB_TOKEN` | Fine-grained token limited to **Only select repositories** (your build repo, or your forks): **Actions: read and write** and **Contents: read**. To update pinned build tools from the dashboard, raise **Contents** to read and write; to use Sync fork on a fork, also add **Workflows: read and write**. Give it nothing else. Also lifts the API rate limit for changelogs. |
| `GITHUB_RELEASES_TOKEN` | Optional. For release notes from private repos `GITHUB_TOKEN` can't read, such as ones owned by another account: a fine-grained token made on that account, limited to those repos, with **Contents: read** only. Used only for release notes and screenshots, never for builds. |
| `UPLOAD_LINK_HOURS` / `UPLOAD_LINK_DOWNLOADS` | Lifetime of the private links for decrypted IPAs you upload for builds (default 3 hours, 5 downloads). |
| `PUID` / `PGID` | Docker only: the user the server runs as (default `99`/`100`, Unraid's nobody:users). It never runs as root. |
| `FORWARDED_ALLOW_IPS` | Docker only: the proxies or tunnels trusted to say who a visitor is, for locking out wrong passwords (default: private addresses, so one on your network works as is). If yours has another address, add it, separated by commas. Never use `*`: visitors could then dodge the lockout. |
| `UPDATE_CHECK_HOURS` | How often to check the original repos for releases and your forks for new commits (default `6`; `0` turns it off). |

## 3. Expose only the public part

The dashboard has a password, but there's no reason to put it on the internet.
Forward only these paths publicly: `/`, `/source.json`, `/apps.json`, `/playcover.json` (for PlayCover), `/ipa/`,
`/icons/`, `/fonts/`, the favicons (`/favicon.ico`, `/favicon.svg`,
`/apple-touch-icon.png`), and `/base/` if you upload decrypted IPAs for builds (GitHub
downloads them from there). Use the LAN address (`http://<unraid-ip>:8686/admin`) or
Tailscale for the dashboard.

Cloudflare Tunnel example (`config.yml`):

```yaml
ingress:
  - hostname: apps.example.com
    path: ^/(source\.json|apps\.json|playcover\.json|favicon\.(ico|svg)|apple-touch-icon(-precomposed)?\.png|ipa/.*|icons/.*|fonts/.*|base/.*)?$
    service: http://192.168.1.10:8686
  - service: http_status:404
```

Upload IPAs over the LAN: Cloudflare's free plan rejects request bodies over
100 MB, and many app IPAs are bigger than that. Downloads aren't affected.

**Let Cloudflare cache the IPAs.** Each IPA and image is stored under a name
unique to its content, and Sidestash tells caches to keep them for good. Cloudflare
doesn't cache `.ipa` files unless asked, so add a Cache Rule (Caching → Cache
Rules → Create rule): *URI Path starts with `/ipa/`* or *starts with `/icons/`*,
then **Eligible for cache**. Installs are then served from Cloudflare instead of
your upload bandwidth (the free plan caches files up to 512 MB). Leave `/base/`
out: those links are private and marked never to be cached.

## 4. Add an app and its build

1. Get a repo whose workflow builds the IPA. Either:
   - **One repo of your own build workflows** (recommended): each workflow
     clones the tweak's original repo at the version you ask for, so there are
     no forks to keep in sync. Give the workflow an input named `ref`, and
     Sidestash fills in the new release's tag when you start an update.
   - **A fork of the tweak's repo**, using its own workflow. Enable Actions in
     the fork (GitHub turns them off in new forks).
2. In the dashboard, open **Add app**. Either drop an .ipa you already have, or
   enter the bundle ID your build produces, a name and the original repo.
   If the App Store base app has a different bundle ID, set it under **Listing**.
3. On the app's page, under **Build**, fill in the **Build repo**, the **Workflow file**
   (the one in `.github/workflows` that builds the IPA) and the **Branch**. Sidestash
   reads the workflow's inputs and shows them as fields.
4. Fill in the inputs. Many workflows want a decrypted .ipa of the original app
   (an input with `ipa` in its name, like `ipa_url`): press **Upload .ipa**, paste a
   direct link (a Dropbox link ending in `dl=1` works), or have Sidestash
   [get it from the App Store](#get-apps-from-the-app-store-optional). GitHub downloads
   it, so uploads and App Store apps need `PUBLIC_URL` set to your public address
   and `/base/` forwarded.
5. Make sure the workflow uploads the IPA as an artifact (`actions/upload-artifact`);
   that's where Sidestash picks it up. Artifacts with "deb" in their name are skipped.

Then press **Start build**. The run panel next to it shows each stage and links
to the log on GitHub. Sidestash publishes IPAs from the confirmed run once
their bundle IDs match the app you built. The new version appears under
**Versions**. GitHub keeps the artifacts according to the repository's
retention settings. Anyone signed in to GitHub with read access to the
build repo can download them while they last. Use a short `retention-days`
on your artifact upload step to limit public availability and storage use
in private repos. [GitHub artifact retention](https://docs.github.com/en/actions/tutorials/store-and-share-data#configuring-a-custom-artifact-retention-period)

If the dispatch response gets lost, look for the run in the repository's
**Actions** tab before starting another build. You can download the correct
IPA there and upload it to Sidestash yourself.

If a run fails before it builds anything, check the runner images in the
workflow: a `runs-on` image that doesn't exist leaves the run queued, and
`ubuntu-latest` moving to a new Ubuntu has broken tweak toolchains before.
Pinning an image (e.g. `ubuntu-24.04`) fixes that.

**Keeping up with the original repos.** Every few hours Sidestash checks each
app's original repo for a new release and compares your fork's build branch with
it. The Overview's **Updates** list shows when a release is newer than the
version you've published, when the App Store has a newer base app, and, if you
build from a fork, when your fork is behind, with a **Sync fork** button. Sync does what GitHub's Sync fork
button does; if your build branch only exists in your fork (say `sidestash`,
holding your own edits), it syncs the default branch and then merges that into
your build branch. A conflict is left for you to resolve on GitHub.
**Check for updates** on the Overview checks right away.

For routine updates you don't need the app page: press **Update** next to the app on the
Overview, check the version, and press **Update** again. The steps show there until the
new version is published, and you can close the page meanwhile.

**Pinned build tools.** A build repo can keep a `pins.json` that fixes each
outside tool its workflows download (Theos, SDKs, cyan and so on) to an exact
commit or release. Sidestash checks those against their upstream with each update
check, lists them under **Build tools** on the Overview, and shows new versions
under **Updates**. **Update** commits the new pin to the build repo, so give the
GitHub token **Contents: Read and write** on that repo as well. Pins marked
`"hold": true` are skipped by **Update all**. See
[SeahDev/builds](https://github.com/SeahDev/builds) for an example.

## Get apps from the App Store (optional)

Many builds need a decrypted .ipa of the original app. With this, a build can start from **Latest
from the App Store** (or an older version you choose): Sidestash downloads the app your Apple
account has, decrypts it, and passes it to the build. If the vault is locked, the build waits until
you unlock it. If the app isn't on your account yet, it asks before adding it. Use it only for apps
you have a right to, and keep the decrypted files to yourself. It uses
[ipatool](https://github.com/majd/ipatool) and [UnfairPlay](https://github.com/DrWhax/unfairplay),
and needs an Intel or AMD server.

The Apple login never goes into Sidestash. It's kept by a second container,
`sidestash-appstore`, which has no ports and no web page. Consider using a separate Apple
account for it.

**1. Make an UnfairPlay file on your Mac** (Apple silicon):

1. In the App Store app, sign in with the Apple account you'll use here. It must be the same one.
2. Install any iPhone app from it, open the app once, and quit it.
3. Download [UnfairPlay](https://github.com/DrWhax/unfairplay/releases) and run, in its folder
   (no `/` at the end of the app's path):

   ```sh
   sudo ./unfairplay setup --app "/Applications/APPNAME.app"
   ```

   It prints where it saved the file, next to `"model"`. Keep that file private.

**2. Prepare Unraid.** In Unraid's terminal:

```sh
docker network create sidestash
mkdir -p /mnt/user/appdata/sidestash-appstore && chown 99:100 /mnt/user/appdata/sidestash-appstore
openssl rand -hex 32                                    # the token for step 3
openssl rand -hex 5 | sed 's/../:&/g; s/^/02/'          # a made-up MAC address for step 3
```

Turn on **Settings › Docker › Preserve user defined networks** (stop Docker to change it), or
Unraid deletes the network when Docker restarts.

**3. Add the container.** Copy [`unraid/sidestash-appstore.xml`](unraid/sidestash-appstore.xml) to
`/boot/config/plugins/dockerMan/templates-user/my-sidestash-appstore.xml`, then Add Container ›
Template: sidestash-appstore. Fill in the token. In **Extra Parameters** (Advanced View), replace
`CHANGE-ME` with the MAC address and leave the rest, which locks the container down.

Then edit the Sidestash container: set **Network Type** to `sidestash`, **App Store address** to
`http://sidestash-appstore:8687`, and **App Store token** to the same token. If a reverse proxy or
tunnel reaches Sidestash by container name, it has to be on that network too.

**4. Set it up.** Open the App Store container's **Console** and run `appstore setup` to choose a
passphrase. If you've chosen a password in Sidestash (**Source › Password**), use that one, so a single password
does both. Then, in Terminal on your Mac, send the UnfairPlay file straight into the vault:

```sh
ssh root@TOWER docker exec -i sidestash-appstore appstore import-model < "/path/to/the/file.bin"
```

Back in the Console, run `appstore login` and sign in. The first time can take a few minutes.

**The container locks an hour after you unlock it, and after a restart or update.** From then on it
starts nothing new. The unlocked files are cleared within a minute of that, or of any running
download, version lookup or sign-in ending (a finished download that Sidestash doesn't collect is
dropped after 30 minutes).
To change the hour, set **Lock after (minutes)** on the container. Unlock it at
`https://YOUR-SIDESTASH/unlock` (a waiting build links there), or run `appstore unlock` in its
Console. Only getting an app from the App Store needs it. The source, installs,
uploads and other builds keep working while it's locked, stopped or removed.

| Command | What it does |
|---|---|
| `appstore status` | Says what's set up and what to do next |
| `appstore unlock` / `appstore lock` | Opens or closes the vault |
| `appstore login` | Signs in again, when Apple asks for it |
| `appstore passphrase` | Changes the vault's passphrase |
| `appstore forget` | Deletes the vault, with the login and UnfairPlay file in it |

**One password for both.** Choose a password under **Source › Password** and it opens the vault too.
If the vault had a passphrase of its own, the unlock page asks for it once. After that, changing the
password changes both. If the container was off or busy at the time, the unlock page asks for the
earlier password once. Signing in doesn't unlock the vault: you type the password again when a build
needs it. Until you choose a password in Sidestash, the vault keeps its own passphrase, saved in a
password manager under the username `app-store-vault`.

**How the login is protected.** The password, session, cookies and UnfairPlay file are in one
encrypted file, `vault.enc`. Unlocked, they exist only in memory; `--memory-swap` in Extra Parameters
keeps that memory from being swapped to disk (Docker's log warns if your system can't enforce it, in
which case turn swap off on the server). Sidestash can ask for a status, a
version list or an app, and never for the login. When you unlock on that page, the passphrase
passes through Sidestash, which doesn't save or log it. Use one you don't use anywhere else, and
only over HTTPS or your home network. Your Apple ID is removed from each decrypted app,
which is then checked and deleted if anything is left. What this can't stop: someone with root on
the server while the vault is unlocked. Copies of `vault.enc` in old backups still open with the
passphrase they had then. The passphrase can't be recovered; if you lose it, run
`appstore forget` and set it up again.

ipatool depends on Apple's private systems, so it stops working now and then until it's updated.
You can still upload an existing IPA from the dashboard while the companion is unavailable.

## 5. Building on your Mac instead

Build as the tweak's README describes, then either drag the .ipa onto the
dashboard or run:

```sh
printf 'Paste your ADMIN_TOKEN: '
read -rs SIDESTASH_TOKEN
printf '\n'
SIDESTASH_URL=http://192.168.1.10:8686 SIDESTASH_TOKEN="$SIDESTASH_TOKEN" \
  ./scripts/upload.sh packages/MyTweak_1.4.0_MyApp_2.3.1.ipa "Built with FLEX"
unset SIDESTASH_TOKEN
```

**File names.** The IPA only records the base app's version, so the tweak's
version comes from the file name. Name files
`<Tweak>_<tweak version>_<App>_<app version>[_<variant>].ipa`, for example
`Sparkle_1.6.1_Instagram_454.1.0.ipa` or `YTKACE_1.1.5_YouTube_21.33.6_iOS16.ipa`,
and Sidestash reads the tweak version (1.6.1) from it. An .ipa named any other
way is published without a tweak version; set it under **Versions → Edit**, or
rename the file before uploading. Published IPAs use the same
scheme with a short content hash added, e.g. `Sparkle_1.6.1_Instagram_454.1.0_09210ece.ipa`.

## Security

- **Keep the dashboard private.** Forward only the public paths listed above;
  reach `/admin` over your LAN or Tailscale. The password is the only lock on it.
- **Signing in** sets a cookie for 30 days that pages can't read and other sites
  can't send. It's signed with a key kept in `/data/session.key` together with
  the password: change the password (or delete that file) to sign out every
  device. Over plain `http://` on your LAN the cookie isn't encrypted; Tailscale
  is, or put HTTPS in front.
- **The password isn't kept.** Once you choose one under **Source › Password**,
  only a slow, salted hash of it is, in `/data/admin.json`. It's at least 12
  characters, and it can't be recovered. If you forget it, delete that file, set
  `ADMIN_PASSWORD` and restart. That resets the dashboard, not the App Store
  vault: without its password, run `appstore forget` and set it up again.
- **Wrong passwords are throttled:** 10 in 15 minutes locks that address out
  for 15 minutes, and 100 from anywhere stops all sign-ins for as long. Devices
  already signed in keep working, and unlocking the vault or changing the password
  there has a limit of its own (10 in 15 minutes).
- **Cross-site requests are refused.** Changes are only accepted with the
  `X-Sidestash` header the dashboard sends, which another site can't add.
  `scripts/upload.sh` uses `ADMIN_TOKEN` instead, which browsers never send on
  their own. That token can upload an app and nothing else.
- **Outside build tools are pinned.** With a `pins.json` in your build repo,
  nothing a tool's author changes reaches your IPAs until you update the pin.
- **Dependencies:** Dependabot opens weekly pull requests for Python packages,
  the Docker base image and GitHub Actions.
- **Upload links are short-lived.** Public forks have public Actions logs, and
  workflows often print their inputs, so the private link to a decrypted IPA
  may be seen by others. Each one is deleted when a build that used it
  works, or after `UPLOAD_LINK_HOURS`, whichever is first; a failed run keeps
  it so you can try again. It stops downloading after `UPLOAD_LINK_DOWNLOADS`.
- **The container doesn't run as root.** It fixes ownership of `/data`, then
  drops to `PUID`:`PGID`.

## Backups

For a full backup, stop Sidestash and copy its entire `/data` volume, including
`db.json`, IPAs, images, and the dashboard's password and session files. On the
Mac that is `./data`. On Unraid, include the mapped folder in the **Appdata
Backup** plugin. Save your deployment settings separately. If you use the App
Store companion, stop it and back up its separate `/data` volume too. You'll
need the vault passphrase from the time of that backup.

To restore, stop the services, restore the saved volumes to their original
mounts with the original ownership, then restart with the deployment settings
and image versions from the backup. If the public address changed, update
`PUBLIC_URL`.

**Source → Data → Metadata export** downloads a ZIP of source data and images.
It leaves out IPAs, password and session files, and some build inputs used for
App Store downloads. Use a full volume backup for recovery.

## Things to know

- **Version numbers come from the IPA**, which means the *base app* version
  (say Instagram 454.1), because AltStore checks the downloaded app against the
  source. A new tweak release on the same base version therefore looks like
  the same version to update checkers. Install it from the source manually,
  or bump to a newer base.
- **Latest = highest version number.** When a tweak ships separate builds for
  older iOS versions, the older-iOS build never shows as an "update" over the
  newer one; AltStore picks the newest build your iOS supports using `minOSVersion`.
- **App Store notes** only attach when the IPA's version equals the version
  currently live in the App Store. "Re-pull changelogs" on a version refetches both.
- **Everything in the source is public** to anyone with the URL, including the
  modified IPAs. Decrypted IPAs you upload for builds are never listed: each
  has a long random link and is deleted when a build that used it works, or
  after `UPLOAD_LINK_HOURS`.
- **Hide from source** removes a version from the listing. Its direct download
  URL still works. Deleting the version removes the origin file. To withdraw
  cached copies from a CDN you run, also purge the IPA URL there. Remove any
  copies still stored as GitHub Actions artifacts separately. Copies people
  already downloaded or cached can remain.
- **Not affiliated** with Apple, AltStore, or the authors of any tweak or app
  you use it with.
- **No warranty.** This is a personal project; it comes as is.
- **The Docker image** contains the app code. Your `.env` and `/data` stay on your server.
- **Fonts:** SF Pro and SF Mono, bundled as web fonts in `app/static/fonts` so every
  device gets them. `scripts/build-fonts.py` rebuilds them from the fonts installed on a Mac.

## License

[MIT](LICENSE) for Sidestash's own code. It does not cover Apple's SF Pro and SF Mono
font files in `app/static/fonts`, which remain under Apple's terms, or the
third-party tools the App Store container downloads, which keep their own licenses.
