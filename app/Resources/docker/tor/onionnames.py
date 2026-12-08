"""
OnionPress onionname registry — DNS for the onion web.

Runs on OnionHome only. Maps human-readable onionnames (e.g. "brewsterkahle")
to .onion addresses (e.g. "op2ijk...onion"). Case-insensitive uniqueness with
display case preserved.

Design notes:
- Atomic register — no reservation on /suggest or /check.
- Names are sticky once their site has gone live; no liveness-based
  recycling and no name is ever handed to another address. A name whose
  site never went live (the hub never knew its address and the site never
  served it) expires after a grace period and stays as a tombstone, held
  for its own address only: see "Names That Never Went Live" below.
  Explicit /release frees a name.
- Reserved names come from two layers: a hardcoded set (this module) and a
  dynamic table populated from the onionpress.org WordPress page slugs.
- Schema designed so a /lookup can serve on every request without touching the
  network or WordPress.

Callers should open the DB via db_connect() and treat it as a short-lived
connection (no long-running transactions).
"""

import json
import os
import random
import re
import secrets
import sqlite3
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------

# The registry DB lives on a named Docker volume of its own,
# onionpress-onionnames-data, mounted at /var/lib/onionnames in the tor
# container and nowhere else, so it survives container recreates (image
# updates, `docker compose down/up`, VM resizes) and nothing but this
# container can change which address a name points at. WordPress looks
# names up through /api/name/lookup. Never put it back under
# /var/lib/onionpress: that is onionpress-persistent-data, which the
# wordpress container mounts read-write. It lived in onionhome/ there until
# the tor image's entrypoint moved it (onionhome-registry-migrate.py;
# docs/DOCKER-SOCKET.md, "The OnionHome name registry").
#
# Analytics stay at /var/lib/onionhome/analytics/ via the existing host
# bind-mount. Do NOT move that.
DATA_DIR = "/var/lib/onionnames"
DB_PATH = os.path.join(DATA_DIR, "onionnames.db")

# Written into DATA_DIR by that move once the registry is in place on the
# volume (moved, or there was none to move, or the volume held one already).
# Without it DATA_DIR is not the volume (a compose file older than the
# image) or a registry still waits at the old location, and one opened here
# would start empty: every name free to claim again, by anyone.
# registry_in_place() says whether the name endpoints may serve.
VOLUME_MARKER = os.path.join(DATA_DIR, ".migrated-from-persistent-data")

MIN_NAME_LEN = 5
MAX_NAME_LEN = 40

# WordPress container hostname on the Docker network — used to refresh the
# dynamic reservations table from /wp-json. Short timeout: if WP is not up
# we skip this refresh and try again on the next tick.
WP_API_URL = "http://wordpress:80/wp-json/wp/v2/pages"
WP_API_TIMEOUT = 5

# How often to refresh dynamic reservations (seconds).
DYNAMIC_REFRESH_INTERVAL = 3600

# Canonical charset: a-z A-Z 0-9 . _ -
_NAME_ALLOWED_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$")
_ALL_NUMERIC_RE = re.compile(r"^[0-9]+$")
_ONION_RE = re.compile(r"^[a-z2-7]{56}\.onion$")


# Hardcoded reserved names. Lowercased. Matching is case-insensitive.
# Keep this list narrow — anything we genuinely need to reserve. Add marketing
# site paths via the dynamic reservations table instead, so the list can grow
# without code changes.
HARDCODED_RESERVED = frozenset([
    # WordPress internals
    "wp-admin", "wp-content", "wp-login", "wp-config", "wp-includes",
    "wp-json", "wp-cron", "wp-signup", "wp-activate", "wp-trackback",
    "wp-mail", "wp-comments-post", "feed", "xmlrpc", "xmlrpc.php",
    # OnionPress paths
    "follow", "onionpress-status", "onionpress-settings",
    # Brand / network
    "onionpress", "onionhome", "onionheaven", "onioncellar",
    "tor", "torproject", "archive", "archiveorg",
    # Common handles that would be confusing
    "admin", "administrator", "root", "system", "staff", "moderator",
    "test", "null", "undefined", "anonymous", "user", "users",
    "api", "apis", "www", "mail", "ftp", "ssh", "help", "support",
    "about", "contact", "home", "index", "static", "assets",
    "public", "private", "security", "abuse", "legal", "terms",
    "privacy", "dmca", "login", "logout", "signin", "signup",
    "register", "settings", "account", "profile", "search",
])

# Brand names that are reserved for everyone EXCEPT the specific .onion
# address they're meant to belong to. The canonical owner can register
# their brand name; every other caller hits the usual "reserved" rejection.
# Keyed by lowercased name → the single .onion address allowed to claim it.
BRAND_NAMES = {
    "onionhome":   "op2homeiwjb4fdqnfkj5kbokvcee45zpk2pwgvpz5rrkanp5qqwxzbyd.onion",
    "onionheaven": "oheavenfhbohpdjijmxo3xgvvuo6eleyhhorbompoycle6x5eajlp7qd.onion",
}


# ---------------------------------------------------------------------------
# Logging — mirrors the style used by onionheaven_common.log()
# ---------------------------------------------------------------------------

def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"[{ts}] onionnames: {msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# DB schema / connection
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS onionnames (
    name_lower    TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    onionaddress  TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    last_seen_at  TEXT,
    live_at       TEXT,
    unseen_since  TEXT,
    checked_at    TEXT,
    expired_at    TEXT
);
CREATE INDEX IF NOT EXISTS onionnames_by_address
    ON onionnames (onionaddress);

CREATE TABLE IF NOT EXISTS dynamic_reservations (
    name_lower   TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    refreshed_at TEXT NOT NULL
);
"""


def db_connect(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# The name lifecycle's columns (see "Names That Never Went Live"), added to
# a registry made before them. All NULL for an existing row: not known to
# have gone live, never checked, not expired.
LIFECYCLE_COLUMNS = ("live_at", "unseen_since", "checked_at", "expired_at")


def db_init(conn):
    conn.executescript(SCHEMA)
    have = {row[1] for row in conn.execute("PRAGMA table_info(onionnames)")}
    for column in LIFECYCLE_COLUMNS:
        if column not in have:
            try:
                conn.execute(f"ALTER TABLE onionnames ADD COLUMN {column} TEXT")
            except sqlite3.OperationalError as e:
                # Another request's db_init added it first.
                if "duplicate column" not in str(e):
                    raise
    conn.commit()


def registry_in_place(marker=VOLUME_MARKER):
    """True once the registry's volume is in place (see VOLUME_MARKER)."""
    return os.path.exists(marker)


def _utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_name(name):
    """Validate a candidate onionname. Returns (ok, reason).

    reason is None on success; otherwise a short machine-readable string
    ('too_short', 'too_long', 'invalid_chars', 'all_numeric').
    """
    if not isinstance(name, str) or not name:
        return False, "empty"
    if len(name) < MIN_NAME_LEN:
        return False, "too_short"
    if len(name) > MAX_NAME_LEN:
        return False, "too_long"
    if not _NAME_ALLOWED_RE.fullmatch(name):
        return False, "invalid_chars"
    if _ALL_NUMERIC_RE.fullmatch(name):
        return False, "all_numeric"
    return True, None


def is_hardcoded_reserved(name):
    return name.lower() in HARDCODED_RESERVED


def is_dynamic_reserved(conn, name):
    row = conn.execute(
        "SELECT 1 FROM dynamic_reservations WHERE name_lower = ?",
        (name.lower(),)
    ).fetchone()
    return row is not None


def is_reserved(conn, name):
    return is_hardcoded_reserved(name) or is_dynamic_reserved(conn, name)


# ---------------------------------------------------------------------------
# Core operations
# ---------------------------------------------------------------------------

def check_name(conn, name):
    """Return a dict describing availability for `name`.

    Keys:
      available: bool
      reason:    one of 'invalid_chars', 'too_short', 'too_long',
                 'all_numeric', 'reserved', 'taken', or None.
    """
    ok, reason = validate_name(name)
    if not ok:
        return {"available": False, "reason": reason}
    if is_reserved(conn, name):
        return {"available": False, "reason": "reserved"}
    row = conn.execute(
        "SELECT name FROM onionnames WHERE name_lower = ?",
        (name.lower(),)
    ).fetchone()
    if row is not None:
        return {"available": False, "reason": "taken"}
    return {"available": True, "reason": None}


def lookup_name(conn, name):
    """Look up an onionname. Case-insensitive. Returns a dict, or None for
    a name nobody holds or one that expired (check_name still calls an
    expired name taken)."""
    if not isinstance(name, str) or not name:
        return None
    row = conn.execute(
        "SELECT name, onionaddress, registered_at, last_seen_at "
        "FROM onionnames WHERE name_lower = ? AND expired_at IS NULL",
        (name.lower(),)
    ).fetchone()
    if row is None:
        # Unknown, or expired: a tombstone points nowhere, and stays taken.
        return None
    return {
        "onionname": row["name"],
        "onionaddress": row["onionaddress"],
        "url": f"http://{row['onionaddress']}/{row['name']}",
        "registered_at": row["registered_at"],
        "last_seen_at": row["last_seen_at"],
    }


# Names one address may hold (issue #391): registration is free and
# self-signed, so without a cap one key could take every name there is.
# Expired names (tombstones) count: they are still the address's.
MAX_NAMES_PER_ADDRESS = int(os.environ.get("ONIONHOME_MAX_NAMES_PER_ADDRESS", "10"))


def register_name(conn, name, onionaddress):
    """Atomic register. Returns (ok, error_reason, alternatives).

    On success: (True, None, None) — the row was inserted.
    On failure: (False, reason, alternatives) where `reason` is one of
        'invalid_chars', 'too_short', 'too_long', 'all_numeric',
        'reserved', 'taken', 'invalid_address', 'too_many' (the address
        holds MAX_NAMES_PER_ADDRESS names already)
    and `alternatives` is a list of 3 candidate names (only for 'taken'/
    'reserved').

    An expired name is taken for every other address; its own address gets
    it back (True, None, None) with a fresh grace period.
    """
    if not _ONION_RE.fullmatch(onionaddress or ""):
        return False, "invalid_address", None

    ok, reason = validate_name(name)
    if not ok:
        return False, reason, None

    if _revive_expired(conn, name, onionaddress):
        return True, None, None

    if is_reserved(conn, name):
        # Brand exception: onionhome / onionheaven are reserved against
        # everyone EXCEPT their canonical .onion address. Any other
        # instance trying to claim these still hits "reserved" here.
        canonical = BRAND_NAMES.get(name.lower())
        if canonical is None or canonical != onionaddress:
            return False, "reserved", generate_alternatives(conn, name)

    held = conn.execute(
        "SELECT COUNT(*) FROM onionnames WHERE onionaddress = ?", (onionaddress,)
    ).fetchone()[0]
    if held >= MAX_NAMES_PER_ADDRESS:
        return False, "too_many", None

    name_lower = name.lower()
    try:
        conn.execute(
            "INSERT INTO onionnames "
            "(name_lower, name, onionaddress, registered_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (name_lower, name, onionaddress, _utcnow(), _utcnow())
        )
        conn.commit()
        return True, None, None
    except sqlite3.IntegrityError:
        return False, "taken", generate_alternatives(conn, name)


def release_name(conn, name, onionaddress):
    """Release `name` iff it's currently held by `onionaddress`.

    Returns (ok, reason). reason is None on success, else 'not_found' or
    'not_owner'.
    """
    row = conn.execute(
        "SELECT onionaddress FROM onionnames WHERE name_lower = ?",
        (name.lower(),)
    ).fetchone()
    if row is None:
        return False, "not_found"
    if row["onionaddress"] != onionaddress:
        return False, "not_owner"
    conn.execute(
        "DELETE FROM onionnames WHERE name_lower = ?",
        (name.lower(),)
    )
    conn.commit()
    return True, None


def _revive_expired(conn, name, onionaddress):
    """Give an expired name back to the address it expired from. True if
    it did. Its grace period starts again (last_seen_at), its run of "not
    live" checks is forgotten."""
    cur = conn.execute(
        "UPDATE onionnames SET expired_at = NULL, unseen_since = NULL, "
        "checked_at = NULL, last_seen_at = ? "
        "WHERE name_lower = ? AND onionaddress = ? AND expired_at IS NOT NULL",
        (_utcnow(), name.lower(), onionaddress)
    )
    conn.commit()
    if cur.rowcount:
        log(f"expired name {name.lower()} taken back by its own address")
        return True
    return False


def touch_last_seen(conn, onionaddress):
    """The address asked again for a name it holds (an idempotent register,
    such as the name-sync plugin's daily pass from an installed WordPress):
    its names' grace periods start again and their runs of "not live"
    checks end."""
    conn.execute(
        "UPDATE onionnames SET last_seen_at = ?, unseen_since = NULL "
        "WHERE onionaddress = ? AND expired_at IS NULL",
        (_utcnow(), onionaddress)
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Names That Never Went Live
# ---------------------------------------------------------------------------
#
# Setup registers a name before WordPress is installed, so some names point
# at sites that never came to be. Such a name expires; every other name is
# kept for good:
#
# - Went live (live_at): the OnionHeaven hub knows the address (any row,
#   online, taken over or unregistered: nothing registers with the hub
#   before WordPress is installed), or the site itself served the name's
#   page (http://<address>/<name>/ answered 2xx, which needs an installed
#   WordPress). Once seen, a name never expires, whatever happens later.
# - Never went live: past NAME_GRACE_DAYS since the owner last asked for
#   it (last_seen_at: registration, or an idempotent register again), and
#   every check for NAME_CONFIRM_DAYS has been a definite "no" (the hub
#   answered 404 and the site served nothing). A hub that cannot be asked
#   is never a "no" (unseen_since stays as it was).
# - Expired (expired_at) is a tombstone: lookups find nothing, check_name
#   and every other address still get "taken", the address keeps counting
#   it against MAX_NAMES_PER_ADDRESS, and only its own address can take it
#   back (register_name) or free it (release_name). No name is ever handed
#   from one address to another except through an explicit release.
# - The brands' own names (BRAND_NAMES on their canonical addresses) are
#   never checked.
#
# ONIONHOME_EXPIRE_UNUSED_NAMES=no keeps the checks but expires nothing
# (log only: "would expire").

NAME_GRACE_DAYS = 90
NAME_CONFIRM_DAYS = 14
NAME_RECHECK_SECONDS = 24 * 3600
EXPIRY_PASS_INTERVAL = 3600
EXPIRY_FIRST_PASS_DELAY = 600          # let Tor bootstrap after a start
EXPIRY_MAX_CHECKS_PER_PASS = 20
EXPIRY_CHECK_TIMEOUT = 60

# The OnionHeaven hub, asked GET /status/<address> on its API port.
HUB_ADDRESS = BRAND_NAMES["onionheaven"]
HUB_API_PORT = 8083

WENT_LIVE = "live"
NOT_LIVE = "not-live"
UNKNOWN = "unknown"

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def expiry_enforced():
    """False only for an exact ONIONHOME_EXPIRE_UNUSED_NAMES=no."""
    return os.environ.get("ONIONHOME_EXPIRE_UNUSED_NAMES", "").strip().lower() != "no"


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime(_TIME_FORMAT)


def _is_brand_owner(name_lower, onionaddress):
    return BRAND_NAMES.get(name_lower) == onionaddress


def _tor_get_status(url, timeout=EXPIRY_CHECK_TIMEOUT, runner=None):
    """HTTP status of a GET through Tor's SOCKS port, or None when there
    was no answer. `runner(args, timeout) -> (rc, stdout)` as in
    forward_via_tor."""
    args = [
        "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
        "--max-time", str(timeout),
        "--socks5-hostname", "127.0.0.1:9050",
        url,
    ]
    if runner is None:
        def runner(a, to):
            try:
                r = subprocess.run(a, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=to)
                return r.returncode, r.stdout or ""
            except (OSError, subprocess.TimeoutExpired):
                return -1, ""
    rc, out = runner(args, timeout + 5)
    out = (out or "").strip()
    if rc != 0 or not out.isdigit() or out == "000":
        return None
    return int(out)


def hub_knows_address(onionaddress, runner=None):
    """True if the hub has a row for the address, False if it said it has
    none (404), None if it could not be asked or gave another answer."""
    status = _tor_get_status(
        f"http://{HUB_ADDRESS}:{HUB_API_PORT}/status/{onionaddress}", runner=runner)
    if status == 200:
        return True
    if status == 404:
        return False
    return None


def site_serves_name(onionaddress, name, runner=None):
    """True if the site answered its name's page with a 2xx: an installed
    WordPress (one still being set up redirects to its installer)."""
    status = _tor_get_status(f"http://{onionaddress}/{name}/", runner=runner)
    return status is not None and 200 <= status < 300


def check_went_live(name, onionaddress, runner=None):
    """WENT_LIVE, NOT_LIVE (the hub said no and the site served nothing) or
    UNKNOWN (the hub could not say, and the site served nothing)."""
    hub = hub_knows_address(onionaddress, runner=runner)
    if hub is True:
        return WENT_LIVE
    if site_serves_name(onionaddress, name, runner=runner):
        return WENT_LIVE
    return NOT_LIVE if hub is False else UNKNOWN


def expiry_candidates(conn, now, limit=EXPIRY_MAX_CHECKS_PER_PASS):
    """Names to check now: not known to have gone live, not expired, old
    enough that their confirmation window has begun, and not checked within
    NAME_RECHECK_SECONDS. Least recently checked first."""
    window_opens = _iso(now - timedelta(days=NAME_GRACE_DAYS - NAME_CONFIRM_DAYS))
    recheck = _iso(now - timedelta(seconds=NAME_RECHECK_SECONDS))
    rows = conn.execute(
        "SELECT name_lower, name, onionaddress FROM onionnames "
        "WHERE live_at IS NULL AND expired_at IS NULL "
        "AND COALESCE(last_seen_at, registered_at) <= ? "
        "AND (checked_at IS NULL OR checked_at <= ?) "
        "ORDER BY checked_at IS NOT NULL, checked_at, registered_at",
        (window_opens, recheck)
    ).fetchall()
    out = []
    for row in rows:
        if _is_brand_owner(row["name_lower"], row["onionaddress"]):
            continue
        out.append((row["name_lower"], row["name"], row["onionaddress"]))
        if len(out) >= limit:
            break
    return out


def record_check(conn, name_lower, onionaddress, result, now, enforce=None):
    """Apply one check's result. Returns what happened: 'live', 'expired',
    'would-expire', 'pending', 'unknown', or 'gone' (the row changed
    meanwhile: released, taken back, seen live)."""
    if enforce is None:
        enforce = expiry_enforced()
    stamp = _iso(now)
    row = conn.execute(
        "SELECT COALESCE(last_seen_at, registered_at) AS since, unseen_since "
        "FROM onionnames WHERE name_lower = ? AND onionaddress = ? "
        "AND live_at IS NULL AND expired_at IS NULL",
        (name_lower, onionaddress)
    ).fetchone()
    if row is None:
        return "gone"
    where = (" WHERE name_lower = ? AND onionaddress = ? "
             "AND live_at IS NULL AND expired_at IS NULL")
    key = (name_lower, onionaddress)

    if result == WENT_LIVE:
        conn.execute("UPDATE onionnames SET live_at = ?, unseen_since = NULL, "
                     "checked_at = ?" + where, (stamp, stamp) + key)
        conn.commit()
        log(f"name {name_lower}: its site went live; kept for good")
        return "live"

    if result != NOT_LIVE:
        conn.execute("UPDATE onionnames SET checked_at = ?" + where, (stamp,) + key)
        conn.commit()
        return "unknown"

    unseen = row["unseen_since"] or stamp
    due = (row["since"] <= _iso(now - timedelta(days=NAME_GRACE_DAYS))
           and unseen <= _iso(now - timedelta(days=NAME_CONFIRM_DAYS)))
    if due and enforce:
        # Not if the owner asked for it again since it was read.
        cur = conn.execute(
            "UPDATE onionnames SET expired_at = ?, unseen_since = ?, checked_at = ?"
            + where + " AND COALESCE(last_seen_at, registered_at) = ?",
            (stamp, unseen, stamp) + key + (row["since"],))
        conn.commit()
        if not cur.rowcount:
            return "gone"
        log(f"name {name_lower}: expired (its site never went live; "
            f"not live since {unseen}); kept as a tombstone for {onionaddress}")
        return "expired"
    conn.execute("UPDATE onionnames SET unseen_since = ?, checked_at = ?" + where,
                 (unseen, stamp) + key)
    conn.commit()
    if due:
        log(f"name {name_lower}: would expire (ONIONHOME_EXPIRE_UNUSED_NAMES=no)")
        return "would-expire"
    return "pending"


def run_expiry_pass(db_path=DB_PATH, now=None, checker=check_went_live,
                    enforce=None, limit=EXPIRY_MAX_CHECKS_PER_PASS):
    """Check the due names once. The network checks run with no database
    connection open. Returns {outcome: count}."""
    if now is None:
        now = datetime.now(timezone.utc)
    conn = db_connect(db_path)
    try:
        db_init(conn)
        due = expiry_candidates(conn, now, limit=limit)
    finally:
        conn.close()
    counts = {}
    for name_lower, name, onionaddress in due:
        try:
            result = checker(name, onionaddress)
        except Exception as e:
            log(f"name {name_lower}: check failed: {e}")
            result = UNKNOWN
        conn = db_connect(db_path)
        try:
            outcome = record_check(conn, name_lower, onionaddress, result,
                                   now, enforce=enforce)
        finally:
            conn.close()
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def start_expiry_thread(db_path=DB_PATH, interval=EXPIRY_PASS_INTERVAL,
                        first_delay=EXPIRY_FIRST_PASS_DELAY):
    """Run run_expiry_pass every `interval` seconds in a daemon thread."""
    def loop():
        time.sleep(first_delay)
        while True:
            try:
                counts = run_expiry_pass(db_path)
                if counts:
                    summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                    log(f"name expiry pass: {summary}")
            except Exception as e:
                log(f"name expiry thread error: {e}")
            time.sleep(interval)

    t = threading.Thread(target=loop, name="onionnames-expiry", daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------

_WORDLIST_CACHE = {}
_WORDLIST_LOCK = threading.Lock()


def _load_wordlist(lang):
    """Import wordlists.<lang>; falls back to English."""
    with _WORDLIST_LOCK:
        if lang in _WORDLIST_CACHE:
            return _WORDLIST_CACHE[lang]
    try:
        from wordlists import SUPPORTED_LANGUAGES, get_wordlist
    except ImportError as e:
        log(f"wordlists package unavailable: {e}")
        return None, None
    try:
        adjectives, nouns = get_wordlist(lang)
    except Exception as e:
        log(f"failed to load wordlist for {lang!r}: {e}")
        return None, None
    with _WORDLIST_LOCK:
        _WORDLIST_CACHE[lang] = (adjectives, nouns)
    return adjectives, nouns


def suggest_name(conn, lang="en", max_attempts=20):
    """Return a random adjective-noun onionname that's currently available.

    Returns None if the language's wordlist is unavailable or every attempt
    hit a collision (shouldn't happen with millions of combinations, but
    bounded anyway).
    """
    adjectives, nouns = _load_wordlist(lang)
    if not adjectives or not nouns:
        return None
    rnd = random.SystemRandom()
    for _ in range(max_attempts):
        candidate = f"{rnd.choice(adjectives)}-{rnd.choice(nouns)}"
        # Suggestions must also pass validation (word lists curated but
        # defensive check in case of length overflow from long combos).
        ok, _ = validate_name(candidate)
        if not ok:
            continue
        result = check_name(conn, candidate)
        if result["available"]:
            return candidate
    return None


def generate_alternatives(conn, base, count=3, lang="en"):
    """Generate up to `count` available alternatives around `base`.

    Strategy:
      1. base-NNNN (random 4-digit suffix) — up to count//2
      2. base-<random-noun> — fills remaining slots
    Falls back to an empty list if nothing available.
    """
    alternatives = []
    seen = {base.lower()}
    rnd = random.SystemRandom()

    # Number-suffix attempts
    for _ in range(count * 4):
        if len(alternatives) >= max(1, count // 2):
            break
        suffix = f"{rnd.randint(0, 9999):04d}"
        candidate = f"{base}-{suffix}"
        if candidate.lower() in seen:
            continue
        seen.add(candidate.lower())
        ok, _ = validate_name(candidate)
        if not ok:
            continue
        if check_name(conn, candidate)["available"]:
            alternatives.append(candidate)

    # Noun-suffix attempts
    adjectives, nouns = _load_wordlist(lang)
    if nouns:
        for _ in range(count * 8):
            if len(alternatives) >= count:
                break
            suffix = rnd.choice(nouns)
            candidate = f"{base}-{suffix}"
            if candidate.lower() in seen:
                continue
            seen.add(candidate.lower())
            ok, _ = validate_name(candidate)
            if not ok:
                continue
            if check_name(conn, candidate)["available"]:
                alternatives.append(candidate)

    return alternatives


# ---------------------------------------------------------------------------
# Dynamic reservations — fetched from onionpress.org's WordPress pages
# ---------------------------------------------------------------------------

def _extract_slugs(payload):
    """Pull slug strings out of a wp-json pages payload."""
    slugs = set()
    if not isinstance(payload, list):
        return slugs
    for item in payload:
        if not isinstance(item, dict):
            continue
        slug = item.get("slug")
        if isinstance(slug, str) and slug:
            slugs.add(slug.lower())
    return slugs


def fetch_wp_slugs(url=WP_API_URL, timeout=WP_API_TIMEOUT):
    """Fetch top-level page slugs from the WordPress REST API.

    Returns a set of lowercased slugs, or an empty set on error.
    """
    slugs = set()
    per_page = 100
    for page in range(1, 6):  # cap at 500 pages (5 * 100)
        q = f"?per_page={per_page}&page={page}&_fields=slug"
        try:
            req = urllib.request.Request(url + q, headers={
                "Accept": "application/json",
                "User-Agent": "onionnames-refresh/1",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            log(f"fetch_wp_slugs: {e}")
            break
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            break
        batch = _extract_slugs(data)
        if not batch:
            break
        slugs |= batch
        if len(batch) < per_page:
            break
    return slugs


def refresh_dynamic_reservations(conn, slugs=None):
    """Upsert `slugs` into dynamic_reservations; trim entries no longer present.

    If `slugs` is None, fetch from WordPress via fetch_wp_slugs().

    Returns the number of rows in the table after the refresh, or None if the
    fetch failed (no changes made).
    """
    if slugs is None:
        slugs = fetch_wp_slugs()
        if not slugs:
            return None

    now = _utcnow()
    slugs_lower = {s.lower() for s in slugs if isinstance(s, str) and s}

    with conn:
        conn.executemany(
            "INSERT INTO dynamic_reservations (name_lower, source, refreshed_at) "
            "VALUES (?, 'wp-pages', ?) "
            "ON CONFLICT(name_lower) DO UPDATE SET refreshed_at = excluded.refreshed_at",
            [(s, now) for s in slugs_lower]
        )
        # Prune slugs that are no longer in the WP response.
        placeholders = ",".join(["?"] * len(slugs_lower)) if slugs_lower else "''"
        params = tuple(slugs_lower) if slugs_lower else ()
        conn.execute(
            f"DELETE FROM dynamic_reservations "
            f"WHERE source = 'wp-pages' AND name_lower NOT IN ({placeholders})",
            params
        )

    count = conn.execute(
        "SELECT COUNT(*) FROM dynamic_reservations"
    ).fetchone()[0]
    return count


def start_refresh_thread(db_path=DB_PATH, interval=DYNAMIC_REFRESH_INTERVAL):
    """Start a daemon thread that refreshes dynamic reservations periodically.

    Returns the Thread object. First refresh happens after `interval` so
    startup isn't blocked — callers typically run a synchronous refresh once
    at boot before calling this.
    """
    def loop():
        while True:
            time.sleep(interval)
            try:
                conn = db_connect(db_path)
                try:
                    count = refresh_dynamic_reservations(conn)
                    if count is not None:
                        log(f"dynamic reservations refreshed: {count} entries")
                finally:
                    conn.close()
            except Exception as e:
                log(f"refresh thread error: {e}")

    t = threading.Thread(target=loop, name="onionnames-refresh", daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------------------
# Local sign-and-forward path
# ---------------------------------------------------------------------------
#
# The tor container exposes /api/name/register-local and /release-local on
# port 8083, but source-IP-locked to the Docker network so they are only
# reachable from sibling containers (the WordPress mu-plugin). The handler
# either (a) short-circuits to the in-process registry when this instance IS
# OnionHome, or (b) signs with the local HS key and forwards to the remote
# OnionHome via Tor SOCKS. Both paths go through helpers here so the logic
# is testable without touching HTTPServer.

CTOR_SECRET_PATH = "/var/lib/tor/hidden_service/wordpress/hs_ed25519_secret_key"
CTOR_PUBLIC_PATH = "/var/lib/tor/hidden_service/wordpress/hs_ed25519_public_key"

def read_local_hs_key(secret_path=CTOR_SECRET_PATH,
                      public_path=CTOR_PUBLIC_PATH):
    """Load the local wordpress HS Ed25519 keys (onion_keys reads C Tor's
    format).

    Returns (expanded_64, public_32). Raises OSError / ValueError on any
    failure — callers should treat the endpoint as unavailable in that case.
    """
    import onion_keys  # imported late like onion_auth in _sign, below
    with open(secret_path, "rb") as f:
        expanded = onion_keys.parse_ctor_secret(f.read())
    with open(public_path, "rb") as f:
        public = onion_keys.parse_ctor_public(f.read())
    return expanded, public


def read_local_onion_address(
        hostname_path="/var/lib/tor/hidden_service/wordpress/hostname"):
    """Return this instance's wordpress onion address, or None if not written."""
    try:
        with open(hostname_path) as f:
            addr = f.read().strip()
    except OSError:
        return None
    if _ONION_RE.fullmatch(addr):
        return addr
    return None


def local_register(name, own_address, db_path=DB_PATH):
    """Direct in-process registration on OnionHome. No signing, no network.

    Returns (http_status, body_dict). Idempotent for same-address re-register
    just like /api/name/register.
    """
    conn = db_connect(db_path)
    try:
        db_init(conn)
        existing = lookup_name(conn, name)
        if (existing and existing["onionaddress"] == own_address
                and existing["onionname"].lower() == name.lower()):
            touch_last_seen(conn, own_address)
            return 200, {
                "onionname": existing["onionname"],
                "onionaddress": own_address,
                "url": existing["url"],
                "already_registered": True,
            }
        ok, reason, alternatives = register_name(conn, name, own_address)
    finally:
        conn.close()

    if ok:
        return 201, {
            "onionname": name,
            "onionaddress": own_address,
            "url": f"http://{own_address}/{name}",
        }
    status = 409 if reason in ("taken", "reserved") else (429 if reason == "too_many" else 400)
    body = {"error": reason}
    if alternatives:
        body["suggestions"] = alternatives
    return status, body


def local_release(name, own_address, db_path=DB_PATH):
    """Direct in-process release on OnionHome. Returns (status, body_dict)."""
    conn = db_connect(db_path)
    try:
        db_init(conn)
        ok, reason = release_name(conn, name, own_address)
    finally:
        conn.close()
    if ok:
        return 200, {"released": True, "onionname": name}
    status = 404 if reason == "not_found" else 403
    return status, {"error": reason}


# Importing onion_auth at module top-time is fine in the tor container, but
# lazy-loaded here so the rest of onionnames.py can be imported in test
# environments where onion_auth might not be on sys.path.

def _sign(onionaddress, endpoint, name):
    import onion_auth
    expanded, public = read_local_hs_key()
    ts = onion_auth.make_timestamp()
    sig = onion_auth.sign_name_payload(
        expanded, public, endpoint, onionaddress, name, ts,
    )
    return ts, sig


def forward_via_tor(path, payload, target_address, target_port=8083,
                    timeout=30, runner=None):
    """Send a signed payload to OnionHome via Tor SOCKS, return (status, body).

    Uses `curl --socks5-hostname 127.0.0.1:9050 …`. `runner` is a callable
    (args_list, timeout) -> (rc, stdout_str); injected for tests. In prod we
    shell out to `curl` via subprocess.
    """
    url = f"http://{target_address}:{target_port}{path}"
    body = json.dumps(payload)
    curl_args = [
        "curl", "-s", "-S", "-o", "-",
        "-X", "POST",
        "-H", "Content-Type: application/json",
        "--data", body,
        "--max-time", str(timeout),
        "--socks5-hostname", "127.0.0.1:9050",
        "-w", "\n__HTTP_STATUS__:%{http_code}",
        url,
    ]

    if runner is None:
        def _default(args, to):
            try:
                r = subprocess.run(
                    args, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=to,
                )
                return r.returncode, r.stdout or ""
            except subprocess.TimeoutExpired:
                return -1, ""
        runner = _default

    rc, raw = runner(curl_args, timeout + 5)
    if rc != 0 or not raw:
        return 503, {
            "error": "upstream_unreachable",
            "detail": {"curl_rc": rc},
        }

    marker = "\n__HTTP_STATUS__:"
    idx = raw.rfind(marker)
    if idx == -1:
        return 502, {"error": "bad_upstream_response"}
    body_str = raw[:idx]
    try:
        status = int(raw[idx + len(marker):].strip())
    except ValueError:
        return 502, {"error": "bad_upstream_status"}

    body_dict = {}
    if body_str.strip():
        try:
            body_dict = json.loads(body_str)
        except json.JSONDecodeError:
            return 502, {"error": "bad_upstream_json",
                         "raw": body_str[:200]}
    return status, body_dict


def sign_and_forward(endpoint, name, own_address, target_address,
                     target_port=8083, timeout=30, runner=None):
    """Sign a register/release payload with the local HS key and forward.

    `endpoint` is "register" or "release". Returns (http_status, body_dict).
    """
    try:
        ts, sig = _sign(own_address, endpoint, name)
    except Exception as e:
        log(f"sign_and_forward: sign failed: {e}")
        return 500, {"error": "sign_failed", "detail": str(e)}

    payload = {
        "onionname": name,
        "onionaddress": own_address,
        "timestamp": ts,
        "signature": sig,
    }
    path = f"/api/name/{endpoint}"
    return forward_via_tor(
        path, payload, target_address,
        target_port=target_port, timeout=timeout, runner=runner,
    )
