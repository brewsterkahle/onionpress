"""Names whose sites never went live expire; every other name is kept.

onionnames.py, "Names That Never Went Live": a name expires only when its
site never went live (the OnionHeaven hub never knew the address and the
site never served the name's page), NAME_GRACE_DAYS after the owner last
asked for it and after NAME_CONFIRM_DAYS of definite "no" answers. A name
seen live is kept for good. An expired name is a tombstone: it resolves to
nothing, stays taken for every other address, counts against the address's
cap, and only its own address can take it back or release it. A restore
carries the tombstones (onionhome-registry-migrate.py).
"""

import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

_TOR_DIR = os.path.join(
    os.path.dirname(__file__), "..", "app", "Resources", "docker", "tor"
)
sys.path.insert(0, _TOR_DIR)

import onionnames  # noqa: E402

ALICE = "a" * 56 + ".onion"
BOB = "b" * 56 + ".onion"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
GRACE = onionnames.NAME_GRACE_DAYS
CONFIRM = onionnames.NAME_CONFIRM_DAYS


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(n):
    return T0 + timedelta(days=n)


class _DB(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.conn = onionnames.db_connect(self.db_path)
        onionnames.db_init(self.conn)
        self._log = onionnames.log
        onionnames.log = lambda msg: None

    def tearDown(self):
        onionnames.log = self._log
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except OSError:
                pass

    def add(self, name, address=ALICE, day=0):
        self.conn.execute(
            "INSERT INTO onionnames (name_lower, name, onionaddress, "
            "registered_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
            (name.lower(), name, address, _iso(_day(day)), _iso(_day(day))))
        self.conn.commit()

    def row(self, name):
        return self.conn.execute(
            "SELECT * FROM onionnames WHERE name_lower = ?", (name.lower(),)).fetchone()

    def check(self, name, result, day, address=ALICE, enforce=True):
        return onionnames.record_check(self.conn, name.lower(), address, result,
                                       _day(day), enforce=enforce)

    def candidates(self, day):
        return [c[0] for c in onionnames.expiry_candidates(self.conn, _day(day))]


class TestSchema(_DB):

    def test_an_older_registry_gains_the_lifecycle_columns(self):
        conn = sqlite3.connect(self.db_path + ".old.db")
        conn.execute("CREATE TABLE onionnames (name_lower TEXT PRIMARY KEY, "
                     "name TEXT NOT NULL, onionaddress TEXT NOT NULL, "
                     "registered_at TEXT NOT NULL, last_seen_at TEXT)")
        conn.execute("INSERT INTO onionnames VALUES ('alice', 'alice', ?, "
                     "'2025-01-01T00:00:00Z', NULL)", (ALICE,))
        conn.commit()
        conn.close()
        try:
            old = onionnames.db_connect(self.db_path + ".old.db")
            try:
                onionnames.db_init(old)
                onionnames.db_init(old)        # twice is harmless
                cols = {r[1] for r in old.execute("PRAGMA table_info(onionnames)")}
                row = old.execute("SELECT * FROM onionnames").fetchone()
            finally:
                old.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(self.db_path + ".old.db" + suffix)
                except OSError:
                    pass
        self.assertTrue(set(onionnames.LIFECYCLE_COLUMNS) <= cols)
        for col in onionnames.LIFECYCLE_COLUMNS:
            self.assertIsNone(row[col])


class TestWhenANameIsChecked(_DB):

    def test_not_before_its_confirmation_window_opens(self):
        self.add("alice")
        opens = onionnames.NAME_GRACE_DAYS - onionnames.NAME_CONFIRM_DAYS
        self.assertEqual(self.candidates(opens - 1), [])
        self.assertEqual(self.candidates(opens), ["alice"])

    def test_at_most_once_a_day(self):
        self.add("alice")
        day = GRACE - CONFIRM + 4
        self.check("alice", onionnames.NOT_LIVE, day)
        self.assertEqual(self.candidates(day + 0.5), [])
        self.assertEqual(self.candidates(day + 1), ["alice"])

    def test_never_once_live_or_expired(self):
        self.add("alice")
        self.add("bobby", BOB)
        self.check("alice", onionnames.WENT_LIVE, GRACE - CONFIRM)
        for day in (GRACE - CONFIRM, GRACE + 1):
            self.check("bobby", onionnames.NOT_LIVE, day, address=BOB)
        self.assertIsNotNone(self.row("bobby")["expired_at"])
        self.assertEqual(self.candidates(400), [])

    def test_the_brands_on_their_own_addresses_are_never_checked(self):
        for name, address in onionnames.BRAND_NAMES.items():
            self.add(name, address)
        self.add("onionhomefan", onionnames.BRAND_NAMES["onionhome"])
        self.assertEqual(self.candidates(400), ["onionhomefan"])


class TestExpiry(_DB):

    def test_a_name_never_seen_live_expires_after_grace_and_confirmation(self):
        self.add("alice")
        first = GRACE - CONFIRM + 4         # the window opened 4 days before
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, first), "pending")
        self.assertEqual(self.row("alice")["unseen_since"], _iso(_day(first)))
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, GRACE + 1), "pending",
                         "past grace, but not yet CONFIRM days of definite answers")
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, first + CONFIRM),
                         "expired")
        self.assertEqual(self.row("alice")["expired_at"], _iso(_day(first + CONFIRM)))

    def test_an_old_name_first_checked_late_still_gets_its_confirmation_window(self):
        # The first pass after this change reaches names years old.
        self.add("alice", day=-400)
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 0), "pending")
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 13), "pending")
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 14), "expired")

    def test_a_hub_that_cannot_say_is_never_a_no(self):
        self.add("alice", day=-400)
        for day in range(0, 60):
            self.assertEqual(self.check("alice", onionnames.UNKNOWN, day), "unknown")
        self.assertIsNone(self.row("alice")["unseen_since"])
        self.assertIsNone(self.row("alice")["expired_at"])

    def test_an_unknown_answer_does_not_expire_even_inside_a_run_of_noes(self):
        self.add("alice", day=-400)
        self.check("alice", onionnames.NOT_LIVE, 0)
        self.assertEqual(self.check("alice", onionnames.UNKNOWN, 20), "unknown")
        self.assertIsNone(self.row("alice")["expired_at"])
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 21), "expired")

    def test_a_name_seen_live_once_is_kept_for_good(self):
        self.add("alice", day=-400)
        self.check("alice", onionnames.NOT_LIVE, 0)
        self.assertEqual(self.check("alice", onionnames.WENT_LIVE, 10), "live")
        self.assertEqual(self.row("alice")["live_at"], _iso(_day(10)))
        self.assertIsNone(self.row("alice")["unseen_since"])
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 500), "gone")
        self.assertIsNone(self.row("alice")["expired_at"])

    def test_the_owner_asking_again_restarts_grace_and_the_run(self):
        self.add("alice", day=-400)
        self.check("alice", onionnames.NOT_LIVE, 0)
        self.conn.execute("UPDATE onionnames SET last_seen_at = ? WHERE name_lower = 'alice'",
                          (_iso(_day(10)),))
        self.conn.commit()
        onionnames.touch_last_seen(self.conn, ALICE)   # stamps "now": far later
        self.assertIsNone(self.row("alice")["unseen_since"])
        self.assertNotEqual(self.row("alice")["last_seen_at"], _iso(_day(10)))

    def test_off_switch_logs_and_expires_nothing(self):
        self.add("alice", day=-400)
        self.check("alice", onionnames.NOT_LIVE, 0, enforce=False)
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 30, enforce=False),
                         "would-expire")
        self.assertIsNone(self.row("alice")["expired_at"])

    def test_the_off_switch_is_an_exact_no(self):
        old = os.environ.get("ONIONHOME_EXPIRE_UNUSED_NAMES")
        try:
            for value, enforced in (("no", False), (" NO ", False), ("", True),
                                    ("yes", True), ("off", True)):
                os.environ["ONIONHOME_EXPIRE_UNUSED_NAMES"] = value
                self.assertEqual(onionnames.expiry_enforced(), enforced, value)
            del os.environ["ONIONHOME_EXPIRE_UNUSED_NAMES"]
            self.assertTrue(onionnames.expiry_enforced())
        finally:
            if old is not None:
                os.environ["ONIONHOME_EXPIRE_UNUSED_NAMES"] = old

    def test_a_row_that_changed_meanwhile_is_left_alone(self):
        self.add("alice", day=-400)
        self.conn.execute("DELETE FROM onionnames")
        self.add("alice", BOB, day=-400)               # released, then Bob took it
        self.assertEqual(self.check("alice", onionnames.NOT_LIVE, 0), "gone")
        self.assertIsNone(self.row("alice")["unseen_since"])


class TestTombstones(_DB):

    def expire(self, name="alice", address=ALICE):
        self.add(name, address, day=-400)
        self.check(name, onionnames.NOT_LIVE, 0, address=address)
        self.assertEqual(self.check(name, onionnames.NOT_LIVE, 14, address=address),
                         "expired")

    def test_an_expired_name_resolves_to_nothing(self):
        self.expire()
        self.assertIsNone(onionnames.lookup_name(self.conn, "alice"))
        self.assertIsNone(onionnames.lookup_name(self.conn, "ALICE"))

    def test_it_stays_taken_for_every_other_address(self):
        self.expire()
        self.assertEqual(onionnames.check_name(self.conn, "alice"),
                         {"available": False, "reason": "taken"})
        ok, reason, alts = onionnames.register_name(self.conn, "Alice", BOB)
        self.assertEqual((ok, reason), (False, "taken"))
        self.assertTrue(alts)
        self.assertEqual(self.row("alice")["onionaddress"], ALICE)

    def test_its_own_address_takes_it_back_with_a_fresh_grace_period(self):
        self.expire()
        self.assertEqual(onionnames.register_name(self.conn, "alice", ALICE),
                         (True, None, None))
        row = self.row("alice")
        self.assertIsNone(row["expired_at"])
        self.assertIsNone(row["unseen_since"])
        self.assertEqual(onionnames.lookup_name(self.conn, "alice")["onionaddress"], ALICE)
        now = datetime.now(timezone.utc)
        self.assertEqual(onionnames.expiry_candidates(self.conn, now), [])

    def test_it_counts_against_the_address_cap(self):
        self.expire()
        for i in range(onionnames.MAX_NAMES_PER_ADDRESS - 1):
            ok, reason, _ = onionnames.register_name(self.conn, f"mysite{i}", ALICE)
            self.assertTrue(ok, reason)
        self.assertEqual(onionnames.register_name(self.conn, "onemore", ALICE)[:2],
                         (False, "too_many"))
        # Taking an expired name back adds no row: never refused by the cap.
        self.assertTrue(onionnames.register_name(self.conn, "alice", ALICE)[0])

    def test_only_its_own_address_can_release_it(self):
        self.expire()
        self.assertEqual(onionnames.release_name(self.conn, "alice", BOB),
                         (False, "not_owner"))
        self.assertEqual(onionnames.release_name(self.conn, "alice", ALICE), (True, None))
        self.assertTrue(onionnames.register_name(self.conn, "alice", BOB)[0])

    def test_the_owners_idempotent_register_is_not_found_as_a_tombstone(self):
        # local_register (and web-server's register) answer an owner's repeat
        # from lookup_name; an expired name goes through register_name's
        # take-back instead, answered 201.
        self.expire()
        status, body = onionnames.local_register("alice", ALICE, db_path=self.db_path)
        self.assertEqual(status, 201)
        self.assertIsNone(self.row("alice")["expired_at"])
        status, body = onionnames.local_register("alice", BOB, db_path=self.db_path)
        self.assertEqual((status, body["error"]), (409, "taken"))


class TestChecks(unittest.TestCase):
    """check_went_live over a fake curl: the hub's coarse GET /status/<address>
    first, then the site's own page for the name."""

    def runner(self, answers):
        self.urls = []

        def run(args, timeout):
            url = args[-1]
            self.urls.append(url)
            for prefix, answer in answers.items():
                if url.startswith(prefix):
                    return answer
            raise AssertionError(url)
        return run

    HUB = f"http://{onionnames.HUB_ADDRESS}:8083/status/"
    SITE = f"http://{ALICE}/"

    def test_the_hub_knowing_the_address_is_live(self):
        run = self.runner({self.HUB: (0, "200")})
        self.assertEqual(onionnames.check_went_live("alice", ALICE, runner=run),
                         onionnames.WENT_LIVE)
        self.assertEqual(self.urls, [self.HUB + ALICE])

    def test_the_site_serving_the_name_is_live(self):
        run = self.runner({self.HUB: (0, "404"), self.SITE: (0, "200")})
        self.assertEqual(onionnames.check_went_live("Alice", ALICE, runner=run),
                         onionnames.WENT_LIVE)
        self.assertEqual(self.urls[-1], self.SITE + "Alice/")

    def test_a_hub_no_and_a_site_still_installing_is_not_live(self):
        run = self.runner({self.HUB: (0, "404"), self.SITE: (0, "302")})
        self.assertEqual(onionnames.check_went_live("alice", ALICE, runner=run),
                         onionnames.NOT_LIVE)

    def test_a_hub_no_and_a_site_away_is_not_live(self):
        run = self.runner({self.HUB: (0, "404"), self.SITE: (28, "000")})
        self.assertEqual(onionnames.check_went_live("alice", ALICE, runner=run),
                         onionnames.NOT_LIVE)

    def test_no_answer_or_another_answer_from_the_hub_is_unknown(self):
        for hub in ((7, "000"), (0, "500"), (0, "403"), (-1, ""), (0, "junk")):
            with self.subTest(hub=hub):
                run = self.runner({self.HUB: hub, self.SITE: (28, "000")})
                self.assertEqual(onionnames.check_went_live("alice", ALICE, runner=run),
                                 onionnames.UNKNOWN)

    def test_checks_go_through_tor(self):
        seen = []

        def run(args, timeout):
            seen.append(args)
            return 0, "200"
        onionnames.check_went_live("alice", ALICE, runner=run)
        self.assertIn("--socks5-hostname", seen[0])
        self.assertEqual(seen[0][seen[0].index("--socks5-hostname") + 1], "127.0.0.1:9050")


class TestPass(_DB):

    def test_a_pass_checks_due_names_only_and_records_each(self):
        self.add("alice", day=-400)
        self.add("bobby", BOB, day=-400)
        self.add("fresh", BOB, day=0)
        asked = []

        def checker(name, address):
            asked.append(name)
            return onionnames.WENT_LIVE if name == "bobby" else onionnames.NOT_LIVE
        counts = onionnames.run_expiry_pass(self.db_path, now=_day(1),
                                            checker=checker, enforce=True)
        self.assertEqual(sorted(asked), ["alice", "bobby"])
        self.assertEqual(counts, {"pending": 1, "live": 1})
        counts = onionnames.run_expiry_pass(self.db_path, now=_day(15),
                                            checker=checker, enforce=True)
        self.assertEqual(counts, {"expired": 1})

    def test_a_checker_that_raises_is_unknown(self):
        self.add("alice", day=-400)

        def checker(name, address):
            raise RuntimeError("tor is down")
        self.assertEqual(onionnames.run_expiry_pass(self.db_path, now=_day(1),
                                                    checker=checker, enforce=True),
                         {"unknown": 1})

    def test_a_pass_is_bounded(self):
        for i in range(5):
            self.add(f"name{i}x", day=-400)
        counts = onionnames.run_expiry_pass(
            self.db_path, now=_day(1), checker=lambda n, a: onionnames.UNKNOWN,
            enforce=True, limit=2)
        self.assertEqual(counts, {"unknown": 2})


class TestRestoreCarriesTombstones(_DB):
    """onionhome-registry-migrate.py rebuilds the registry row by row on a
    restore: the lifecycle columns must come through."""

    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location(
            "onionhome_registry_migrate",
            os.path.join(_TOR_DIR, "onionhome-registry-migrate.py"))
        self.migrate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.migrate)
        self.migrate.log = lambda msg: None

    def test_tombstones_and_live_marks_survive_a_rebuild(self):
        self.add("alice", day=-400)
        self.add("bobby", BOB, day=-400)
        self.check("alice", onionnames.NOT_LIVE, 0)
        self.check("alice", onionnames.NOT_LIVE, 14)
        self.assertEqual(self.check("bobby", onionnames.WENT_LIVE, 0, address=BOB), "live")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        names, reservations, left_out = self.migrate._read_registry(self.db_path)
        out = self.db_path + ".rebuilt"
        try:
            self.migrate._write_registry(out, names, reservations)
            conn = onionnames.db_connect(out)
            try:
                rows = {r["name_lower"]: dict(r) for r in conn.execute(
                    "SELECT * FROM onionnames")}
            finally:
                conn.close()
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    os.unlink(out + suffix)
                except OSError:
                    pass
        self.assertEqual(left_out, 0)
        self.assertEqual(rows["alice"]["expired_at"], _iso(_day(14)))
        self.assertEqual(rows["alice"]["unseen_since"], _iso(_day(0)))
        self.assertEqual(rows["bobby"]["live_at"], _iso(_day(0)))
        self.assertIsNone(rows["bobby"]["expired_at"])


class TestWiring(unittest.TestCase):
    """OnionHome runs the pass, and an owner's repeat register renews."""

    def test_web_server_starts_the_pass_and_renews_on_a_repeat(self):
        with open(os.path.join(_TOR_DIR, "web-server.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("onionnames.start_expiry_thread()", src)
        self.assertIn("onionnames.touch_last_seen(conn, onionaddress)", src)


if __name__ == "__main__":
    unittest.main()
