# The Docker socket

Access to the Docker socket is root on the Docker host: the Colima VM on
macOS, the user's own account under rootless Docker on Linux. So the socket
goes only where it is needed, never into a container that serves Tor
traffic, and `tests/test_docker_socket_scope.py` fails if that changes.

## Who has it

| Container | Socket | Uses Docker for | Faces |
|---|---|---|---|
| `onionpress-tor` | **no** | — (see below) | Tor: the site, the healthcheck service, the OnionHeaven API on 8083 |
| `onionheaven` | **no** | the heartbeat asks `onionheaven-farm` (below) to start, remove, inspect and run fixed commands in the takeover workers | no onion service; outbound Tor; 8082/9050 on `onionpress-network`, 9050 for WordPress on `onionpress-wordpress-network` |
| `onionheaven-farm` | yes, read-only mount | the farm controller (`onionheaven-farm.py`): `docker run` a worker with a fixed shape, `rm`, `ps`, `inspect`, `exec` one of eight fixed commands, `cat` the site's address in `onionpress-tor`; refuses everything else | nothing (`network_mode: none`), a unix socket on the `onionpress-onionheaven-farm` volume that only `onionheaven` mounts |
| `onionheaven-takeover-N` | no | — | Tor (the redirect for taken-over addresses) |
| `autoheal` | **no** | restarts unhealthy `autoheal=true` containers, via `autoheal-proxy` | nothing (`network_mode: none`) |
| `autoheal-proxy` | yes, read-only mount | passes `GET /containers/json` and `POST /containers/<id>/restart`, refuses the rest | nothing (`network_mode: none`), a unix socket on the `onionpress-autoheal-proxy` volume |

Every Docker call `onionpress-tor` used to make came from `web-server.py`
through `onionheaven_common`, and all of it was OnionHeaven hub work. On a
node nobody registers with, none of it ever ran. `onionheaven` held the
socket itself until the farm controller (below) took it over.

## How onionpress-tor works without it

`onionheaven_common.farm_available()` is false there, and the shared code
records the work in the registry (on the `onionpress-onionheaven-data`
volume, which both containers mount; see "The OnionHeaven hub data" below)
for a process that has Docker:

- **`/offline`** — `takeover_function` runs its guards, then sets
  `takeover_requested` instead of picking a worker. The heartbeat's next pass
  (every 15–20 s, plus the pass itself) sees it (`takeover_requested_now`: no `/online` since)
  and calls `takeover_function(force=True)` itself, once. If no worker is
  ready, the staleness check takes over later — as before, when a deferred
  `/offline` takeover also waited for it.
- **`/online`, `/unregister`** — `release_function` marks the row online and
  sets `release_pending` in the same UPDATE. The worker holding the address
  already polls for that every 2 s (`process_releases` in
  `onionheaven-takeover-worker.py`) and runs the `DEL_ONION`. The heartbeat's
  RECONCILE pass removes the address from any other worker (the old "safety
  sweep"), and `fix_assigned_count_drift` corrects the `assigned_count` this
  path does not count down. One case is slower than before: an address still
  waiting in the worker's queue manager (a takeover burst) is added after the
  release, and RECONCILE removes it on the next pass.
- **`/status`, `/status/<addr>`** — no per-worker queue counts, and
  `serving_status` reads `activating` for an assigned takeover. Neither spawns
  a `docker` per request any more.
- **`/reset-onionheaven`** — answers 503. `onionpress reset-onionheaven`
  (Linux) runs `reset_onionheaven()` in the `onionheaven` container instead.

With an older compose file that mounts no farm socket into `onionheaven`,
the heartbeat records the same way and nothing acts on it (see the release
rule under "The farm controller").

**Release rule:** this is compose plus tor-image code. Publish the tor image
built from the change and refresh the pins before releasing the app and the
`.deb`. The new compose with an old image still works but degrades on a hub:
releases wait for RECONCILE (two per worker per pass), `/offline` waits for
the 180 s staleness check, and `assigned_count` drifts upward.

## The OnionHeaven hub data

The hub's registry (`registry.db`) and the onion service key of every site
registered with it (`keys/<address>/`) live on their own volume,
`onionpress-onionheaven-data`, mounted at `/var/lib/onionheaven`:

| Container | `onionpress-onionheaven-data` | `onionpress-persistent-data` |
|---|---|---|
| `onionpress-wordpress` | **no** | yes (status, settings-page actions) |
| `onionpress-tor` | yes (registration API) | yes |
| `onionheaven` | yes (heartbeat, takeovers) | yes |
| `onionheaven-takeover-N` | yes (keys for `ADD_ONION`, registry) | **no** |

Both used to be `onionheaven/` on `onionpress-persistent-data`, which the
WordPress container mounts read-write, so file permissions inside that
container were all that kept the site's PHP away from every registrant's key.
The new mount point is outside `/var/lib/onionpress` on purpose: a volume
mounted inside a directory WordPress can write is only as separate as that
directory entry. Host-side code reaches the data through the `onionheaven`
or `onionpress-tor` container, never `onionpress-wordpress`.
`tests/test_onionheaven_data_volume.py` enforces all of this.

**Moving existing data.** In `onionpress-tor` and `onionheaven` the
entrypoint runs `onionheaven-data-migrate.py` before anything opens the
registry, on every start; a lock on the volume makes the second container
wait for the first. Nothing moves unless both `/var/lib/onionheaven` and
`/var/lib/onionpress` are mount points.

- Only what older versions wrote there moves: `registry.db` (with its
  `-wal` or `-journal`), `keys/<address>.onion/` with its key files and
  `hostname`, and the hub's logs and flag files. WordPress owns the folder
  the old directory is in and can replace it, so the directory is walked
  through directory descriptors, never following a link and never deeper
  than that layout. Nothing else there (other names, deeper trees, special
  files, a file over its size limit or with holes in it) is ever copied.
- The registry is never opened where it is: root's SQLite would write
  through a link planted beside it as its `-shm`. The database and its
  write-ahead log are copied by descriptor, with the log's header unchanged
  around the copy, so they are one state even while an older container
  still writes to them, and SQLite makes one database file of that copy on
  the volume (`Connection.backup`). A registry that is no sound SQLite
  database moves as it is.
- Everything copied is root's, folders `0700`, files `0600`. The copy is
  verified and synced to disk, put in place (a log or journal before its
  database), `.migrated-from-persistent-data` is written, and only then is
  each old file removed that still has the bytes copied: the registry's
  files all together or none. A file that changed stays at the old
  location, and the next run (the other container's, seconds later, or the
  next start's) keeps it aside.
- What was already on the volume before that first move is kept in
  `.pre-migration-<time>/`. What turns up at the old location later is kept
  in `legacy-leftover-<time>/` and not used, if it fits beside a reserve of
  free space; everything else there is removed. A registry written there
  after the move gets a loud warning in the log: an older OnionPress used
  the old location since.
- Kept copies hold registrants' private keys, so they do not stay: a key
  the volume holds with the same bytes is dropped from them, unregistering
  an address drops its key from them (`purge_kept_keys`), and each copy is
  removed 30 days after it was made.
- If the first move fails while registrants' keys are at stake (a non-empty
  key file in `keys/<address>.onion/`), the container exits without
  removing anything and Docker restarts it. With no keys there it starts
  anyway and marks the volume, so a later start never sets aside what the
  hub writes there meanwhile. Once the data in use has moved it always
  starts: WordPress can write to the old location, and must not be able to
  keep the hub from starting.

Containers an older version started (takeover workers, and an
`onionpress-tor` or `onionheaven` from the older image) mount the old volume
and would go on using the old location. Before compose starts anything,
every start (`retire_old_onionheaven_containers` in both launchers,
`ContainerManager.start_core`) removes each of them that does not mount
`onionpress-onionheaven-data`; compose recreates the two services, and the
farm, when stopped, goes all at once with a second's grace. The heartbeat
removes any it finds later (`cleanup_dead_workers`, whether the registry
lists them or not) and reassigns their addresses to workers it starts with
the new volume.

**What the socket is aimed at.** The heartbeat reads the names of its
workers back from the registry, and `onionpress-tor` and every takeover
worker can write the registry as root. So a name from there gets a docker
call (exec, inspect, cp, rm) only if it is a worker's name, whole
(`onionheaven-takeover-N`, or `onionheaven-poll-N` from an older version),
and an address handed to a worker only if it is one v3 onion address; a
row naming anything else is dropped on the next pass and its addresses are
reassigned. `tests/test_hub_registry_names.py` lists every docker call in
the image and where its arguments come from.

**Backups.** A backup holds a hub's data when the volume has any (a key
directory, or a row in the registry; `backup.hub_data_state`): the registry
as `sqlite3 .backup` copies it, one consistent state while the hub writes,
and `keys/`, nothing else from the volume. With a backup recovery key set
up (below) they are read out of `onionheaven` into memory, packed into one
tar, sealed to the key with libsodium's `crypto_box_seal` (PyNaCl's
`SealedBox`) and stored as `onionheaven.sealed` in the encrypted archive;
none of it is ever a file in the clear on the host (`stage_hub_backup`;
Linux runs it as `onionpress.cli stage-hub-backup`), and `metadata.json`
says `onionheaven_data: "sealed"` with the key's id. Without a key it is as
before: a plain `onionheaven/` folder under the backup's password only
(`stage_hub_data`), with a warning in the log, in the app's finished-backup
message and in `onionpress backup`'s output, every time. When `onionheaven`
cannot say whether the volume holds hub data (the container is not running,
or `sqlite3` cannot read the registry, locked for more than 10 seconds,
damaged), the backup is made without it and says so in the same places and
in `metadata.json` (`onionheaven_data_unchecked`); it is never taken for a
node without hub data.

A restore checks whatever it would put on this volume, sealed or not: a
backup file is whoever made it's, and one made by code in WordPress, under a
password WordPress knows, could carry anything. Each `keys/<name>` must be a
v3 onion address whose key parses, has that address and a secret scalar
that gives its public key (the hub's own check, `key-convert.py`'s
`keypair_error`); it goes in as a fresh PEM of that key pair with a
hostname of our own, root's, by `docker cp -` of a tar made in memory. The
registry is checked in the container (`REGISTRY_RESTORE_SH`: SQLite's
integrity check, the hub's two tables and their primary-key indexes only,
rows with v3 addresses only) and put back through SQLite's `.restore`, never
as a copy over the database in use, whose `-wal` SQLite would apply to it.
Anything else is left out and logged (`hub_backup.check`,
`backup.write_hub_data`). Until 2.5.3 Mac backups held no hub data at all
(they waited for a `master-key.json` nothing writes any more).

None of it goes through WordPress. The Settings page's backup is handed to
the WordPress container for download, under the admin password WordPress
saw, and it holds the node's own onion service key: with the hub's, code in
WordPress could run a rival hub that collects registrants' keys from their
heartbeats (with OnionHome's, answer name lookups). So on a hub or on
OnionHome that backup is refused before anything is copied
(`settings_page_backup_refusal`: the node's own address is the canonical
hub's or OnionHome's, its config has `ONIONHEAVEN_ACCEPT_REGISTRATIONS=yes`,
this volume holds registrants' keys or registry rows, or OnionHome's
registry is on its volume; never `status.json`'s `server_active`, the
status page's view, which was true on every Linux node until #345), and the
page says why. It fails closed: when the
node has no address to check, or the onionheaven or onionpress-tor container
does not answer those checks, the backup is refused as well, since the node
could be either. A hub is backed up from
the app (Backup…) or with `onionpress backup`. The Settings page's restore
refuses a backup holding registrants' keys, plain or sealed, before
touching anything, and never writes this volume; restore such a backup
from the app or with `onionpress restore`.

**The hub's backup recovery key.** Set up once, on the hub: `onionpress
hub-recovery-key create` (on the Mac,
`/Applications/OnionPress.app/Contents/MacOS/onionpress hub-recovery-key
create`). It keeps the public half in `~/.onionpress/hub-backup-recovery.pub`
(mode 0600; not in `~/.onionpress/shared`, which the VM mounts, and not in
`config`, which the Settings page can write) and prints the private half
once, with the key's id. **The operator holds the private half, offline:**
in a password manager or on paper, never on the hub. `hub-recovery-key
check` confirms that a kept copy is the key set up here; `show` prints the
id. Making a backup needs no secret. Restoring the hub data needs the
private half: the app's Restore… asks for it on a hub's backup, and
`onionpress restore` takes it from `ONIONPRESS_HUB_RECOVERY_KEY` or a
prompt (never argv); it is checked against the backup's key id, and the
seal opened, before anything is restored. Without it, or with another key,
everything else is restored and the log names the hub data as left out;
`onionpress hub-recovery-key restore <backup>` restores it later, with
OnionPress running (also after a restore from the welcome screen, which
does not ask: its import runs in the launcher, and carrying the opened data
there would mean writing it in the clear into `~/.onionpress`).

Losing the private half costs the sites that are offline at the time of a
restore their takeover, until they come back; it never costs anyone their
address. Registrants that are online send their keys again within a minute,
and the hub never hands a key back. `create --force` makes a new key for
later backups; earlier ones still need the old private half. OnionPress
versions from before sealed hub data restore the site from such a backup
and leave `onionheaven.sealed` aside without a word; the README in the zip
says so.

**Checklist for the hub Mac.** The volume itself holds every registrant's
key in the clear, inside the VM disk (`~/.onionpress/colima/_lima/colima/diffdisk`; a VM made since Colima
0.10.3: `~/.onionpress/colima/_lima/_disks/colima/datadisk`):

- FileVault on.
- Time Machine to an encrypted backup disk, or the VM excluded from it:
  `tmutil addexclusion ~/.onionpress/colima/_lima`.
- Delete the pre-update `onionheaven-before-update.tar` (step 1 below) and
  any copy of the VM disk made during a repair (diffdisk clones) once they
  have served.
- Set up the backup recovery key, and keep its private half off the Mac.

**Release rule:** compose plus tor-image code again. Publish the tor image,
refresh the pins, then release the app and the `.deb`. A new compose file with
an old image moves nothing (the old image keeps using the old location), but
the hub's status counts and the backups' hub data come up empty until the
image arrives. An old compose file with a new image must never ship: the
data stays put, but the hub would run on an empty registry in the container's
writable layer.

**Never downgrade a hub across this release.** An older image reads and
writes the old location again, which the move has emptied: it runs on an
empty registry, and what it records there is kept aside, not used, by the
next start of a newer one (with the warning above). Registrations made in
between then exist only in that `legacy-leftover-<time>/registry.db`.

On the hub itself:

1. Before updating, count what there is: `docker exec onionheaven sqlite3
   /var/lib/onionpress/onionheaven/registry.db 'SELECT COUNT(*) FROM
   registry WHERE unregistered_at IS NULL'` and `docker exec onionheaven sh
   -c 'ls /var/lib/onionpress/onionheaven/keys | wc -l'`. Keep a copy of the
   old directory too, since a backup made by an older OnionPress does not
   hold it: `docker exec onionheaven tar -C /var/lib/onionpress -cf -
   onionheaven > onionheaven-before-update.tar`. It holds every registrant's
   private key: keep it encrypted and offline, and delete it once the
   counts below agree.
2. Stop OnionPress completely, which also removes the takeover workers;
   `docker ps -a` then lists no `onionheaven-takeover-*` or `onionpress-tor`.
3. Update, start, and look for the "moved the OnionHeaven data" line in the
   logs of `onionheaven` (or `onionpress-tor`, whichever started first),
   and for no `WARNING` or `ERROR` line from `onionheaven-data-migrate`.
4. Count again on the new location (`/var/lib/onionheaven/registry.db`,
   `/var/lib/onionheaven/keys`) and compare.

## The OnionHome name registry

OnionHome's onionname registry (`onionnames.db`: which onionname points at
which onion address, for every lookup and every follow by name) lives on its
own volume too, `onionpress-onionnames-data`, mounted at `/var/lib/onionnames`
in one container:

| Container | `onionpress-onionnames-data` |
|---|---|
| `onionpress-tor` | yes (`web-server.py`'s `/api/name/*`, its only reader and writer) |
| `onionpress-wordpress` | **no** (the directory plugin looks names up through `/api/name/lookup`) |
| `onionheaven`, `onionheaven-takeover-N` | no |

It used to be `onionhome/` on `onionpress-persistent-data`, which WordPress
mounts read-write (and `fix_onionpress_permissions` handed that directory to
www-data): code running in WordPress on OnionHome could point any name at an
onion address of its choosing, or delete the registry. Host-side code reaches
it through `onionpress-tor`; backup and restore copy `onionnames.db` and its
`-wal`, nothing else, and the archive still calls the folder `onionhome/`.
When `onionpress-tor` does not answer whether the registry is there, a
backup is made without it and says so (the log, the finished-backup
message, `metadata.json`'s `onionhome_registry_unchecked`).
A restore never puts the backup's file on the volume: the image's own
`onionhome-registry-migrate.py` rebuilds it from a private copy in
`onionpress-tor`, with the checks described below, and the result replaces
the registry in use through SQLite's backup API; the log gives the name
count before and after.
`tests/test_onionhome_registry_volume.py` enforces all of this. The Settings
page's backups keep the registry (nothing in it is secret), but its restore
refuses a backup carrying it and never writes this volume: code running in
WordPress can make that upload, and would point names wherever it liked.
OnionHome is restored from the app or with `onionpress restore`.

**Moving existing data.** `onionpress-tor`'s entrypoint runs
`onionhome-registry-migrate.py` before `web-server.py` starts, on every node
(anywhere but OnionHome there is nothing to move, and the volume is just
marked). Everything at the old location may be WordPress's work, so it reads
it as untrusted:

- Nothing there is walked: only `onionnames.db`, `-wal` and `-journal`,
  through `O_NOFOLLOW` descriptors below the old directory (itself opened
  without following a link), each a regular file of at most 256 MiB that is
  not sparse; the database must start with SQLite's header.
- SQLite never opens a path there. The files are copied into a private,
  root-only folder on the new volume until the copy is stable (no legitimate
  writer is left: the old `onionpress-tor` is the container being replaced).
- The new registry is a new database with `onionnames.py`'s schema holding
  only rows that pass its checks (name, v3 address, timestamps), read from
  the private copy under SQLite's defensive settings after `quick_check`. It
  is renamed into place after any stale `-wal`, `-journal` or `-shm` on the
  volume is removed; the private copy is always deleted, nothing is kept
  aside, and the copied files leave the old location if still unchanged.
- The marker (`.migrated-from-persistent-data`) is written whenever the
  container is to start on the new volume: after a move, with no registry at
  the old location (or only something that is not one: no `onionnames`
  table), or when the volume already holds one (a restore, or an interrupted
  run). Only when both `/var/lib/onionnames` and `/var/lib/onionpress` are
  mount points. Once it exists the old location is never read again.
- Every start makes the volume `root:root`, 0700, and its files 0600.

`web-server.py` serves no name until that marker is on the volume
(`onionnames.registry_in_place`): without it `/var/lib/onionnames` is not the
volume, or a registry still waits at the old location, and one opened there
would start empty, every name free for anyone to claim. `/api/name/*`
answers 503 then. So a registry that cannot be moved does not stop the
container: the site stays up, names answer 503, nothing is moved or removed,
no marker is written, and the next start tries again. That covers a registry
that keeps changing, one SQLite finds damaged, and a file carrying SQLite's
header (`onionnames.db`, or its `-wal`/`-journal`) that is too large or too
sparse to read safely: such a file is held, never taken for "not a
registry", because abandoning a real one would serve an empty registry with
every name free to claim. Each hold logs one ERROR line from
onionhome-registry-migrate. Nothing WordPress plants can keep the container
from starting.

When the ERROR appears:
1. Preferred: restore a backup made before the update. The restore puts the
   registry on the new volume; the next start finds it there, marks the
   volume and serves it. (Backups taken during the hold contain no registry.)
2. No backup, and the held file is the real registry: copy the old
   directory out (`docker cp onionpress-tor:/var/lib/onionpress/onionhome
   ./held`), inspect only the copy with `sqlite3 -safe` and `PRAGMA
   trusted_schema=OFF` (`PRAGMA integrity_check; SELECT COUNT(*) FROM
   onionnames;`), compact it (`PRAGMA wal_checkpoint(TRUNCATE); VACUUM;`),
   copy the compacted `onionnames.db` back over the old one, delete the old
   `-wal`, `-shm` and `-journal`, and restart onionpress-tor. Check that the
   "moved … N names, … K invalid rows left out" line gives N+K equal to the
   count you took.
3. Only if the file holds no names worth keeping: move the old directory
   aside (`docker exec onionpress-tor mv /var/lib/onionpress/onionhome
   /var/lib/onionpress/onionhome.aside`) and restart; the volume is marked
   and starts empty, every name free to claim. The old in-container
path `/var/lib/onionhome/onionnames.db` is no longer moved by
`web-server.py` itself; every container recreate wiped it long ago.

**Release rule:** compose plus tor image, as above: publish the tor image,
refresh the pins, then release the app and the `.deb`. A new compose file
with an old image moves nothing (the old image keeps the old location), but
the new app's backups leave the registry out, and a restore writes it where
the old image does not look (and the later move would take that restored
copy over the registry in use); so never release this compose file with pins
to an older image. A new image with an old compose file serves no names
(503) rather than an empty registry. On OnionHome itself: count the names
first (`docker exec onionpress-tor sqlite3
/var/lib/onionpress/onionhome/onionnames.db 'SELECT COUNT(*) FROM
onionnames'`), update, start, and look for "moved the OnionHome name registry
to its own volume: N names, …, K invalid rows left out" in `docker logs
onionpress-tor`: N plus K is the count from before, and the same query on
`/var/lib/onionnames/onionnames.db` gives N. Never downgrade OnionHome after
that: an older image would serve the old location, now empty.

## WordPress's network

WordPress is the code visitors reach, and plugins are code anyone can write.
Everything OnionPress's own code fetches goes through Tor (the
onionpress-tor-proxy mu-plugin, socks5h in the plugins' raw curl), and
Docker's resolver answers for the containers only (`dns: 127.0.0.1`). Until
issue #144 that was all: a socket opened to an address went straight out,
to the internet from the publisher's own address, to their LAN, and on macOS
through the Colima VM's gateway to the Mac itself. The iptables clearnet log
only recorded it.

Now `wordpress` and `db` are on `onionpress-wordpress-network` and nothing
else. Its bridge has a fixed name, `onionpress-wp0`. `onionpress-tor`,
`onionheaven` and `onionpress-cloudflared` are on it as well as on
`onionpress-network`, which stays their way out (socat to `wordpress:80`,
the SOCKS ports on 9050, the API on 8083); the takeover workers are not.

On the Docker host, the `ONIONPRESS-WP` chain sees every packet that comes in
from `onionpress-wp0` and either leaves it (`DOCKER-USER`, so `FORWARD`) or is
addressed to the host itself (a jump at the top of `INPUT`):

| | |
|---|---|
| replies (`RELATED,ESTABLISHED`) | pass: the published port, LAN browsers on Linux, docker-proxy's connections, anything the host opened |
| anything else | logged as `CLEARNET-blocked:` (6/min) and refused (`icmp-admin-prohibited`, so the caller fails at once) |
| between containers on the bridge | never enters the chain |

So WordPress keeps everything it had: `db:3306`, both SOCKS ports, 8083,
Docker's resolver, its published port, onion visitors through socat and
Cloudflare visitors through cloudflared. Its default gateway is
`onionpress-wp0`'s address, where docker-proxy's connections come from, so
auto-login's "local" scope and `/__op_proxy.php` admit what they admitted
before; LAN visitors still arrive from their own addresses. Measured on
Docker 27.4 (2026-10-13, a throwaway Colima VM): WordPress and MariaDB got
"No route to host" for 1.1.1.1, the VM, the VM's gateway (the Mac), the
other bridge's gateway and the VM's own address, UDP went unanswered, and
everything listed above worked, from the VM, the Mac and a client in a
separate network namespace standing in for the LAN.

The rules name the bridge, never an address: they hold whatever subnet
Docker picks, survive container restarts, and can be in place before the
bridge exists. `onionpress/wordpress_egress.py` has the script (iptables,
and ip6tables where present, for Dockers before 26 whose containers kept an
IPv6 link-local address) and runs it before the first `compose up` of every
start (`block_wordpress_egress` in both launchers,
`ContainerManager.start_core`):

- **macOS:** in the Colima VM through `limactl shell`. It also installs the
  script as `/usr/local/sbin/onionpress-wordpress-egress` and a
  `docker.service` drop-in that runs it (`ExecStartPre=-`) before dockerd
  starts, so after a VM boot the containers Docker restarts on its own find
  the rules already there. Closed from the first packet.
- **Linux, rootless Docker:** in RootlessKit's namespaces, which hold the
  bridges, entered as their owner (`nsenter -U --preserve-credentials -n -m`
  into `$XDG_RUNTIME_DIR/dockerd-rootless/child_pid`). The namespace is new
  each time the rootless daemon starts; the launcher's status loop re-applies
  the rules within 30 s when it changes. A daemon that restarts on its own
  (crash, `systemctl --user restart docker`) brings the containers back
  before that: they are open for up to 30 s. After a clean shutdown there is
  nothing to bring back (`onionpress stop` removes the containers).
- **Linux, system Docker:** on the host. The launcher is a docker-group user,
  and none of the images carries iptables, so a one-shot helper runs the
  host's own: `docker run --rm --privileged --pid host --network none
  --entrypoint nsenter <pinned tor image> -t 1 -m -n -- sh -c <script>`.
  The docker group is root on the host already; the helper joins no network,
  reads nothing from any container and is gone in a quarter of a second. The
  rules then live in the kernel until the host reboots. Docker restarts the
  containers at boot before the user's service runs (the system daemon and
  the user's service stop in no particular order at shutdown, so they are
  often still there), so the `.deb` also ships the script as
  `/opt/onionpress/onionpress-wordpress-egress` and a vendor drop-in,
  `/usr/lib/systemd/system/docker.service.d/onionpress-wordpress-egress.conf`,
  that runs it (`ExecStartPre=-`) before dockerd starts, as in the VM. What
  stays open: a firewall reload that flushes `DOCKER-USER` (firewalld)
  leaves them out until the next OnionPress start or Docker restart.

Without the rules the site still starts, with a WARNING in the log (and
`wordpress-egress` in the macOS START SUMMARY): WordPress's own requests
still go through Tor.

`onionpress-wordpress-network` must sort after `onionpress-network`: a
container on two plain IPv4 bridges takes its default route from the first
network name in lexical order (Docker's endpoint ordering; measured on 27.4
in both connect orders), and tor, onionheaven and cloudflared must keep
theirs on the network that reaches the internet. It is IPv4-only for the
same reason. `tests/test_wordpress_egress.py` holds all of this, and runs
the script against a fake iptables.

**The Tor side.** `tor`, `onionheaven`, `onionpress-cloudflared` and the
takeover workers need public Tor relays and Cloudflare's edge, nothing
else. Until this they also reached the publisher's LAN, the Docker host's
own services and, on macOS, every service on the Mac's loopback: the Colima
VM's gateway, `192.168.5.2` (`host.lima.internal`, also
`host.docker.internal` in the containers), is the Mac's `127.0.0.1` to
Lima. Measured 2026-10-13 from a container on a plain bridge in a throwaway
VM: a listener on the Mac's `127.0.0.1` answered (as from `127.0.0.1`), and
so did WordPress's published port through Lima's forward, as the gateway
auto-login admits. `onionpress-network`'s bridge now has a fixed name,
`onionpress-tor0`, and the `ONIONPRESS-TOR` chain sees everything that
comes in from it and leaves it or is for the host:

| | |
|---|---|
| replies (`RELATED,ESTABLISHED`) | pass: Tor's published SOCKS port, docker-proxy's connections |
| DNS (udp/tcp 53), to anywhere | pass: Docker's resolver asks a LAN or on-host DNS server (Pi-hole) from the container's own namespace when the host's `resolv.conf` names one |
| the host itself (`addrtype LOCAL`), `10/8`, `100.64/10`, `127/8`, `169.254/16`, `172.16/12`, `192.168/16`, `224/4`, `240/4` (IPv6: `fc00::/7`, `fe80::/10`, `ff00::/8`) | `ONIONPRESS-TOR-REFUSE`: logged as `CLEARNET-local-blocked:` (6/min) and refused |
| anything else (the internet) | pass |

`198.18.0.0/15` stays open: fake-IP proxies on the publisher's machine
answer public names with it, which cloudflared would then fail to reach. A
Cloudflare tunnel whose ingress points at a LAN service (not OnionPress's
`wordpress:80`) stops reaching it. Docker cannot rename a network's
bridge, so an `onionpress-network` created before has Docker's `br-<id>`,
which the rules miss: both launchers (`migrate_tor_network`, identical) and
`ContainerManager.migrate_tor_network` remove it before the first
`compose up` of a start, and compose creates it on `onionpress-tor0`. They
remove `onionheaven` first (it starts workers on that network), then every
OnionPress container on it (compose recreates its services, the heartbeat
its workers) and only disconnect anything else. Compose 2.40 would itself
recreate a network whose options changed, but its `network rm` fails
while a takeover worker, which is no compose service, is attached, and
the whole `compose up` with it (measured).

**The published port.** On Linux WordPress's port is published on
`127.0.0.1`, or on `0.0.0.0` once the owner turns LAN access on
(`LAN_ACCESS=yes`). Docker skips its DNAT for anything that comes in from one of its
bridges (`-A DOCKER -i <bridge> -j RETURN` for each), so a container on
any bridge, OnionPress's or another project's, that connects to any host
address on that port reaches `docker-proxy` on `INPUT`, which hands the
connection to WordPress from the gateway: auto-login's "local" scope and
`/__op_proxy.php` admitted it (a token is still required; measured from
another network's container, peer = the gateway). The script adds
`INPUT ! -i lo -p tcp --dport <ONIONPRESS_WP_PORT> -j ONIONPRESS-WP`: the
publisher's browser (loopback; Lima's forward on macOS) and LAN visitors
(DNAT'd to WordPress, so never on `INPUT`, and seen with their own
address) are unchanged; containers get "No route to host". The port, with
this user's offset, is the script's last argument (`--wp-port`; both
launchers pass `$ONIONPRESS_WP_PORT`); a changed port replaces the rule.
The VM's drop-in carries the port; the `.deb`'s cannot know it and leaves
the rule alone, so after a reboot of a Linux system-Docker host other
projects' containers can reach the port until OnionPress starts (the Tor
side cannot, its chain is back first). With Docker's userland proxy
turned off (not the default) there is no docker-proxy in the path: a
container on another bridge is DNAT'd and, on Docker 27, should be dropped
by Docker's own inter-network isolation; that configuration was not
measured, and a Docker that forwards it would show the gateway again
(its source is masqueraded).

**Rootless Docker's port driver.** Docker's rootless default, RootlessKit's
`builtin` port driver, hands every client of a published port to the
namespace without its address, and docker-proxy then connects to WordPress
from the gateway: the publisher's browser and a LAN device look the same
(measured on Docker 27.4 / RootlessKit 2.3.1: `127.0.0.1` and a client in
another network namespace both arrived as the gateway). So with LAN access
on (`LAN_ACCESS=yes`: `0.0.0.0`, for a headless machine managed from another
device; off by default),
auto-login's "local" scope admits LAN devices; what remains is the token
(single use, 2 minutes, handed only to this machine's browser).
`/__op_proxy.php` is not installed on Linux. The ways out are not
OnionPress's alone to take: `LAN_ACCESS=no`, the default (no LAN
access), the `slirp4netns` port driver (`DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER`
in the user's docker.service: LAN clients keep their address, the
publisher's browser arrives as `10.0.2.2`, which auto-login would then have
to admit; measured), or RootlessKit 3's builtin driver with Docker's
userland proxy off. The Linux launcher logs a `NOTE` at every start while
this holds (`note_if_lan_looks_local`).

**Upgrading** needs nothing by hand and no image publish: the new compose
file moves `wordpress` and `db` (Compose recreates them), the first start
recreates `onionpress-network` on `onionpress-tor0` (a takeover worker on
the hub is removed and comes back with the heartbeat), and puts the rules
in place before either. The macOS launcher used to
add `LOG` rules keyed by WordPress's and MariaDB's addresses on
`onionpress-network`; the script removes them, since those addresses go to
other containers after the move.

**Checking a live install.** In the VM (macOS) or on the host (Linux system
Docker), `sudo iptables -S ONIONPRESS-WP` shows the three rules,
`sudo iptables -S ONIONPRESS-TOR` and `ONIONPRESS-TOR-REFUSE` the Tor
side's, and `sudo iptables -S DOCKER-USER` and `sudo iptables -S INPUT` the
jumps (the port rule among them); `docker network inspect -f '{{json
.Options}}' onionpress-network` names `onionpress-tor0`;
`docker exec onionpress-tor curl -s -m 5 http://192.168.5.2:9077/`
(macOS) or `http://<a LAN address>/` fails at once;
`docker exec onionpress-wordpress php -r 'var_dump(@fsockopen("1.1.1.1",
443, $e, $s, 5));'` prints `bool(false)` (error 113), and
`docker exec onionpress-wordpress curl -s --socks5-hostname
onionpress-tor:9050 https://check.torproject.org/api/ip` still says
`"IsTor":true`. `onionpress.cli wordpress-egress --check` asks the same as
the launchers do.

## The farm controller

`onionheaven` hosts no onion service, but it runs Tor, a shell HTTP
responder on 8082 and a SOCKS port reachable from `onionpress-network`, and
its heartbeat parses output from workers that do face Tor, works through a
registry that anyone on Tor writes to, and fetches registrants' healthcheck
addresses. It used to mount the Docker socket read-write to create and
drive the takeover workers, so a bug there was `docker run -v $HOME:/x` on
the Docker host. A path allowlist such as the one in front of autoheal is no
help: `POST /containers/create` with any `Binds` and `POST
/containers/<id>/exec` with any `Cmd` are paths it would have to allow, and
`:ro` on the mount changes nothing (the API is HTTP over the socket).

So the socket moved to a container of its own, `onionheaven-farm`, running
`onionheaven-farm.py` from the same image (entrypoint mode
`FARM_CONTROLLER=1`) with `network_mode: none`, every capability dropped
and a read-only root filesystem. It listens on `/run/onionheaven-farm/farm.sock` (mode 0600, root;
the heartbeat is root too) on the `onionpress-onionheaven-farm` volume,
which only it and `onionheaven` mount. One JSON line in, one out, per
connection. The verbs, each with validated arguments:

| Verb | Arguments | Runs |
|---|---|---|
| `spawn` | `name` = `onionheaven-takeover-N` | `docker rm -f` then a `docker run` whose every flag is the controller's: the image compose passes it as `ONIONHEAVEN_IMAGE` (else its own image ID, never a tag), `onionpress-network`, the hub data volume at `/var/lib/onionheaven` and nothing else, the nofile ulimit, bounded logs, `--cap-drop ALL` plus the worker's three capabilities, `no-new-privileges`, `TAKEOVER_WORKER=1`, `CONTAINER_NAME`, `MAX_TAKEOVER_SERVICES`, `TZ`, restart unless-stopped. Refused beyond `ONIONHEAVEN_MAX_WORKERS` (64) worker containers. |
| `remove` | `name` (also the older `onionheaven-poll-N`) | `docker rm -f` |
| `list` | — | `docker ps -a`, filtered to worker names |
| `inspect` | `name` | `docker inspect`: exists, running, the `Mounts` JSON (the heartbeat's `_mounts_hub_data` reads it as before) |
| `exec` | `name` = `onionheaven-takeover-N`, `verb`, `address` (v3, required by `takeover`/`release`/`has`/`addr_state`, refused by the rest) | `docker exec` of one of: the queue manager's `takeover`, `release`, `has`, `addr_state`, `status`; Tor's `bootstrap-phase` or `onions/detached` through the control port; `alive` (is the worker process running). The command lines are the controller's, from the ones the heartbeat used to pass to `docker exec` itself. |
| `tor-address` | — | `docker exec onionpress-tor cat` of the hostname file, checked against the v3 pattern (hub admission in `onionheaven`, which does not mount the Tor state volume) |

Unknown ops, fields, verbs, and names or addresses that do not match are
refused and logged, as is every request's outcome (`docker logs
onionheaven-farm`), without the workers' output. Output returned to the
heartbeat is capped at 64 KiB per stream; requests at 4 KiB.

On the heartbeat's side `onionheaven_common` has `farm_available()`,
`farm_request()` (one request), `farm_exec()` (returns a `CompletedProcess`
so the callers parse the worker's output as they did), `farm_list`,
`farm_inspect`, `farm_remove`. `reset_onionheaven` restarts the heartbeat
as a local process (it runs inside `onionheaven`) and no longer copies code
into workers: they start from the pinned image, which is the current code.
The `tor-address` verb is the only call that reaches a container other than
a worker.

`tests/test_onionheaven_farm.py` holds the validation table, the fixed argv
of every verb, the protocol over a real unix socket, and a census: the
only compose services that mount the socket are the two proxies (each with
no network and no capability), and the only script in the tor image that
calls `docker` is the controller.

**Release rule:** compose plus tor-image code, together. A new compose
file with an old image: `onionheaven-farm` runs the old entrypoint, which
knows no `FARM_CONTROLLER` and, thanks to `NO_ONION_SERVICE=1`, idles as a
SOCKS-only Tor with no network; the old heartbeat has no socket and records
requests nothing acts on. An old compose file with a new image: the
heartbeat has the socket but no farm socket, so the same. Either way a hub
takes nothing over until both arrive. Normal nodes run `onionheaven-farm`
too (every node runs `onionheaven`, since every node accepts registrations);
it idles.

## Next

1. **Workers without `docker exec`.** Give each worker's queue manager a
   control socket on a volume shared only with `onionheaven` (never
   `onionpress-persistent-data`, which `wordpress` also mounts). Then the
   controller only spawns, inspects and removes, and `exec` disappears.
2. **Smaller surfaces.** Bind `onionheaven`'s 8082 redirect and SOCKS port
   to loopback or drop them (takeovers are served by the workers), move
   workers to a network of their own, and build the tor image without the
   docker CLI where it is not used.
3. **Normal nodes.** If registration becomes hub-only, the controller and
   `onionheaven` could move behind a compose profile that only a hub
   enables, and a normal install would run nothing with the socket except
   `autoheal-proxy`.
