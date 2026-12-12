"""A static site at the root of the address: `onionpress site ...`.

An advanced feature with no setup step, menu item or setting: a folder of
plain files (any static site generator's output, another CMS's export)
is published with one command and answers "/" and its own paths.
WordPress keeps every other path: /<onionname>/, /wp-admin/, the REST
API. Nothing changes for an install that never publishes one.

    onionpress site publish DIR [--unsandboxed] [--json]
    onionpress site status [--json]
    onionpress site rollback [ID] [--json]
    onionpress site remove [--json]

The folder is checked on the host before a byte moves (plain files and
folders only; no name WordPress answers under; see `scan`), streamed into
the WordPress container as www-data, like everything the host hands that
container, and unpacked as a new generation on the onionpress-site-data
volume:

    /var/lib/onionpress-site/generations/<id>/site/...   the files
    /var/lib/onionpress-site/generations/<id>/unsandboxed (--unsandboxed)
    /var/lib/onionpress-site/generations/<id>/pages.json  the HTML pages,
        each with its sha256: the Wayback sweep archives the live
        generation's (onionpress-wayback-archive.php)
    /var/lib/onionpress-site/current -> generations/<id>

`current` is a link renamed into place, so a visitor sees the old site
or the new one, never half of either. The image's
onionpress-static-site.conf serves it (PHP off, sandboxed off
WordPress's origin unless --unsandboxed). The newest KEEP_GENERATIONS
generations stay for `rollback`; `remove` takes the link away and
WordPress answers "/" again.

What was published is recorded in ~/.onionpress/static-site.json (the
host's, 0600): `status` reads it, and `onionname set` refuses a name
that a published top-level folder would hide.
"""

import datetime
import hashlib
import io
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unicodedata
import urllib.parse

from . import confirm as _confirm
from . import wp_files

VOLUME_DIR = "/var/lib/onionpress-site"
# The conf that serves a generation; an image without it serves nothing.
SERVING_CONF = "/etc/apache2/conf-enabled/onionpress-static-site.conf"
STATE_FILE = "static-site.json"

KEEP_GENERATIONS = 3
MAX_FILES = 100_000
MAX_NAME_BYTES = 255
PUBLISH_FLOOR_S = 300

# The pages the Wayback sweep is told of (onionpress-wayback-archive.php
# reads the list; its OP_WB_STATIC_* constants are held to these).
PAGES_FILE = "pages.json"
PAGES_MEMBER = ".onionpress-pages.json"   # a dot-name: no site file has it
PAGE_FILE_RE = re.compile(r"\.html?\Z", re.IGNORECASE)
MAX_WAYBACK_PAGES = 20_000

GENERATION_ID_RE = re.compile(r"\A[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\Z")

# Top-level names that are WordPress's: /wp-admin, /wp-login.php, /wp-json...
# (every name starting wp-), its front controller and xmlrpc.php.
RESERVED_TOP_LEVEL = frozenset({"index.php", "xmlrpc.php"})
RESERVED_PREFIX = "wp-"
# Files Apache would hand to an interpreter anywhere else on the site; the
# conf refuses them as well (the same list as My Creations').
CODE_FILE_RE = re.compile(r"\.(php[0-9]*|pht(ml)?|phar|phps|cgi|shtml)\Z", re.IGNORECASE)

# $1 = generation id, $2 = "yes" for an unsandboxed one. stdin: the tar.
# www-data's, in a folder that is www-data's (the image makes it so).
UNPACK_SCRIPT = (
    'b=' + VOLUME_DIR + '; d="$b/generations/$1"; '
    'mkdir -p "$b/generations" && mkdir "$d" "$d/site" || exit 1; '
    'if tar -xf - -C "$d/site" && [ -f "$d/site/index.html" ] '
    '&& mv "$d/site/' + PAGES_MEMBER + '" "$d/' + PAGES_FILE + '" '
    '&& { [ "$2" != yes ] || : > "$d/unsandboxed"; }; then exit 0; fi; '
    'rm -rf "$d"; exit 1'
)
# $1 = generation id. The link is made beside `current` and renamed over it.
FLIP_SCRIPT = (
    'b=' + VOLUME_DIR + '; cd "$b" && [ -f "generations/$1/site/index.html" ] || exit 1; '
    'rm -f current.new && ln -s "generations/$1" current.new '
    '&& mv -Tf current.new current'
)
REMOVE_SCRIPT = 'rm -f ' + VOLUME_DIR + '/current'
# "$@" = the generation ids kept; every other folder of generations/ goes.
PRUNE_SCRIPT = (
    'cd ' + VOLUME_DIR + '/generations || exit 0; '
    'for d in *; do [ -d "$d" ] || continue; keep=no; '
    'for k in "$@"; do [ "$d" = "$k" ] && keep=yes; done; '
    '[ "$keep" = yes ] || rm -rf -- "$d"; done'
)
LIVE_SCRIPT = 'readlink ' + VOLUME_DIR + '/current 2>/dev/null || true'
# What a backup asks of the live generation: is it there, and how served.
SANDBOX_SCRIPT = (
    'c=' + VOLUME_DIR + '/current; [ -f "$c/site/index.html" ] || exit 1; '
    'if [ -f "$c/unsandboxed" ]; then echo unsandboxed; else echo sandboxed; fi'
)
# The folder of a backup that holds the site's files (backup.stage_static_site).
BACKUP_DIR = "static-site"


class PublishRefused(Exception):
    """The folder cannot be published as it is; `problems` lists why, one
    line each, naming the path."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class Unavailable(Exception):
    """The site cannot be reached or asked right now; nothing changed."""


class Scan:
    """What `scan` found: `files` and `dirs` (relative paths, / separated,
    sorted), `bytes`, the `top_level` names and the dot-names `skipped`."""

    def __init__(self, root, files, dirs, nbytes, top_level, skipped):
        self.root = root
        self.files = files
        self.dirs = dirs
        self.bytes = nbytes
        self.top_level = top_level
        self.skipped = skipped


def _name_problem(name):
    """Why *name* cannot be a path segment of the site, or ""."""
    if len(os.fsencode(name)) > MAX_NAME_BYTES:
        return "its name is too long"
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return "its name is not valid UTF-8"
    if "\\" in name:
        return "its name has a backslash"
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in name):
        return "its name has a control character"
    return ""


def reserved_top_level(name):
    """True for a top-level name WordPress answers under."""
    low = name.lower()
    return low.startswith(RESERVED_PREFIX) or low in RESERVED_TOP_LEVEL


def scan(src_dir):
    """Check the folder *src_dir* and list what a publish would carry.

    Plain files and folders only: a link, socket or device anywhere is
    refused (nothing is followed). Dot-names (.git, .DS_Store, .htaccess)
    are left out and reported, never published: the site serves none.
    Refused: no index.html at the top; a top-level name that is
    WordPress's (`reserved_top_level`); a file Apache would run elsewhere
    (CODE_FILE_RE); a name with a backslash or control character; more
    than MAX_FILES files. Raises PublishRefused with every problem found
    (at most 50 listed), OSError when the folder cannot be read.
    """
    root = os.path.realpath(src_dir)
    if not os.path.isdir(root):
        raise PublishRefused([f"{src_dir}: not a folder"])
    files, dirs, skipped, problems = [], [], [], []
    nbytes = 0

    def walk(folder, rel):
        nonlocal nbytes
        with os.scandir(folder) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            path = f"{rel}/{entry.name}" if rel else entry.name
            if entry.name.startswith("."):
                skipped.append(path)
                continue
            why = _name_problem(entry.name)
            if why:
                problems.append(f"{path!r}: {why}")
                continue
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                if not rel and reserved_top_level(entry.name):
                    problems.append(f"{path}/: WordPress answers under this name")
                    continue
                dirs.append(path)
                walk(entry.path, path)
            elif stat.S_ISREG(st.st_mode):
                if not rel and reserved_top_level(entry.name):
                    problems.append(f"{path}: WordPress answers under this name")
                elif CODE_FILE_RE.search(entry.name):
                    problems.append(f"{path}: a script, which a static site cannot run")
                else:
                    files.append(path)
                    nbytes += st.st_size
            elif stat.S_ISLNK(st.st_mode):
                problems.append(f"{path}: a link (publish the files themselves)")
            else:
                problems.append(f"{path}: not a plain file or folder")

    walk(root, "")
    if "index.html" not in files:
        problems.insert(0, "index.html: there is none at the top of the folder")
    if len(files) > MAX_FILES:
        problems.insert(0, f"{len(files)} files: more than the {MAX_FILES} a site may hold")
    if problems:
        more = len(problems) - 50
        raise PublishRefused(problems[:50] + ([f"... and {more} more"] if more > 0 else []))
    top_level = sorted({p.split("/", 1)[0] for p in files + dirs})
    return Scan(root, files, dirs, nbytes, top_level, skipped)


def page_url_path(rel):
    """The URL path the page file *rel* is served at ("/" for the top
    index.html, "/about/" for about/index.html), or "" when *rel* is not
    a page. Percent-encoded: the sweep sends it to the Wayback Machine."""
    if not PAGE_FILE_RE.search(rel):
        return ""
    folder, _, name = rel.rpartition("/")
    if name == "index.html":
        rel = folder + "/" if folder else ""
    return "/" + urllib.parse.quote(rel, safe="/")


def wayback_pages(files):
    """The page files of *files* the Wayback sweep is told of: at most
    MAX_WAYBACK_PAGES, the ones nearest the top first."""
    pages = [rel for rel in files if page_url_path(rel)]
    pages.sort(key=lambda rel: (rel.count("/"), rel))
    return pages[:MAX_WAYBACK_PAGES]


class _Hashed:
    """A file whose bytes are hashed as tarfile reads them."""

    def __init__(self, f):
        self.f = f
        self.sha256 = hashlib.sha256()

    def read(self, n=-1):
        data = self.f.read(n)
        self.sha256.update(data)
        return data


def write_tar(found, out):
    """Write the files *found* (a Scan) lists to the binary stream *out*.
    Each is opened without following a link and must still be a regular
    file: what is published is what was checked, or nothing. The last
    member is PAGES_MEMBER, the pages and the sha256 of what was written
    for each. Returns how many pages it lists."""
    listed = set(wayback_pages(found.files))
    pages = {}
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tf:
        for rel in found.dirs:
            info = tarfile.TarInfo(rel)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tf.addfile(info)
        for rel in found.files:
            fd = os.open(os.path.join(found.root, *rel.split("/")),
                         os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"not a regular file any more: {rel}")
                info = tarfile.TarInfo(rel)
                info.type = tarfile.REGTYPE
                info.mode = 0o644
                info.mtime = int(st.st_mtime)
                info.size = st.st_size
                if rel in listed:
                    hashed = _Hashed(f)
                    tf.addfile(info, hashed)
                    pages[page_url_path(rel)] = hashed.sha256.hexdigest()
                else:
                    tf.addfile(info, f)
        body = json.dumps({"version": 1, "pages": pages}, sort_keys=True).encode("ascii")
        info = tarfile.TarInfo(PAGES_MEMBER)
        info.type = tarfile.REGTYPE
        info.mode = 0o644
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return len(pages)


# ---- the record on the host ----

def state_path(data_dir):
    return os.path.join(data_dir, STATE_FILE)


def read_state(data_dir):
    """The record: {"current": id or None, "generations": [...newest
    first]}. A missing or unreadable record is the empty one."""
    empty = {"current": None, "generations": []}
    try:
        with open(state_path(data_dir), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return empty
    if not isinstance(doc, dict) or not isinstance(doc.get("generations"), list):
        return empty
    generations = [g for g in doc["generations"]
                   if isinstance(g, dict) and GENERATION_ID_RE.match(str(g.get("id", "")))]
    current = doc.get("current")
    if current not in [g["id"] for g in generations]:
        current = None
    return {"current": current, "generations": generations}


def write_state(data_dir, state):
    path = state_path(data_dir)
    fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".static-site.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def live_generation(state):
    """The record of the generation at the root, or None."""
    for g in state["generations"]:
        if g["id"] == state["current"]:
            return g
    return None


def hidden_by_site(name, data_dir):
    """True when the published site has a top-level name that would hide
    WordPress's /*name*/ (an onionname about to be taken)."""
    live = live_generation(read_state(data_dir))
    if not live:
        return False
    return name.lower() in {str(t).lower() for t in live.get("top_level") or []}


# ---- asking the WordPress container ----

def _as_www_data(docker, script, *args, timeout=60):
    return docker.run(["exec", "-u", wp_files.WP_USER, wp_files.WP_CONTAINER,
                       "sh", "-c", script, "sh", *args], timeout=timeout, quiet=True)


def require_serving(docker):
    """Raise Unavailable unless the WordPress container is running an
    image that serves a static site."""
    if not docker.container_running(wp_files.WP_CONTAINER):
        raise Unavailable("OnionPress is not running. Start it, then run this again.")
    r = _as_www_data(docker, 'test -f "$1"', SERVING_CONF)
    if not r.ok:
        raise Unavailable(
            "This install's WordPress image does not serve static sites yet "
            "(it came before the feature). Update OnionPress, then run this again.")


def wordpress_root_names(docker):
    """The first path segments WordPress answers as a site or a user
    (/<onionname>/): every site's path and every user's login and
    nicename, lower-cased. Raises Unavailable when WordPress cannot say
    (not installed, not answering): no answer is not "none"."""
    names = set()
    sites = docker.wp("site", "list", "--field=path", offline=True, quiet=True)
    users = docker.wp("user", "list", "--network", "--fields=user_login,user_nicename",
                      "--format=csv", offline=True, quiet=True)
    if not sites.ok or not users.ok:
        raise Unavailable(
            "WordPress did not answer which names it uses (is it set up and "
            "running?). Nothing was published.")
    for line in sites.stdout.splitlines():
        seg = line.strip().strip("/").split("/", 1)[0]
        if seg:
            names.add(seg.lower())
    for line in users.stdout.splitlines()[1:]:
        for field in line.split(","):
            if field.strip():
                names.add(field.strip().lower())
    return names


def root_site_is_wordpress(docker):
    """True on an install whose public face is WordPress's main site
    (onionpress.org, OnionHome: the onionpress_root_site option)."""
    r = docker.wp("option", "get", "onionpress_root_site", offline=True, quiet=True)
    return r.ok and r.stdout.strip() == "yes"


def collisions(top_level, names):
    """The published top-level names WordPress also answers under."""
    return sorted(t for t in top_level if t.lower() in names)


def _stream_generation(docker, found, gen_id, unsandboxed):
    timeout = wp_files.sized_timeout(found.bytes, PUBLISH_FLOOR_S)
    args = ["exec", "-i", "-u", wp_files.WP_USER, wp_files.WP_CONTAINER,
            "sh", "-c", UNPACK_SCRIPT, "sh", gen_id, "yes" if unsandboxed else "no"]
    with tempfile.TemporaryFile() as err:
        proc = docker.popen(args, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=err)
        killer = threading.Timer(timeout, proc.kill)
        killer.daemon = True
        killer.start()
        try:
            try:
                write_tar(found, proc.stdin)
            except BrokenPipeError:
                pass  # the container side gave up; its exit status says why
            except BaseException:
                proc.kill()     # a cut-off archive: the unpack fails and
                proc.wait()     # removes its folder; `current` is untouched
                raise
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            rc = proc.wait()
        finally:
            killer.cancel()
        err.seek(0)
        return rc, err.read().decode("utf-8", errors="replace").strip()


def new_generation_id(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)


def publish(src_dir, data_dir, docker, log, *, unsandboxed=False, check=False, now=None,
            restoring=False):
    """Publish the folder *src_dir* as the site at the root. Returns the
    new generation's record (with "skipped"); with *check*, what it would
    be, nothing changed. Raises PublishRefused (the folder), Unavailable
    (the site), RuntimeError (the handoff failed; the old site stays).

    *restoring* (a backup's copy of the site, restore_from_backup): the
    folder gets every check, but a top-level name a WordPress site or user
    has is not a refusal. The backup was of that state, and `site status`
    warns of it as before."""
    found = scan(src_dir)
    require_serving(docker)
    if root_site_is_wordpress(docker):
        raise PublishRefused([
            "this install's front page is WordPress's main site "
            "(onionpress_root_site); a static site would replace it"])
    hidden = [] if restoring else collisions(found.top_level, wordpress_root_names(docker))
    if hidden:
        raise PublishRefused(
            [f"{name}: WordPress has a site or a user at /{name}/, which this would hide"
             for name in hidden])

    gen_id = new_generation_id(now)
    record = {
        "id": gen_id,
        "published": gen_id.split("-")[0],
        "files": len(found.files),
        "pages": len(wayback_pages(found.files)),
        "bytes": found.bytes,
        "top_level": found.top_level,
        "sandboxed": not unsandboxed,
    }
    if check:
        return {**record, "skipped": found.skipped}

    rc, err = _stream_generation(docker, found, gen_id, unsandboxed)
    if rc != 0:
        raise RuntimeError("the files did not reach the site"
                           + (f": {err[-300:]}" if err else ""))
    r = _as_www_data(docker, FLIP_SCRIPT, gen_id)
    if not r.ok:
        raise RuntimeError("the new site could not be put in place: "
                           + (r.stderr or "").strip()[-300:])
    state = read_state(data_dir)
    generations = [record] + [g for g in state["generations"] if g["id"] != gen_id]
    kept = generations[:KEEP_GENERATIONS]
    write_state(data_dir, {"current": gen_id, "generations": kept})
    _as_www_data(docker, PRUNE_SCRIPT, *[g["id"] for g in kept], timeout=300)
    log(f"site: published generation {gen_id} ({len(found.files)} files, "
        f"{found.bytes} bytes, {'sandboxed' if not unsandboxed else 'unsandboxed'})")
    return {**record, "skipped": found.skipped}


# ---- in a backup ----

def backup_facts(data_dir, docker):
    """The static site a backup made now could hold: {"files", "bytes"
    (None when this install's record does not know the live generation),
    "sandboxed"}, or None when no static site is being served or the site
    cannot be asked."""
    if not docker.container_running(wp_files.WP_CONTAINER):
        return None
    r = _as_www_data(docker, SANDBOX_SCRIPT)
    answer = (r.stdout or "").strip()
    if not r.ok or answer not in ("sandboxed", "unsandboxed"):
        return None
    live = live_generation(read_state(data_dir)) or {}
    link = (_as_www_data(docker, LIVE_SCRIPT).stdout or "").strip()
    known = bool(live) and link == f"generations/{live['id']}"
    return {
        "files": live.get("files") if known else None,
        "bytes": live.get("bytes") if known else None,
        "sandboxed": answer == "sandboxed",
    }


def backup_tar_argv():
    """The `exec` arguments (for Docker.popen) that stream the live
    generation's files as a tar, read as www-data. The backup unpacks it
    as plain files only (backup.stage_static_site)."""
    return (wp_files.exec_args("tar", "-cf", "-")
            + ["--hard-dereference", "--ignore-failed-read",
               "-C", VOLUME_DIR + "/current/site", "."])


def rollback(gen_id, data_dir, docker, log):
    """Put the generation *gen_id* at the root; without one, the newest
    that is not there now. Returns its record."""
    state = read_state(data_dir)
    if gen_id:
        target = next((g for g in state["generations"] if g["id"] == gen_id), None)
        if target is None:
            raise PublishRefused([f"{gen_id}: no such generation (see `onionpress site status`)"])
    else:
        target = next((g for g in state["generations"] if g["id"] != state["current"]), None)
        if target is None:
            raise PublishRefused(["there is no other generation to go back to"])
    require_serving(docker)
    r = _as_www_data(docker, FLIP_SCRIPT, target["id"])
    if not r.ok:
        raise RuntimeError(f"generation {target['id']} could not be put in place "
                           "(its files are gone?)")
    write_state(data_dir, {"current": target["id"], "generations": state["generations"]})
    log(f"site: generation {target['id']} is at the root again")
    return target


def remove(data_dir, docker, log):
    """Take the static site off the root: WordPress answers "/" again.
    The stored generations stay (for `rollback`) until later publishes
    replace them. Returns True when there was one to take off."""
    state = read_state(data_dir)
    if not docker.container_running(wp_files.WP_CONTAINER):
        raise Unavailable("OnionPress is not running. Start it, then run this again.")
    live = _as_www_data(docker, LIVE_SCRIPT)
    r = _as_www_data(docker, REMOVE_SCRIPT)
    if not r.ok:
        raise RuntimeError("the static site could not be taken off: "
                           + (r.stderr or "").strip()[-300:])
    write_state(data_dir, {"current": None, "generations": state["generations"]})
    was_there = bool(state["current"]) or bool((live.stdout or "").strip())
    if was_there:
        log("site: the static site is off the root")
    return was_there


def status(data_dir, docker):
    """What is published: the record, plus what the running site says.
    "serving" is True/False when the container answered, None when it
    could not be asked; "collisions" the same (a list, or None)."""
    state = read_state(data_dir)
    live = live_generation(state)
    doc = {
        "published": live is not None,
        "current": state["current"],
        "sandboxed": live.get("sandboxed") if live else None,
        "generations": state["generations"],
        "serving": None,
        "collisions": None,
    }
    if not docker.container_running(wp_files.WP_CONTAINER):
        return doc
    r = _as_www_data(docker, LIVE_SCRIPT)
    if r.ok:
        link = (r.stdout or "").strip()
        doc["serving"] = bool(live) and link == f"generations/{live['id']}"
        if link and not live:
            doc["serving"] = True      # a site this record does not know
            doc["current"] = link.rsplit("/", 1)[-1]
            doc["published"] = True
    if live:
        try:
            doc["collisions"] = collisions(live.get("top_level") or [],
                                           wordpress_root_names(docker))
        except Unavailable:
            pass
    return doc


# ---- the command ----

def _refusal(problems, json_output, out, err):
    if json_output:
        print(_confirm.dumps({"error": "refused", "problems": problems}), file=out)
    else:
        print("ERROR: not published:", file=err)
        for line in problems:
            print(f"  {line}", file=err)
    return _confirm.EXIT_REFUSED


def run_site_command(args, data_dir, docker, log, *, out=None, err=None):
    """`onionpress site publish|status|rollback|remove`. Exit 0 done, 1
    failed (the previous site stays), 3 refused (nothing changed)."""
    out = out or sys.stdout
    err = err or sys.stderr
    json_output = getattr(args, "json", False)
    command = args.site_command
    try:
        if command == "status":
            doc = status(data_dir, docker)
            if json_output:
                print(_confirm.dumps(doc), file=out)
                return 0
            if not doc["published"]:
                print("No static site is published: WordPress answers at the root.", file=out)
            else:
                state = {True: "being served", False: "NOT being served (publish it again)",
                         None: "OnionPress is not running"}[doc["serving"]]
                print(f"Static site: generation {doc['current']}, {state}"
                      + ("" if doc["sandboxed"] is not False else ", unsandboxed"), file=out)
                for name in doc["collisions"] or []:
                    print(f"WARNING: /{name}/ of the static site hides a WordPress "
                          "site or user of that name.", file=out)
            for g in doc["generations"]:
                mark = "*" if g["id"] == doc["current"] else " "
                print(f" {mark} {g['id']}  {g.get('files', '?')} files, "
                      f"{g.get('bytes', '?')} bytes", file=out)
            return 0
        if command == "publish":
            record = publish(args.folder, data_dir, docker, log,
                             unsandboxed=args.unsandboxed, check=args.check)
            if json_output:
                print(_confirm.dumps({"ok": True, "checked_only": bool(args.check), **record}),
                      file=out)
                return 0
            verb = "Would publish" if args.check else "Published"
            print(f"{verb} {record['files']} files ({record['bytes']} bytes) as "
                  f"generation {record['id']}.", file=out)
            print(f"{record.get('pages', 0)} page(s) "
                  + ("would be" if args.check else "are")
                  + " listed for the Wayback Machine sweep.", file=out)
            if record["skipped"]:
                print(f"Left out {len(record['skipped'])} dot-file(s) and folder(s): "
                      + ", ".join(record["skipped"][:5])
                      + (" ..." if len(record["skipped"]) > 5 else ""), file=out)
            if not args.check:
                print("It answers at the root of the address. WordPress is still at "
                      "/<onionname>/ and /wp-admin/; link to it from the site if "
                      "visitors should find it.", file=out)
            return 0
        if command == "rollback":
            record = rollback(args.generation, data_dir, docker, log)
            return _confirm.answer_ok(json_output, out,
                                      f"Generation {record['id']} is at the root.",
                                      current=record["id"])
        if command == "remove":
            was_there = remove(data_dir, docker, log)
            return _confirm.answer_ok(
                json_output, out,
                "The static site is off the root; WordPress answers there again."
                if was_there else "No static site was published.",
                removed=was_there)
    except PublishRefused as e:
        return _refusal(e.problems, json_output, out, err)
    except Unavailable as e:
        return _confirm.answer_error(e, json_output, out, err, code=_confirm.EXIT_REFUSED)
    except (RuntimeError, OSError, ValueError) as e:
        log(f"site: {command} failed: {e}")
        return _confirm.answer_error(e, json_output, out, err)
    raise ValueError(f"unknown site command {command!r}")
