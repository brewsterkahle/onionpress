#!/usr/bin/env python3
"""`onionpress daemon` (onionpress.daemon, issue #367, CLI-first phase 3):
the Mac's loops out of the menubar, as a per-user launchd agent, and the
menubar as a view of its state file.

Run with stubs: a fake Docker (canned answers by argv prefix), a fake
HealthChecker, a recorded launcher. No docker, no launchctl (patched), no
network. DOCKER_HOST points at nothing in the suite anyway.
"""
import ast
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))

from onionpress import daemon as op_daemon  # noqa: E402
from onionpress import daemon_client as op_daemon_client  # noqa: E402
from onionpress import config as op_config  # noqa: E402
from onionpress import status_writer  # noqa: E402
from onionpress.docker import DockerResult  # noqa: E402
from onionpress.platform import OS, resolve_paths  # noqa: E402

ADDR = "a" * 56 + ".onion"
HC = "h" * 56 + ".onion"


def _read(rel):
    with open(os.path.join(PROJECT_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _methods(src):
    tree = ast.parse(src)
    cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OnionPressApp"][0]
    return {n.name: ast.get_source_segment(src, n)
            for n in cls.body if isinstance(n, ast.FunctionDef)}


# The UI processes' code: the menubar and the windows it opens.
UI_SOURCES = {"menubar": "src/menubar.py",
              "onionpress.setup_window": "src/onionpress/setup_window.py",
              "onionpress.settings_ui": "src/onionpress/settings_ui.py"}

# Run in a fresh interpreter: AppKit, rumps and objc are stand-ins (any
# attribute is a class or a pass-through decorator), so the UI modules
# import headless, without PyObjC and without touching the window server;
# prints the onionpress modules the imports loaded.
_UI_IMPORT_PROBE = r"""
import importlib, json, sys, types

class _Meta(type):
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Stub

class _Stub(metaclass=_Meta):
    def __init__(self, *a, **k):
        pass
    def __call__(self, *a, **k):
        return _Stub()
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Stub()

def _decorator(*a, **k):
    if len(a) == 1 and callable(a[0]) and not k:
        return a[0]
    return lambda f: f

class _Mod(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Stub if name[:1].isupper() else _decorator

for name in ("rumps", "AppKit", "objc", "Foundation", "Quartz",
             "PyObjCTools", "PyObjCTools.AppHelper"):
    sys.modules[name] = _Mod(name)
sys.path.insert(0, sys.argv[1])
for target in sys.argv[2:]:
    importlib.import_module(target)
print(json.dumps(sorted(m for m in sys.modules
                        if m == "onionpress" or m.startswith("onionpress."))))
"""


def _named_onionpress_modules(rel):
    """Every onionpress module *rel* names in an import statement, at the
    top or inside a function (a lazy import still runs in that process)."""
    names = set()
    for node in ast.walk(ast.parse(_read(rel))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names if a.name.startswith("onionpress."))
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: inside the onionpress package
                base = "onionpress" + (f".{node.module}" if node.module else "")
            elif node.module and (node.module == "onionpress"
                                  or node.module.startswith("onionpress.")):
                base = node.module
            else:
                continue
            names.add(base)
            if base == "onionpress":
                names.update(f"onionpress.{a.name}" for a in node.names)
    names.discard("onionpress")
    return names


_UI_CLOSURE = []


def ui_import_closure():
    """The onionpress modules a UI process loads: the closure of importing
    menubar, setup_window and settings_ui, and every onionpress module they
    import lazily, in a subprocess (issue #475). Cached: one run per suite."""
    if not _UI_CLOSURE:
        targets = set(UI_SOURCES)
        for rel in UI_SOURCES.values():
            targets |= _named_onionpress_modules(rel)
        env = dict(os.environ, DOCKER_HOST="unix:///var/empty/no-docker-for-tests.sock")
        r = subprocess.run([sys.executable, "-c", _UI_IMPORT_PROBE,
                            os.path.join(PROJECT_ROOT, "src"), *sorted(targets)],
                           capture_output=True, text=True, timeout=120, env=env,
                           cwd=PROJECT_ROOT)
        if r.returncode != 0:
            raise AssertionError(f"importing the UI modules failed:\n{r.stderr}")
        _UI_CLOSURE.append(frozenset(json.loads(r.stdout.strip().splitlines()[-1])))
    return _UI_CLOSURE[0]


class FakeDocker:
    """Answers `docker <argv>` from a table of prefixes; records calls."""

    docker_bin = "/x/docker"
    env = {"DOCKER_HOST": "unix:///nowhere"}

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def _answer(self, args):
        key = " ".join(str(a) for a in args)
        for prefix in sorted(self.answers, key=len, reverse=True):
            if key == prefix or key.startswith(prefix + " "):
                out = self.answers[prefix]
                if callable(out):
                    out = out(args)
                if isinstance(out, tuple):
                    rc, text = out
                else:
                    rc, text = 0, out
                return DockerResult(returncode=rc, stdout=text, stderr="")
        return DockerResult(returncode=1, stdout="", stderr="no such answer")

    def run(self, args, timeout=30, check=False, input=None, extra_env=None, quiet=False,
            binary=False):
        self.calls.append((list(str(a) for a in args), input))
        return self._answer(args)

    def popen(self, args, *, extra_env=None, **kwargs):
        """A real subprocess.Popen on this fake's binary and environment:
        the log capture tests patch subprocess.Popen and read its argv."""
        return subprocess.Popen([self.docker_bin, *(str(a) for a in args)],
                                env={**self.env, **(extra_env or {})}, **kwargs)

    def exec(self, container, command, timeout=30, check=False, input=None,
             quiet=False, user=None, extra_env=None):
        args = ["exec", container, *(command if isinstance(command, list) else [command])]
        self.calls.append((args, input))
        return self._answer(args)

    def wp(self, *args, timeout=30, check=False, quiet=False, **kw):
        """wp-cli as www-data (status_writer.wp_installed asks `wp core
        is-installed`): answered under the "wp ..." prefix."""
        argv = ["wp", *args]
        self.calls.append((argv, None))
        return self._answer(argv)


class FakeHealth:
    def __init__(self, *, bootstrapped=(True, 100), hostname=ADDR, internal=True,
                 external=(True, "200"), wordpress=True, internet=True):
        self.bootstrapped = bootstrapped
        self.hostname = hostname
        self.internal = internal
        self.external = external
        self.wordpress = wordpress
        self.internet = internet
        self.last_probe = {}

    def check_wordpress_external(self, wp_port, log=True):
        return self.wordpress

    def check_tor_hostname(self, expected=""):
        return self.hostname

    def check_tor_bootstrap(self):
        return self.bootstrapped

    def check_internal_connectivity(self):
        return self.internal

    def check_external_reachability(self, address):
        return self.external

    def check_internet_connectivity(self):
        return self.internet

    def network_reachable(self):
        return self.internet

    def check_vm_wedge(self):
        return None


class _DaemonCase(unittest.TestCase):
    # The platform under test (the daemon's os_name seam, issue #407):
    # tests/test_linux_daemon.py runs the same harness as Linux.
    OS_NAME = OS.MACOS

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="op-daemon-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.makedirs(os.path.join(self.dir, "colima"))
        with open(os.path.join(self.dir, "colima", ".initialized"), "w") as f:
            f.write("1")
        with open(os.path.join(self.dir, "config"), "w") as f:
            f.write("REGISTER_WITH_ONIONHEAVEN=no\nSHARE_ANALYTICS_WITH_ONIONHOME=no\n")
        self.paths = resolve_paths(data_dir=self.dir, app_bundle="")
        self.docker = FakeDocker({
            "info": "ok",
            "ps -a --filter label=com.docker.compose.project":
                "onionpress-tor\trunning\tdocker\nonionpress-wordpress\trunning\tdocker\n"
                "onionpress-db\trunning\tdocker\nonionheaven\trunning\tdocker\n",
            "ps --format {{.Names}}\t{{.State}} --filter name=onionpress":
                "onionpress-tor\trunning\nonionpress-wordpress\trunning\n",
            "ps --format {{.Names}} --filter name=onionheaven-takeover": "",
            "images --format {{.Repository}}": "ghcr.io/x/onionpress-wordpress\nmariadb\nghcr.io/x/onionpress-tor\n",
            "exec onionpress-tor cat /var/lib/tor/hidden_service/wordpress/hostname": ADDR + "\n",
            "exec onionpress-tor cat /var/lib/tor/hidden_service/healthcheck/hostname": HC + "\n",
            "exec onionpress-wordpress sh -c test -f /var/lib/onionpress/.upload-analytics && rm /var/lib/onionpress/.upload-analytics": (1, ""),
            "exec -u www-data": "",
            "exec -i -u www-data": "",
        })
        self.health = FakeHealth()
        self.launcher_calls = []
        self.launcher_answers = {}
        # The platform under test, wherever the tests run: the daemon's
        # os_name and the status writer's platform seam (#523).
        patcher = mock.patch.object(status_writer, "detect_os", return_value=self.OS_NAME)
        patcher.start()
        self.addCleanup(patcher.stop)
        status_writer._BOOT_TIME.clear()
        self.addCleanup(status_writer._BOOT_TIME.clear)
        self.d = op_daemon.Daemon(self.paths, version="9.9", launcher_script="/x/onionpress",
                                  docker=self.docker, health_checker=self.health,
                                  os_name=self.OS_NAME)
        # Nothing that forks, binds or sleeps for real.
        self.d.caffeine = mock.Mock()
        self.d.start_onion_proxy = lambda: None
        self.d.start_web_log_capture = lambda: None
        self.d.start_container_log_capture = lambda: None
        self.d.start_clearnet_log_capture = lambda: None
        self.d.stop_web_log_capture = lambda: None
        self.d.stop_container_log_capture = lambda: None
        self.proxy_stopped = False

        def _stop_proxy():
            self.proxy_stopped = True
        self.d.stop_onion_proxy = _stop_proxy
        self.d._hub_loops = lambda: None
        self.d._resync_ports = lambda: None
        self.d.run_launcher = self._run_launcher
        # No real CLI subprocess either: a pass's archive.org-keys thread
        # ran `onionpress --data-dir <this dir> ensure-archive-s3-keys`,
        # whose port resolution removed the .previous-port-offset a later
        # _shutdown had written (seen on the macOS runner, PR #565).
        self.cli_calls = []
        self.d.run_cli = self._run_cli
        self.d._settings_page_thread_sync = True

    def _run_launcher(self, args, timeout=60, env=None):
        self.launcher_calls.append(list(args))
        rc, out = self.launcher_answers.get(args[0], (0, ""))
        return rc, out

    def _run_cli(self, args, timeout=60):
        self.cli_calls.append(list(args))
        return 0, ""

    def state(self):
        return op_daemon.read_state(self.dir)

    def tick(self):
        self.d.check_status()
        # the settings-page run is a thread: let it finish
        for _ in range(50):
            if not self.d._settings_page_busy:
                break
            time.sleep(0.02)


class TestSetupCompleteNeedsAnInstalledWordPress(_DaemonCase):
    """The start brings Tor up before setup, so a ready site can be one
    nobody has set up. The daemon's `.setup_complete` is for an installed
    WordPress only: with the marker the menubar shows no setup window
    again (found live: a first run whose setup window timed out was left
    marked complete, and Tor Browser opened on the refused installer)."""

    def _marker(self):
        return os.path.join(self.dir, ".setup_complete")

    def test_not_written_while_wordpress_is_not_installed(self):
        self.docker.answers["wp core is-installed"] = (1, "")
        self.tick()
        self.assertTrue(self.state()["is_ready"])
        self.assertFalse(os.path.exists(self._marker()))
        self.tick()
        self.assertFalse(os.path.exists(self._marker()))

    def test_written_on_the_ready_pass_that_finds_it_installed(self):
        self.docker.answers["wp core is-installed"] = (1, "")
        self.tick()
        self.assertFalse(os.path.exists(self._marker()))
        # Setup ran: the site was ready all along, no new transition.
        self.docker.answers["wp core is-installed"] = (0, "")
        self.tick()
        self.tick()
        self.assertTrue(self.state()["is_ready"])
        self.assertTrue(os.path.exists(self._marker()))

    def test_an_unknown_answer_writes_nothing(self):
        self.d._wp_installed = None
        self.d.check_wp_installed = lambda: None
        self.d._mark_setup_complete_once_installed()
        self.assertFalse(os.path.exists(self._marker()))
        self.d.check_wp_installed = lambda: True
        self.d._mark_setup_complete_once_installed()
        self.assertTrue(os.path.exists(self._marker()))

    def test_the_one_writer_in_the_daemon(self):
        src = _read("src/onionpress/daemon.py")
        self.assertEqual(src.count('self._marker(".setup_complete")'), 1)
        body = src[src.index("def _mark_setup_complete_once_installed"):]
        body = body[:body.index("\n    def ", 10)]
        self.assertIn('self._marker(".setup_complete")', body)
        self.assertIn("if installed is not True:", body)


class TestStatusPass(_DaemonCase):

    def test_a_running_ready_stack_lands_in_the_state_file(self):
        self.docker.answers["wp core is-installed"] = ""       # an installed site
        self.tick()
        s = self.state()
        self.assertEqual(s["pid"], os.getpid())
        self.assertTrue(s["is_running"])
        self.assertTrue(s["is_ready"])
        self.assertEqual(s["onion_address"], ADDR)
        self.assertEqual(s["healthcheck_address"], HC)
        self.assertEqual(s["display_state"], "available")
        self.assertEqual(s["bootstrap_pct"], 100)
        self.assertTrue(s["runtime_ready"])
        self.assertTrue(s["wordpress_up"])
        self.assertEqual(s["images_present"], {"wordpress": True, "mariadb": True, "tor": True})
        self.assertEqual(s["ports"]["wp"], self.d.wp_port)
        # The address is cached for the next launch, .setup_complete written
        self.assertEqual(op_config.cached_onion_address(self.dir), ADDR)
        self.assertTrue(os.path.exists(os.path.join(self.dir, ".setup_complete")))
        self.assertTrue(op_daemon.state_is_fresh(s))
        # caffeinate follows the running stack
        self.d.caffeine.start.assert_called()

    def test_status_json_is_written_as_www_data(self):
        self.tick()
        puts = [c for c in self.docker.calls if c[0][:3] == ["exec", "-i", "-u"]
                or (c[0][0] == "exec" and "-u" in c[0][:4])]
        names = " ".join(" ".join(c[0]) for c in puts)
        for name in ("status.json", "version", "config-current.json"):
            self.assertIn(f"/var/lib/onionpress/{name}", names)
        status_put = next(c for c in puts if "status.json" in " ".join(c[0]))
        doc = json.loads(status_put[1])
        self.assertEqual(doc["state"], "running")
        self.assertEqual(doc["onion_address"], ADDR)
        self.assertEqual(doc["platform"], "macos")
        self.assertLessEqual(set(doc), op_daemon.redact.WORDPRESS_STATUS_KEYS)
        # One writer for both platforms (#523): the fields Linux's tray
        # reads are gathered here too, and the state file carries the
        # whole status document.
        full = self.d._last_status_payload
        for key in ("wp_installed", "onboarded", "mkp224o_available", "wayback_queue_count",
                    "vanity_in_progress", "serving_from_wayback", "wp_admin_password_path", "wp_port"):
            self.assertIn(key, full)
        self.assertEqual(full["wp_port"], self.d.wp_port)
        self.assertEqual(full["containers"], {"onionpress-tor": "running", "onionpress-wordpress": "running",
                                              "onionpress-db": "running", "onionheaven": "running"})
        self.assertEqual(self.state()["status"], full)
        with open(os.path.join(self.dir, "status.json")) as f:
            self.assertEqual(json.load(f), full)

    def test_the_tick_runs_handle_action_once_at_a_time(self):
        self.launcher_answers["handle-action"] = (0, '{"handled": null}\n')
        self.tick()
        self.assertEqual([c for c in self.launcher_calls if c[0] == "handle-action"],
                         [["handle-action", "--json"]])

    def test_a_pending_question_goes_into_the_state_not_an_answer(self):
        question = {"confirm": "address-change", "action": "import-key-file",
                    "current": ADDR, "new": "b" * 56 + ".onion"}
        # handle-action exits 0 with the question (its first run is the check)
        self.launcher_answers["handle-action"] = (0, json.dumps(question) + "\n")
        self.tick()
        s = self.state()
        self.assertEqual(s["pending_question"]["confirm"], "address-change")
        self.assertEqual(s["pending_question"]["new"], "b" * 56 + ".onion")
        # The daemon never answers for the person at the Mac
        for call in self.launcher_calls:
            self.assertNotIn("--confirmed", call)
            self.assertNotIn("--cancel", call)
        # Answered elsewhere: the next plain run finds nothing pending
        self.launcher_answers["handle-action"] = (0, '{"handled": null}\n')
        self.tick()
        self.assertIsNone(self.state()["pending_question"])

    def test_a_failed_handle_action_is_said_once_an_hour(self):
        self.launcher_answers["handle-action"] = (1, "boom\n")
        self.tick()
        self.assertIn("handle-action failed", self.state()["settings_page_error"])

    def test_not_running_is_stopped_and_everything_resets(self):
        self.tick()
        self.docker.answers["ps -a --filter label=com.docker.compose.project"] = \
            "onionpress-tor\texited\tdocker\nonionpress-wordpress\trunning\tdocker\n"
        self.tick()
        s = self.state()
        self.assertFalse(s["is_running"])
        self.assertFalse(s["is_ready"])
        self.assertEqual(s["display_state"], "stopped")
        self.assertEqual(s["healthcheck_address"], "")
        self.assertEqual(s["onion_address"], ADDR)       # the cached address stays visible
        self.assertEqual(s["status"]["state"], "stopped")  # the status document too (#523)
        self.assertEqual(s["status"]["containers"], {"onionpress-tor": "exited",
                                                     "onionpress-wordpress": "running"})
        self.d.caffeine.stop.assert_called()
        self.assertIn("Service stopped", "".join(self._log_text()))
        self.assertTrue(self.proxy_stopped)

    def _log_text(self):
        logs = os.path.join(self.dir, "logs")
        out = []
        for name in sorted(os.listdir(logs)):
            if name.startswith("onionpress-"):
                with open(os.path.join(logs, name)) as f:
                    out.append(f.read())
        return out

    def test_the_probe_failing_twice_goes_yellow_and_feeds_the_trigger(self):
        self.tick()
        self.assertTrue(self.d.is_ready)
        self.health.external = (False, "000:rc=28")
        self.tick()
        self.assertTrue(self.d.is_ready, "one failure is transient")
        self.tick()
        self.assertFalse(self.d.is_ready)
        s = self.state()
        self.assertEqual(s["display_state"], "starting")
        self.assertIsNotNone(s["yellow_since"])
        self.assertEqual(s["probe"]["code"], "000:rc=28")
        self.assertIsNotNone(self.d._recovery.trigger.failing_since)

    def test_time_offline_does_not_count_towards_stuck(self):
        """#139: after a long outage the daemon read "stuck" (Slow to
        connect) as soon as the network came back."""
        self.tick()
        self.health.internet = False
        self.tick()
        self.assertEqual(self.state()["display_state"], "offline")
        self.d._yellow_since -= 3600
        self.health.internet = True
        self.health.external = (False, "000:rc=28")
        self.tick()
        self.assertEqual(self.state()["display_state"], "starting")

    def test_the_daemon_runs_the_shared_recovery_step(self):
        """Issue #480: one #266 driver. The daemon's trigger is a
        reachability.RecoveryWindow's, and a due request reaches the
        watchdog through it (or only the log with
        REPUBLISH_ON_UNREACHABLE=no)."""
        from onionpress.health import RepublishTrigger
        from onionpress.reachability import RecoveryWindow
        self.assertIsInstance(self.d._recovery, RecoveryWindow)
        self.d._recovery.trigger = RepublishTrigger(failing_for=0, fast_for=0, cooldown=0)
        self.tick()
        self.health.external = (False, "000:rc=28")
        with mock.patch("onionpress.launcher_ops.request_watchdog_republish",
                        return_value="requested") as req:
            self.tick()
        req.assert_called_once()
        self.assertEqual(req.call_args.args[1], "onionpress-tor")
        with open(os.path.join(self.dir, "config"), "a") as f:
            f.write("REPUBLISH_ON_UNREACHABLE=no\n")
        with mock.patch("onionpress.launcher_ops.request_watchdog_republish") as req:
            self.tick()
        req.assert_not_called()
        self.assertIn("log-only", "".join(self._log_text()))

    def test_daemon_offline_holds_the_probe_until_the_stack_is_down(self):
        """`daemon offline` (the launcher's stop) holds the probe: the
        containers going down fail every probe, which is no evidence
        about the onion service, so no failure path runs and nothing
        counts towards a republish. The first pass that sees the stack
        down lifts the hold."""
        self.tick()
        self.assertTrue(self.d.is_ready)
        self.d._offline_now()
        self.health.external = (False, "000:rc=137")
        self.health.check_external_reachability = mock.Mock(return_value=(False, "000:rc=137"))
        self.d._recovery.trigger.reset = mock.Mock()
        self.tick()
        self.tick()
        self.health.check_external_reachability.assert_not_called()
        self.d._recovery.trigger.reset.assert_called()
        self.assertIsNone(self.d._recovery.trigger.failing_since)
        self.assertTrue(self.d.is_ready, "a stop is not a failing probe")
        self.docker.answers["ps -a --filter label=com.docker.compose.project"] = \
            "onionpress-tor\texited\tdocker\nonionpress-wordpress\texited\tdocker\n"
        self.tick()
        self.assertFalse(self.d._stopping)
        self.docker.answers["ps -a --filter label=com.docker.compose.project"] = \
            "onionpress-tor\trunning\tdocker\nonionpress-wordpress\trunning\tdocker\n"
        self.tick()                                   # the next start probes again
        self.health.check_external_reachability.assert_called()

    def test_a_probe_running_when_the_stop_begins_counts_for_nothing(self):
        self.tick()

        def _stop_lands_mid_probe(address):
            self.d._offline_now()
            return (False, "000:rc=137")
        self.health.check_external_reachability = _stop_lands_mid_probe
        self.tick()
        self.tick()
        self.assertIsNone(self.d._recovery.trigger.failing_since)
        self.assertTrue(self.d.is_ready)

    def test_the_stop_hold_ends_after_its_cap(self):
        """A stop that never took the stack down (it failed, or a restart
        came back between two passes) holds the probe no longer than
        STOP_HOLD_SECONDS; a wake lifts it too."""
        self.tick()
        self.d._offline_now()
        self.assertTrue(self.d._stop_hold())
        self.d._stopping_since -= op_daemon.STOP_HOLD_SECONDS + 1
        self.assertFalse(self.d._stop_hold())
        self.assertFalse(self.d._stopping)
        self.d._offline_now()
        with mock.patch("onionpress.launcher_ops.signal_watchdog", return_value=True):
            self.d.handle_wake()
        self.assertFalse(self.d._stop_hold())

    def test_no_internet_is_offline_and_resets_the_window(self):
        self.tick()
        self.health.internet = False
        self.d._recovery.trigger.reset = mock.Mock()
        self.tick()
        s = self.state()
        self.assertFalse(s["has_internet"])
        self.assertEqual(s["display_state"], "offline")
        self.d._recovery.trigger.reset.assert_called()

    def test_the_config_marker_is_taken_by_the_daemon(self):
        op_config.note_config_changed(self.dir, ["PREVENT_SLEEP"])
        self.tick()
        self.assertEqual(op_config.take_config_changes(self.dir), [])
        self.d.caffeine.stop.assert_called()

    def test_upload_trigger_marker_starts_an_upload(self):
        with open(os.path.join(self.dir, op_daemon.UPLOAD_TRIGGER_MARKER), "w") as f:
            f.write("1")
        with mock.patch.object(self.d, "_manual_analytics_upload") as upload:
            self.tick()
            for _ in range(50):
                if upload.called:
                    break
                time.sleep(0.02)
        upload.assert_called_once()
        self.assertFalse(os.path.exists(os.path.join(self.dir, op_daemon.UPLOAD_TRIGGER_MARKER)))

    def test_port_conflict_is_reported_only_while_not_running(self):
        self.docker.answers["ps -a --filter label=com.docker.compose.project"] = ""
        with mock.patch.object(self.d, "check_port_conflict", return_value=[8080, 9050]):
            self.tick()
        self.assertEqual(self.state()["port_conflict"], [8080, 9050])
        self.docker.answers["ps -a --filter label=com.docker.compose.project"] = \
            "onionpress-tor\trunning\tdocker\n"
        self.tick()
        self.assertEqual(self.state()["port_conflict"], [])

    def test_no_port_conflict_while_docker_does_not_answer(self):
        # a timed-out `docker ps` reads as not running, but the stack may be
        # up and holding its own ports: no "Cannot Start" dialog on a blip
        self.docker.answers["ps -a --filter label=com.docker.compose.project"] = (-1, "")
        with mock.patch.object(self.d, "check_port_conflict", return_value=[8080, 9050]) as check:
            self.tick()
        check.assert_not_called()
        self.assertEqual(self.state()["port_conflict"], [])

    def test_a_crash_in_a_pass_still_publishes(self):
        self.d._full_health_pass = mock.Mock(side_effect=RuntimeError("x"))
        self.tick()
        self.assertTrue(os.path.exists(op_daemon.state_path(self.dir)))
        self.assertFalse(self.d.checking)


class TestPorts(_DaemonCase):
    """Issue #476: the daemon's ports are one PortConfig (self.ports);
    _apply_ports replaces it, exports it to the environment the launcher
    inherits and keeps onion_proxy's defaults in step."""

    def test_apply_ports_moves_all_of_them_together(self):
        from onionpress import onion_proxy
        for name in ("PROXY_PORT", "PHP_PROXY_PORT"):
            self.addCleanup(setattr, onion_proxy, name, getattr(onion_proxy, name))
        pc = op_config.PortConfig.from_offset(10000)
        with mock.patch.dict(os.environ):
            self.d._apply_ports(pc)
            self.assertEqual(os.environ["ONIONPRESS_PORT_OFFSET"], "10000")
            self.assertEqual(os.environ["ONIONPRESS_WP_PORT"], "18080")
            self.assertEqual(os.environ["ONIONPRESS_SOCKS_PORT"], "19050")
            self.assertEqual(os.environ["ONIONPRESS_PROXY_PORT"], "19077")
        self.assertIs(self.d.ports, pc)
        self.assertEqual((self.d.port_offset, self.d.wp_port, self.d.socks_port,
                          self.d.proxy_port), (10000, 18080, 19050, 19077))
        self.assertEqual((onion_proxy.PROXY_PORT, onion_proxy.PHP_PROXY_PORT),
                         (19077, 18080))

    def test_the_port_attributes_are_views(self):
        with self.assertRaises(AttributeError):
            self.d.wp_port = 1


class TestHubLoopsGate(_DaemonCase):
    """The heartbeat starts only on "yes" (unset = yes), once Tor is
    bootstrapped and the address is known; the opt-out and the upkeep run
    whatever the choice; analytics once."""

    def setUp(self):
        super().setUp()
        del self.d._hub_loops          # the real one
        self.d.onion_address = ADDR
        self.d._last_bootstrap_pct = 100

    def _run(self, choice):
        with open(os.path.join(self.dir, "config"), "w") as f:
            f.write(f"REGISTER_WITH_ONIONHEAVEN={choice}\n" if choice is not None else "")
        client = self.d.hub_client
        with mock.patch.object(client, "start_registration_thread") as start, \
                mock.patch.object(client, "maybe_unregister_after_opt_out") as optout, \
                mock.patch.object(client, "maintain_registration") as maintain, \
                mock.patch("onionpress.analytics_sharing.start_analytics_sharing") as analytics:
            self.d._hub_loops()
        return start, optout, maintain, analytics

    def test_the_daemon_holds_one_client_of_itself(self):
        from onionpress import onionheaven
        client = self.d.hub_client
        self.assertIsInstance(client, onionheaven.OnionHeavenClient)
        self.assertIs(client.app, self.d)
        self.assertIs(onionheaven.client_of(self.d), client)
        self.assertTrue(client.drives_own_snapshot)
        self.d._sleeping = True
        self.assertTrue(client._sleeping())

    def test_yes_and_unset_start_the_heartbeat(self):
        for choice in ("yes", None):
            with self.subTest(choice=choice):
                self.d.hub_client.registration_in_flight = False
                start, optout, maintain, analytics = self._run(choice)
                start.assert_called_once_with()
                optout.assert_called_once_with()
                maintain.assert_called_once_with()
                self.assertTrue(self.d.hub_client.registration_in_flight)

    def test_no_and_a_typo_never_start_it(self):
        for choice in ("no", "nope"):
            with self.subTest(choice=choice):
                self.d.hub_client.registration_in_flight = False
                start, optout, maintain, analytics = self._run(choice)
                start.assert_not_called()
                optout.assert_called_once_with()

    def test_not_before_bootstrap(self):
        self.d._last_bootstrap_pct = 50
        start, optout, maintain, analytics = self._run("yes")
        start.assert_not_called()
        optout.assert_not_called()

    def test_analytics_sharing_starts_once(self):
        self._run("no")
        _, _, _, analytics = self._run("no")
        analytics.assert_not_called()
        self.assertTrue(self.d._analytics_sharing_started)


class TestSleepWake(_DaemonCase):

    def test_sleep_signals_the_watchdogs_and_pauses(self):
        self.tick()
        with mock.patch("onionpress.launcher_ops.signal_watchdog", return_value=True) as sig, \
                mock.patch.object(self.d.hub_client, "notify_offline", return_value=True) as off:
            self.d.hub_client.registration_succeeded = True
            self.d.handle_sleep()
        self.assertTrue(self.d._sleeping)
        self.assertEqual([c.args[1:] for c in sig.call_args_list],
                         [("onionpress-tor", "USR1"), ("onionheaven", "USR1")])
        off.assert_called_once()
        self.assertTrue(self.state()["sleeping"])
        self.d.caffeine.stop.assert_called()

    def test_wake_resets_the_window_and_supersedes_the_heartbeat(self):
        self.tick()
        self.d._recovery.trigger.reset = mock.Mock()
        gen = self.d.hub_client.heartbeat_generation
        self.d.hub_client.registration_succeeded = True
        with mock.patch("onionpress.launcher_ops.signal_watchdog", return_value=True) as sig:
            self.d.handle_wake()
        self.d._recovery.trigger.reset.assert_called_once()
        self.assertEqual(self.d.hub_client.heartbeat_generation, gen + 1)
        self.assertFalse(self.d.hub_client.registration_succeeded)
        self.assertFalse(self.d._sleeping)
        self.assertFalse(self.d.is_ready)
        self.assertEqual([c.args[1:] for c in sig.call_args_list],
                         [("onionpress-tor", "USR2"), ("onionheaven", "USR2")])

    def test_usr1_sends_offline_and_acknowledges(self):
        self.tick()
        with mock.patch.object(self.d.hub_client, "notify_offline", return_value=True) as off:
            self.d.hub_client.registration_succeeded = True
            self.d._offline_now()
        off.assert_called_once()
        self.assertTrue(os.path.exists(os.path.join(self.dir, op_daemon.OFFLINE_ACK_MARKER)))

    def test_shutdown_sends_offline_only_for_a_quit(self):
        self.tick()
        self.d.hub_client.registration_succeeded = True
        self.d.stop_onion_proxy = lambda: None
        with mock.patch.object(self.d.hub_client, "notify_offline", return_value=True) as off:
            self.d._shutdown()
        off.assert_not_called()                        # launchd restart / update: coming back
        with open(os.path.join(self.dir, op_daemon.QUITTING_MARKER), "w") as f:
            f.write("1")
        self.d._quitting = False
        with mock.patch.object(self.d.hub_client, "notify_offline", return_value=True) as off:
            self.d._shutdown()
        off.assert_called_once()                       # `daemon stop` for a quit
        self.assertFalse(os.path.exists(os.path.join(self.dir, op_daemon.QUITTING_MARKER)))
        with open(os.path.join(self.dir, ".previous-port-offset")) as f:
            self.assertEqual(f.read().strip(), str(self.d.port_offset))


class TestCliOnlySubcommands(_DaemonCase):
    """A subcommand with no launcher case (ensure-archive-s3-keys) is run
    as the CLI's own, in this interpreter and isolated from the current
    directory (derivatives.isolated_cli_argv), never through the launcher:
    through the launcher it reached the Mac launcher's default case, which
    answered usage and exit 1 on every run until 2026-10-31 (the launchers'
    default case now delegates too, but the daemon does not depend on it)."""

    def setUp(self):
        super().setUp()
        del self.d.run_cli  # the real one, its subprocess.run mocked per test
        self.logged = []
        self.d._log_func = self.logged.append

    def test_the_archive_keys_reconcile_runs_the_cli(self):
        from onionpress import derivatives
        with mock.patch.object(op_daemon.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="archive.org keys: present\n")
            self.d._reconcile_archive_s3_keys()
        self.assertEqual(run.call_args.args[0],
                         derivatives.isolated_cli_argv("--data-dir", self.dir, "ensure-archive-s3-keys"))
        self.assertEqual(run.call_args.kwargs["cwd"], self.dir)
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(self.launcher_calls, [])
        self.assertIn("archive.org keys: archive.org keys: present", "\n".join(self.logged))

    def test_a_failed_reconcile_is_a_log_line(self):
        with mock.patch.object(op_daemon.subprocess, "run", side_effect=OSError("no interpreter")):
            self.d._reconcile_archive_s3_keys()
        self.assertEqual(self.launcher_calls, [])
        self.assertIn("Error running onionpress ensure-archive-s3-keys: no interpreter",
                      "\n".join(self.logged))


class TestStateFile(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="op-daemon-state-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_round_trip_is_atomic(self):
        path = op_daemon.state_path(self.dir)
        op_daemon.write_json_atomic(path, {"a": 1})
        self.assertEqual(op_daemon.read_state(self.dir), {"a": 1})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".tmp")], [])
        with open(path, "w") as f:
            f.write("{not json")
        self.assertIsNone(op_daemon.read_state(self.dir))
        self.assertIsNone(op_daemon.read_state(os.path.join(self.dir, "missing")))

    def test_fresh_means_recent_and_alive(self):
        now = 1_000_000.0
        live = {"pid": os.getpid(), "updated_at": now - 10}
        self.assertTrue(op_daemon.state_is_fresh(live, now))
        self.assertFalse(op_daemon.state_is_fresh({**live, "updated_at": now - 200}, now))
        self.assertFalse(op_daemon.state_is_fresh({**live, "pid": 2 ** 22 - 1}, now))
        self.assertFalse(op_daemon.state_is_fresh(None, now))
        self.assertFalse(op_daemon.state_is_fresh({"pid": os.getpid(), "updated_at": "x"}, now))

    def test_display_state(self):
        now = 1_000_000.0
        ds = op_daemon.display_state_of
        base = {"is_running": True, "is_ready": False, "has_internet": True,
                "yellow_since": None, "last_check_complete": now}
        self.assertEqual(ds(None, now), "stopped")
        self.assertEqual(ds({**base, "is_running": False}, now), "stopped")
        self.assertEqual(ds({**base, "is_ready": True}, now), "available")
        self.assertEqual(ds({**base, "last_check_complete": now - 400}, now), "stalled")
        self.assertEqual(ds({**base, "has_internet": False}, now), "offline")
        self.assertEqual(ds({**base, "yellow_since": now - 400}, now), "stuck")
        self.assertEqual(ds(base, now), "starting")

    def test_poll_interval_is_the_menubars_old_schedule(self):
        self.assertEqual(op_daemon.poll_interval("available"), 30)
        self.assertEqual(op_daemon.poll_interval("offline"), 10)
        for s in ("starting", "stuck", "stalled", "stopped"):
            self.assertEqual(op_daemon.poll_interval(s), 5)

    def test_daemon_pid(self):
        self.assertIsNone(op_daemon.daemon_pid(self.dir))
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(os.getpid()))
        self.assertEqual(op_daemon.daemon_pid(self.dir), os.getpid())
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(2 ** 22 - 1))
        self.assertIsNone(op_daemon.daemon_pid(self.dir))


class TestLaunchdAgent(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="op-daemon-agent-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        # The launchd side, wherever the tests run (the systemd side is
        # tests/test_linux_daemon.py's).
        patcher = mock.patch.object(op_daemon_client, "_on_linux", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        # This temp dir plays the account's own ~/.onionpress: the default
        # label (another dir's is derived: TestLabelPerDataDir).
        patcher = mock.patch.object(op_daemon_client, "default_data_dir", return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plist = os.path.join(self.dir, "org.onionpress.daemon.plist")
        self.launcher = os.path.join(self.dir, "onionpress")
        with open(self.launcher, "w") as f:
            f.write("#!/bin/sh\n")
        self.lines = []

    def test_plist(self):
        p = op_daemon.agent_plist(self.launcher, "/logs")
        self.assertEqual(p["Label"], "org.onionpress.daemon")
        self.assertEqual(p["ProgramArguments"], [self.launcher, "daemon"])
        self.assertTrue(p["RunAtLoad"])
        self.assertEqual(p["KeepAlive"], {"SuccessfulExit": False})
        self.assertTrue(p["AbandonProcessGroup"])
        self.assertEqual(p["LimitLoadToSessionType"], "Aqua")
        self.assertEqual(p["StandardOutPath"], "/logs/daemon-stdout.log")
        self.assertEqual(p["StandardErrorPath"], "/logs/daemon-stderr.log")
        self.assertNotIn("ONIONPRESS_PORT_OFFSET", p["EnvironmentVariables"])
        self.assertEqual(p["EnvironmentVariables"]["HOME"], os.path.expanduser("~"))
        p = op_daemon.agent_plist(self.launcher, "/logs", port_offset_env="10000")
        self.assertEqual(p["EnvironmentVariables"]["ONIONPRESS_PORT_OFFSET"], "10000")

    def test_install_is_idempotent_and_refuses_no_launcher(self):
        path = op_daemon.install_agent(self.launcher, self.dir, self.lines.append, self.plist)
        self.assertEqual(path, self.plist)
        with open(self.plist, "rb") as f:
            self.assertEqual(plistlib.load(f)["ProgramArguments"], [self.launcher, "daemon"])
        mtime = os.stat(self.plist).st_mtime_ns
        op_daemon.install_agent(self.launcher, self.dir, self.lines.append, self.plist)
        self.assertEqual(os.stat(self.plist).st_mtime_ns, mtime)
        self.assertEqual("", op_daemon.install_agent(os.path.join(self.dir, "none"), self.dir,
                                                     self.lines.append, self.plist))
        self.assertTrue(os.path.isdir(os.path.join(self.dir, "logs")))

    def test_start_bootstraps_then_kickstarts(self):
        calls = []
        states = iter([(False, None), (True, 4242)])

        def launchctl(args, timeout=20):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: next(states)), \
                mock.patch.object(op_daemon_client, "_gui_domain", lambda: "gui/501"):
            ok = op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist)
        self.assertTrue(ok)
        self.assertEqual(calls, [["bootstrap", "gui/501", self.plist]])
        # Loaded but not running: kickstart
        calls.clear()
        states = iter([(True, None), (True, 7)])
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: next(states)), \
                mock.patch.object(op_daemon_client, "_gui_domain", lambda: "gui/501"):
            ok = op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist)
        self.assertTrue(ok)
        # (launchd's `print` is asked which program it holds: none named here)
        self.assertEqual([c for c in calls if c[0] != "print"],
                         [["kickstart", "gui/501/org.onionpress.daemon"]])

    def _launchd(self, program, calls, bootstrap_rc=0):
        """A launchd holding the agent loaded, not running, for *program*
        ('' : its print names none); bootout unloads it, bootstrap loads
        and runs it."""
        held = {"loaded": True, "pid": None, "program": program}

        def launchctl(args, timeout=20):
            calls.append(args)
            if args[0] == "print":
                if not held["loaded"]:
                    return subprocess.CompletedProcess(args, 113, "", "Could not find service")
                out = "gui/501/org.onionpress.daemon = {\n\tstate = spawn scheduled\n"
                if held["program"]:
                    out += f"\tprogram = {held['program']}\n"
                if held["pid"]:
                    out += f"\tpid = {held['pid']}\n"
                return subprocess.CompletedProcess(args, 0, out + "}\n", "")
            if args[0] == "bootout":
                held["loaded"] = False
            elif args[0] == "bootstrap":
                if bootstrap_rc:
                    return subprocess.CompletedProcess(args, bootstrap_rc, "", "Bootstrap failed: 5")
                held.update(loaded=True, pid=4242, program=self.launcher)
            elif args[0] == "kickstart":
                held["pid"] = 7
            return subprocess.CompletedProcess(args, 0, "", "")
        return launchctl

    def _start(self, launchctl):
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "_gui_domain", lambda: "gui/501"), \
                mock.patch.object(op_daemon_client.time, "sleep", lambda s: None):
            return op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist)

    def test_a_job_loaded_for_another_bundle_is_loaded_again(self):
        """launchd reads a plist only at bootstrap: an agent it loaded at
        login from a bundle since deleted keeps that program, and a
        kickstart of it never starts (found live: every `daemon start`
        timed out for 20 minutes beside a correct plist on disk)."""
        calls = []
        ok = self._start(self._launchd("/Applications/OnionPress.app/Contents/MacOS/onionpress", calls))
        self.assertTrue(ok)
        verbs = [c for c in calls if c[0] != "print"]
        self.assertEqual(verbs, [["bootout", "gui/501/org.onionpress.daemon"],
                                 ["bootstrap", "gui/501", self.plist]])
        self.assertTrue(any("another bundle" in line and "/Applications/OnionPress.app" in line
                            for line in self.lines), self.lines)

    def test_a_job_loaded_for_this_bundle_is_kickstarted(self):
        for program in (self.launcher, ""):
            with self.subTest(program=program):
                calls = []
                self.assertTrue(self._start(self._launchd(program, calls)))
                self.assertEqual([c for c in calls if c[0] != "print"],
                                 [["kickstart", "gui/501/org.onionpress.daemon"]])

    def test_a_link_to_this_bundle_is_this_bundle(self):
        link = os.path.join(self.dir, "linked-launcher")
        os.symlink(self.launcher, link)
        calls = []
        self.assertTrue(self._start(self._launchd(link, calls)))
        self.assertEqual([c for c in calls if c[0] != "print"],
                         [["kickstart", "gui/501/org.onionpress.daemon"]])

    def test_a_refused_reload_is_reported(self):
        calls = []
        ok = self._start(self._launchd("/gone/onionpress", calls, bootstrap_rc=5))
        self.assertFalse(ok)
        self.assertTrue(any("launchctl failed (rc 5)" in line for line in self.lines), self.lines)

    def test_loaded_program(self):
        calls = []
        with mock.patch.object(op_daemon_client, "_launchctl", self._launchd("/a b/onionpress", calls)), \
                mock.patch.object(op_daemon_client, "_gui_domain", lambda: "gui/501"):
            self.assertEqual(op_daemon_client.agent_loaded_program(self.dir), "/a b/onionpress")
            op_daemon_client._launchctl(["bootout", "x"])
            self.assertEqual(op_daemon_client.agent_loaded_program(self.dir), "")

    def test_stop_boots_out_and_marks_a_quit(self):
        calls = []

        def launchctl(args, timeout=20):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(2 ** 22 - 1))      # not alive: nothing to wait for
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (True, None)), \
                mock.patch.object(op_daemon_client, "_gui_domain", lambda: "gui/501"):
            ok = op_daemon.stop_agent(self.dir, self.lines.append, self.plist, offline=True)
        self.assertTrue(ok)
        self.assertEqual(calls, [["bootout", "gui/501/org.onionpress.daemon"]])
        # No live pid: no quit marker to leave for a daemon that is not there
        self.assertFalse(os.path.exists(os.path.join(self.dir, op_daemon.QUITTING_MARKER)))
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(os.getpid()))
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)), \
                mock.patch.object(op_daemon.os, "kill") as kill:
            op_daemon.stop_agent(self.dir, self.lines.append, self.plist, wait=0.1, offline=True)
        self.assertTrue(os.path.exists(os.path.join(self.dir, op_daemon.QUITTING_MARKER)))
        kill.assert_any_call(os.getpid(), op_daemon.signal.SIGTERM)
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)), \
                mock.patch.object(op_daemon.os, "kill"):
            op_daemon.stop_agent(self.dir, self.lines.append, self.plist, wait=0.1, offline=False)
        self.assertFalse(os.path.exists(os.path.join(self.dir, op_daemon.QUITTING_MARKER)))

    def test_status_and_the_cli(self):
        with mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)):
            doc = op_daemon.agent_status(self.dir)
        self.assertFalse(doc["loaded"])
        self.assertFalse(doc["state_fresh"])
        out = io.StringIO()
        paths = resolve_paths(data_dir=self.dir, app_bundle="")
        with mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (True, 77)):
            rc = op_daemon.run_daemon_command("status", paths, self.lines.append,
                                              json_output=True, out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["pid"], 77)
        with mock.patch.object(op_daemon, "stop_agent", return_value=True) as stop:
            rc = op_daemon.run_daemon_command("stop", paths, self.lines.append,
                                              no_offline=True, out=io.StringIO())
        self.assertEqual(rc, 0)
        self.assertFalse(stop.call_args.kwargs["offline"])
        with mock.patch.object(op_daemon, "start_agent", return_value=False):
            rc = op_daemon.run_daemon_command("start", paths, self.lines.append,
                                              launcher_script=self.launcher, out=io.StringIO())
        self.assertEqual(rc, 1)

    def test_request_offline_waits_for_the_ack(self):
        self.assertFalse(op_daemon.request_offline(self.dir, self.lines.append, wait=0.1))
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(os.getpid()))
        ack = os.path.join(self.dir, op_daemon.OFFLINE_ACK_MARKER)

        def kill(pid, sig):
            if sig == 0:
                return          # pid_alive's liveness check
            self.assertEqual(sig, op_daemon.signal.SIGUSR1)
            with open(ack, "w") as f:
                f.write("1")
        with mock.patch.object(op_daemon.os, "kill", kill):
            self.assertTrue(op_daemon.request_offline(self.dir, self.lines.append, wait=2))
        self.assertFalse(os.path.exists(ack))

    def test_cli_dispatch_needs_no_docker(self):
        from onionpress import cli
        with mock.patch.object(cli, "OnionPressCLI", side_effect=AssertionError("setup ran")), \
                mock.patch("onionpress.daemon.run_daemon_command", return_value=0) as run:
            rc = cli.main(["--data-dir", self.dir, "daemon", "status", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(run.call_args.args[0], "status")
        self.assertTrue(run.call_args.kwargs["json_output"])
        self.assertTrue(run.call_args.kwargs["launcher_script"])



class TestNoGuiSession(unittest.TestCase):
    """Issue #233: over SSH with no GUI login launchd's gui domain refuses
    the agent; `daemon start` runs the daemon without launchd, one per
    data dir (the serve lock), and `daemon status` / `daemon stop` know
    it. No real launchctl: a refused bootstrap is simulated."""

    REFUSED = "Bootstrap failed: 125: Domain does not support specified action"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="op-daemon-nogui-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        for name, value in (("_on_linux", False), ("default_data_dir", self.dir),
                            ("_gui_domain", "gui/501")):
            patcher = mock.patch.object(op_daemon_client, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.plist = os.path.join(self.dir, "org.onionpress.daemon.plist")
        self.launcher = os.path.join(self.dir, "onionpress")
        with open(self.launcher, "w") as f:
            f.write("#!/bin/sh\n")
        self.lines = []
        self.calls = []

    def launchctl(self, args, timeout=20):
        self.calls.append(args)
        if args[0] == "bootstrap":
            return subprocess.CompletedProcess(args, 125, "", self.REFUSED)
        return subprocess.CompletedProcess(args, 0, "", "")

    def hold_lock(self):
        fd = op_daemon.acquire_daemon_lock(self.dir)
        self.assertIsNotNone(fd)
        self.addCleanup(os.close, fd)
        return fd

    def test_the_lock_is_one_holder_per_data_dir(self):
        self.assertFalse(op_daemon.daemon_lock_held(self.dir))
        fd = op_daemon.acquire_daemon_lock(self.dir)
        self.assertTrue(op_daemon.daemon_lock_held(self.dir))
        self.assertIsNone(op_daemon.acquire_daemon_lock(self.dir))
        self.assertEqual(os.stat(op_daemon_client.lock_path(self.dir)).st_mode & 0o777, 0o600)
        os.close(fd)
        self.assertFalse(op_daemon.daemon_lock_held(self.dir))

    def test_a_refused_bootstrap_starts_the_daemon_without_launchd(self):
        started = {}

        def popen(argv, **kw):
            started.update(kw, argv=argv)
            self.hold_lock()            # the daemon takes its lock
            return mock.Mock(pid=4242, poll=mock.Mock(return_value=None))
        with mock.patch.object(op_daemon_client, "_launchctl", self.launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)), \
                mock.patch.object(op_daemon_client.subprocess, "Popen", popen), \
                mock.patch.dict(os.environ, {"SSH_CONNECTION": "10.0.0.1 22 10.0.0.2 22",
                                             "DOCKER_HOST": "unix:///x",
                                             "ONIONPRESS_PORT_OFFSET": "20000",
                                             "PATH": "/usr/bin:/bin"}):
            ok = op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist,
                                       port_offset="10000")
        self.assertTrue(ok)
        self.assertEqual(self.calls, [["bootstrap", "gui/501", self.plist]])
        # What the plist runs, where it logs, in a session of its own
        self.assertEqual(started["argv"], [self.launcher, "daemon"])
        self.assertTrue(started["start_new_session"])
        self.assertIs(started["stdin"], subprocess.DEVNULL)
        self.assertEqual(started["stdout"].name,
                         os.path.join(self.dir, "logs", "daemon-stdout.log"))
        self.assertEqual(started["stderr"].name,
                         os.path.join(self.dir, "logs", "daemon-stderr.log"))
        env = started["env"]
        self.assertEqual(env["ONIONPRESS_DAEMON_DETACHED"], "1")
        self.assertNotIn("ONIONPRESS_DAEMON_LAUNCHD", env)
        self.assertEqual(env["ONIONPRESS_PORT_OFFSET"], "10000")    # the plist's, not the shell's
        self.assertEqual(env["HOME"], os.path.expanduser("~"))
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertNotIn("SSH_CONNECTION", env)
        self.assertNotIn("DOCKER_HOST", env)
        self.assertTrue(any("without launchd" in line for line in self.lines), self.lines)
        # The plist is still written: a later GUI login's agent loads it
        self.assertTrue(os.path.exists(self.plist))

    def test_a_detached_daemon_that_exits_is_a_failed_start(self):
        proc = mock.Mock(pid=4242, poll=mock.Mock(return_value=1))
        with mock.patch.object(op_daemon_client, "_launchctl", self.launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)), \
                mock.patch.object(op_daemon_client.subprocess, "Popen", return_value=proc):
            ok = op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist)
        self.assertFalse(ok)
        self.assertTrue(any("exited (rc 1" in line for line in self.lines), self.lines)

    def test_a_held_lock_is_a_running_daemon(self):
        self.hold_lock()
        with mock.patch.object(op_daemon_client, "_launchctl", self.launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (True, None)), \
                mock.patch.object(op_daemon_client.subprocess, "Popen") as popen:
            ok = op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist)
        self.assertTrue(ok)
        self.assertEqual(self.calls, [])         # no kickstart into a lock-held exit
        popen.assert_not_called()

    def test_a_real_detached_start_outlives_its_session(self):
        # A stand-in launcher that does what `daemon serve` does first:
        # take the lock, write the pid, then wait to be stopped.
        script = (f"#!{sys.executable}\n"
                  "import fcntl, json, os, time\n"
                  f"d = {self.dir!r}\n"
                  "fd = os.open(os.path.join(d, 'daemon.lock'), os.O_RDWR | os.O_CREAT, 0o600)\n"
                  "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                  "open(os.path.join(d, 'daemon.pid'), 'w').write(str(os.getpid()))\n"
                  "json.dump(dict(os.environ), open(os.path.join(d, 'env.json'), 'w'))\n"
                  "time.sleep(60)\n")
        with open(self.launcher, "w") as f:
            f.write(script)
        os.chmod(self.launcher, 0o700)
        with mock.patch.object(op_daemon_client, "_launchctl", self.launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)):
            ok = op_daemon.start_agent(self.launcher, self.dir, self.lines.append, self.plist)
        pid = op_daemon.daemon_pid(self.dir)
        if pid:
            self.addCleanup(lambda: op_daemon_client.pid_alive(pid) and os.kill(pid, 9))
        self.assertTrue(ok, self.lines)
        self.assertTrue(pid)
        self.assertNotEqual(os.getsid(pid), os.getsid(0))
        # Here the daemon is this test's child (a CLI's exits, and launchd
        # reaps it): reap it, or a zombie would read as alive.
        threading.Thread(target=os.waitpid, args=(pid, 0), daemon=True).start()
        with open(os.path.join(self.dir, "env.json")) as f:
            self.assertEqual(json.load(f)["ONIONPRESS_DAEMON_DETACHED"], "1")
        # status and stop know it; the agent is not loaded (no GUI session)
        with mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)):
            doc = op_daemon.agent_status(self.dir)
            self.assertEqual(doc["pid"], pid)
            self.assertTrue(doc["without_launchd"])
            self.assertTrue(op_daemon.stop_agent(self.dir, self.lines.append, self.plist,
                                                 wait=10, offline=False))
        self.assertFalse(op_daemon.daemon_lock_held(self.dir))

    def test_serve_exits_0_while_another_daemon_holds_the_lock(self):
        paths = resolve_paths(data_dir=self.dir, app_bundle="")
        self.hold_lock()
        with mock.patch.object(op_daemon, "detect_os", return_value=OS.MACOS), \
                mock.patch.object(op_daemon, "Daemon") as daemon:
            rc = op_daemon.run_daemon_command("serve", paths, self.lines.append)
        self.assertEqual(rc, 0)         # launchd's KeepAlive leaves an exit 0 down
        daemon.assert_not_called()      # no log opened by a second daemon
        self.assertTrue(any("not starting a second" in line for line in self.lines))

    def test_serve_holds_the_lock_while_it_runs(self):
        paths = resolve_paths(data_dir=self.dir, app_bundle="")
        held = []
        for os_name, want in ((OS.MACOS, True), (OS.LINUX, False)):
            with self.subTest(os_name=os_name), \
                    mock.patch.object(op_daemon, "detect_os", return_value=os_name), \
                    mock.patch.object(op_daemon, "Daemon") as daemon:
                daemon.return_value.run.side_effect = \
                    lambda: held.append(op_daemon.daemon_lock_held(self.dir))
                self.assertEqual(op_daemon.run_daemon_command("serve", paths, self.lines.append), 0)
                self.assertEqual(held[-1], want)     # Linux's systemd unit: no lock
                self.assertFalse(op_daemon.daemon_lock_held(self.dir))

    def test_stop_terms_a_daemon_launchd_does_not_run(self):
        # A GUI login loaded the agent (whose own start found the lock and
        # exited); the daemon is the one started without launchd.
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(os.getpid()))
        with mock.patch.object(op_daemon_client, "_launchctl", self.launchctl), \
                mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (True, None)), \
                mock.patch.object(op_daemon_client.os, "kill") as kill:
            op_daemon.stop_agent(self.dir, self.lines.append, self.plist, wait=0.1, offline=False)
        self.assertEqual(self.calls, [["bootout", "gui/501/org.onionpress.daemon"]])
        kill.assert_any_call(os.getpid(), op_daemon.signal.SIGTERM)

    def test_status_says_without_launchd(self):
        paths = resolve_paths(data_dir=self.dir, app_bundle="")
        with open(op_daemon.pid_path(self.dir), "w") as f:
            f.write(str(os.getpid()))
        out = io.StringIO()
        with mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (False, None)):
            self.assertTrue(op_daemon.agent_status(self.dir)["without_launchd"])
            op_daemon.run_daemon_command("status", paths, self.lines.append, out=out)
        self.assertIn(f"running without launchd (pid {os.getpid()}", out.getvalue())
        with mock.patch.object(op_daemon_client, "agent_loaded_pid", lambda *a: (True, 77)):
            self.assertFalse(op_daemon.agent_status(self.dir)["without_launchd"])


class TestLabelPerDataDir(unittest.TestCase):
    """Issue #505: launchd's gui domain is per user, so a second install on
    the account (a test HOME, a dev build) gets its own label; the
    account's own ~/.onionpress keeps the literal, which the e2e harness's
    safety check reads."""

    def setUp(self):
        self.default = tempfile.mkdtemp(prefix="op-default-")
        self.other = tempfile.mkdtemp(prefix="op-other-")
        for d in (self.default, self.other):
            self.addCleanup(shutil.rmtree, d, True)
        patcher = mock.patch.object(op_daemon_client, "_on_linux", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(op_daemon_client, "default_data_dir", return_value=self.default)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_dir_keeps_the_literal_labels(self):
        from onionpress import login_item
        self.assertEqual(op_daemon_client.agent_label(self.default), "org.onionpress.daemon")
        self.assertEqual(op_daemon_client.agent_label(""), "org.onionpress.daemon")
        self.assertEqual(login_item.launchagent_label(self.default), "com.onionpress.launcher")
        self.assertEqual(op_daemon_client.AGENT_LABEL, "org.onionpress.daemon")
        self.assertEqual(login_item.LAUNCHAGENT_LABEL, "com.onionpress.launcher")

    def test_another_dir_gets_a_derived_label(self):
        from onionpress import login_item
        label = op_daemon_client.agent_label(self.other)
        self.assertRegex(label, r"^org\.onionpress\.daemon\.[0-9a-f]{8}$")
        self.assertEqual(label, op_daemon_client.agent_label(self.other), "deterministic")
        self.assertNotEqual(label, op_daemon_client.agent_label(
            tempfile.mkdtemp(prefix="op-third-", dir=self.other)))
        login = login_item.launchagent_label(self.other)
        self.assertEqual(login, "com.onionpress.launcher." + label.rsplit(".", 1)[1])
        # Paths are normalized: a link to the dir names the same agent.
        link = os.path.join(self.default, "link")
        os.symlink(self.other, link)
        self.assertEqual(op_daemon_client.agent_label(link), label)
        # The default is the passwd home's, not $HOME's.
        with mock.patch.dict(os.environ, {"HOME": self.other}):
            self.assertEqual(op_daemon_client.agent_label(self.other), label)
        self.assertTrue(op_daemon_client.agent_plist_path(self.other).endswith(
            f"/Library/LaunchAgents/{label}.plist"))
        self.assertTrue(login_item.launchagent_path(self.other).endswith(
            f"/Library/LaunchAgents/{login}.plist"))

    def test_every_launchctl_target_is_the_data_dirs(self):
        label = op_daemon_client.agent_label(self.other)
        launcher = os.path.join(self.other, "onionpress")
        with open(launcher, "w") as f:
            f.write("#!/bin/sh\n")
        calls, loaded = [], []

        def launchctl(args, timeout=20):
            # A launchd of one agent: bootstrap loads it, bootout unloads it,
            # print answers its pid while loaded.
            calls.append(args)
            if args[0] == "bootstrap":
                loaded.append(1)
            elif args[0] == "bootout":
                loaded.clear()
            elif args[0] == "print":
                return subprocess.CompletedProcess(args, 0 if loaded else 1,
                                                   "\tpid = 9\n" if loaded else "", "")
            return subprocess.CompletedProcess(args, 0, "", "")
        plist = os.path.join(self.other, "agent.plist")
        with mock.patch.object(op_daemon_client, "_launchctl", launchctl), \
                mock.patch.object(op_daemon_client, "_gui_domain", lambda: "gui/501"):
            ok = op_daemon_client.start_agent(launcher, self.other, lambda *_: None, plist)
            self.assertTrue(ok)
            with open(plist, "rb") as f:
                self.assertEqual(plistlib.load(f)["Label"], label)
            self.assertIn(["bootstrap", "gui/501", plist], calls)
            self.assertTrue(all(a[-1] == f"gui/501/{label}" for a in calls if a[0] == "print"), calls)
            calls.clear()
            op_daemon_client.stop_agent(self.other, lambda *_: None, plist, wait=0.1)
            self.assertIn(["bootout", f"gui/501/{label}"], calls)
            calls.clear()
            loaded.append(1)        # as after a crash: loaded, then uninstalled
            op_daemon_client.remove_agent(lambda *_: None, plist, data_dir=self.other)
            self.assertIn(["bootout", f"gui/501/{label}"], calls)
            self.assertFalse(os.path.exists(plist))
            doc = op_daemon_client.agent_status(self.other)
        self.assertEqual(doc["label"], label)
        self.assertTrue(doc["plist"].endswith(f"{label}.plist"))
        # The real install's agent is never named.
        self.assertFalse(any(a[-1] == "gui/501/org.onionpress.daemon" for a in calls))

    def test_the_login_item_follows_the_config_folder(self):
        from onionpress import config as op_config, login_item
        bundle = os.path.join(self.other, "OnionPress.app")
        os.makedirs(os.path.join(bundle, "Contents", "MacOS"))
        cfg = os.path.join(self.other, "config")
        with open(cfg, "w") as f:
            f.write("LAUNCH_ON_LOGIN=yes\n")
        plist = os.path.join(self.other, "la.plist")
        op_config.apply_side_effects(["LAUNCH_ON_LOGIN"], cfg, "macos", lambda *_: None,
                                     app_bundle=bundle, launchagent_path=plist)
        with open(plist, "rb") as f:
            self.assertEqual(plistlib.load(f)["Label"], login_item.launchagent_label(self.other))

class TestUpdateOrder(unittest.TestCase):
    """`onionpress update`: download, stage, stop the daemon, swap,
    start the daemon from the new bundle (CLAUDE.md's Gatekeeper note)."""

    def test_hooks_around_the_swap(self):
        from onionpress import updater
        order = []
        with mock.patch.object(updater.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "", "")), \
                mock.patch.object(updater.os.path, "getsize", return_value=2_000_000), \
                mock.patch.object(updater.os.path, "isdir", return_value=True), \
                mock.patch.object(updater, "stage_new_bundle",
                                  side_effect=lambda s, i: order.append("stage") or "/tmp/staged"), \
                mock.patch.object(updater, "swap_in_bundle",
                                  side_effect=lambda *a, **k: order.append("swap")), \
                mock.patch.object(updater, "_fetch_release_sums",
                                  return_value=f"{'a' * 64}  x.dmg\n"), \
                mock.patch.object(updater, "sha256_of", return_value="a" * 64), \
                mock.patch.object(updater.shutil, "rmtree"):
            updater.download_and_install(
                {"assets": [{"name": "x.dmg", "browser_download_url": "https://x/x.dmg"}]},
                "9.9", "/Applications/OnionPress.app",
                before_swap=lambda: order.append("stop-daemon"),
                after_swap=lambda: order.append("start-daemon"))
        self.assertEqual(order, ["stage", "stop-daemon", "swap", "start-daemon"])

    def test_cmd_update_wires_the_daemon(self):
        src = _read("src/onionpress/cli.py")
        body = src[src.index("def cmd_update("):src.index("def cmd_uninstall(")]
        self.assertIn("before_swap=_stop_daemon, after_swap=_start_daemon", body)
        self.assertIn("_daemon.stop_agent(paths.data_dir, log, offline=False)", body)
        self.assertIn("_daemon.start_agent(launcher, paths.data_dir, log", body)


class TestMenubarIsAView(unittest.TestCase):
    """src/menubar.py holds no loop that talks to docker, the hub or Tor:
    its one background loop reads the daemon's state file. Since issue
    #527 it runs docker nowhere: the first-run setup, the onionname and
    the login token are `onionpress setup`, `onionname set` and `open`."""

    LOOP_MODULES = ("health", "onion_proxy", "thumbnails", "power",
                    "analytics_sharing", "reachability_stats", "system_metrics",
                    "reachability", "mac_power")
    # Methods that may name docker: none since issue #527.
    DOCKER_ALLOWED = set()

    def setUp(self):
        self.src = _read("src/menubar.py")
        self.methods = _methods(self.src)

    def test_loop_modules_are_not_imported(self):
        tree = ast.parse(self.src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "onionpress":
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("onionpress."):
                imported.add(node.module.split(".", 1)[1])
        for name in self.LOOP_MODULES:
            with self.subTest(module=name):
                self.assertNotIn(name, imported)
        for name in ("HealthChecker", "RepublishTrigger", "CaffeineManager",
                     "onion_proxy.", "thumbnails.", "analytics_sharing.", "_health_checker",
                     "_docker.", "check_tor_reachability", "write_status_to_volume",
                     "healthcheck-messages", "start_registration_thread",
                     "register_wake_notification", "handle_sleep", "handle_wake",
                     "start_container_log_capture", "start_web_log_capture",
                     "start_clearnet_log_capture", "monitor_image_downloads",
                     "start_thumbnail_generator", "start_status_checker"):
            with self.subTest(name=name):
                self.assertNotIn(name, self.src)

    def test_loop_modules_are_not_imported_transitively(self):
        """Issue #475: what the UI modules import, and what those import.
        The menubar reads the state through daemon_client, never
        onionpress.daemon (which loads every loop)."""
        loaded = ui_import_closure()
        self.assertIn("onionpress.daemon_client", loaded)
        self.assertNotIn("onionpress.daemon", loaded)
        for name in self.LOOP_MODULES:
            with self.subTest(module=name):
                self.assertNotIn(f"onionpress.{name}", loaded)

    def test_containers_is_not_imported_transitively(self):
        """Issue #475: the menubar asks image_overrides, not containers
        (which runs the stack), whether the images are local builds. The
        runner itself (onionpress.docker, issue #477) is in the closure,
        a wrapper with no loop, through the modules the welcome screen
        takes its name and title helpers from; nothing in the menubar
        runs it (issue #527)."""
        self.assertIn("onionpress.docker", ui_import_closure())
        self.assertNotIn("onionpress.containers", ui_import_closure())
        tree = ast.parse(_read("src/onionpress/image_overrides.py"))
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)])

    def test_daemon_client_imports_the_standard_library_only(self):
        tree = ast.parse(_read("src/onionpress/daemon_client.py"))
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)])
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual(imported, {"fcntl", "hashlib", "json", "os", "plistlib", "pwd",
                                    "signal", "subprocess", "time"})

    def test_daemon_reexports_the_client(self):
        from onionpress import daemon_client
        for name in ("read_state", "state_is_fresh", "display_state_of", "daemon_pid",
                     "agent_loaded_pid", "start_agent", "stop_agent", "remove_agent",
                     "agent_status", "request_offline", "ONIONNAME_RETRY_MARKER",
                     "STALE_AFTER_SECONDS", "QUITTING_MARKER", "PID_FILENAME"):
            with self.subTest(name=name):
                self.assertIs(getattr(op_daemon, name), getattr(daemon_client, name))

    def test_no_timer_but_the_splash_tips(self):
        """And one dialog's own clock: the onionname dialog counts its
        five minutes down and closes itself. It names no docker, hub or
        Tor and runs no command."""
        timers = [m.start() for m in re.finditer(r"rumps\.Timer\(|NSTimer\.", self.src)]
        self.assertLessEqual(len(timers), 3)
        countdown = []
        for pos in timers:
            near = self.src[pos - 600:pos + 600]
            if "onionname_timeout_note" in near:
                countdown.append(near)
            else:
                self.assertIn("tip", near.lower())
        self.assertLessEqual(len(countdown), 1)
        for near in countdown:
            for word in ("docker", "launcher", "subprocess", "hub", "tor_"):
                self.assertNotIn(word, near)

    def test_the_loops_left_read_a_file_only(self):
        """Every `while` loop in the menubar: the view tick (a file read),
        the splash, a wait on the daemon's state, or an action's bounded
        wait; none runs docker, the launcher's status/address, or the hub."""
        for name, body in self.methods.items():
            if "while " not in body:
                continue
            with self.subTest(method=name):
                self.assertNotRegex(body, r'\["docker"|_docker\.|self\.docker\.|docker_bin|onionheaven\.(?!is_onionheaven_instance|describe_remaining)[a-z_]+\(|wp_cli_args|run_command\(')
                self.assertNotIn('"status"', body)
                self.assertNotIn('"address"', body)

    def test_docker_only_in_one_shot_actions(self):
        for name, body in self.methods.items():
            if re.search(r'\["docker"|wp_cli_args|docker_bin|_docker\.|self\.docker\.', body):
                with self.subTest(method=name):
                    self.assertIn(name, self.DOCKER_ALLOWED)
                    self.assertNotIn("while ", body)

    def test_the_view_loop_reads_the_state_file(self):
        body = self.methods["_view_tick"]
        self.assertIn("op_daemon.read_state(self.app_support)", body)
        self.assertIn("op_daemon.state_is_fresh(state, now)", body)
        self.assertIn("self.ensure_daemon_running(now)", body)
        loop = self.methods["start_view_loop"]
        self.assertIn("self._view_tick()", loop)
        self.assertIn("VIEW_TICK_SECONDS", loop)

    def test_stale_state_is_reconnecting_never_stopped(self):
        """The view is ui_client.status_view's (its tests hold the stale
        case: tests/test_ui_client.py), given the last read whatever its
        age."""
        self.assertIn("self._state_doc = state", self.methods["_view_tick"])
        view = self.methods["status_view"]
        self.assertIn("ui_client.status_view(", view)
        self.assertIn("self._state_doc, time.time(), daemon_seen=self._daemon_seen", view)
        self.assertIn("return self.status_view().category", self.methods["display_state"])
        menu = self.methods["update_menu"]
        self.assertIn("view = self.status_view()", menu)
        self.assertIn('self.menu["Starting..."].title = view.title', menu)
        self.assertNotIn('"reconnecting"', self.methods["ensure_daemon_running"])

    def test_the_menubar_starts_the_daemon_when_there_is_none(self):
        body = self.methods["ensure_daemon_running"]
        self.assertIn('self.launcher.run("daemon", "start"', body)
        self.assertIn("op_daemon.daemon_pid(self.app_support)", body)
        self.assertIn("op_daemon.agent_loaded_pid(self.app_support)", body)

    def test_quit_goes_through_the_launcher(self):
        body = self.methods["_perform_quit_cleanup"]
        self.assertIn('self.launcher.run("quit", "--leave-menubar"', body)
        self.assertIn('"--no-offline"', body)
        self.assertIn("QUIT_KEEPS_SITE_RUNNING", self.methods["_quit_keeps_site_running"])
        self.assertNotIn("colima_bin", body)
        self.assertNotIn('"stop"]', body)
        self.assertNotIn("notify_onionheaven_offline", self.src)

    def test_menubar_log_is_its_own(self):
        self.assertIn('RotatingLog(\n            self.logs_dir, "menubar"', self.src)
        self.assertNotIn('_rotating("onionpress")', self.src)
        # View Logs is one window of every log, read only (log_merge).
        self.assertIn('MergedTail(self.app_support, "macos")', self.methods["view_logs"])
        self.assertNotIn("show_for_file", self.methods["view_logs"])


class TestLauncherWiring(unittest.TestCase):
    """app/MacOS/onionpress: start starts the agent, stop asks the daemon
    for /offline first, quit stops the daemon before the containers and
    takes --leave-menubar."""

    def setUp(self):
        self.src = _read("app/MacOS/onionpress")
        main = self.src[self.src.index("\nmain() {"):]
        self.cases = {}
        for name in ("start", "stop", "quit", "daemon", "upload-analytics"):
            m = re.search(rf"\n        {re.escape(name)}\)\n(.*?)\n            ;;", main, re.S)
            self.assertIsNotNone(m, name)
            self.cases[name] = m.group(1)

    def test_start_starts_the_agent_before_the_containers(self):
        body = self.cases["start"]
        self.assertLess(body.index("daemon start"), body.index("start_containers"))
        self.assertIn('--launcher "$SCRIPT_DIR/onionpress"', body)

    def test_stop_asks_offline_first(self):
        body = self.cases["stop"]
        self.assertLess(body.index("daemon offline"), body.index("stop_containers"))

    def test_quit_stops_the_daemon_first_and_leaves_the_menubar_when_told(self):
        body = self.cases["quit"]
        self.assertLess(body.index("daemon stop"), body.index("stop_containers"))
        # Either flag in any position: run in tests/test_launcher_dispatch_mac.py.
        self.assertIn("--leave-menubar) QUIT_LEAVE_MENUBAR=yes", body)
        self.assertIn("--no-offline", body)

    def test_daemon_case_delegates(self):
        self.assertIn('exec "$_BUNDLED_PYTHON_BIN" -m onionpress.cli --data-dir "$DATA_DIR" daemon --launcher "$SCRIPT_DIR/onionpress" "${@:2}"',
                      self.cases["daemon"])
        # upload-analytics is the CLI's (analytics_sharing.request_upload,
        # #351): the daemon.pid check moved there with the Linux launcher's
        # delegation (tests/test_settings_page_share_now.py).
        self.assertIn('bundled_python -m onionpress.cli --data-dir "$DATA_DIR" upload-analytics',
                      self.cases["upload-analytics"])
        self.assertNotIn('daemon.pid', self.cases["upload-analytics"])

    def test_help_names_the_daemon(self):
        from onionpress import cli
        self.assertIn("  daemon        ", cli.launcher_help("macos"))

    def test_setup_py_bundles_the_module(self):
        self.assertIn("'onionpress.daemon'", _read("setup.py"))


if __name__ == "__main__":
    unittest.main()
