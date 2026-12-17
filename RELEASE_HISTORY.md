# OnionPress Release History

What changed in each release, newest first, written for the people who run
OnionPress. Every release adds its section here before it is cut:
`build/release.sh` puts that section at the top of the GitHub release's notes,
above GitHub's generated list of pull requests, and refuses a version that
has none.

Each section's heading is `## X.Y.Z — YYYY-MM-DD`. Full lists of changes are
on each [GitHub release](https://github.com/brewsterkahle/onionpress/releases).

## 2.8.2 — 2026-12-17

A new WordPress image on PHP 8.3.38, the security release PHP published
on 17 December 2026. On Linux, WordPress's port is no longer open to the
local network unless you turn that on. The tor image is 2.8.0's.

### What to do
- **Update** (`onionpress update`, or Check for Updates in the menu). The
  new WordPress image is pulled at the next start. Your site, its address
  and its WordPress (7.1) are untouched.
- **Linux, if you reach the site's `http://<machine>:8080` from another
  device on your network: turn LAN access back on after updating.** It is
  off after this update (#603):
  `onionpress config set LAN_ACCESS yes && onionpress restart`.
  The onion address and everything on the machine itself work as before.
  A Mac is unchanged.

### Highlights
- **PHP 8.3.38.** PHP's release of 17 December fixes 15 vulnerabilities,
  five of them rated critical, two in the Apache module OnionPress uses
  (CVE-2026-151113, CVE-2026-150630). 2.8.0 and 2.8.1 ran PHP 8.3.37.
  - As OnionPress ships it, none of the five critical ones can be
    reached: each needs something the image does not have (a GB18030
    database connection, a Chinese or Japanese legacy locale, Server Side
    Includes or `virtual()`, an error page handled by PHP, or the OPcache
    JIT).
  - A plugin you installed yourself, or an `ErrorDocument` line added to
    `.htaccess`, could supply one of those. Updating closes them whatever
    is installed.
  - Two of the others can make a site unavailable as shipped: temporary
    files left behind by aborted uploads (CVE-2024-8928) and a crash in
    OPcache (CVE-2026-150690).
- **WordPress stays on 7.1.** Docker Hub now builds its WordPress image
  only for 7.2, so the image takes PHP and Apache (2.4.72) from the
  current official image and WordPress 7.1.5 from the last 7.1 one. A
  site keeps getting 7.1's security releases at each start, as before.
- **Linux: LAN access is off unless you turn it on** (#603). WordPress's
  port used to open on every network interface once the site was set up.
  It now stays on the machine itself (127.0.0.1) unless
  `~/.onionpress/config` says `LAN_ACCESS=yes`. `onionpress setup` ends
  by saying how to open it.

### Also in this release
- The bundled wordlists that suggest onionnames are parsed as data, never
  evaluated as Python.

## 2.8.1 — 2026-12-12

Two fixes: a Mac whose VM was made with a 100 GB disk starts again, and
the onionname is now fixed once the site is set up, because changing it
afterwards left the site at a path that answered 404. The images are
2.8.0's.

### What to do
- Nothing is required. Update as usual (`onionpress update`, or Check
  for Updates in the menu).
- Mac, if OnionPress stopped starting and the log says "diffDisk:
  Shrinking is currently unavailable": install this release and start
  again. The VM, the site and its address are untouched.

### Highlights
- **Mac: an older, larger VM starts again** (#598). A VM made before the
  20 GB disk cap has a 100 GB disk. When a start went through one of the
  launcher's recovery paths it asked for 20 GB, the VM refused to
  shrink, and OnionPress never started again: the icon stayed gray. On
  Apple Silicon an existing VM is now started at the size its disk has,
  which also repairs an install already stuck this way. Intel Macs are
  as they were in 2.8.0.
- **The onionname is fixed once the site is set up** (#600). The name is
  three things at once: the name OnionHome registers, your site's path
  (`/name/`) and your WordPress login. Changing it after setup moved the
  first and sometimes the third, never the path, so the address
  redirected to a page that was not there. Now:
  - `onionpress onionname set NAME` registers only the name the site
    has. It is how a name that could not be registered at setup is tried
    again, and it never replaces a working registration because OnionHome
    did not answer.
  - A site whose name is taken by someone else can move whole:
    `onionpress onionname set NAME --rename-site` (the dialog's "Rename
    the Site") registers the new name first, then moves the login and
    the path together and rewrites the site's own links in its posts. If
    the name is taken or OnionHome does not answer, nothing changes. A
    site whose name is registered cannot be renamed.
  - The collision dialog says what the name is and that the site works
    without a registered one; "Keep the Site as It Is" is remembered.
  - The setup forms say the name cannot be changed later.
  - `--rename-admin` and the dialog's tick box from 2.8.0, which renamed
    only the login, are gone.

### Also in this release
- Running the unit tests on a Mac with OnionPress installed no longer
  writes a test's onionname into the real `~/.onionpress/config` (#599).
  That was the cause of a "name is already taken" dialog on developers'
  own installs.

## 2.8.0 — 2026-12-12

A folder of plain files can now be published at the root of the address,
the Mac app's logs are read in one window, and several onionname and
start problems are fixed. Fresh tor and WordPress images ship with it.

### What to do
- Nothing is required. Update as usual (`onionpress update`, or Check
  for Updates in the menu); the first start pulls the new images.

### Highlights
- **A static site at the root of the address** (#592), for people who
  want it: `onionpress site publish DIR` puts a folder of plain files
  (Hugo, Jekyll, a mirror, hand-written pages) at `/`, while WordPress
  keeps `/wp-admin`, your onionname's site and everything else.
  `site status`, `site rollback` and `site remove` go with it; the three
  newest publishes are kept. The files are never run as PHP and are
  served sandboxed, the Wayback sweep archives their pages, and a backup
  asks whether to take a copy. Nothing changes for an install that never
  publishes one. See `docs/STATIC-SITES.md`.
- **Every log in one place** (#593). View Logs in the Mac menu, the
  Linux tray's log window and `onionpress logs --all` show the daemon's
  log, the launcher's, the app's and the tray's or menubar's as one,
  ordered by time, each line tagged with where it came from. A failed
  start's reason used to be in a different file from the one people
  sent.
- **Mac: a start no longer fails because two starts raced** (#593). The
  app started the VM when it opened, and the menu bar ran a second start
  after three minutes whether or not the first was done; the second one
  failed at once. A later start now waits for the first.
- **Mac: no "Cannot Start — port already in use" for OnionPress's own
  ports** (#590). When Docker was slow to answer, the daemon took the
  running site's own port forward for another program and showed the
  dialog while the site was up.

### Also in this release
- **A taken onionname is asked about once** (#591). The dialog came back
  on every start, sometimes twice, and its default button renamed the
  admin login without saying so. It now explains what an onionname is,
  leaves the field empty, offers the login rename as an unticked box,
  and "Don't Register a Name" is remembered (`onionpress onionname
  skip`). "Choose an Onionname…" in the menu picks one later.
- **Changing the onionname after a collision renames the admin
  WordPress really has** (#595), and checks that it can before anything
  is registered: a rename that cannot be done changes nothing and says
  why. `onionpress onionname release NAME` gives back a spare name.
- Mac: a new install's VM gets 2 GB of memory wherever a default still
  said 1 GB (#595).
- Images: the tor image is rebuilt on the current Onimages base, the
  WordPress image on WordPress 7.1.5, and autoheal is re-pinned to its
  current build. Sites stay on the WordPress 7.1 branch; 7.2 (released
  2026-12-11) comes with a later release, once it is tested here.

### OnionHeaven hub and OnionHome operators
- **OnionHome expires names whose sites never went live** (#594). Setup
  registers a name before WordPress is installed, so some names pointed
  at sites that never came to be. A name is kept for good once the hub
  knows its address or the site serves the name's page. One that was
  never live expires after 30 days without its owner asking for it and
  14 days of definite "no" answers; a hub that cannot be asked is never
  a "no", so nothing expires in the first 14 days after this update. An
  expired name changes hands to nobody: only its own address can take it
  back or release it. `ONIONHOME_EXPIRE_UNUSED_NAMES=no` keeps the
  checks but only logs.
- As before: take a backup and note the registry and name counts before
  updating, compare them afterwards, and never downgrade.

## 2.7.0 — 2026-11-18

Linux now runs the same background daemon as the Mac, and both apps hand
all their work to the one `onionpress` command. Fresh tor and WordPress
images ship with it, and MariaDB 13.0.2 and autoheal are re-pinned to
their current builds.

### What to do
- **Linux, if you first installed with 2.6.0 or 2.6.1: take a new backup
  after updating.** A first start on those versions could pick a Tor key
  that never reached the key volume, and a backup of that site could not
  be restored (#519). 2.7.0 recovers the key from Tor's own files and
  puts it in every backup; one with no readable key now says so instead
  of writing an archive no restore accepts.
- Backup passwords are no longer accepted as a command-line argument
  (#504): give them in `ONIONPRESS_BACKUP_PASSWORD`, on stdin or at the
  prompt.

### Highlights
- **Linux: one daemon, `onionpress-daemon.service`** (#407). It replaces
  the heartbeat service and the watcher timer, which the update retires.
  It runs the OnionHeaven heartbeat, the reachability probe and the Tor
  recovery loop, writes the site's status and handles sleep and wake,
  as the Mac's daemon does.
- **One updater on both platforms** (#525): `onionpress update` is the
  same command on a Mac and on Linux, and takes `--version X.Y.Z`,
  `--pre` and `--force`. The Settings page's update button only checks.
- **First-run setup, backup, restore and key import all run through
  `onionpress`** on both platforms (#527, #406, #524), so the Mac app,
  the Linux tray and the terminal do the same thing the same way. The
  menubar and the tray now only show the daemon's state and run
  `onionpress` commands (#526, #547).
- **`onionpress open`** picks the browser on both platforms (#546): Tor
  Browser or a browser with the extension opens the site logged in, Brave
  gets the plain address.
- **Mac: Uninstall moves OnionPress.app to the Trash** (#570), as its
  last step, so nothing is left behind (Finder's Put Back works). If
  another account on this Mac still uses OnionPress, the app stays in
  Applications and the uninstall names that account.

### Also in this release
- Onionnames are registered with OnionHome only while OnionHeaven is on
  and an OnionHome is configured (#554). The reachability probe asks the
  hub only while you are registered with it.
- The WordPress Settings page no longer does the host's work (#528): its
  release line, Share Now and the archive.org login go through the host.
- The tor image serves its healthcheck and redirect from Python with
  connection limits, no longer from shell scripts (#559).
- **Offline now reads "Offline"** (#139). A network that is connected
  but leads nowhere (Wi-Fi with no route, a captive portal) showed
  "Connecting to Tor…" and then "Slow to connect — try Restart". The
  daemon now reads the routing table and asks Tor whether it reaches any
  relay, and the time spent offline no longer counts towards "slow to
  connect".
- **Sync now starts the sync** (#409). The Mastodon, Bluesky and blog
  importers' Sync now, the blog's Start archiving and the Wayback kick
  asked for wp-cron at an address nothing answered inside the container;
  the import waited for the next visit to the site.
- Mac: a first run no longer stalls when launchd still holds the daemon
  of an app that was moved or deleted, and setup is no longer marked
  complete before WordPress is installed (#578).
- Browser extension: an onion site's redirects and cookies now reach
  the browser, so "open my site" through the extension arrives logged in
  and other onion sites' logins work (#323). A redirect that leaves
  .onion is refused.
- Mac: the browser extension's helper (its native messaging host) can
  start from the installed app (#318). It could not before, so the
  extension always assumed the first account's port.
- `onionpress status` asks Tor itself whether it has bootstrapped; it
  could say `"tor_bootstrapped": false` about a site that was up (#568).
- A restore keeps the site on its own port, instead of moving it to
  18080 because its own running site held 8080 (#507).
- A stop and start soon after someone used the site at localhost no
  longer moves it to port 18080 (#584). The check for a free port took
  the last connections of the site it had just stopped for another
  program.
- Mac: `onionpress start` over SSH, with nobody logged in at the screen,
  now runs the daemon too (#233). Before, the site came up with no
  reachability check, recovery or heartbeat. `onionpress daemon status`
  says "running without launchd" for it.
- Chrome and Brave accept the extension's helper: the extension now has
  one fixed ID, which the app names (#318). Reload the unpacked
  extension after updating.
- Mac: the app starts its VM through the same code as `onionpress
  start` (#545). A new install's VM gets 2 GB of memory (was 1 GB), and
  every start gets the VM recovery and disk check.
- Mac: a second install on the same account no longer takes the first
  one's daemon for its own (#505); the menubar no longer stalls for three
  minutes at launch; the terminal `setup` suggests a username again.
- Linux: Cache Enabler installs with Debian 13's Compose; the `.deb` no
  longer leaves the old heartbeat's runtime hold behind (#506).

### Worth knowing
- Linux: if another program already holds one of OnionPress's ports (a
  system `tor` on 9050 is the usual one), every OnionPress port moves up
  by 10000 and the site is at http://localhost:18080, although the
  install message says 8080.

### OnionHeaven hub and OnionHome operators
- The tor image's healthcheck answers a plain `OK` on 127.0.0.1 only and
  no longer names its content address (#559); nothing read the old body.
- **A takeover is released only by the site's own signed `/online`**
  (#455). The worker's audit of the healthcheck address is logged
  (`unsigned_answer`, `confirmed_dead`) and releases nothing: anything
  holding the healthcheck key, or a cached page, could end a failover
  of a site that was down. A live site is released by its next
  heartbeat, within a minute. Nodes need no change.
- As before: take a backup and note the registry and name counts before
  updating, compare them afterwards, and never downgrade.

## 2.6.2 — 2026-11-17

A one-fix release for the Mac menu bar. Same container images as 2.6.1.

### Highlights
- **The menu bar shows the site's real state again.** In 2.6.1 the menu
  bar read the daemon's state every few seconds but never kept it, so the
  onion stayed gray and the menu said "Stopped" (with Stop and Restart
  grayed out) while the site was up and reachable. It now turns purple
  when the onion service is reachable, as before.
- **Launch no longer waits three minutes.** The same missing state made
  every launch wait the full 3 minutes for the container runtime and log
  "Container runtime not ready after 3 minutes", even though the daemon
  had reported it ready within seconds. The port-conflict warning at
  launch works again too.

## 2.6.1 — 2026-10-31

Fixes from the first live checks of 2.6.0 on Ubuntu 24.04 with rootless
Docker, fresh images, and the terminal setup moved into Python.

### Highlights
- **Linux: the OnionHeaven heartbeat works under rootless Docker** (#503).
  On the `.deb`'s default install the heartbeat service could not reach
  Docker, so the hub never heard from the site and the Tor recovery loop
  never ran. It now finds the same Docker socket the launcher uses.
- **`onionpress restore` works from any folder on Linux** (#508), no longer
  fails on the My Creations folder, and starts Tor again if the import
  fails, so the site stays reachable while you try again.
- **`onionpress setup --from-backup` restores the backup's site** (#509).
  It used to install an empty site under the backup's address; now it does
  what `onionpress restore` does, in one step.
- **Fresh images** (tor and WordPress, still WordPress 7.1 on PHP 8.3.36)
  with the hub API limits, the installer rule and the smaller hub changes
  of the 2.6.0 series; the third-party images are re-pinned and now served
  from our own registry namespace, so a publisher cleaning up old versions
  cannot leave a first run unable to start (#501).

### Also in this release
- **Linux:** the `.deb` sets up rootless Docker and Compose v2 on
  Ubuntu 24.04 (#486); `onionpress start` refuses too old a Docker or
  Compose and says how to upgrade (`onionpress check-docker`).
- **Both platforms:** `onionpress start` and `setup` run in Python
  (#442); a start no longer refreshes images (they change only with a
  release) and prunes the ones a release superseded; cloudflared starts at
  one point on both platforms.
- The onion key handling is one module (#408); dead code and vestigial
  files are gone (#411, #412).

### Worth knowing
- A restore keeps its unpacked backup if it fails, and the next start
  imports it again, on Linux as on the Mac.
- A backup's `wp-content/creations` is never written by a restore: My
  Creations is your `~/OnionPress` folder on this machine.

### OnionHeaven hub and OnionHome operators
- Dead registry rows are bounded (#492); request bodies get onion-circuit
  time and bad lengths are refused before reading (#461).
- As before: take a backup and note the registry and name counts before
  updating, compare them afterwards, and never downgrade.

## 2.6.0 — 2026-10-26

A large security round and a new way the Mac app runs.

### Highlights
- **On a Mac, OnionPress now runs as a background service** (#367). The
  status checks, the OnionHeaven heartbeat, Tor recovery and the Settings
  page's requests run in `onionpress daemon`, a per-user launchd agent; the
  menu bar icon only shows its state. If the icon says "Reconnecting to the
  OnionPress service...", the service is restarting; it does not mean your
  site stopped. Quit still takes the site down, unless you set
  `onionpress config set QUIT_KEEPS_SITE_RUNNING yes`.
- **Everything the app does is an `onionpress` command** (#365, #366, #382):
  `onionpress config get|set|unset|list`, `onionpress onionheaven
  enable|disable|status|overview`, `address`, `version`, `logs`, `open`,
  `check-reachability`, `onionname`, `backup`, `restore`. The Mac menu and
  the Linux tray call the same commands, and destructive ones ask before
  they act.
- **Updates are checked before they are installed.** A Mac update mounts
  the new DMG only if it matches the release's published `SHA256SUMS`, and
  WordPress core updates come only from downloads.wordpress.org and must
  match WordPress.org's checksums (#395).
- **The Settings page can no longer install an update on a Mac**; it reports
  a newer release and points you to Check for Updates… in the menu, which
  asks you at the Mac.

### Security fixes
- The local proxy the browser extension uses carries `.onion` only: no
  other website can read your onion address from it or use it to reach your
  network.
- The healthcheck service's message channel is gone: nothing a stranger
  sends to your healthcheck address is shown to you as a message.
- Your `~/.onionpress` folder is readable only by you, and its config file
  only by you, on every path that creates them (#397).
- Settings page requests are size-limited and throttled (#396); actions
  with a side effect need a fresh nonce (#402).
- Imported posts (blog, Reddit and other importers) are filtered as they
  come in (#403); the hit counter checks its nonce (#398); My Creations
  serves documents that could run scripts in a sandbox (#399).
- A plain node's onion address no longer exposes the hub API (#393).
- Every input of the Mac build, every GitHub Actions step and every image
  the stack runs is pinned by hash.

### Also in this release
- **Fresh images:** new tor and WordPress images (still WordPress 7.1 on
  PHP 8.3.36), and re-pinned MariaDB 13.0.2 and autoheal.
- **A launch downloads only what a release moved.** `UPDATE_ON_LAUNCH` now
  defaults to `no` everywhere; launches no longer contact the image
  registry for nothing (#36).
- **Linux:** the `.deb` finishes its own setup on Debian 13 with rootless
  Docker; upgrades restart the site (#357); `install.sh` installs the
  newest release, not the development branch; the healthcheck key is left
  out of backups, as on the Mac; Share Now and the tray's Backup… and
  Restore… work like the Mac's (#351, #375).
- **Mac:** a first start on a new account no longer puts Colima's files in
  `~/.colima` (#370); a headless `onionpress setup` no longer shows the
  welcome screen afterwards (#374).
- **Docs:** the README says what an OnionHeaven hub can do with your key
  and how to opt out.

### Worth knowing
- Mac users: this update installs the background service. After updating,
  the first launch starts it; you do not need to do anything.
- If you set `UPDATE_ON_LAUNCH=yes` yourself, it is kept.
- Backups still use format 2; older backups still restore.

### OnionHeaven hub and OnionHome operators
- Free registrations are capped: 4 registrations per address, 5,000
  addresses per hub, 10 names per address on OnionHome (#391). Existing
  registrations always keep their place. Each cap can be changed with an
  `ONIONHEAVEN_MAX_*` / `ONIONHOME_*` environment variable.
- A signed request is accepted only once (#400); the hub API answers only on
  a hub's or OnionHome's own address (#393).
- As before: take a backup and note the registry and name counts before
  updating, compare them afterwards, and never downgrade.

## 2.5.6 — 2026-10-21

- **Existing sites move to WordPress 7.1**, the version the WordPress image
  now ships (#362).
- **OnionHeaven is on by default, with no startup prompt** (#361). The
  heartbeat sends your onion service's private key to the hub so it can keep
  your site up while your computer is off. To opt out, set
  `REGISTER_WITH_ONIONHEAVEN=no` in `~/.onionpress/config`, untick it in
  Settings, or run `onionpress onionheaven disable` on Linux; an explicit
  `no` also asks the hub to delete the key it holds. Installs that never
  answered the 2.5.x prompt start registering with this update.
- **License:** OnionPress is AGPL-3.0-or-later, now declared everywhere it
  ships, with third-party notices (#360).
- **Theme:** posts show their replies (comments.php, #363).
- **Mac Settings dialog** is wider, so fields show their values (#364).
- **Linux:** the Cloudflare Tunnel runs once the Settings page saves a token
  (#352, #359).

## 2.5.5 — 2026-10-21

- **Security fix:** the WordPress image is built on PHP 8.3.36, which fixes
  the "PHP2Shell" vulnerability. The image build refuses a PHP without the
  fix. Please update.
- The tor image's Onimages base is re-pinned (the previous digest was gone
  from the registry).

## 2.5.4 — 2026-10-15

Continues the hardening of 2.5.3 and fixes a round of reliability issues.

### Highlights
- **WordPress talks to the outside world only through Tor.** The WordPress
  and database containers can no longer reach your LAN, your computer's own
  services or the internet directly, and make no DNS lookups outside Docker
  (#144). The Tor side reaches only the internet, never your local network.
- **Your onion address is never lost by accident.**
  - A damaged key file no longer turns into a new address (#311).
  - Importing a key keeps a copy of the old one in
    `~/.onionpress/replaced-keys/`. On a Mac, a key imported from the
    Settings page must be confirmed at the Mac.
  - Restoring a backup of a different address from the Settings page asks at
    the Mac first (Linux refuses and points to `onionpress restore`). A
    backup without a key restores onto the address you already have.
- **Every container drops all Linux capabilities** and adds back only what it
  needs, with `no-new-privileges` on everything.
- **Third-party images are pinned** (MariaDB, autoheal, cloudflared, the
  socket proxy). A launch downloads only an image a release has moved (#36).
- **Tor recovers by itself.** The watchdog that republishes your onion
  service is supervised and restarted if it stops (#313). On Linux the
  reachability check and automatic republish now run (#310).
- **Mac auto-update swaps the app by rename**, fixing the "Input/output
  error" that broke the 2.5.2 → 2.5.3 update.
- **Linux `onionpress update` installs real releases**: the release's `.deb`,
  checked against the published `SHA256SUMS`, only if newer.

### Also in this release
- **My Creations:** faster listings, resumable downloads and video seeking,
  up to 200 files per upload with a report of anything refused, Mac
  thumbnails from launch (#319, #325).
- **Backups and restores** get time limits that grow with the site; a failed
  Mac restore says why (#317, #323).
- **Following:** the blogroll refreshes in the background (#314), default
  follows are kept, and OnionHome names stay attached (#315).
- **Wayback:** one archive.org login and one sweep for the whole network,
  over the archive.org onion (#322).
- **Settings page backups** leave out the Mac's onion key and the Cloudflare
  token. Backups from the menu or `onionpress backup` keep everything.
- **Cloudflare Tunnel** tokens keep their `=` padding (#323).
- **Linux:** autoheal starts with the other containers (#324), onionname
  errors name the real limits, `START_ON_BOOT` uses user units, and the
  `.deb`'s files are owned by root (#316, #326).
- **Browser extension** routes `.onion` through OnionPress's local proxy
  instead of Tor's SOCKS port (#318).
- **The Mac app is universal** again (Apple Silicon and Intel) (#326).

### Worth knowing
- Linux users on 2.5.3: install this `.deb` by hand
  (`sudo apt install ./onionpress.deb`); from 2.5.4 on, `onionpress update`
  can do it.
- Mac users: the safer update code takes effect from the *next* update. If
  the 2.5.3 → 2.5.4 auto-update fails, download `onionpress.dmg` and drag it
  to Applications.
- A Cloudflare Tunnel ingress rule that points at a LAN service stops
  working.
- Rootless Docker on Linux: LAN visitors to the local WordPress port look
  like the machine itself; the launcher says so at start.
- Backups still use the 2.5.3 format.

### OnionHeaven hub and OnionHome operators
- The Docker socket moved out of `onionheaven` into a new `onionheaven-farm`
  controller with no network and no capabilities. After the first start,
  check `docker logs onionheaven-farm` for "listening on" and the first
  `spawn … -> ok`.
- Hub backups can be sealed to an offline recovery key
  (`onionpress hub-recovery-key create`).
- The Settings page refuses to back up or restore a hub or OnionHome.
- Registrants' keys and request signatures are checked with libsodium.
- Take a backup and note the registry and name counts before updating,
  compare them afterwards, and never downgrade. See `docs/DOCKER-SOCKET.md`.

## 2.5.3 — 2026-10-13

A security hardening release: backups, the local WordPress site, its
containers, the Tor setup and the OnionHeaven/OnionHome services.

### Worth knowing
- **New backup format**, encrypted with libsodium. OnionPress 2.5.2 and
  earlier can't restore it, so update every machine you might restore on.
  Old backups still restore.
- **Linux:** install from the `.deb`, which now depends on `python3-nacl`
  (`onionpress update` can't deliver this release, #316). Tor's SOCKS port
  is local-only. `ONIONPRESS_BIND_HOST` now takes effect.
- **Restore** no longer brings back the OnionHeaven or analytics choices, the
  Cloudflare token or advanced settings.
- **On sites with more than one user,** only the site owner gets
  OnionPress's settings, backup, restore and service controls;
  `/onionpress-status` is owner-only.
- **Page caching (Cache Enabler) and Wayback link fixing (IA Link Fixer) are
  on.** Opt out with `INSTALL_CACHE_ENABLER=no` / `INSTALL_IA_PLUGIN=no`.
- **Following** accepts `.onion` and public web addresses only.
- Blog importer snapshots move to a hidden folder; PHP-like files are refused
  in My Creations and uploads; the Cloudflare token field is write-only.

### OnionHeaven hub and OnionHome operators
Both move their data onto dedicated Docker volumes on first start. Take a
backup and note the registry or name counts first, check them afterwards,
and never downgrade. See `docs/DOCKER-SOCKET.md`.

## 2.5.2 — 2026-10-12

- **OnionHeaven registration became opt-in** with a startup prompt (#297;
  reversed in 2.5.6).
- **The onion service republishes itself** when the app's probe finds it
  unreachable for 10 minutes while Tor looks healthy (#300), with a better
  probe: a static health page, faster failure checks, a reset after wake and
  a classifier for why it failed (#308).
- **Backups store original images only** and regenerate the other sizes on
  restore, about half the size for media-heavy sites (#306).
- **OnionPress's Colima stays out of your own `~/.docker` and
  `~/.ssh/config`**, and never adopts another Colima VM (#285, #287, #279).
- **A wedged VM is recovered** from the start path (#286); every component
  failure at boot shows in the logs (#292).
- Hub API requires signatures from onion callers (#302); takeover guards run
  before a site is marked taken over (#296).
- Writing: "New Post" in the admin bar and an onboarding first post (#305);
  a progress indicator when following by name and tips on the launch splash
  (#303).
- `onionpress get <url>` fetches a page through Tor (#307).
- Fixes: wrong backup passwords are reported (#288), vanity key import keeps
  the prefix length (#301), launcher lifecycle and auto-login redirect fixes
  (#273, thanks @guoliu), Linux install and analytics fixes (#294, #295).
- The DMG is built with `diskutil image` and carries no `__pycache__`
  (#290, #291).

## 2.5.1 — 2026-10-01

- The launchers wait for Docker before checking the onion key volume, and
  refuse to start if they cannot tell, instead of risking a new address.
- `build/base-image-digest.sh` retries transient registry errors.

## 2.5.0 — 2026-09-30

- **The tor image is built on the Tor Project's official Onimages C Tor
  image**, and Arti is removed: C Tor is the only Tor implementation (#283).
- The onion key volume is renamed (`onionpress-arti-state` →
  `onionpress-onion-keys`); the launcher copies it over once, on first start,
  and refuses to start if the copy fails, so the address is kept.
