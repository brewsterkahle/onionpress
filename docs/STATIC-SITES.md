# A static site at the root of the address

An advanced feature. OnionPress installs, sets up and runs exactly as
before until you publish a static site; there is no setting, menu item or
setup step for it.

A static site is a folder of plain files with an `index.html`: the output
of Hugo, Jekyll, Eleventy, Astro, moss, a `wget` mirror, or pages written
by hand. Publishing one puts it at the root of the site's address (the
onion address, and a Cloudflare Tunnel's domain if there is one).
WordPress stays where it is:

| Path | Answered by |
|---|---|
| `/` and every path the folder holds | the static site |
| `/<onionname>/…` | WordPress (the blog, the social archives, My Creations) |
| `/wp-admin/`, `/wp-login.php`, `/wp-json/`, `/wp-content/` | WordPress |
| any other path | WordPress |

The only thing that changes for visitors is `/` itself, which without a
static site redirects to `/<onionname>/`. Link to `/<onionname>/` from
your static site if visitors should find the blog.

## Commands

```
onionpress site publish DIR [--check] [--unsandboxed] [--json]
onionpress site status [--json]
onionpress site rollback [ID] [--json]
onionpress site remove [--json]
```

- **publish** checks the folder, copies it into the site and switches to
  it in one step: a visitor sees the old site or the new one, never half.
  `--check` only checks and reports. The three newest publishes are kept.
- **status** shows what is published, whether it is being served, and any
  name it has come to share with WordPress (see below).
- **rollback** puts the previous publish back, or the one named.
- **remove** takes the static site off the root; WordPress answers there
  again. `rollback` brings it back.

OnionPress must be running. Exit status: 0 done, 1 failed (the site that
was there stays), 3 refused (nothing changed). With `--json` the answer
is one JSON object on stdout; a refusal is
`{"error": "refused", "problems": [...]}` with one line per path.

## What a folder may hold

Checked on your computer before anything is copied:

- An `index.html` at the top.
- Plain files and folders only. A symbolic link, socket or device is
  refused; nothing is followed out of the folder.
- No top-level name that is WordPress's: anything starting with `wp-`,
  `index.php`, `xmlrpc.php`.
- No top-level name WordPress uses for a site or a user (your onionname:
  `/<onionname>/` would be hidden behind it).
- No scripts the web server would run elsewhere (`.php`, `.phtml`,
  `.phar`, `.cgi`, `.shtml`). A static site runs nothing on the server.
- Names starting with a dot (`.git`, `.DS_Store`, `.htaccess`,
  `.well-known`) are left out and listed, not refused. They are never
  published.
- At most 100,000 files.

The check also runs the other way: `onionpress onionname set NAME` refuses
a name that a published top-level folder would hide. A user or site
created in wp-admin is not stopped, so `onionpress site status` lists any
such collision; rename the folder and publish again.

An install whose front page is WordPress's own main site (onionpress.org,
OnionHome) refuses a static site.

## Scripts in your pages

Your static site shares its address with wp-admin, where you are logged
in. So by default its pages are served sandboxed
(`Content-Security-Policy: sandbox allow-scripts allow-forms allow-popups
allow-modals allow-downloads`): JavaScript runs, but as an origin of its
own. It cannot read WordPress's cookies or act in your admin session if a
theme or dependency of the static site turns out to be hostile.

The cost: a sandboxed page has no cookies, `localStorage` or service
worker of its own, and its requests to the site are cross-origin (every
published file is sent with `Access-Control-Allow-Origin: *`, so fonts,
module scripts and `fetch()` of your own JSON work).

If your site needs those and you trust every script it loads:

```
onionpress site publish DIR --unsandboxed
```

The choice belongs to the publish: publishing again without the flag
sandboxes the site again.

## In the Wayback Machine

The sweep that sends WordPress's posts to the Internet Archive's Wayback
Machine sends the static site's pages too, so they outlive the address.
A publish lists every `.html` / `.htm` file (the 20,000 nearest the top
of the folder, if there are more) and says how many; the sweep picks the
list up within a few minutes and works through it at the pace
archive.org allows, alongside the posts. Each capture takes the page with
its images, styles and scripts. A later publish archives again only the
pages whose file changed, and new ones.

It needs what the posts need: an archive.org login (OnionPress Settings)
and a reachable address. Progress is on the Wayback Archive page in
wp-admin. There is no switch to keep a static site out of the archive.

Not archived: files no page shows (a linked PDF or download), and pages
past the 20,000.

## In a backup

When a static site is published, a backup asks whether to put a copy of
it in as well: a dialog in the menubar app and the Linux tray (Include,
Leave Out, Cancel), a `[Y/n]` question from `onionpress backup` at a
terminal. A script says it up front:

```
onionpress backup --static-site yes|no
```

A backup that can ask nobody (no terminal, no flag) takes the site and
says so. The finished backup says whether the site is in it.

A restore of a backup that holds the site (`onionpress restore`, Restore…
in the app) publishes it again at the root, with every check a publish
makes on the folder, sandboxed unless the backup was of an unsandboxed
site. If it cannot be published (an older WordPress image, say) the rest
of the restore stands and a warning says to publish the site again.

The copy is the live site's files. The older publishes kept for
`rollback` are not in a backup.

The backup made from the Settings page in wp-admin never holds the static
site and its restore never publishes one: a static site is published only
from the computer OnionPress runs on.

## What it does not do yet

- Dot-folders are never served, so `/.well-known/` is not available.

## For tools that publish to OnionPress

Run `onionpress site publish DIR --json` as the user who runs OnionPress,
and read the last line of stdout. `--check --json` validates without
publishing. There is no network endpoint and nothing to authenticate:
the command is the interface.

## How it works

`onionpress site publish` (`src/onionpress/static_site.py`) streams the
checked files into the WordPress container as `www-data` and unpacks them
as a new generation on the `onionpress-site-data` volume:

```
/var/lib/onionpress-site/generations/<id>/site/...
/var/lib/onionpress-site/generations/<id>/pages.json
/var/lib/onionpress-site/current -> generations/<id>
```

`current` is a link renamed into place. The WordPress image's
`onionpress-static-site.conf` serves a request from `current/site` when
the path is a file there (PHP off, no `.htaccess`), and otherwise leaves
it to WordPress; with no `current` it matches nothing. What was published
is recorded in `~/.onionpress/static-site.json`. Uninstall, reset and
scrub remove the volume with the others.

The serving conf is in the WordPress image, so the feature needs the
image of the release that carries it; `publish` says so on an older one.
