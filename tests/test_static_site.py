"""`onionpress site`: a static site at the root of the address
(onionpress.static_site).

The folder checks run on real folders; publish, rollback, remove and
status run against a stub `docker` that executes the module's container
scripts in a temp folder standing for the onionpress-site-data volume.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import textwrap
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from onionpress import app_commands, backup, static_site  # noqa: E402

import fake_docker  # noqa: E402

STUB = textwrap.dedent('''\
    #!{python}
    """docker, for tests/test_static_site.py: `inspect`, and `exec` of a
    `sh -c` script (run here, the volume's path swapped for a temp
    folder) or of wp-cli (answered from files)."""
    import os, subprocess, sys
    here = os.path.dirname(os.path.abspath(__file__))
    args = sys.argv[1:]
    with open(os.path.join(here, "calls"), "a") as f:
        f.write(repr(args) + "\\n")
    if args[0] == "inspect":
        print("false" if os.path.exists(os.path.join(here, "stopped")) else "true")
        sys.exit(0)
    assert args[0] == "exec", args
    rest, user = args[1:], None
    while rest[0].startswith("-"):
        if rest[0] == "-i":
            rest = rest[1:]
        else:
            if rest[0] == "-u":
                user = rest[1]
            rest = rest[2:]
    assert user == "www-data", args
    assert rest[0] == "onionpress-wordpress", args
    cmd = rest[1:]
    if cmd[0] == "wp":
        name = {{"site": "sites", "user": "users", "option": "root-site"}}[cmd[1]]
        path = os.path.join(here, name)
        if not os.path.exists(path):
            sys.exit(1)
        sys.stdout.write(open(path).read())
        sys.exit(0)
    if cmd[0] == "tar":
        argv = [a.replace("{volume}", os.path.join(here, "volume")) for a in cmd]
        if "GNU" not in subprocess.run(["tar", "--version"], capture_output=True,
                                       text=True).stdout:      # bsdtar
            argv = [a for a in argv if a not in ("--hard-dereference",
                                                 "--ignore-failed-read")]
            argv.insert(1, "--no-mac-metadata")    # no ._ files of xattrs
        sys.exit(subprocess.run(argv, env=dict(os.environ, COPYFILE_DISABLE="1")).returncode)
    assert cmd[:2] == ["sh", "-c"], args
    script = cmd[2].replace("{volume}", os.path.join(here, "volume"))
    script = script.replace("{conf}", os.path.join(here, "conf"))
    if subprocess.run(["mv", "-T", "/dev/null", "/dev/null"],
                      capture_output=True).returncode == 64:   # BSD mv: no -T
        script = script.replace(
            "mv -Tf current.new current",
            "{python} -c 'import os; os.replace(\\"current.new\\", \\"current\\")'")
    rest = [a.replace("{conf}", os.path.join(here, "conf")) for a in cmd[3:]]
    sys.exit(subprocess.run(["sh", "-c", script] + rest).returncode)
''')


def tree(root, files):
    for rel, body in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(body)


SITE = {"index.html": "<h1>home</h1>", "about/index.html": "about",
        "css/site.css": "body{}", "feed.xml": "<rss/>"}


class Sandbox(unittest.TestCase):

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="onionpress-site-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src = os.path.join(self.tmp, "out")
        tree(self.src, SITE)
        self.data_dir = os.path.join(self.tmp, "data")
        os.makedirs(self.data_dir, mode=0o700)
        self.stub_dir = os.path.join(self.tmp, "stub")
        self.volume = os.path.join(self.stub_dir, "volume")
        os.makedirs(self.volume)
        stub = os.path.join(self.stub_dir, "docker")
        with open(stub, "w") as f:
            f.write(STUB.format(python=sys.executable, volume=static_site.VOLUME_DIR,
                                conf=static_site.SERVING_CONF))
        os.chmod(stub, 0o755)
        self.answer("conf", "")
        self.answer("sites", "/\n/alice/\n")
        self.answer("users", "user_login,user_nicename\nalice,alice\nBob Smith,bob-smith\n")
        self.docker = fake_docker.over_binary(stub)
        self.logged = []
        self.log = self.logged.append

    def answer(self, name, text):
        with open(os.path.join(self.stub_dir, name), "w") as f:
            f.write(text)

    def calls(self):
        try:
            with open(os.path.join(self.stub_dir, "calls")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def live(self):
        """The folder `current` points at, or None."""
        link = os.path.join(self.volume, "current")
        return os.path.realpath(link) if os.path.islink(link) else None

    def served(self, rel):
        with open(os.path.join(self.live(), "site", rel)) as f:
            return f.read()

    def publish(self, **kw):
        return static_site.publish(self.src, self.data_dir, self.docker, self.log, **kw)


class TestScan(Sandbox):

    def test_a_plain_folder_is_listed(self):
        found = static_site.scan(self.src)
        self.assertEqual(found.files, sorted(SITE))
        self.assertEqual(found.dirs, ["about", "css"])
        self.assertEqual(found.top_level, ["about", "css", "feed.xml", "index.html"])
        self.assertEqual(found.bytes, sum(len(b) for b in SITE.values()))
        self.assertEqual(found.skipped, [])

    def test_dot_names_are_left_out_and_reported(self):
        tree(self.src, {".git/config": "x", ".DS_Store": "x", "about/.htaccess": "x",
                        ".well-known/x": "x"})
        found = static_site.scan(self.src)
        self.assertEqual(found.files, sorted(SITE))
        self.assertEqual(found.skipped, [".DS_Store", ".git", ".well-known", "about/.htaccess"])

    def refused(self, *needles):
        with self.assertRaises(static_site.PublishRefused) as cm:
            static_site.scan(self.src)
        text = "\n".join(cm.exception.problems)
        for needle in needles:
            self.assertIn(needle, text)
        return cm.exception.problems

    def test_no_index_is_refused(self):
        os.unlink(os.path.join(self.src, "index.html"))
        self.refused("index.html: there is none")

    def test_a_link_is_refused_and_not_followed(self):
        outside = os.path.join(self.tmp, "secret")
        tree(outside, {"key": "private"})
        os.symlink(outside, os.path.join(self.src, "linked"))
        os.symlink(os.path.join(outside, "key"), os.path.join(self.src, "about", "k.txt"))
        problems = self.refused("linked: a link", "about/k.txt: a link")
        self.assertEqual(len(problems), 2)

    def test_a_special_file_is_refused(self):
        os.mkfifo(os.path.join(self.src, "pipe"))
        self.refused("pipe: not a plain file or folder")

    def test_wordpress_names_at_the_top_are_refused(self):
        tree(self.src, {"wp-admin/index.html": "x", "WP-Content/a.css": "x",
                        "wp-login.html": "x", "index.php": "x", "xmlrpc.php": "x"})
        self.refused("wp-admin/: WordPress answers under this name",
                     "WP-Content/: WordPress", "wp-login.html: WordPress",
                     "index.php: WordPress", "xmlrpc.php: WordPress")

    def test_wp_names_below_the_top_are_the_sites_own(self):
        tree(self.src, {"blog/wp-content/a.css": "x"})
        self.assertIn("blog/wp-content/a.css", static_site.scan(self.src).files)

    def test_scripts_are_refused_anywhere(self):
        tree(self.src, {"a/b/shell.PHP": "x", "x.phtml": "x", "y.php7": "x",
                        "z.shtml": "x", "ok.php.txt": "fine"})
        problems = self.refused("a/b/shell.PHP: a script", "x.phtml", "y.php7", "z.shtml")
        self.assertEqual(len(problems), 4)

    def test_names_a_url_cannot_carry_are_refused(self):
        tree(self.src, {"a\\b.html": "x", "tab\there.html": "x"})
        self.refused("backslash", "control character")

    def test_not_a_folder(self):
        with self.assertRaises(static_site.PublishRefused):
            static_site.scan(os.path.join(self.src, "index.html"))

    def test_too_many_files(self):
        with unittest.mock.patch.object(static_site, "MAX_FILES", 3):
            self.refused("4 files: more than the 3")

    def test_the_conf_and_the_module_agree_on_what_is_reserved(self):
        self.assertTrue(static_site.reserved_top_level("wp-json"))
        self.assertTrue(static_site.reserved_top_level("Index.PHP"))
        self.assertFalse(static_site.reserved_top_level("wordpress"))
        self.assertFalse(static_site.reserved_top_level("index.html"))


class TestWriteTar(Sandbox):

    def test_the_tar_holds_what_was_listed_as_plain_members(self):
        found = static_site.scan(self.src)
        buf = io.BytesIO()
        static_site.write_tar(found, buf)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tf:
            members = {m.name: m for m in tf.getmembers()}
            self.assertEqual(sorted(members), sorted(
                found.files + found.dirs + [static_site.PAGES_MEMBER]))
            self.assertTrue(all(m.isdir() or m.isreg() for m in members.values()))
            self.assertEqual(tf.extractfile("about/index.html").read(), b"about")
            self.assertEqual(stat.S_IMODE(members["css/site.css"].mode), 0o644)

    def test_the_last_member_lists_the_pages_with_what_was_written(self):
        tree(self.src, {"notes/a b.html": "spaced", "old.HTM": "old"})
        found = static_site.scan(self.src)
        buf = io.BytesIO()
        self.assertEqual(static_site.write_tar(found, buf), 4)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tf:
            self.assertEqual(tf.getnames()[-1], static_site.PAGES_MEMBER)
            doc = json.loads(tf.extractfile(static_site.PAGES_MEMBER).read())
        self.assertEqual(doc["version"], 1)
        self.assertEqual(sorted(doc["pages"]),
                         ["/", "/about/", "/notes/a%20b.html", "/old.HTM"])
        self.assertEqual(doc["pages"]["/about/"], hashlib.sha256(b"about").hexdigest())
        self.assertEqual(doc["pages"]["/notes/a%20b.html"],
                         hashlib.sha256(b"spaced").hexdigest())

    def test_a_page_is_an_html_file_at_the_url_it_is_served_at(self):
        for rel, path in (("index.html", "/"), ("a/index.html", "/a/"),
                          ("a/b.html", "/a/b.html"), ("a/index.htm", "/a/index.htm"),
                          ("caf\u00e9.html", "/caf%C3%A9.html"),
                          ("feed.xml", ""), ("css/site.css", ""), ("html", "")):
            self.assertEqual(static_site.page_url_path(rel), path, rel)

    def test_the_pages_listed_are_capped_nearest_the_top_first(self):
        files = ["deep/er/x.html", "index.html", "b.html", "deep/y.html", "a.css"]
        with unittest.mock.patch.object(static_site, "MAX_WAYBACK_PAGES", 3):
            self.assertEqual(static_site.wayback_pages(files),
                             ["b.html", "index.html", "deep/y.html"])

    def test_a_file_swapped_for_a_link_after_the_check_is_not_published(self):
        found = static_site.scan(self.src)
        target = os.path.join(self.src, "feed.xml")
        os.unlink(target)
        os.symlink("/etc/hosts", target)
        with self.assertRaises(OSError):
            static_site.write_tar(found, io.BytesIO())


class TestPublish(Sandbox):

    def test_publish_puts_the_folder_at_the_root(self):
        record = self.publish()
        self.assertRegex(record["id"], static_site.GENERATION_ID_RE)
        self.assertEqual(os.path.dirname(self.live()),
                         os.path.join(self.volume, "generations"))
        self.assertEqual(os.path.basename(self.live()), record["id"])
        for rel, body in SITE.items():
            self.assertEqual(self.served(rel), body)
        self.assertFalse(os.path.exists(os.path.join(self.live(), "unsandboxed")))
        self.assertEqual((record["files"], record["sandboxed"]), (4, True))
        self.assertEqual(record["pages"], 2)
        with open(os.path.join(self.live(), static_site.PAGES_FILE)) as f:
            self.assertEqual(sorted(json.load(f)["pages"]), ["/", "/about/"])
        state = static_site.read_state(self.data_dir)
        self.assertEqual(state["current"], record["id"])
        self.assertEqual(state["generations"][0]["top_level"],
                         ["about", "css", "feed.xml", "index.html"])
        self.assertEqual(stat.S_IMODE(os.stat(static_site.state_path(self.data_dir)).st_mode),
                         0o600)
        self.assertTrue(any("published generation" in m for m in self.logged))

    def test_dot_files_never_reach_the_volume(self):
        tree(self.src, {".git/config": "secret", "about/.env": "secret"})
        record = self.publish()
        self.assertEqual(record["skipped"], [".git", "about/.env"])
        for root, dirs, files in os.walk(self.volume):
            self.assertFalse([n for n in dirs + files if n.startswith(".")], root)

    def test_unsandboxed_is_marked_beside_the_site(self):
        record = self.publish(unsandboxed=True)
        self.assertTrue(os.path.isfile(os.path.join(self.live(), "unsandboxed")))
        self.assertFalse(record["sandboxed"])

    def test_check_changes_nothing(self):
        record = self.publish(check=True)
        self.assertEqual(record["files"], 4)
        self.assertIsNone(self.live())
        self.assertEqual(os.listdir(self.volume), [])
        self.assertFalse(os.path.exists(static_site.state_path(self.data_dir)))

    def test_a_refused_folder_touches_no_container(self):
        os.symlink("/etc", os.path.join(self.src, "etc"))
        with self.assertRaises(static_site.PublishRefused):
            self.publish()
        self.assertEqual(self.calls(), "")

    def test_a_name_wordpress_uses_is_refused(self):
        tree(self.src, {"alice/index.html": "x", "Bob-Smith/index.html": "x"})
        with self.assertRaises(static_site.PublishRefused) as cm:
            self.publish()
        self.assertEqual(len(cm.exception.problems), 2)
        self.assertIn("alice: WordPress has a site or a user at /alice/",
                      cm.exception.problems[1] + cm.exception.problems[0])
        self.assertIsNone(self.live())

    def test_wordpress_not_answering_is_not_no_names(self):
        os.unlink(os.path.join(self.stub_dir, "users"))
        with self.assertRaises(static_site.Unavailable):
            self.publish()
        self.assertIsNone(self.live())

    def test_a_wordpress_front_page_is_never_replaced(self):
        self.answer("root-site", "yes\n")
        with self.assertRaises(static_site.PublishRefused) as cm:
            self.publish()
        self.assertIn("onionpress_root_site", cm.exception.problems[0])

    def test_not_running_and_an_older_image_are_said(self):
        os.unlink(os.path.join(self.stub_dir, "conf"))
        with self.assertRaises(static_site.Unavailable) as cm:
            self.publish()
        self.assertIn("does not serve static sites yet", str(cm.exception))
        self.answer("stopped", "")
        with self.assertRaises(static_site.Unavailable) as cm:
            self.publish()
        self.assertIn("not running", str(cm.exception))

    def test_a_second_publish_replaces_the_first_and_keeps_it(self):
        first = self.publish()
        tree(self.src, {"index.html": "<h1>second</h1>"})
        os.unlink(os.path.join(self.src, "feed.xml"))
        second = self.publish()
        self.assertEqual(self.served("index.html"), "<h1>second</h1>")
        self.assertFalse(os.path.exists(os.path.join(self.live(), "site", "feed.xml")))
        self.assertEqual(sorted(os.listdir(os.path.join(self.volume, "generations"))),
                         sorted([first["id"], second["id"]]))
        self.assertEqual([g["id"] for g in static_site.read_state(self.data_dir)["generations"]],
                         [second["id"], first["id"]])

    def test_only_the_newest_generations_are_kept(self):
        ids = [self.publish()["id"] for _ in range(static_site.KEEP_GENERATIONS + 2)]
        kept = ids[-static_site.KEEP_GENERATIONS:]
        self.assertEqual(sorted(os.listdir(os.path.join(self.volume, "generations"))),
                         sorted(kept))
        self.assertEqual(os.path.basename(self.live()), ids[-1])

    def test_a_failed_handoff_leaves_the_old_site(self):
        first = self.publish()
        # The volume refuses the next generation.
        os.chmod(os.path.join(self.volume, "generations"), 0o500)
        self.addCleanup(os.chmod, os.path.join(self.volume, "generations"), 0o700)
        with self.assertRaises(RuntimeError):
            self.publish()
        self.assertEqual(os.path.basename(self.live()), first["id"])
        self.assertEqual(static_site.read_state(self.data_dir)["current"], first["id"])

    def test_everything_runs_as_www_data(self):
        self.publish()
        for line in self.calls().splitlines():
            if "'exec'" in line:
                self.assertIn("'-u', 'www-data'", line)


class TestRollbackAndRemove(Sandbox):

    def two(self):
        first = self.publish()
        tree(self.src, {"index.html": "<h1>second</h1>"})
        return first, self.publish()

    def test_rollback_goes_to_the_one_before(self):
        first, _second = self.two()
        record = static_site.rollback("", self.data_dir, self.docker, self.log)
        self.assertEqual(record["id"], first["id"])
        self.assertEqual(self.served("index.html"), "<h1>home</h1>")
        self.assertEqual(static_site.read_state(self.data_dir)["current"], first["id"])

    def test_rollback_to_a_named_generation(self):
        _first, second = self.two()
        static_site.rollback("", self.data_dir, self.docker, self.log)
        static_site.rollback(second["id"], self.data_dir, self.docker, self.log)
        self.assertEqual(self.served("index.html"), "<h1>second</h1>")

    def test_rollback_refuses_what_it_does_not_know(self):
        self.publish()
        for gen_id in ("", "20200101T000000Z-00000000", "../../etc"):
            with self.assertRaises(static_site.PublishRefused):
                static_site.rollback(gen_id, self.data_dir, self.docker, self.log)

    def test_remove_gives_the_root_back_and_rollback_returns_the_site(self):
        record = self.publish()
        self.assertTrue(static_site.remove(self.data_dir, self.docker, self.log))
        self.assertIsNone(self.live())
        state = static_site.read_state(self.data_dir)
        self.assertEqual((state["current"], len(state["generations"])), (None, 1))
        self.assertFalse(static_site.remove(self.data_dir, self.docker, self.log))
        static_site.rollback("", self.data_dir, self.docker, self.log)
        self.assertEqual(os.path.basename(self.live()), record["id"])


class TestBackup(Sandbox):
    """The static site in a backup: what the owner is asked about
    (backup_facts), the copy (backup.stage_static_site) and its way back
    (backup.restore_static_site)."""

    def stage(self):
        staging = os.path.join(self.tmp, "staging")
        os.makedirs(staging)
        return staging, backup.stage_static_site(staging, self.log, data_dir=self.data_dir,
                                                 docker=self.docker)

    def test_no_static_site_is_nothing_to_ask_about(self):
        self.assertIsNone(static_site.backup_facts(self.data_dir, self.docker))
        self.publish()
        static_site.remove(self.data_dir, self.docker, self.log)
        self.assertIsNone(static_site.backup_facts(self.data_dir, self.docker))
        staging, fields = self.stage()
        self.assertIsNone(fields)
        self.assertEqual(os.listdir(staging), [])

    def test_a_stopped_site_is_nothing_to_ask_about(self):
        self.publish()
        self.answer("stopped", "")
        self.assertIsNone(static_site.backup_facts(self.data_dir, self.docker))

    def test_the_facts_are_the_live_generations(self):
        record = self.publish()
        self.assertEqual(static_site.backup_facts(self.data_dir, self.docker),
                         {"files": 4, "bytes": record["bytes"], "sandboxed": True})
        self.publish(unsandboxed=True)
        self.assertIs(static_site.backup_facts(self.data_dir, self.docker)["sandboxed"], False)

    def test_a_site_this_record_does_not_know_is_still_there_to_back_up(self):
        self.publish()
        os.unlink(static_site.state_path(self.data_dir))
        self.assertEqual(static_site.backup_facts(self.data_dir, self.docker),
                         {"files": None, "bytes": None, "sandboxed": True})

    def test_the_copy_is_the_served_files_read_as_www_data(self):
        self.publish()
        staging, fields = self.stage()
        self.assertEqual(fields, {"sandboxed": True, "files": 4})
        copy = os.path.join(staging, static_site.BACKUP_DIR)
        for rel, body in SITE.items():
            with open(os.path.join(copy, rel)) as f:
                self.assertEqual(f.read(), body)
        # The page list is the publish's to make again, not the backup's.
        self.assertFalse(os.path.exists(os.path.join(copy, static_site.PAGES_FILE)))
        self.assertIn("'-u', 'www-data', 'onionpress-wordpress', 'tar'", self.calls())

    def test_a_link_planted_in_the_volume_is_not_in_the_copy(self):
        self.publish()
        os.symlink("/etc/hosts", os.path.join(self.live(), "site", "hosts.html"))
        staging, fields = self.stage()
        copy = os.path.join(staging, static_site.BACKUP_DIR)
        self.assertFalse(os.path.lexists(os.path.join(copy, "hosts.html")))
        self.assertEqual(fields["files"], 4)

    def restored(self, metadata, sites=None, **files):
        """A backup's staging with the site (plus *files*), on an install
        that has none; returns restore_static_site's answer."""
        self.publish(unsandboxed=metadata.get("static_site", {}).get("sandboxed") is False)
        staging, _ = self.stage()
        tree(os.path.join(staging, static_site.BACKUP_DIR), files)
        shutil.rmtree(self.volume)
        os.makedirs(self.volume)
        os.unlink(static_site.state_path(self.data_dir))
        self.logged.clear()
        if sites:
            self.answer("sites", sites)
        return backup.restore_static_site(staging, metadata, self.log, docker=self.docker,
                                          data_dir=self.data_dir)

    def test_a_restore_publishes_the_copy_again(self):
        self.assertTrue(self.restored({"static_site": {"sandboxed": True, "files": 4}}))
        for rel, body in SITE.items():
            self.assertEqual(self.served(rel), body)
        self.assertFalse(os.path.exists(os.path.join(self.live(), "unsandboxed")))
        self.assertTrue(os.path.isfile(os.path.join(self.live(), static_site.PAGES_FILE)))
        self.assertEqual(static_site.status(self.data_dir, self.docker)["serving"], True)
        self.assertTrue(any("at the root again" in m for m in self.logged))

    def test_only_a_backup_that_says_unsandboxed_is_served_so(self):
        self.assertTrue(self.restored({"static_site": {"sandboxed": False}}))
        self.assertTrue(os.path.exists(os.path.join(self.live(), "unsandboxed")))

    def test_any_other_word_is_sandboxed(self):
        for value in ("no", 0, None):
            with self.subTest(value=value):
                self.assertTrue(self.restored({"static_site": {"sandboxed": value}}))
                self.assertFalse(os.path.exists(os.path.join(self.live(), "unsandboxed")))
                shutil.rmtree(os.path.join(self.tmp, "staging"))

    def test_a_backup_that_does_not_say_it_holds_one_publishes_nothing(self):
        self.assertFalse(self.restored({}))
        self.assertIsNone(self.live())

    def test_a_name_wordpress_has_does_not_stop_the_restore(self):
        # The backup was of that state; `site status` goes on warning.
        self.assertTrue(self.restored({"static_site": {"sandboxed": True}},
                                      sites="/\n/about/\n"))
        self.assertEqual(static_site.status(self.data_dir, self.docker)["collisions"], ["about"])

    def test_a_copy_with_a_script_is_a_warning_and_no_site(self):
        self.assertFalse(self.restored({"static_site": {"sandboxed": True}},
                                       **{"shell.php": "<?php"}))
        self.assertIsNone(self.live())
        self.assertTrue(any(m.startswith("WARNING: the backup's static site was not put back")
                            and "shell.php" in m and "onionpress site publish" in m
                            for m in self.logged), self.logged)

    def test_an_older_image_is_a_warning_and_no_failure(self):
        os.unlink(os.path.join(self.stub_dir, "conf"))
        staging = os.path.join(self.tmp, "staging")
        tree(os.path.join(staging, static_site.BACKUP_DIR), SITE)
        self.assertFalse(backup.restore_static_site(
            staging, {"static_site": {"sandboxed": True}}, self.log, docker=self.docker,
            data_dir=self.data_dir))
        self.assertTrue(any("was not put back" in m for m in self.logged))

    def test_who_takes_it_and_who_never_does(self):
        cli_src = _read_src("cli.py")
        owner = cli_src[cli_src.index("    def cmd_backup("):cli_src.index("    def cmd_restore_check(")]
        self.assertIn("include_static_site=take_site", owner)
        page = cli_src[cli_src.index("def cmd_settings_page_backup("):
                       cli_src.index("def cmd_settings_page_restore(")]
        self.assertIn("include_static_site=False", page)
        backup_src = _read_src("backup.py")
        in_place = backup_src[backup_src.index("def restore_from_backup("):
                              backup_src.index("def _restore_backup_key(")]
        self.assertIn("static_site_too=not through_wordpress", in_place)
        artifacts = backup_src[backup_src.index("def restore_container_artifacts("):
                               backup_src.index("# ─── Restoring OnionHome's name registry")]
        self.assertLess(artifacts.index("if static_site_too:"),
                        artifacts.index("restore_static_site(staging, metadata"))
        self.assertIn("STATIC_SITE_THROUGH_WORDPRESS_NOTE", artifacts)


def _read_src(name):
    with open(os.path.join(os.path.dirname(os.path.abspath(static_site.__file__)), name),
              encoding="utf-8") as f:
        return f.read()


class TestStatus(Sandbox):

    def test_nothing_published(self):
        doc = static_site.status(self.data_dir, self.docker)
        self.assertEqual((doc["published"], doc["current"], doc["serving"]),
                         (False, None, False))

    def test_published_and_served(self):
        record = self.publish()
        doc = static_site.status(self.data_dir, self.docker)
        self.assertEqual((doc["published"], doc["current"], doc["serving"], doc["sandboxed"],
                          doc["collisions"]), (True, record["id"], True, True, []))

    def test_a_name_taken_in_wordpress_later_is_a_collision(self):
        self.publish()
        self.answer("sites", "/\n/alice/\n/about/\n")
        self.assertEqual(static_site.status(self.data_dir, self.docker)["collisions"], ["about"])

    def test_a_volume_that_lost_the_site_says_so(self):
        self.publish()
        os.unlink(os.path.join(self.volume, "current"))
        self.assertIs(static_site.status(self.data_dir, self.docker)["serving"], False)

    def test_stopped_is_unknown_not_no(self):
        self.publish()
        self.answer("stopped", "")
        doc = static_site.status(self.data_dir, self.docker)
        self.assertEqual((doc["published"], doc["serving"], doc["collisions"]),
                         (True, None, None))

    def test_a_damaged_record_is_the_empty_one(self):
        with open(static_site.state_path(self.data_dir), "w") as f:
            f.write('{"current": "x", "generations": [{"id": "../x"}, 7]}')
        self.assertEqual(static_site.read_state(self.data_dir),
                         {"current": None, "generations": []})


class TestCommand(Sandbox):

    def run_command(self, *argv, **flags):
        args = argparse.Namespace(site_command=argv[0], json=False, **flags)
        out, err = io.StringIO(), io.StringIO()
        rc = static_site.run_site_command(args, self.data_dir, self.docker, self.log,
                                          out=out, err=err)
        return rc, out.getvalue(), err.getvalue()

    def publish_args(self, **over):
        return {"folder": self.src, "unsandboxed": False, "check": False, **over}

    def test_publish_then_status_in_words(self):
        tree(self.src, {".DS_Store": "x"})
        rc, out, _ = self.run_command("publish", **self.publish_args())
        self.assertEqual(rc, 0)
        self.assertIn("Published 4 files", out)
        self.assertIn("Left out 1 dot-file(s) and folder(s): .DS_Store", out)
        self.assertIn("/wp-admin/", out)
        rc, out, _ = self.run_command("status")
        self.assertEqual(rc, 0)
        self.assertIn("being served", out)
        self.assertNotIn("NOT", out)

    def test_publish_in_json(self):
        args = argparse.Namespace(site_command="publish", json=True, **self.publish_args())
        out = io.StringIO()
        self.assertEqual(static_site.run_site_command(args, self.data_dir, self.docker,
                                                      self.log, out=out), 0)
        doc = json.loads(out.getvalue())
        self.assertEqual((doc["ok"], doc["files"], doc["checked_only"], doc["sandboxed"]),
                         (True, 4, False, True))

    def test_a_refusal_names_every_path_and_exits_3(self):
        tree(self.src, {"wp-admin/x.html": "x", "alice/index.html": "x"})
        rc, _, err = self.run_command("publish", **self.publish_args())
        self.assertEqual(rc, 3)
        self.assertIn("wp-admin/: WordPress answers under this name", err)
        args = argparse.Namespace(site_command="publish", json=True, **self.publish_args())
        out = io.StringIO()
        self.assertEqual(static_site.run_site_command(args, self.data_dir, self.docker,
                                                      self.log, out=out), 3)
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["error"], "refused")
        self.assertEqual(len(doc["problems"]), 1)

    def test_not_running_exits_3(self):
        self.answer("stopped", "")
        rc, _, err = self.run_command("publish", **self.publish_args())
        self.assertEqual((rc, "not running" in err), (3, True))
        rc, _, _ = self.run_command("remove")
        self.assertEqual(rc, 3)

    def test_status_warns_of_a_later_collision(self):
        self.run_command("publish", **self.publish_args())
        self.answer("users", "user_login,user_nicename\ncss,css\n")
        _, out, _ = self.run_command("status")
        self.assertIn("WARNING: /css/ of the static site hides", out)

    def test_rollback_and_remove_answers(self):
        self.run_command("publish", **self.publish_args())
        rc, _, err = self.run_command("rollback", generation="")
        self.assertEqual((rc, "no other generation" in err), (3, True))
        rc, out, _ = self.run_command("remove")
        self.assertEqual((rc, "WordPress answers there again" in out), (0, True))
        rc, out, _ = self.run_command("remove")
        self.assertEqual((rc, "No static site was published" in out), (0, True))
        rc, out, _ = self.run_command("status")
        self.assertIn("No static site is published", out)


class TestOnionnameSet(Sandbox):
    """An onionname a published folder would hide is refused before
    OnionHome is asked (the other direction of publish's check)."""

    def setUp(self):
        super().setUp()
        self.publish()
        self.paths = unittest.mock.Mock(data_dir=self.data_dir,
                                        config_file=os.path.join(self.data_dir, "config"))
        self.registrar = unittest.mock.Mock()

    def _set(self, name, json_output=False):
        out = io.StringIO()
        rc = app_commands.onionname_set(name, self.paths, fake_docker.no_docker(self),
                                        "linux", self.log, json_output=json_output, out=out,
                                        registrar=self.registrar)
        return rc, out.getvalue()

    def test_a_hidden_name_is_refused(self):
        for name in ("about", "About", "css"):
            rc, out = self._set(name)
            self.assertEqual(rc, 2)
            self.assertIn("static site published at the root", out)
        rc, out = self._set("about", json_output=True)
        self.assertEqual((rc, json.loads(out)["name"]), (2, "about"))
        self.registrar.register.assert_not_called()
        self.assertFalse(os.path.exists(self.paths.config_file))

    def test_only_the_live_generation_counts(self):
        self.assertTrue(static_site.hidden_by_site("about", self.data_dir))
        self.assertFalse(static_site.hidden_by_site("carol", self.data_dir))
        static_site.remove(self.data_dir, self.docker, self.log)
        self.assertFalse(static_site.hidden_by_site("about", self.data_dir))


if __name__ == "__main__":
    unittest.main()
