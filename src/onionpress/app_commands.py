"""The app's remaining functions as `onionpress` subcommands (issue #382).

What the Mac menubar, the Linux tray and the WordPress Settings page offer
and the command line did not: `version`, `address --url/--copy`,
`check-reachability`, `logs --app/--launcher/--web`, `open
site|admin|settings|onion` and `onionname show|set`.
One implementation for both platforms; both launchers hand the subcommand
to onionpress.cli, which calls in here. None of these constructs
OnionPressCLI (its setup creates config and secrets and probes ports):
each takes the resolved paths and a Docker wrapper.

Secrets stay off argv: an auto-login token reaches the browser through
launcher_ops.login_target's file:// page, never a command line; the
clipboard gets the shareable URL, which carries no token.
"""

import collections
import datetime
import json
import os
import shutil
import subprocess
import sys
import time

from . import __version__
from . import config as _config
from . import key_manager, launcher_ops, onion_hostname
from .log_rotation import current_log_path

TOR_CONTAINER = "onionpress-tor"
WORDPRESS_CONTAINER = "onionpress-wordpress"
ONIONHEAVEN_CONTAINER = "onionheaven"

# The daemon's cache of the served address (the menubar's too).
ADDRESS_CACHE = "onion_address"
# daemon.ONIONNAME_RETRY_MARKER (a test keeps them equal): what the Mac
# daemon takes on its next tick.
ONIONNAME_RETRY_MARKER = ".onionname-retry"
# ONIONNAME_REGISTERED's third value: not registered, and the owner said
# not to ask again (`onionname skip`). Nothing retries a declined name.
ONIONNAME_DECLINED = "declined"
# Said when an onionname is recorded but not registered because
# OnionHeaven (or OnionHome) is off on this install.
ONIONNAME_KEPT_NOTE = ("OnionHome did not answer just now; the name stays recorded as "
                       "registered.")
ONIONNAME_OFF_NOTE = ("Not registered with OnionHome: onionnames are registered only while "
                      "OnionHeaven is on (REGISTER_WITH_ONIONHEAVEN), and it is off on "
                      "this install.")

# The daemon's web log capture skips the app's own probes the same way.
HEALTHCHECK_LOG_MARK = "OnionPress-HealthCheck"

LOG_KINDS = ("app", "launcher", "web")
OPEN_TARGETS = ("site", "admin", "settings", "onion", "get-tor-browser")

NO_ADDRESS_MSG = "No onion address available (is OnionPress running?)"


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------

def version_command(os_name, *, json_output=False, out=None):
    """`onionpress version [--json]`: the About box's number."""
    out = out or sys.stdout
    if json_output:
        print(json.dumps({"version": __version__, "platform": os_name}), file=out)
    else:
        print(f"OnionPress {__version__}", file=out)
    return 0


# ---------------------------------------------------------------------------
# the address
# ---------------------------------------------------------------------------

def served_address(docker, data_dir=""):
    """The onion address the tor container serves, else the daemon's
    cached one, else '' (never anything but a whole v3 address)."""
    try:
        addr = onion_hostname.read_served_address(docker)
    except Exception:
        addr = ""
    if addr:
        return addr
    if data_dir:
        try:
            with open(os.path.join(data_dir, ADDRESS_CACHE), encoding="utf-8") as f:
                addr = f.read().strip()
        except OSError:
            addr = ""
        if key_manager.is_valid_onion_address(addr):
            return addr
    return ""


def onionname_of(config_file):
    return _config.read_value(config_file, "ONIONNAME", "").strip()


def shareable_url(address, onionname=""):
    """The site's URL as the menu's Copy Onion Address gives it: with the
    /<onionname>/ subsite path, no login token."""
    return f"http://{address}/{onionname}/" if onionname else f"http://{address}/"


def clipboard_tools(os_name):
    if os_name == "macos":
        return [["pbcopy"]]
    return [["wl-copy"], ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"]]


def copy_to_clipboard(text, os_name):
    """Put *text* on the clipboard with the first tool found; returns the
    tool's name. RuntimeError when there is none or it fails."""
    for argv in clipboard_tools(os_name):
        if shutil.which(argv[0]):
            r = subprocess.run(argv, input=text.encode("utf-8"), capture_output=True,
                               timeout=15)
            if r.returncode != 0:
                raise RuntimeError(f"{argv[0]} failed: "
                                   f"{r.stderr.decode('utf-8', 'replace').strip()}")
            return argv[0]
    wanted = " or ".join(a[0] for a in clipboard_tools(os_name))
    raise RuntimeError(f"no clipboard tool found (install {wanted})")


def address_command(paths, docker, os_name, *, url=False, copy=False, out=None):
    """`onionpress address [--url] [--copy]`."""
    out = out or sys.stdout
    addr = served_address(docker, paths.data_dir)
    if not addr:
        print(NO_ADDRESS_MSG, file=sys.stderr)
        return 1
    text = shareable_url(addr, onionname_of(paths.config_file)) if (url or copy) else addr
    print(text, file=out)
    if copy:
        try:
            tool = copy_to_clipboard(text, os_name)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(f"Not copied: {e}", file=sys.stderr)
            return 1
        print(f"Copied to the clipboard ({tool}).", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# check-reachability: the Settings page's test
# ---------------------------------------------------------------------------

def reachability_test(docker, address, max_time=60):
    """Fetch http://<address>/ through the independent `onionheaven` Tor
    client (not the tor container that hosts the service, whose own
    circuits say nothing about what visitors see). The page's test and
    handle-action's check-reachability share this; the result dict is
    what reachability-result.json holds."""
    r = docker.run(
        ["exec", ONIONHEAVEN_CONTAINER, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
         "--max-time", str(max_time), "--socks5-hostname", "127.0.0.1:9050",
         f"http://{address}/"],
        timeout=max_time + 15, quiet=True)
    code = r.output.strip() if r.ok else ""
    code = code if code.isdigit() else "000"
    return {"reachable": 200 <= int(code) < 500, "http_code": code,
            "address": address, "tested_at": _now_iso()}


def check_reachability_command(paths, docker, *, json_output=False, out=None):
    """`onionpress check-reachability [--json]`: exit 0 reachable, 1 not,
    2 no address to test."""
    out = out or sys.stdout
    addr = served_address(docker, paths.data_dir)
    if not addr:
        result = {"reachable": False, "error": "No onion address found",
                  "tested_at": _now_iso()}
        rc = 2
    else:
        result = reachability_test(docker, addr)
        rc = 0 if result["reachable"] else 1
    if json_output:
        print(json.dumps(result), file=out)
    elif rc == 2:
        print(NO_ADDRESS_MSG, file=out)
    elif rc == 0:
        print(f"Reachable: http://{addr}/ answered HTTP {result['http_code']} through "
              f"the onionheaven Tor client.", file=out)
    else:
        print(f"Not reachable: http://{addr}/ gave HTTP {result['http_code']} through "
              f"the onionheaven Tor client (000: no answer).", file=out)
    return rc


# ---------------------------------------------------------------------------
# logs --app | --launcher | --web
# ---------------------------------------------------------------------------

def log_file_for(paths, kind, os_name):
    """The file a log kind is read from, or None (web usage without the
    daemon's capture: read from the container instead)."""
    logs_dir = os.path.join(paths.data_dir, "logs")
    if kind == "launcher":
        return paths.log_file
    if kind == "app":
        # The daemon's rotating log on both platforms (issue #407); the
        # flat onionpress.log (the launcher's) until the daemon has one.
        path = current_log_path(logs_dir, "onionpress")
        if path and os.path.exists(path):
            return path
        return paths.log_file
    if kind == "web":
        path = current_log_path(logs_dir, "wordpress-visitors")
        return path if path and os.path.exists(path) else None
    raise ValueError(f"unknown log kind: {kind}")


def tail_lines(path, lines):
    """The last *lines* of a text file (all of it for lines <= 0)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        if lines <= 0:
            return list(f)
        return list(collections.deque(f, maxlen=lines))


def _follow_file(path, lines):
    try:
        return subprocess.call(["tail", "-n", str(max(lines, 0)), "-F", path])
    except KeyboardInterrupt:
        return 0


def is_visitor_line(line):
    return HEALTHCHECK_LOG_MARK not in line


def _web_log_from_container(docker, lines, follow, out):
    """The WordPress container's access log, the app's own probes left
    out, as the daemon's wordpress-visitors capture has it."""
    if follow:
        try:
            proc = docker.popen(
                ["logs", "-f", "--tail", str(max(lines, 0)), WORDPRESS_CONTAINER],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"Could not read the web usage log: {e}", file=sys.stderr)
            return 1
        try:
            for line in proc.stdout:
                if is_visitor_line(line):
                    out.write(line)
                    out.flush()
        except KeyboardInterrupt:
            pass
        finally:
            proc.terminate()
        return 0
    args = ["logs", WORDPRESS_CONTAINER]
    if lines > 0:
        args[1:1] = ["--tail", str(lines)]
    r = docker.run(args, timeout=60, quiet=True)
    if not r.ok:
        print("No web usage log: the WordPress container is not running.", file=sys.stderr)
        return 1
    for line in (r.stdout + r.stderr).splitlines(keepends=True):
        if is_visitor_line(line):
            out.write(line)
    return 0


def _merged_log(paths, os_name, lines, follow, out, interval=1.0):
    """Every OnionPress log of this install as one (log_merge): the
    daemon's, the launcher's, the menubar's or tray's, the app entry
    script's, each line tagged with its source, in time order."""
    from .log_merge import MergedTail
    tail = MergedTail(paths.data_dir, os_name)
    text = tail.initial(lines)
    if not text and not follow:
        print(f"No logs yet ({paths.data_dir}).", file=sys.stderr)
        return 1
    out.write(text)
    if not follow:
        return 0
    try:
        while True:
            out.flush()
            time.sleep(interval)
            out.write(tail.poll())
    except KeyboardInterrupt:
        return 0


def logs_command(paths, docker, os_name, kind, *, lines=200, follow=False, out=None):
    """`onionpress logs --all|--app|--launcher|--web [-n N] [-f]`."""
    out = out or sys.stdout
    if kind == "all":
        return _merged_log(paths, os_name, lines, follow, out)
    path = log_file_for(paths, kind, os_name)
    if path is None:
        return _web_log_from_container(docker, lines, follow, out)
    if not os.path.exists(path):
        print(f"No {kind} log yet ({path}).", file=sys.stderr)
        return 1
    if follow:
        return _follow_file(path, lines)
    out.writelines(tail_lines(path, lines))
    return 0


# ---------------------------------------------------------------------------
# open site | admin | settings | onion | get-tor-browser
# ---------------------------------------------------------------------------

def wordpress_port(docker):
    """The published WordPress port: what the launcher exported, else the
    running stack's (config.resolve_port_offset, through *docker*)."""
    value = os.environ.get("ONIONPRESS_WP_PORT", "")
    if value.isdigit():
        return int(value)
    return _config.resolve_port_offset(docker).wp_port


def open_target(what, paths, docker):
    """(url, prefer_tor) for `open <what>`: the local site, wp-admin, the
    Settings page, or the onion address in a Tor-capable browser. The
    /<onionname>/ path takes the owner to their own subsite."""
    name = onionname_of(paths.config_file)
    if what == "onion":
        addr = served_address(docker, paths.data_dir)
        if not addr:
            raise RuntimeError(NO_ADDRESS_MSG)
        return shareable_url(addr, name), True
    base = f"http://localhost:{wordpress_port(docker)}"
    if what == "site":
        return (f"{base}/{name}/" if name else f"{base}/"), False
    if what == "admin":
        return f"{base}/wp-admin/", False
    if what == "settings":
        return f"{base}/wp-admin/admin.php?page=onionpress-settings", False
    raise ValueError(f"open: what is {what!r}; one of {', '.join(OPEN_TARGETS)}")


def open_command(what, paths, docker, *, json_output=False, out=None, extension_wait=0):
    """`onionpress open site|admin|settings|onion|get-tor-browser [--json]`,
    logged in as the owner: the browser gets launcher_ops.login_target's
    file:// page (the token never on a command line); the onion address
    goes to a Tor-capable browser through launcher_ops.open_onion, which
    makes every choice of browser for the menubar and the tray (issues
    #527, #546; *extension_wait* is its Mac extension wait);
    `get-tor-browser` opens Tor Browser's download page, the answer to
    `needs: tor-browser`. With --json the answer is one JSON object
    (open_onion's for `onion`)."""
    out = out or sys.stdout

    def say(message):
        print(message, file=sys.stderr if json_output else out, flush=True)

    url = ""
    try:
        if what == "get-tor-browser":
            url, prefer_tor = launcher_ops.TOR_BROWSER_DOWNLOAD_URL, None
        else:
            url, prefer_tor = open_target(what, paths, docker)
        if prefer_tor is None:
            # Nothing to log in to: the page itself, no token minted.
            launcher_ops.open_in_browser(url)
            answer = {"ok": True, "browser": "default"}
        elif prefer_tor:
            answer = launcher_ops.open_onion(url, docker=docker, data_dir=paths.data_dir,
                                             say=say, extension_wait=extension_wait)
        else:
            launcher_ops.open_in_browser(launcher_ops.login_target(url, docker=docker))
            answer = {"ok": True, "browser": "default"}
    except RuntimeError as e:
        answer = {"error": str(e)}
    if json_output:
        print(json.dumps({"url": url, **answer}), file=out)
    elif answer.get("error"):
        print(f"ERROR: {answer['error']}", file=sys.stderr)
    elif answer.get("paste_url"):
        print("Tor Browser is already running: paste this into a new tab (it logs you "
              f"in once, for two minutes):\n{answer['paste_url']}", file=out)
    elif answer.get("launching"):
        print("Tor Browser is starting already: open the site once it is up.", file=out)
    else:
        print(f"Opening {url}", file=out)
    return 1 if answer.get("error") else 0


# ---------------------------------------------------------------------------
# onionname show | set | skip | release
# ---------------------------------------------------------------------------

def onionname_record(config_file):
    name = onionname_of(config_file)
    address = _config.read_value(config_file, "ONIONNAME_ADDRESS", "").strip()
    state = _config.read_value(config_file, "ONIONNAME_REGISTERED", "").strip()
    registered = state == "yes"
    return {"name": name, "address": address, "registered": registered,
            "declined": bool(name) and state == ONIONNAME_DECLINED,
            "url": shareable_url(address, name) if name and address else ""}


def onionname_show(paths, *, json_output=False, out=None):
    """`onionpress onionname show [--json]`."""
    out = out or sys.stdout
    record = onionname_record(paths.config_file)
    if json_output:
        print(json.dumps(record), file=out)
        return 0
    if not record["name"]:
        print("No onionname is set (onionpress onionname set NAME).", file=out)
        return 0
    print(f"onionname: {record['name']}", file=out)
    print(f"address: {record['address'] or '(not recorded)'}", file=out)
    print("registered: " + ("yes" if record["registered"] else
                            "no (left unregistered: onionpress onionname set NAME --rename-site renames the site)"
                            if record["declined"] else "no"), file=out)
    if record["url"]:
        print(f"url: {record['url']}", file=out)
    return 0


def _save_onionname(paths, log, name, address, registered):
    for key, value in (("ONIONNAME", name), ("ONIONNAME_ADDRESS", address),
                       ("ONIONNAME_REGISTERED", "yes" if registered else "no")):
        why = _config.check_config_value(key, value)
        if why:
            raise ValueError(why)
    for key, value in (("ONIONNAME", name), ("ONIONNAME_ADDRESS", address),
                       ("ONIONNAME_REGISTERED", "yes" if registered else "no")):
        log(_config.set_config_value(paths.config_file, key, value).describe())


class OnionnameOutcome(collections.namedtuple(
        "OnionnameOutcome", "status name suggestions note error")):
    """What register_onionname did: status "registered" (OnionHome took
    it for the served address), "recorded" (kept unregistered: the site
    is not running, OnionHome did not answer, or *register* was False),
    "kept" (it was recorded as registered and stays so, OnionHome not
    answering now), "taken" (OnionHome has it for another address: nothing recorded),
    "invalid" (*error* says why: nothing recorded) or "unsaved" (the
    config could not be written: *error*)."""


def register_onionname(name, paths, docker, os_name, log, *, registrar=None,
                       register=True, save=True):
    """Check *name*, register it with OnionHome under the served address
    when there is one, and record it in the config (ONIONNAME,
    ONIONNAME_ADDRESS, ONIONNAME_REGISTERED) unless it is taken. One
    implementation for `onionname set` and the setup (issue #527). A name
    left unregistered is retried by the daemon (.onionname-retry on a Mac).
    *register* False records it unregistered without asking OnionHome.

    A name the config already records as registered is never turned back
    into an unregistered one because OnionHome did not answer this time
    ("kept"). *save* False writes nothing (the site's rename records the
    name itself, once WordPress has it): then the answer is "registered",
    "taken", "invalid" or "unregistered" (*error* says why)."""
    from . import setup_logic
    name = (name or "").strip()
    ok, reason = setup_logic.validate_onionname(name)
    if not ok:
        return OnionnameOutcome("invalid", name, [], "",
                                setup_logic.onionname_error_message(reason))

    from .onionnames_registrar import configured_onionhome
    onionhome = configured_onionhome(paths.config_file, log) if register else ""
    address = served_address(docker, paths.data_dir) if onionhome else ""
    result = None
    if address:
        if registrar is None:
            from .onionnames_registrar import Registrar
            registrar = Registrar(docker, log=log, onionhome_address=onionhome)
        try:
            result = registrar.register(name, address)
        except Exception as e:  # the registrar reports, never raises; belt and braces
            log(f"onionname: registering {name!r} failed: {e}")
            result = None

    if result is not None and result.status == "collision":
        log(f"onionname: {name!r} is taken; not recorded")
        return OnionnameOutcome("taken", name, list(result.suggestions or []), "", "")

    registered = result is not None and result.ok
    if not save:
        if registered:
            return OnionnameOutcome("registered", name, [], address, "")
        why = ("onionnames are off (OnionHeaven or OnionHome is off in the config)"
               if not onionhome else "the site is not running" if not address
               else "OnionHome did not answer")
        return OnionnameOutcome("unregistered", name, [], "", why)
    record = onionname_record(paths.config_file)
    if not registered and record["name"] == name and record["registered"]:
        log(f"onionname: {name!r} stays registered (not confirmed just now: "
            f"{result.status if result is not None else 'OnionHome was not asked'})")
        return OnionnameOutcome("kept", name, [], ONIONNAME_KEPT_NOTE, "")
    try:
        _save_onionname(paths, log, name, address if registered else "", registered)
    except (ValueError, OSError) as e:
        return OnionnameOutcome("unsaved", name, [], "", str(e))
    if registered:
        log(f"onionname: {name!r} registered for {address}")
        return OnionnameOutcome("registered", name, [], "", "")
    if register and not onionhome:
        # OnionHeaven off, or ONIONHOME_ADDRESS empty: no OnionHome, so no
        # retry either (onionnames_registrar.configured_onionhome).
        log(f"onionname: {name!r} recorded; not registered: OnionHeaven or OnionHome is off")
        return OnionnameOutcome("recorded", name, [], ONIONNAME_OFF_NOTE, "")
    if os_name == "macos":
        try:
            with open(os.path.join(paths.data_dir, ONIONNAME_RETRY_MARKER), "w") as f:
                f.write(str(datetime.datetime.now(datetime.timezone.utc).timestamp()))
        except OSError:
            pass
        note = ("Not registered yet: OnionPress registers it once the site is running "
                "(start OnionPress)." if not address else
                "Not registered yet (OnionHome did not answer): OnionPress keeps trying.")
    else:
        note = ("Not registered yet: run this command again while OnionPress is running."
                if not address else
                "Not registered yet (OnionHome did not answer): run this command again later.")
    if result is not None:
        log(f"onionname: {name!r} recorded, registration deferred ({result.status})")
    elif not register:
        log(f"onionname: {name!r} recorded, registration left for later")
    else:
        log(f"onionname: {name!r} recorded, OnionPress not running")
    return OnionnameOutcome("recorded", name, [], note, "")


def onionname_skip(paths, log, *, json_output=False, out=None):
    """`onionpress onionname skip [--json]`: the answer "don't register a
    name" to a taken onionname. The recorded name stays (it is the
    owner's WordPress login) with ONIONNAME_REGISTERED=declined, which
    the daemon's retry leaves alone, so no start asks again. A registered
    name is left as it is; `onionname set NAME --rename-site` renames
    the site to a free name later."""
    out = out or sys.stdout
    record = onionname_record(paths.config_file)
    if record["name"] and not record["registered"] and not record["declined"]:
        try:
            log(_config.set_config_value(paths.config_file, "ONIONNAME_REGISTERED",
                                         ONIONNAME_DECLINED).describe())
        except (ValueError, OSError) as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        log(f"onionname: {record['name']!r} left unregistered; not asked again")
        record = onionname_record(paths.config_file)
    if json_output:
        print(json.dumps({"ok": True, **record}), file=out)
    elif not record["name"]:
        print("No onionname is set (onionpress onionname set NAME).", file=out)
    elif record["registered"]:
        print(f"'{record['name']}' is registered: nothing to skip.", file=out)
    else:
        print(f"'{record['name']}' stays unregistered and OnionPress will not ask again. "
              "The site can be renamed to a free name any time: "
              "onionpress onionname set NAME --rename-site", file=out)
    return 0


RELEASE_REASONS = {
    "not_found": "OnionHome has no such name",
    "forbidden": "OnionHome refused: the name belongs to another address",
    "invalid": "OnionHome refused the request",
    "unreachable": "OnionHome did not answer; try again later",
}


def onionname_release(name, paths, docker, log, *, json_output=False, out=None,
                      registrar=None):
    """`onionpress onionname release NAME [--json]`: give a name this
    address holds at OnionHome back (the registrar's signed release), for
    a name left behind by a change of name. The name the config records
    is the site's own and is refused. The config is not written. A release takes a name back, so it
    goes to the config's OnionHome whether or not OnionHeaven is on (only
    a registration needs it on). Exit 0 released, 1 not, 2 a name that
    cannot be released."""
    from . import setup_logic
    from .onionnames_registrar import (
        DEFAULT_ONIONHOME_ADDRESS, ONIONHOME_ADDRESS_KEY, Registrar)
    out = out or sys.stdout
    name = (name or "").strip()

    def answer(rc, error="", **fields):
        if json_output:
            print(json.dumps({"ok": rc == 0, "name": name, **fields,
                              **({"error": error} if error else {})}), file=out)
        elif error:
            print(f"ERROR: {error}", file=sys.stderr)
        else:
            print(f"Released '{name}'.", file=out)
        return rc

    ok, reason = setup_logic.validate_onionname(name)
    if not ok:
        return answer(2, setup_logic.onionname_error_message(reason))
    if name == onionname_of(paths.config_file):
        return answer(2, f"'{name}' is this site's onionname: it is not released.")
    onionhome = _config.read_value(paths.config_file, ONIONHOME_ADDRESS_KEY,
                                   DEFAULT_ONIONHOME_ADDRESS).strip()
    if not key_manager.is_valid_onion_address(onionhome):
        return answer(1, "No OnionHome to ask: ONIONHOME_ADDRESS in the config is empty "
                         "or not an onion address.")
    address = served_address(docker, paths.data_dir)
    if not address:
        return answer(1, NO_ADDRESS_MSG)
    if registrar is None:
        registrar = Registrar(docker, log=log, onionhome_address=onionhome)
    try:
        result = registrar.release(name, address)
    except Exception as e:  # the registrar reports, never raises; belt and braces
        log(f"onionname: releasing {name!r} failed: {e}")
        return answer(1, "The release could not be sent (see the OnionPress log).")
    if result.ok:
        log(f"onionname: {name!r} released (was registered for {address})")
        return answer(0, address=address)
    log(f"onionname: {name!r} not released: {result.status} ({result.reason})")
    return answer(1, f"'{name}' was not released: "
                     f"{RELEASE_REASONS.get(result.status, 'OnionHome answered with an error')}.")


def onionname_fixed_message(site_name, registered):
    """Why `onionname set OTHER` is refused on a site that is set up."""
    fixed = (f"The onionname is fixed once the site is set up: '{site_name}' is also the "
             f"site's path (/{site_name}/) and its WordPress login.")
    if registered:
        return fixed + f" '{site_name}' is registered and stays this site's name."
    return (fixed + f" '{site_name}' is not registered, so the whole site can still be "
            "renamed to a name that is free: onionpress onionname set NAME --rename-site")


def onionname_set(name, paths, docker, os_name, log, *, json_output=False, out=None,
                  registrar=None, rename_site=False):
    """`onionpress onionname set NAME [--rename-site] [--json]`.

    Until the site is set up the name is free to choose: NAME is checked,
    registered and recorded (register_onionname), a taken one refused
    with its suggestions (exit 2).

    Once WordPress is installed (.setup_complete) the onionname is fixed:
    it is the site's path and the owner's login as well as the name
    OnionHome points at the address. The site's name is the one WordPress
    has (the owner's login; the config's when WordPress does not answer).
      - NAME is the site's name: registered (the daemon's retry) and
        recorded, which also puts right a config that says another name.
      - Another NAME: refused (exit 2), unless the site's name is not
        registered and *rename_site* asks for the rename of everything:
        the rename is checked, NAME registered (it must register: taken,
        or no answer, changes nothing), then the login and the site's path
        renamed (setup_logic.rename_site) and the name recorded. A rename
        that fails after the registration gives NAME back and is exit 1."""
    from . import setup_logic
    out = out or sys.stdout
    old_name = onionname_of(paths.config_file)
    from . import static_site
    wanted = (name or "").strip()

    def refuse(rc, error, **fields):
        if json_output:
            print(json.dumps({"ok": False, "error": error, "name": old_name, **fields}),
                  file=out)
        else:
            print(f"ERROR: {error}", file=sys.stderr)
        return rc

    set_up = os.path.exists(os.path.join(paths.data_dir, setup_logic.SETUP_COMPLETE_MARKER))
    valid = setup_logic.validate_onionname(wanted)[0]
    owner = site_name = ""
    renaming = False
    if set_up and valid:
        owner = setup_logic.site_owner_login(old_name, docker=docker, log=log)
        site_name = owner or old_name
        record = onionname_record(paths.config_file)
        registered = record["registered"] and record["name"] == site_name
        if site_name and wanted != site_name:
            if not rename_site or registered:
                log(f"onionname: {wanted!r} refused: the site's name is {site_name!r}, fixed "
                    "since its setup")
                return refuse(2, onionname_fixed_message(site_name, registered),
                              name=site_name, fixed=True)
            if not owner:
                return refuse(1, "Nothing was changed: WordPress is not answering, and the "
                                 "rename needs it. Start OnionPress and try again.")
            if old_name and old_name != owner:
                return refuse(1, f"Nothing was changed: the config records '{old_name}', but "
                                 f"the site WordPress has is '{owner}'. Put that right first: "
                                 f"onionpress onionname set {owner}")
            renaming = True

    if static_site.hidden_by_site(wanted, paths.data_dir):
        # The published static site answers /NAME/: the name's WordPress
        # site would be hidden behind it. Refused before anything is asked.
        outcome = OnionnameOutcome(
            "invalid", wanted, [], "",
            f"The static site published at the root has a /{wanted}/ "
            "of its own, which would hide this name's site. Pick another name, "
            "or publish the static site without that folder.")
    elif renaming:
        check = setup_logic.check_site_rename(owner, wanted, docker=docker, log=log)
        if not check.ok:
            log(f"onionname: {wanted!r} not registered: the site's rename would fail: "
                f"{check.error}")
            return refuse(1, f"Nothing was changed: the site cannot be renamed to "
                             f"'{wanted}' ({check.error}). It is still '{owner}'.",
                          site_renamed=False)
        if registrar is None:
            from .onionnames_registrar import Registrar, configured_onionhome
            onionhome = configured_onionhome(paths.config_file, log)
            if onionhome:
                registrar = Registrar(docker, log=log, onionhome_address=onionhome)
        outcome = register_onionname(wanted, paths, docker, os_name, log, registrar=registrar,
                                     save=False)
        if outcome.status == "unregistered":
            log(f"onionname: the site is not renamed to {wanted!r}: {outcome.error}")
            return refuse(1, f"Nothing was changed: '{wanted}' could not be registered "
                             f"({outcome.error}), and a site is only renamed to a name "
                             "that is registered.", site_renamed=False)
    else:
        outcome = register_onionname(name, paths, docker, os_name, log, registrar=registrar)
    if outcome.status == "unsaved":
        print(f"ERROR: {outcome.error}", file=sys.stderr)
        return 2
    if outcome.status == "invalid":
        if json_output:
            print(json.dumps({"error": outcome.error, "name": outcome.name}), file=out)
        else:
            print(f"ERROR: {outcome.error}", file=out)
        return 2
    if outcome.status == "taken":
        if json_output:
            print(json.dumps({"error": "taken", "name": outcome.name,
                              "suggestions": outcome.suggestions}), file=out)
        else:
            print(f"The onionname '{outcome.name}' is already taken.", file=out)
            if outcome.suggestions:
                print("Suggestions: " + ", ".join(outcome.suggestions), file=out)
        return 2

    if renaming:
        # Registered, nothing recorded yet (save=False; the note is the
        # address it was registered for).
        address = outcome.note
        result = setup_logic.rename_site(owner, wanted, docker=docker, log=log,
                                         onion_addr=address)
        saved = ""
        if result.ok:
            try:
                _save_onionname(paths, log, wanted, address, True)
                log(f"onionname: {wanted!r} registered for {address}")
            except (ValueError, OSError) as e:
                saved = str(e)
        if not result.ok:
            # WordPress still has the old name: the new one goes back.
            released = False
            try:
                released = registrar is not None and registrar.release(wanted, address).ok
            except Exception as e:
                log(f"onionname: releasing {wanted!r} failed: {e}")
            log(f"onionname: {wanted!r} " + ("released again" if released else
                "could not be released (onionpress onionname release does it)"))
            return refuse(1, f"The site was not renamed: {result.error}. It is still "
                             f"'{owner}'." + ("" if released else
                             f" '{wanted}' stays registered for this address: "
                             f"onionpress onionname release {wanted} gives it back."),
                          site_renamed=False)
        if saved:
            return refuse(2, f"The site is now '{wanted}', but the config could not be "
                             f"written: {saved}", name=wanted, site_renamed=True)

    record = onionname_record(paths.config_file)
    if json_output:
        answer = {"ok": True, **record, "note": outcome.note if not renaming else ""}
        if renaming:
            answer["site_renamed"] = True
            answer["site_name_was"] = owner
        print(json.dumps(answer), file=out)
    else:
        if outcome.status == "registered":
            print(f"Registered '{outcome.name}': {record['url']}", file=out)
        elif outcome.status == "kept":
            print(f"'{outcome.name}' is registered. {outcome.note}", file=out)
        else:
            print(f"Recorded '{outcome.name}'. {outcome.note}", file=out)
        if renaming:
            print(f"The site moved from /{owner}/ to /{outcome.name}/ and the WordPress "
                  f"login '{owner}' is now '{outcome.name}'.", file=out)
    return 0
