#!/usr/bin/env python3
"""onionpress.log_merge: every OnionPress log of an install read as one.

A failed start's reason was in the launcher's onionpress.log while the
line saying "start failed" was in the menubar's log, the one a person
looked at and sent. MergedTail is what `onionpress logs --all`, the
menubar's View Logs and the tray's log viewer show: each file's lines
tagged with their source, in time order, nothing written."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from onionpress import log_merge  # noqa: E402
from onionpress.log_merge import MergedTail  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def write(self, rel, lines, mode="a"):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, encoding="utf-8") as f:
            f.write("".join(f"{line}\n" for line in lines))
        return path


class TestInitial(_Case):
    def test_a_mac_start_failure_reads_in_order_with_its_reason(self):
        self.write("logs/menubar-2026-12-11-001.log", [
            "[2026-12-11 18:30:19] Version: 2.7.0",
            "[2026-12-11 18:33:21] launcher: onionpress start",
            "[2026-12-11 18:33:27] onionpress start failed (rc=1)"])
        self.write("onionpress.log", [
            "[2026-12-11 18:33:22] Starting bundled Colima...",
            'time="2026-12-11T18:33:23" level=fatal msg="error starting vm"',
            "[2026-12-11 18:33:26] ERROR: Failed to initialize container runtime"])
        self.write("logs/onionpress-2026-12-11-001.log", ["[2026-12-11 18:30:22] Daemon started"])
        self.write("logs/launcher-2026-12-11-001.log", ["[2026-12-11 18:30:18] Starting onionpress launcher..."])
        self.assertEqual(MergedTail(self.dir, "macos").initial().splitlines(), [
            "app     | [2026-12-11 18:30:18] Starting onionpress launcher...",
            "menubar | [2026-12-11 18:30:19] Version: 2.7.0",
            "daemon  | [2026-12-11 18:30:22] Daemon started",
            "menubar | [2026-12-11 18:33:21] launcher: onionpress start",
            "launcher| [2026-12-11 18:33:22] Starting bundled Colima...",
            # No stamp of its own: it stays with the line before it.
            'launcher| time="2026-12-11T18:33:23" level=fatal msg="error starting vm"',
            "launcher| [2026-12-11 18:33:26] ERROR: Failed to initialize container runtime",
            "menubar | [2026-12-11 18:33:27] onionpress start failed (rc=1)"])

    def test_linux_reads_the_tray_and_its_stamp_without_brackets(self):
        self.write("tray.log", ["2026-12-11 10:00:02 INFO tray started"])
        self.write("onionpress.log", ["[2026-12-11 10:00:01] start", "[2026-12-11 10:00:03] up"])
        # A Mac-only log is not Linux's.
        self.write("logs/menubar-2026-12-11-001.log", ["[2026-12-11 10:00:00] no"])
        self.assertEqual(MergedTail(self.dir, "linux").initial().splitlines(), [
            "launcher| [2026-12-11 10:00:01] start",
            "tray    | 2026-12-11 10:00:02 INFO tray started",
            "launcher| [2026-12-11 10:00:03] up"])

    def test_the_last_lines_are_the_newest_of_all_sources(self):
        self.write("onionpress.log", [f"[2026-12-11 10:00:{i:02d}] launcher {i}" for i in range(0, 60, 2)])
        self.write("logs/onionpress-2026-12-11-001.log",
                   [f"[2026-12-11 10:00:{i:02d}] daemon {i}" for i in range(1, 60, 2)])
        got = MergedTail(self.dir, "macos").initial(4).splitlines()
        self.assertEqual([line.split("] ")[1] for line in got],
                         ["launcher 56", "daemon 57", "launcher 58", "daemon 59"])

    def test_a_days_first_lines_come_with_yesterdays_file(self):
        self.write("logs/onionpress-2026-12-10-001.log", ["[2026-12-10 23:59:58] late"])
        self.write("logs/onionpress-2026-12-11-001.log", ["[2026-12-11 00:00:01] early"])
        # A rolled, compressed file is not read.
        self.write("logs/onionpress-2026-12-09-001.log.gz", ["not text"])
        self.assertEqual(MergedTail(self.dir, "macos").initial().splitlines(), [
            "daemon  | [2026-12-10 23:59:58] late", "daemon  | [2026-12-11 00:00:01] early"])

    def test_no_logs_is_nothing(self):
        self.assertEqual(MergedTail(self.dir, "macos").initial(), "")
        self.assertEqual(MergedTail(self.dir, "macos").poll(), "")

    def test_bytes_that_are_no_text_do_not_stop_the_read(self):
        path = os.path.join(self.dir, "onionpress.log")
        with open(path, "wb") as f:
            f.write(b"[2026-12-11 10:00:00] caf\xe9\n")
        self.assertIn("launcher| [2026-12-11 10:00:00] caf", MergedTail(self.dir, "linux").initial())


class TestPoll(_Case):
    def test_only_what_was_written_since(self):
        self.write("onionpress.log", ["[2026-12-11 10:00:00] old"])
        tail = MergedTail(self.dir, "macos")
        tail.initial()
        self.assertEqual(tail.poll(), "")
        self.write("logs/menubar-2026-12-11-001.log", ["[2026-12-11 10:00:05] menubar new"])
        self.write("onionpress.log", ["[2026-12-11 10:00:04] launcher new", "raw output"])
        self.assertEqual(tail.poll().splitlines(), [
            "launcher| [2026-12-11 10:00:04] launcher new",
            "launcher| raw output",
            "menubar | [2026-12-11 10:00:05] menubar new"])
        self.assertEqual(tail.poll(), "")

    def test_a_line_still_being_written_waits_for_its_end(self):
        path = self.write("onionpress.log", ["[2026-12-11 10:00:00] old"])
        tail = MergedTail(self.dir, "linux")
        tail.initial()
        with open(path, "a") as f:
            f.write("[2026-12-11 10:00:01] half")
        self.assertEqual(tail.poll(), "")
        with open(path, "a") as f:
            f.write(" done\n")
        self.assertEqual(tail.poll(), "launcher| [2026-12-11 10:00:01] half done\n")

    def test_a_roll_to_a_new_file_loses_nothing(self):
        old = self.write("logs/onionpress-2026-12-10-001.log", ["[2026-12-10 23:59:00] a"])
        tail = MergedTail(self.dir, "macos")
        tail.initial()
        self.write("logs/onionpress-2026-12-10-001.log", ["[2026-12-10 23:59:59] b"])
        self.write("logs/onionpress-2026-12-11-001.log", ["[2026-12-11 00:00:01] c"])
        self.assertEqual(tail.poll().splitlines(), [
            "daemon  | [2026-12-10 23:59:59] b", "daemon  | [2026-12-11 00:00:01] c"])
        # The old file compressed away: the new one goes on.
        os.rename(old, old + ".gz")
        self.write("logs/onionpress-2026-12-11-001.log", ["[2026-12-11 00:00:02] d"])
        self.assertEqual(tail.poll(), "daemon  | [2026-12-11 00:00:02] d\n")

    def test_a_truncated_file_is_read_from_its_start(self):
        self.write("onionpress.log", ["[2026-12-11 10:00:00] a long first line"])
        tail = MergedTail(self.dir, "linux")
        tail.initial()
        self.write("onionpress.log", ["[2026-12-11 10:00:09] new"], mode="w")
        self.assertEqual(tail.poll(), "launcher| [2026-12-11 10:00:09] new\n")


class TestTheViewsAreThisOne(unittest.TestCase):
    """Nothing shows a single log where a person looks for the reason."""

    def test_writes_nothing(self):
        src = _read("src/onionpress/log_merge.py")
        for word in ('"w"', '"a"', "os.remove", "os.unlink", "os.rename", ".truncate("):
            self.assertNotIn(word, src, word)

    def test_every_tag_fits_its_column(self):
        for os_name in ("macos", "linux"):
            for tag, kind, _where in log_merge.sources("/x", os_name):
                self.assertLessEqual(len(tag), log_merge.TAG_WIDTH)
                self.assertIn(kind, ("rotating", "file"))

    def test_the_menubar_and_the_tray_show_the_merged_log(self):
        tray = _read("linux/onionpress-tray")
        viewer = tray[tray.index("def show_log_viewer("):tray.index("def _notify_failed(")]
        self.assertIn('log_merge.MergedTail(DATA_DIR, "linux")', viewer)
        self.assertNotIn("open(", viewer)
        menubar = _read("src/menubar.py")
        self.assertIn('MergedTail(self.app_support, "macos")', menubar)
        self.assertNotIn('"Launcher Log', menubar)

    def test_the_merged_window_clears_no_file(self):
        helpers = _read("src/onionpress/ui_helpers.py")
        clear = helpers[helpers.index("def clearLog_("):helpers.index("def toggleWordWrap_(")]
        self.assertIn("if viewer._tail is None:\n                    open(viewer._file_path, 'w')", clear)

    def test_the_bundle_includes_the_module(self):
        self.assertIn("'onionpress.log_merge'", _read("setup.py"))


if __name__ == "__main__":
    unittest.main()
