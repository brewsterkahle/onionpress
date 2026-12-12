"""`onionpress daemon`: the one long-running process on both platforms
(issue #367, CLI-first phase 3, the Mac; issue #407, Linux).

Until this module the menubar process (src/menubar.py) was both the view
and the service: the status loop with the dual probe and the
RepublishTrigger, the OnionHeaven heartbeat and registration upkeep, the
Settings page's handle-action tick, the log
captures, caffeinate, the My Creations thumbnails and the browser
extension's HTTP proxy all ran as threads inside the rumps app. They run
here now, in one per-user launchd agent
(~/Library/LaunchAgents/org.onionpress.daemon.plist, KeepAlive), and the
menubar reads what this process writes. On Linux the same process runs
as the onionpress-daemon.service user unit (until #407 a heartbeat
client of its own, linux/onionpress-heartbeat.py, a bash status loop
forked from the launcher's `start` and a 10 s watcher timer for the
Settings page), and the tray reads the same state file. What differs
between the platforms is a `detect_os()` seam here (self.os_name):
sleep and wake (onionpress.mac_power / onionpress.power's
LogindPowerHandler, one interface), the sleep inhibitor (caffeinate /
systemd-inhibit), the Docker environment (Colima's socket / the
rootless or system socket), runtime readiness, the start of Tor after
the first run's setup (the Mac's start-tor; Linux's start brings Tor up
itself), the hub gate until WordPress is installed (Linux: Tor runs
before setup), the rootless Docker namespace watch (Linux), and what
only a Mac has: the My Creations thumbnails (QuickLook), the VM's
clearnet dmesg capture and the browser extension's proxy. The files:

  ~/.onionpress/daemon-state.json   what the menu shows (address, state,
                                    ports, the pending question),
                                    rewritten atomically on every change
  ~/.onionpress/daemon.pid          this process
  ~/.onionpress/daemon.lock         held by a Mac's daemon (one per data dir)
  status.json in the volume         as before, for the WordPress pages
  ~/.onionpress/onion_address       the cached address, as before

and asks for the few things the view decides, through files it writes:

  .onionname-retry                  a new onionname was chosen after a
                                    collision; register it now
  .reopen                           is the menubar's own (it opens the
                                    browser), the daemon leaves it alone

and signals: USR1 is "offline now" (a `stop`: /offline to the hub while
the tor container is still up; answered with .daemon-offline-ack), USR2
"online now" (wake), TERM a graceful end (/offline, the proxy, captures
and caffeinate stopped, exit 0: launchd's KeepAlive restarts only an
unsuccessful exit). Sleep and wake come from IOKit on the main thread
(onionpress.mac_power), as they did in the menubar.

The question a Settings-page request stops at (a key import, a restore of
another address: onionpress.handle_action's pending-action/) is not
answered here: it goes into the state file and the menubar asks the person
at the Mac, then runs `handle-action --confirmed … | --cancel` itself.

Everything that talks to the hub is onionpress.onionheaven's: the daemon
holds one OnionHeavenClient (hub_client, issue #479), which owns the
session's registration state and reads this object as its host, so the
Mac and the CLI's HubContext share one implementation and one lock
(_hub_lock). The dual probe is
onionpress.health's; the #266 recovery step on its outcome (the
RepublishTrigger, the request to the watchdog, the wake and offline
resets) is onionpress.reachability's RecoveryWindow, one per daemon.
"""

import os
import plistlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

from . import config as op_config
from . import confirm as op_confirm
from . import key_manager
from . import launcher_ops
from . import onion_auth
from . import onion_hostname
from . import onion_proxy
from . import onionheaven
from . import ports
from . import redact
from . import status_writer
from . import thumbnails
from . import host_cloudflared
from . import updater
from .docker import Docker
from .platform import OS, detect_os
from .health import (
    HealthChecker,
    WEDGE_LOAD_WARN,
    WEDGE_LOAD_ALARM,
    WEDGE_FAILING_STREAK_ALARM,
    decode_curl_reason,
)
from .log_rotation import RotatingLog
from .ports import PortAttributes, port_environ
from .power import CaffeineManager, SystemdInhibitor
from .reachability import RecoveryWindow
from .reachability_stats import ReachabilityStats
from .system_metrics import host_metrics, container_metrics

# The view's side (the state file's reader, the pid, the launchd agent)
# is onionpress.daemon_client's, which imports none of the loops' modules
# (issue #475); re-exported here, where the CLI, the uninstaller and the
# tests have always found it.
from .daemon_client import (  # noqa: F401
    AGENT_LABEL,
    LOCK_FILENAME,
    OFFLINE_ACK_MARKER,
    ONIONNAME_RETRY_MARKER,
    PID_FILENAME,
    QUITTING_MARKER,
    STALE_AFTER_SECONDS,
    STALLED_AFTER_SECONDS,
    STATE_FILENAME,
    _gui_domain,
    _launchctl,
    acquire_daemon_lock,
    agent_label,
    agent_loaded_pid,
    agent_plist,
    agent_plist_path,
    agent_status,
    daemon_lock_held,
    daemon_pid,
    data_dir_label,
    default_data_dir,
    display_state_of,
    install_agent,
    pid_alive,
    pid_path,
    read_state,
    remove_agent,
    request_offline,
    start_agent,
    start_detached,
    state_is_fresh,
    state_path,
    stop_agent,
    systemd_unit,
)

UPLOAD_TRIGGER_MARKER = ".upload-analytics"

# How long `daemon offline` holds the probe at most (Daemon._stop_hold):
# a stop takes the containers down well inside it.
STOP_HOLD_SECONDS = 120

# The state file and status.json are written by onionpress.status_writer
# (one writer for both platforms, issue #523); the names stay here for
# the CLI, the uninstaller and the tests.
PLACEHOLDER_ADDRESSES = status_writer.PLACEHOLDER_ADDRESSES
write_json_atomic = status_writer.write_json_atomic
_utc_now = status_writer.utc_now


def poll_interval(display_state):
    """Seconds between status passes (the menubar's old adaptive schedule):
    30 s when the site is up, 10 s offline, 5 s while starting or stuck."""
    if display_state == "available":
        return 30
    if display_state == "offline":
        return 10
    return 5


def run_daemon_command(sub, paths, log, *, launcher_script="", json_output=False,
                       version="", out=None, no_offline=False):
    """`onionpress daemon [serve|start|stop|status|offline]`."""
    out = out or sys.stdout
    sub = sub or "serve"
    if sub == "serve":
        # A Mac's daemon holds the data dir's serve lock (issue #233): a
        # launchd start and one started without launchd never both run.
        # A loser exits 0, which launchd's KeepAlive leaves down.
        lock = None
        if detect_os() != OS.LINUX:
            os.makedirs(paths.data_dir, mode=0o700, exist_ok=True)
            lock = acquire_daemon_lock(paths.data_dir)
            if lock is None:
                log(f"daemon: another daemon (pid {daemon_pid(paths.data_dir) or '?'}) "
                    f"serves {paths.data_dir}; not starting a second")
                return 0
        try:
            Daemon(paths, version=version, launcher_script=launcher_script).run()
        finally:
            if lock is not None:
                os.close(lock)
        return 0
    if sub == "start":
        ok = start_agent(launcher_script, paths.data_dir, log,
                         port_offset=os.environ.get("ONIONPRESS_PORT_OFFSET"))
        if json_output:
            print(op_confirm.dumps({"ok": ok, **agent_status(paths.data_dir)}), file=out)
        elif not ok:
            print("The OnionPress daemon could not be started (see the log).", file=out)
        return 0 if ok else 1
    if sub == "stop":
        ok = stop_agent(paths.data_dir, log, offline=not no_offline)
        if json_output:
            print(op_confirm.dumps({"ok": ok, **agent_status(paths.data_dir)}), file=out)
        return 0 if ok else 1
    if sub == "status":
        doc = agent_status(paths.data_dir)
        if json_output:
            print(op_confirm.dumps(doc), file=out)
        else:
            running = f"running (pid {doc['pid']})" if doc.get("pid") else "not running"
            if doc.get("without_launchd"):
                running = f"running without launchd (pid {doc['pid']})"
            print(f"OnionPress daemon: {running}; agent "
                  f"{'loaded' if doc['loaded'] else 'not loaded'}; state "
                  f"{'fresh' if doc['state_fresh'] else 'stale or missing'}"
                  + (f" ({doc.get('display_state')})" if doc.get("display_state") else ""),
                  file=out)
        return 0
    if sub == "offline":
        ok = request_offline(paths.data_dir, log)
        if json_output:
            print(op_confirm.dumps({"ok": ok}), file=out)
        return 0 if ok else 1
    print(f"Unknown daemon command: {sub}", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# The daemon
# ---------------------------------------------------------------------------

def _listening_pids(port, run=None):
    """PIDs of the caller's own processes listening on TCP *port* (lsof
    sees no other account's), [] when none or lsof did not answer."""
    run = run or subprocess.run
    try:
        r = run(["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-t"],
                capture_output=True, text=True, timeout=5,
                encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    pids = []
    for tok in (getattr(r, "stdout", None) or "").split():
        if tok.isdigit():
            pids.append(int(tok))
    return pids


def _command_line(pid, run=None):
    run = run or subprocess.run
    try:
        r = run(["ps", "-o", "command=", "-p", str(int(pid))],
                capture_output=True, text=True, timeout=5,
                encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    if getattr(r, "returncode", 1) != 0:
        return ""
    return (r.stdout or "").strip()


def held_by_own_lima_forward(port, colima_home, run=None):
    """True when every listener on *port* that lsof can see is this
    install's own Colima/Lima forward (`ssh: <colima_home>/_lima/colima/
    ssh.sock [mux]`, `limactl hostagent … <colima_home>/_lima/…`), and
    there is at least one. Another Lima VM forwarding the same port, any
    other program, or a holder lsof cannot see (another account's) is
    not ours."""
    pids = _listening_pids(port, run=run)
    if not pids:
        return False
    lima_dirs = {os.path.join(colima_home, "_lima") + os.sep}
    try:
        lima_dirs.add(os.path.join(os.path.realpath(colima_home), "_lima") + os.sep)
    except OSError:
        pass
    for pid in pids:
        cmd = _command_line(pid, run=run)
        if not cmd or not any(d in cmd for d in lima_dirs):
            return False
    return True


class Daemon(PortAttributes):
    """The loops. One instance per process; `run()` blocks until TERM."""

    is_onionheaven = False

    def __init__(self, paths, version="", launcher_script="", log_func=None,
                 docker=None, health_checker=None, data_dir=None, os_name=None):
        self.paths = paths
        # The platform seam (issue #407): every difference between the Mac
        # and Linux below reads this, never detect_os() again.
        self.os_name = os_name or detect_os()
        self.app_support = data_dir or paths.data_dir
        self.config_file = paths.config_file
        self.bin_dir = paths.bin_dir
        self.colima_home = paths.colima_home
        self.docker_socket = paths.docker_socket
        self.launcher_script = launcher_script or (
            os.path.join(paths.app_bundle, "Contents", "MacOS", "onionpress")
            if paths.app_bundle else "")
        self.resources_dir = (os.path.join(paths.app_bundle, "Contents", "Resources")
                              if paths.app_bundle else "")
        self.version = version or self._read_bundle_version() or "unknown"
        os.makedirs(self.app_support, exist_ok=True)
        logs_dir = os.path.join(self.app_support, "logs")

        # Visitor-facing logs get IP pseudonymization on rotation
        # (redact.IP_SCRUB_TYPES, shared with the upload-time scrub).
        def _rotating(log_type):
            scrub = redact.make_scrub_fn(self.app_support,
                                         scrub_ips=redact.scrubs_ips(log_type))
            return RotatingLog(logs_dir, log_type, scrub_fn=scrub)

        self._onionpress_log = _rotating("onionpress")
        self._wp_access_log = _rotating("wordpress-access")
        self._wp_visitors_log = _rotating("wordpress-visitors")
        self._tor_log = _rotating("container-tor")
        self._onionheaven_log = _rotating("container-onionheaven")
        self._wp_errors_log = _rotating("container-wordpress")
        self._db_log = _rotating("container-db")
        self._cloudflared_log = _rotating("container-cloudflared")
        self._tor_client_log = _rotating("container-tor-client")
        self._clearnet_log = _rotating("clearnet")
        self._clearnet_last_offset = 0
        self._container_log_processes = {}
        self._log_func = log_func
        self.log_file = self._onionpress_log.current_path()

        self._docker = docker or Docker(paths, log_func=self.log)
        self._health_checker = health_checker or HealthChecker(
            self._docker, log_func=self.log,
            hub_reference=lambda: onionheaven.reference_hub(self))
        self._wedge_probe_next = 0.0
        self._wedge_last_episode = None

        self._stop = threading.Event()
        self._lock = threading.Lock()          # publish_state
        self._checking_lock = threading.Lock()
        self.checking = False
        self._settings_page_lock = threading.Lock()
        self._settings_page_busy = False
        self._settings_page_failed_at = 0.0
        self._settings_page_error = ""
        self._pending_question = None
        self.startup_time = time.time()

        # Ports: resolved in run() (the running stack's, else the first
        # free offset). Until then the environment's or the default.
        # self.ports is the one holder; port_offset, wp_port, socks_port and
        # proxy_port read it (PortAttributes).
        self.ports = op_config.PortConfig.from_offset(
            int(os.environ.get("ONIONPRESS_PORT_OFFSET", "0") or 0))
        self.runtime_ready = False
        self.port_conflict = []

        # The address cached by the last run, for an instant menu.
        self._had_cached_address = False
        self.onion_address = "Starting..."
        cached = op_config.cached_onion_address(self.app_support)
        if cached:
            self.onion_address = cached
            self._had_cached_address = True
        self.is_onionheaven = onionheaven.is_onionheaven_instance(self.onion_address)
        self.healthcheck_address = None
        self.is_running = False
        self.is_ready = False
        self._sleeping = False
        self.web_log_process = None
        self.web_log_thread = None
        self.last_status_logged = None
        # PREVENT_SLEEP: caffeinate on a Mac, systemd-inhibit on Linux
        # (onionpress.power, one interface).
        inhibitor = SystemdInhibitor if self.os_name == OS.LINUX else CaffeineManager
        self.caffeine = inhibitor(self.app_support, self.log, self.read_config_value)
        self.proxy_server = None
        self.proxy_thread = None
        self._wp_installed = None
        self._setup_marked = False
        self._has_internet = True
        self._last_bootstrap_pct = 0
        self._bootstrap_stall_count = 0
        self._yellow_since = None
        self._last_check_complete_ts = time.time()
        self._was_ready = False
        self._tor_internally_ready = False
        self._wordpress_confirmed = False
        self._onionheaven_overview = None   # onionheaven.overview(), from check_status
        self._onionheaven_checked = False
        self._pending_manual_upload = False
        self._onionname_retry_in_flight = False
        self._onionname_retry_giveup = False
        self._onionname_collision = None
        self.cloudflare_tunnel_enabled = bool(self.read_config_value("CLOUDFLARE_TUNNEL_TOKEN"))
        # A host connector for the same tunnel (host_cloudflared, #547):
        # True / False / None (not asked, or could not be), the views show it.
        self.host_cloudflared = None
        self._host_cloudflared_checked_at = 0.0
        self._quitting = False
        # Set by `daemon offline` (the launcher's stop): no probe until the
        # stop has taken the stack down (_stop_hold).
        self._stopping = False
        self._stopping_since = 0.0
        self._consecutive_fail_count = 0
        self._wedge_warning_fired = False
        self._last_not_running = None
        self._s3_keys_reconcile_started = False
        self._analytics_sharing_started = False
        self._clearnet_capture_started = False
        self._capture_supervisor_thread = None
        self._images_present = {"wordpress": False, "mariadb": False, "tor": False}
        # Linux: rootless Docker's network namespace as /proc names it; a
        # new one (the daemon restarted behind our back) holds none of the
        # WordPress network's egress rules (_watch_rootless_netns).
        self._rootless_netns = None
        self._hub_gate_said = False
        self._power = None
        self._last_status_payload = None
        self._containers_seen = {}       # the last pass's {name: state}
        self._status_fields = {}         # status_writer.gather_fields' answers

        self._reachability_stats = ReachabilityStats()
        # The #266 recovery step (onionpress.reachability, shared with
        # Linux). Late-bound, so a replaced log or config reader is seen.
        self._recovery = RecoveryWindow(
            self._docker, lambda m: self.log(m),
            read_config_value=lambda k, d: self.read_config_value(k, d))
        self._last_probe_code = ""
        self._last_probe_why = ""
        self._last_probe_ms = 0
        self._last_reachability = (None, None)
        self._last_snapshot_ts = time.time()
        self._snapshot_interval_seconds = 12 * 3600

        onionheaven.use_configured_hub(
            self.read_config_value("ONIONHEAVEN_ADDRESS", ""), self.log)
        # The OnionHeaven client: registration, heartbeat, /offline, the
        # opt-out and the record's upkeep. Its hooks are late-bound, so a
        # replaced health checker or docker is seen.
        self.hub_client = onionheaven.OnionHeavenClient(
            self,
            sleeping=lambda: self._sleeping,
            wordpress_healthy=lambda: self._health_checker.check_wordpress_local(),
            docker=lambda: self._docker,
            drives_own_snapshot=True)

    # -- small helpers -----------------------------------------------------


    @property
    def docker(self):
        """The one docker runner (issue #477): what onionheaven's client,
        the analytics upload and the status writer run through."""
        return self._docker
    def _read_bundle_version(self):
        try:
            with open(os.path.join(self.paths.app_bundle, "Contents", "Info.plist"), "rb") as f:
                return plistlib.load(f).get("CFBundleShortVersionString", "")
        except (OSError, ValueError, AttributeError, TypeError):
            return ""

    def log(self, message):
        """Timestamped line in onionpress-YYYY-MM-DD-NNN.log (this process
        owns that log; the menubar writes menubar-*.log)."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] {message}\n"
        if self._log_func is not None:
            self._log_func(message)
        try:
            self._onionpress_log.write(line)
        except Exception:
            pass

    def read_config_value(self, key, default=""):
        return op_config.read_value(self.config_file, key, default)

    _read_config_value = read_config_value

    def check_internet_connectivity(self):
        # A default route, and Tor not saying it reaches no relay (a
        # captive portal, #139): HealthChecker.network_reachable.
        return self._health_checker.network_reachable()

    def run_launcher(self, args, timeout=60, env=None):
        """`<launcher> <args>`: the returncode and stdout (stripped), or
        (None, None) when it could not run. stdin is /dev/null."""
        if not self.launcher_script:
            return None, None
        try:
            r = subprocess.run(
                [self.launcher_script, *args], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
                stdin=subprocess.DEVNULL, env={**os.environ, **(env or {})})
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"Error running onionpress {' '.join(args)}: {e}")
            return None, None
        return r.returncode, (r.stdout or "").strip()

    def run_cli(self, args, timeout=60):
        """`onionpress --data-dir <data dir> <args>` in this interpreter
        (derivatives.isolated_cli_argv, never `-m`): the returncode and
        stdout (stripped), or (None, None) when it could not run. For a
        subcommand that is the CLI's alone, with no launcher case."""
        from .derivatives import isolated_cli_argv
        try:
            r = subprocess.run(
                isolated_cli_argv("--data-dir", self.app_support, *args),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, stdin=subprocess.DEVNULL, cwd=self.app_support)
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"Error running onionpress {' '.join(args)}: {e}")
            return None, None
        return r.returncode, (r.stdout or "").strip()

    def _marker(self, name):
        return os.path.join(self.app_support, name)

    def _take_marker(self, name):
        """True once if the marker file exists (and remove it)."""
        path = self._marker(name)
        if not os.path.exists(path):
            return False
        try:
            os.remove(path)
        except OSError:
            pass
        return True

    @property
    def display_state(self):
        return display_state_of(self._state_fields(), time.time())

    @property
    def local_url(self):
        return f"http://localhost:{self.wp_port}"

    def _address_known(self):
        return status_writer.address_known(self.onion_address)

    # -- the state file ----------------------------------------------------

    def _state_fields(self):
        return {
            "is_running": self.is_running,
            "is_ready": self.is_ready,
            "has_internet": self._has_internet,
            "yellow_since": self._yellow_since,
            "last_check_complete": self._last_check_complete_ts,
        }

    def state_document(self, now=None):
        """daemon-state.json's content (status_writer.state_document: the
        one builder, with status.json under "status")."""
        return status_writer.state_document(self, now)

    def publish_state(self):
        """Rewrite daemon-state.json (where the menubar's update_menu was)."""
        try:
            with self._lock:
                status_writer.publish(self)
        except Exception as e:
            self.log(f"daemon: could not write the state file: {e}")

    # The menubar's update_menu() calls, kept by name so the moved code
    # reads as it did.
    update_menu = publish_state


    # -- run -----------------------------------------------------------------

    def run(self):
        """Blocks until TERM. The main thread serves IOKit's sleep/wake
        callbacks (a CFRunLoop, run a second at a time so Python signal
        handlers still run) and the threads do the work."""
        self._write_pid()
        signal.signal(signal.SIGTERM, self._on_term)
        signal.signal(signal.SIGINT, self._on_term)
        signal.signal(signal.SIGUSR1, self._on_usr1)
        signal.signal(signal.SIGUSR2, self._on_usr2)
        self._pending_offline = False
        self._pending_online = False

        self.log("=" * 60)
        self.log(f"=== OnionPress daemon starting (v{self.version}, pid {os.getpid()}) ===")
        self.log("=" * 60)
        self._log_version_info()
        self._setup_environment()
        self._resolve_ports_at_start()
        if self.os_name != OS.LINUX:
            self._share_app_bundle()
        self.publish_state()

        self._power = None
        self._register_power_events()

        threading.Thread(target=self._status_loop, daemon=True, name="status").start()
        self.start_thumbnail_generator()

        try:
            while not self._stop.is_set():
                self._main_loop_once(1.0)
                if self._pending_offline:
                    self._pending_offline = False
                    self._offline_now()
                if self._pending_online:
                    self._pending_online = False
                    self.handle_wake()
        finally:
            self._shutdown()

    def _main_loop_once(self, seconds):
        """One turn of the main run loop: on a Mac IOKit's callbacks fire
        here (the handler turns the CFRunLoop); on Linux the handler's
        GLib loop runs in its own thread and this just waits."""
        try:
            if self._power is not None and self._power.run_loop_once(seconds):
                return
        except Exception:
            pass
        self._stop.wait(seconds)

    def _power_handler_class(self):
        """The platform's sleep/wake events, one interface: IOKit's
        delay-inhibitor on a Mac (onionpress.mac_power), logind's on
        Linux (onionpress.power.LogindPowerHandler)."""
        if self.os_name == OS.LINUX:
            from .power import LogindPowerHandler
            return LogindPowerHandler
        from .mac_power import MacPowerHandler
        return MacPowerHandler

    def _register_power_events(self):
        """Sleep: /offline and DEL_ONION inside the platform's delay-
        inhibitor window, wake: USR2 to the watchdogs (handle_sleep /
        handle_wake, the one policy). Without a registration the
        clock-gap check in check_status is what notices a suspend."""
        try:
            handler = self._power_handler_class()(
                on_will_sleep=lambda: None if self._quitting else self.handle_sleep(),
                on_has_powered_on=lambda: None if self._quitting else self.handle_wake(),
                log=self.log)
            if handler.register():
                self._power = handler
                self.log(f"Registered for sleep and wake events ({type(handler).__name__})")
            else:
                self.log("WARNING: no sleep registration; sleep is noticed by the clock gap only")
        except Exception as e:
            self.log(f"WARNING: power handler init failed: {e}")

    def _write_pid(self):
        try:
            with open(pid_path(self.app_support), "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except OSError as e:
            self.log(f"daemon: could not write the pid file: {e}")

    def _remove_pid(self):
        try:
            with open(pid_path(self.app_support), encoding="utf-8") as f:
                if int(f.read().strip()) == os.getpid():
                    os.remove(pid_path(self.app_support))
        except (OSError, ValueError):
            pass

    def _on_term(self, signum, frame):
        self.log(f"Received signal {signum}: stopping")
        self._stop.set()

    def _on_usr1(self, signum, frame):
        self._pending_offline = True

    def _on_usr2(self, signum, frame):
        self._pending_online = True

    def _shutdown(self):
        """TERM: the hub hears /offline while the tor container is still
        up (a `quit` stops the containers after the daemon; a plain
        restart by launchd or an update comes right back, so only when
        the stack is going down too: `daemon stop` writes
        .daemon-quitting), the proxy, the captures and caffeinate end,
        the pid file goes."""
        self._quitting = True
        # The next daemon waits for this one's WordPress port to free before
        # detecting its offset (a Colima forward can outlast the process).
        try:
            with open(self._marker(ports.PREVIOUS_OFFSET_SENTINEL), "w") as f:
                f.write(str(self.port_offset))
        except OSError:
            pass
        try:
            if (self.hub_client.registration_succeeded and not self.is_onionheaven
                    and self._take_marker(QUITTING_MARKER)):
                try:
                    self.hub_client.notify_offline()
                except Exception:
                    pass
        except Exception:
            pass
        self.stop_onion_proxy()
        self.stop_web_log_capture()
        self.stop_container_log_capture()
        self.caffeine.stop()
        if self._power is not None:
            try:
                self._power.stop()
            except Exception:
                pass
        self._remove_pid()
        self.log("OnionPress daemon stopped")

    def _offline_now(self):
        """USR1 (`onionpress daemon offline`, from the launcher's `stop`):
        hold the probe (_stop_hold), tell the hub /offline now, as the
        menubar's Stop did before stopping the containers, and
        acknowledge."""
        self._stopping = True
        self._stopping_since = time.monotonic()
        try:
            if self.hub_client.registration_succeeded and not self.is_onionheaven:
                try:
                    ok = bool(self.hub_client.notify_offline())
                    self.log(f"daemon: /offline before stop {'landed' if ok else 'MISSED'}")
                except Exception as e:
                    self.log(f"daemon: /offline before stop failed: {e}")
        finally:
            try:
                with open(self._marker(OFFLINE_ACK_MARKER), "w") as f:
                    f.write(str(os.getpid()))
            except OSError:
                pass

    def _stop_hold(self):
        """True while a stop announced by `daemon offline` is under way:
        the containers going down make every probe fail, which is no
        evidence about the onion service. Lifted by the first pass that
        sees the stack down (check_status), by a wake, or after
        STOP_HOLD_SECONDS when the stop never took the stack down (a
        failed stop, or a restart quicker than one status pass)."""
        if not self._stopping:
            return False
        if time.monotonic() - self._stopping_since < STOP_HOLD_SECONDS:
            return True
        self._stopping = False
        self.log("daemon: the stack did not go down after `daemon offline`; probing again")
        return False

    # -- start-up ------------------------------------------------------------

    def _setup_environment(self):
        """What the menubar's __init__ exported for its children: the
        bundle's bin first on PATH, this install's Colima and Docker. On
        Linux: the Docker daemon the rest of OnionPress uses (issue #503:
        the unit runs without the launcher, which exports DOCKER_HOST to
        the user's rootless socket; without it plain `docker` went to
        /var/run/docker.sock and every call failed), the rule of
        platform.resolve_paths (the rootless socket when it exists, else
        the system one), a preset DOCKER_HOST kept. The daemon's own
        Docker (self._docker) is built from the same paths; this is for
        the children that read the environment (the launcher, the
        helpers the hub client and key_manager run)."""
        if self.os_name == OS.LINUX:
            if not os.environ.get("DOCKER_HOST") and os.path.exists(self.docker_socket):
                os.environ["DOCKER_HOST"] = f"unix://{self.docker_socket}"
            self.log(f"Docker: {os.environ.get('DOCKER_HOST') or 'docker\'s default'}")
            return
        docker_config_dir = os.path.join(self.app_support, "docker-config")
        if self.bin_dir:
            os.environ["PATH"] = f"{self.bin_dir}:{os.environ.get('PATH', '')}"
        os.environ["COLIMA_HOME"] = self.colima_home
        os.environ["LIMA_HOME"] = os.path.join(self.colima_home, "_lima")
        # Colima honours COLIMA_HOME only when the directory exists (else it
        # uses ~/.colima, socket forward included): make it before the
        # first colima call, on a fresh install too (#370).
        os.makedirs(os.environ["LIMA_HOME"], exist_ok=True)
        os.environ["LIMA_INSTANCE"] = "onionpress"
        os.environ["DOCKER_HOST"] = f"unix://{self.docker_socket}"
        os.environ["DOCKER_CONFIG"] = docker_config_dir
        try:
            os.makedirs(docker_config_dir, exist_ok=True)
            docker_config_file = os.path.join(docker_config_dir, "config.json")
            if not os.path.exists(docker_config_file):
                with open(docker_config_file, "w") as f:
                    f.write('{\n\t"auths": {},\n\t"currentContext": "colima"\n}\n')
            cli_plugins_dir = os.path.join(docker_config_dir, "cli-plugins")
            os.makedirs(cli_plugins_dir, exist_ok=True)
            compose_plugin_dest = os.path.join(cli_plugins_dir, "docker-compose")
            bundled_compose = os.path.join(self.bin_dir, "docker-compose") if self.bin_dir else ""
            system_compose = os.path.expanduser("~/.docker/cli-plugins/docker-compose")
            if bundled_compose and os.path.isfile(bundled_compose) and not os.path.exists(compose_plugin_dest):
                os.symlink(bundled_compose, compose_plugin_dest)
            elif os.path.islink(system_compose) and not os.path.exists(compose_plugin_dest):
                os.symlink(system_compose, compose_plugin_dest)
        except OSError:
            pass

    def _resolve_ports_at_start(self):
        """Multi-user port offset (CLAUDE.md): ports.resolve_at_start, the
        one rule (issue #405), with no preset: the daemon is the resolver
        the launcher and the CLI take ONIONPRESS_PORT_OFFSET from. It
        waits for our previous instance's port to free
        (.previous-port-offset), then reads the running stack's published
        port or allocates by bind-probing. A Colima found running is left
        alone: with no daemon alive it is a launchd restart after a crash,
        a `daemon stop` + `start` or a terminal `onionpress start`, each a
        live site, and its port is read rather than offset around. The
        result goes into the environment (the launcher honours
        ONIONPRESS_PORT_OFFSET) and the state file (the menubar reads its
        ports from there)."""
        try:
            pc = ports.resolve_at_start(self.app_support, docker=self._docker, log=self.log)
        except Exception as e:
            self.log(f"daemon: port detection failed ({e}); using the environment's offset")
            pc = op_config.PortConfig.from_offset(self.port_offset)
        self._apply_ports(pc)
        self.log(f"Ports: offset {self.port_offset} (WordPress {self.wp_port}, "
                 f"SOCKS {self.socks_port}, proxy {self.proxy_port})")

    def _apply_ports(self, pc):
        """Make *pc* this daemon's ports: self.ports (which the proxy
        server reads at each request), the environment the launcher and
        other children inherit, and onion_proxy's defaults."""
        self.ports = pc
        os.environ.update(port_environ(pc))
        onion_proxy.PROXY_PORT = pc.proxy_port
        onion_proxy.PHP_PROXY_PORT = pc.wp_port

    def _resync_ports(self):
        """After the stack came up: the port Docker actually published,
        which can differ from the start-time snapshot (a stop/start that
        raced another process's allocation)."""
        running_port = launcher_ops.get_running_wp_port(self._docker)
        if running_port is None or running_port == self.wp_port:
            return
        pc = op_config.PortConfig.from_offset(running_port - 8080)
        self.log(f"Port resync: was {self.wp_port}, running stack is on {running_port}")
        self._apply_ports(pc)

    def check_port_conflict(self):
        """Ports bound by something else while our containers are not up:
        [ports], reported in the state for the menubar's dialog.

        The bind test finds a port held by anyone (another account's
        process included, which lsof cannot see). On a Mac a busy port
        held only by this install's own Colima forward (Lima's ssh mux or
        hostagent, which keep the forwarded ports while the containers
        are stopped or merely slow to answer) is not a conflict: lsof
        sees the caller's own processes, so it can name ours, and a
        holder it cannot see stays a conflict."""
        import socket
        in_use = []
        for port in (self.wp_port, self.socks_port, self.proxy_port):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(1)
                    s.bind(("127.0.0.1", port))
            except OSError:
                in_use.append(port)
        if in_use and self.os_name != OS.LINUX and self.colima_home:
            in_use = [p for p in in_use
                      if not held_by_own_lima_forward(p, self.colima_home)]
        return in_use

    def _log_version_info(self):
        try:
            self.log(f"Version: {self.version}")
            self.log(f"Bundle: {self.paths.app_bundle or '(none)'}")
            self.log(f"Launcher: {self.launcher_script or '(none)'}")
            self.log(f"Python: {sys.version.split()[0]} ({sys.executable})")
            self.log(f"Data dir: {self.app_support}")
            if self._had_cached_address:
                self.log(f"Onion address: {self.onion_address}")
            if os.environ.get("ONIONPRESS_DAEMON_LAUNCHD"):
                self.log("Running under launchd (" + agent_label(self.app_support) + ")")
            elif os.environ.get("ONIONPRESS_DAEMON_DETACHED"):
                self.log("Running without launchd (no GUI session: restarted by the next "
                         "`onionpress start`, not after a crash)")
            elif os.environ.get("INVOCATION_ID"):
                self.log("Running under systemd (" + systemd_unit(self.app_support) + ")")
            # Signing goes on without libsodium (a heartbeat that cannot
            # be signed lets the hub take the site over), but on
            # variable-time pure Python: say so (the Mac bundle has it;
            # a Linux install needs python3-nacl).
            if not onion_auth.signing_uses_libsodium():
                self.log("WARNING: Requests are signed without libsodium (pure-Python "
                         "ed25519, not constant-time): install python3-nacl "
                         "(sudo apt install python3-nacl)")
        except Exception:
            pass

    # -- the status loop (the menubar's start_status_checker) ----------------

    def _status_loop(self):
        while not self._stop.is_set():
            if self._sleeping:
                self._stop.wait(30)
                continue
            try:
                self.check_status()
            except Exception as e:
                self.log(f"ERROR in the status loop: {e}")
            self._stop.wait(poll_interval(self.display_state))

    def _runtime_ready(self):
        """Docker answers (on a Mac the launcher may still be initializing
        Colima: its .initialized marker first)."""
        if (self.os_name != OS.LINUX
                and not os.path.exists(os.path.join(self.colima_home, ".initialized"))):
            return False
        r = self._docker.run(["info"], timeout=5, quiet=True)
        return r.ok

    # -- Linux: rootless Docker's network namespace --------------------------

    def _read_rootless_netns(self):
        """Rootless Docker's network namespace, as /proc names it ("" under
        system Docker or when it cannot be read): the bash status loop's
        rootless_netns."""
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        try:
            with open(os.path.join(runtime, "dockerd-rootless", "child_pid"), encoding="utf-8") as f:
                pid = int(f.read().strip())
            return os.readlink(f"/proc/{pid}/ns/net")
        except (OSError, ValueError):
            return ""

    def _watch_rootless_netns(self):
        """A rootless daemon that restarts behind our back (a crash, a
        manual `systemctl --user restart docker`) brings the containers
        back in a new namespace without the WordPress network's egress
        rules (issue #144): put them back, once per namespace, through
        `onionpress wordpress-egress` (the start's own step)."""
        if self.os_name != OS.LINUX:
            return
        now = self._read_rootless_netns()
        if self._rootless_netns is None:
            self._rootless_netns = now
            return
        if now and now != self._rootless_netns:
            self.log("Rootless Docker's network namespace changed (daemon restarted); "
                     "re-applying the WordPress network's egress block")
            self._rootless_netns = now
            threading.Thread(
                target=lambda: self.run_cli(["wordpress-egress", "--wp-port", str(self.wp_port)],
                                            timeout=300),
                daemon=True, name="wordpress-egress").start()

    def _containers(self):
        """[(name, state)] of this install's containers
        (status_writer.list_containers), None when docker did not answer."""
        return status_writer.list_containers(self._docker)

    def _check_images_present(self):
        """Which of the stack's images are here (the first-run setup
        window's "Downloading images" step reads it from the state)."""
        r = self._docker.run(["images", "--format", "{{.Repository}}"], timeout=5, quiet=True)
        if not r.ok:
            return
        repos = r.output.split()
        for name in self._images_present:
            if not self._images_present[name] and any(name in repo for repo in repos):
                self._images_present[name] = True
                self.log(f"Image downloaded: {name}")

    def _read_served_address(self):
        return onion_hostname.read_served_address(self._docker)

    HOST_CLOUDFLARED_INTERVAL = 300

    def _check_host_cloudflared(self, now=None):
        """While the tunnel is on, every HOST_CLOUDFLARED_INTERVAL: is a
        host cloudflared serving the same tunnel (issue #547: the
        menubar's launch-time pgrep, now the daemon's on both platforms;
        the views show `host_cloudflared` from the state)."""
        if not self.cloudflare_tunnel_enabled:
            self.host_cloudflared = None
            self._host_cloudflared_checked_at = 0.0
            return
        now = time.time() if now is None else now
        if now - self._host_cloudflared_checked_at < self.HOST_CLOUDFLARED_INTERVAL:
            return
        self._host_cloudflared_checked_at = now
        found = host_cloudflared.running(self.os_name)
        if found is None:
            self.log("Host cloudflared check failed (no answer)")
        elif found and not self.host_cloudflared:
            self.log("WARNING: Host-level cloudflared detected — this causes intermittent 502 errors")
        elif not found and self.host_cloudflared:
            self.log("Host-level cloudflared no longer running")
        if found is not None:
            self.host_cloudflared = found

    def _share_app_bundle(self):
        """Once per start on a Mac: the app bundle group-writable for the
        admin group, so another admin user's update can replace it
        (updater.share_bundle_with_admins; until #547 the menubar's)."""
        if self.paths.app_bundle:
            updater.share_bundle_with_admins(self.paths.app_bundle, log=self.log)

    def check_status(self):
        """One pass: containers, address, internet, WordPress, the dual
        probe and the republish trigger, the hub's loops, the captures,
        caffeinate, the proxy, status.json and the Settings page's
        requests. The menubar's check_status, with its menu updates
        turned into state writes."""
        if self._quitting:
            return
        with self._checking_lock:
            if self.checking:
                return
            self.checking = True
        try:
            if (not self._wedge_warning_fired and self._yellow_since
                    and (time.time() - self._yellow_since) > 600):
                self.log(
                    "WEDGE WARNING: onion service unreachable for 10+ min. "
                    "Automatic recovery: see the `probe verdict=` and "
                    "`descriptor republish` lines (REPUBLISH_ON_UNREACHABLE="
                    f"{'yes' if self._recovery.republish_enabled() else 'no'}).")
                self._wedge_warning_fired = True

            self._check_host_cloudflared()

            if not self.runtime_ready:
                self.runtime_ready = self._runtime_ready()
                if self.runtime_ready:
                    self.log("Container runtime is ready")

            # The Share Now button (handle-action's upload-analytics, #528)
            # and `onionpress upload-analytics`: the data dir's marker
            if self._take_marker(UPLOAD_TRIGGER_MARKER):
                self.log("Upload-analytics trigger detected")
                threading.Thread(target=self._manual_analytics_upload, daemon=True).start()

            # A new onionname after a collision
            if self._take_marker(ONIONNAME_RETRY_MARKER):
                self._onionname_retry_giveup = False
                self._onionname_collision = None

            # Settings changed by `onionpress config set` (the CLI leaves
            # the keys in .config-changed)
            self.apply_config_changes(op_config.take_config_changes(self.app_support))

            if self.runtime_ready and not all(self._images_present.values()):
                self._check_images_present()
            if self.runtime_ready:
                self._watch_rootless_netns()

            containers = self._containers() if self.runtime_ready else None
            self._containers_seen = dict(containers or [])
            not_running = []
            if containers:
                self.is_running = all(state.lower() == "running" for _, state in containers)
                not_running = sorted(f"{name} ({state})" for name, state in containers
                                     if state.lower() != "running")
            else:
                self.is_running = False
            if not_running != self._last_not_running:
                if not_running:
                    self.log("Containers not running: " + ", ".join(not_running))
                self._last_not_running = not_running

            was_running = self._last_pass_running
            self._last_pass_running = self.is_running
            if self.is_running and not was_running:
                # The stack just came up (a start or restart): the port it
                # really published, and onionheaven's HSFETCH timer armed
                # for the cold start (tor-watchdog arms its own).
                self._resync_ports()
                if self._signal_watchdog("onionheaven", "USR2"):
                    self.log("Sent USR2 (start) to onionheaven watchdog")

            if self.is_running:
                self._probe_vm_wedge()

            if self.is_running:
                addr = self._read_served_address()
                if addr:
                    self.onion_address = addr
                    self.is_onionheaven = onionheaven.is_onionheaven_instance(addr)
                    try:
                        with open(self._marker("onion_address"), "w") as f:
                            f.write(addr)
                    except OSError:
                        pass
                else:
                    self.onion_address = "Generating address..."

                had_internet = self._has_internet
                self._has_internet = self.check_internet_connectivity()
                if not self._has_internet and had_internet:
                    self.log("Internet connectivity lost")
                elif self._has_internet and not had_internet:
                    self.log("Internet connectivity restored")
                    # The time offline is not time spent failing to
                    # connect: the stuck clock ("Slow to connect")
                    # starts now (#139, T1 (b) no-route read "stuck"
                    # right after the route came back).
                    if not self.is_ready:
                        self._yellow_since = time.time()
                    self.publish_state()

                if not self._has_internet:
                    if self.is_ready:
                        self.log("Going offline — no internet connection")
                    self.is_ready = False
                    self._last_reachability = (None, None)
                    self._recovery.note_offline()
                    if self._yellow_since is None:
                        self._yellow_since = time.time()
                else:
                    self._full_health_pass()

                if self.web_log_process is None:
                    threading.Thread(target=self.start_web_log_capture, daemon=True).start()
                if not self._container_log_processes:
                    threading.Thread(target=self.start_container_log_capture, daemon=True).start()
                if not self._clearnet_capture_started and self.os_name != OS.LINUX:
                    # The Colima VM's dmesg; Linux's egress rules log to
                    # the host's kernel log, which the daemon does not read.
                    self._clearnet_capture_started = True
                    threading.Thread(target=self.start_clearnet_log_capture, daemon=True).start()

                self.caffeine.start()

                if self.proxy_server is None:
                    self.start_onion_proxy()
                else:
                    self.proxy_server.onion_address = self.onion_address
                    self.proxy_server.healthcheck_address = self.healthcheck_address
                    self.proxy_server.tor_ready = self.is_ready

                if self.healthcheck_address is None and self._tor_internally_ready:
                    self.read_healthcheck_address()

                if self.is_ready and self._pending_manual_upload:
                    self._pending_manual_upload = False
                    self.log("Analytics upload: running queued Share Now request")
                    threading.Thread(target=self._manual_analytics_upload, daemon=True).start()

                self.write_status_to_volume()
                self.poll_settings_page()
                self._check_wordpress_installed()
                self._hub_loops()
            else:
                self._stopping = False
                if was_running or self.is_ready:
                    self.log("Service stopped")
                    self.last_status_logged = None
                if not self.onion_address or self.onion_address in ("Starting...", "Generating address..."):
                    self.onion_address = "Not running"
                self.is_ready = False
                self._last_reachability = (None, None)
                self._recovery.note_offline()
                self._wp_installed = None
                self._was_ready = False
                self._last_bootstrap_pct = 0
                self._bootstrap_stall_count = 0
                self._yellow_since = None
                self._consecutive_fail_count = 0
                self._wedge_warning_fired = False
                self.healthcheck_address = None
                self._onionheaven_checked = False
                self.hub_client.reset_session()
                self._tor_internally_ready = False
                if self.web_log_process is not None:
                    self.stop_web_log_capture()
                    self.stop_container_log_capture()
                self.caffeine.stop()
                # The extension's proxy serves only while the stack runs (it
                # would otherwise hold its own port against the conflict
                # check below and answer for a stopped site).
                self.stop_onion_proxy()
                # The stopped status (the host copy, the state file's
                # "status"); nothing goes into a volume that is down.
                self.write_status_to_volume()
                if containers is None:
                    # Docker did not answer (a timeout, a busy VM): the
                    # stack may well be up and holding its own ports, so
                    # a bind test says nothing. No dialog on a blip.
                    self.port_conflict = []
                elif self.runtime_ready:
                    self.port_conflict = self.check_port_conflict()
                    if self.port_conflict and not self._port_conflict_logged:
                        self.log("Port conflict: ports "
                                 f"{', '.join(map(str, self.port_conflict))} already in use "
                                 "by another process")
                    self._port_conflict_logged = bool(self.port_conflict)
            if self.is_running:
                self.port_conflict = []
                self._port_conflict_logged = False

            self._maybe_emit_snapshot()
        except Exception as e:
            self.log(f"ERROR in check_status: {e}")
            import traceback
            self.log(traceback.format_exc())
        finally:
            self._last_check_complete_ts = time.time()
            self.checking = False
            self.publish_state()

    _last_pass_running = False
    _port_conflict_logged = False

    def _full_health_pass(self):
        """Internet is there: WordPress, then the dual probe and the #266
        recovery step (RecoveryWindow, shared with Linux)."""
        if self._stop_hold():
            # A stop is taking the stack down: no probe, so no failure
            # path (reference onions, wedge classification) and nothing
            # towards a republish.
            self._recovery.note_offline()
            return
        current_status = (self.is_running, self.onion_address)
        should_log = (current_status != self.last_status_logged) or not self.is_ready
        if not self._wordpress_confirmed:
            wordpress_ready = self._health_checker.check_wordpress_external(self.wp_port, log=should_log)
            if wordpress_ready:
                self._wordpress_confirmed = True
        else:
            wordpress_ready = True
        tor_reachable = self.check_tor_reachability(log_result=should_log)
        if self._stop_hold():
            # The stop began while this probe ran: its failure is the
            # stop's.
            self._recovery.note_offline()
            return
        self._reachability_stats.record_probe(tor_reachable, self._last_probe_code, self._last_probe_ms)
        self._recovery.step(self._tor_internally_ready, tor_reachable,
                            self._last_probe_code, self._last_probe_why)

        previous_ready = self.is_ready
        ready_now = wordpress_ready and tor_reachable
        if ready_now and not previous_ready:
            _now = time.time()
            if self._reachability_stats.current_yellow_start_ts is not None:
                _ydur = int(_now - self._reachability_stats.current_yellow_start_ts)
                self._reachability_stats.exit_yellow(_now)
                self.log(f"reachability: yellow → purple (http={self._last_probe_code}, "
                         f"{self._last_probe_ms}ms, yellow lasted {_ydur}s)")
            elif not self._was_ready:
                self._reachability_stats.reset_session(_now)
            self.is_ready = True
            self._was_ready = True
            self._bootstrap_stall_count = 0
            self._yellow_since = None
            self._consecutive_fail_count = 0
            self._wedge_warning_fired = False
            elapsed = int(time.time() - self.startup_time)
            self.log(f"✓ System fully operational (launched in {elapsed}s)")
            self.last_status_logged = current_status
            self._mark_setup_complete_once_installed()
            self.cloudflare_tunnel_enabled = bool(self.read_config_value("CLOUDFLARE_TUNNEL_TOKEN"))
            if not self._s3_keys_reconcile_started:
                self._s3_keys_reconcile_started = True
                threading.Thread(target=self._reconcile_archive_s3_keys, daemon=True).start()
            self.publish_state()
        elif ready_now:
            self.is_ready = True
            self._mark_setup_complete_once_installed()
            self._bootstrap_stall_count = 0
            self._yellow_since = None
            self._consecutive_fail_count = 0
            self._wedge_warning_fired = False
            self.last_status_logged = current_status
        elif previous_ready and not ready_now:
            if self._stopping or self._quitting:
                self.is_ready = False
                self._consecutive_fail_count = 0
            else:
                self._consecutive_fail_count += 1
                if self._consecutive_fail_count >= 2:
                    self.is_ready = False
                    _trip_ts = time.time()
                    self._yellow_since = _trip_ts
                    self._bootstrap_stall_count = 0
                    self.hub_client.heartbeat_succeeded = False
                    self.startup_time = _trip_ts
                    self._reachability_stats.enter_yellow(_trip_ts)
                    self.log(f"reachability: purple → yellow (http={self._last_probe_code}, "
                             f"{self._last_probe_ms}ms, after 2 fails)")
        else:
            pct = self._parse_bootstrap_percentage()
            if pct > self._last_bootstrap_pct:
                self._last_bootstrap_pct = pct
                self._bootstrap_stall_count = 0
            else:
                self._bootstrap_stall_count += 1
            if self._yellow_since is None:
                self._yellow_since = time.time()

    def _hub_loops(self):
        """OnionHeaven: hub mode once, the heartbeat once Tor is
        bootstrapped, the opt-out and upkeep, analytics, the onionname
        retry (the menubar's second half of check_status)."""
        if self.is_ready and not self._onionheaven_checked:
            self._onionheaven_checked = True
            if self.is_onionheaven:
                self.log("OnionHeaven mode activated (heartbeat monitor runs in onionheaven container)")
            if onionheaven.should_auto_prevent_sleep(self.onion_address):
                sleep_marker = self._marker(".onionheaven_sleep_set")
                if not os.path.exists(sleep_marker):
                    self.write_config_value("PREVENT_SLEEP", "never")
                    try:
                        with open(sleep_marker, "w") as f:
                            f.write("1")
                    except OSError:
                        pass
                    self.log("Auto-set PREVENT_SLEEP=never for always-awake machine (first detection)")
                self.caffeine.stop()
                self.caffeine.start()

        tor_bootstrapped = self._last_bootstrap_pct >= 100 or self.is_ready
        # The heartbeat on "yes" (or unset), the opt-out's /unregister on
        # "no", and the record's upkeep: the client's, re-read every cycle.
        # Not before WordPress is installed (hub_registration_allowed).
        self.hub_client.tick(tor_bootstrapped and self.hub_registration_allowed(),
                             self._address_known())

        if tor_bootstrapped and self._address_known() and not self._analytics_sharing_started:
            self._analytics_sharing_started = True
            from . import analytics_sharing
            analytics_sharing.start_analytics_sharing(self)

        self._drop_answered_onionname_collision()
        if (tor_bootstrapped and self._address_known() and not self.is_onionheaven
                and not self._onionname_retry_in_flight and not self._onionname_retry_giveup):
            pending = self.read_config_value("ONIONNAME", "")
            # "declined" (`onionname skip`): the owner left a taken name
            # unregistered, so it is not asked about again.
            settled = self.read_config_value("ONIONNAME_REGISTERED", "no") in ("yes", "declined")
            # Not while OnionHeaven is off, nor with ONIONHOME_ADDRESS
            # empty: onionnames_registrar.configured_onionhome.
            if pending and not settled and self._onionhome_address():
                self._onionname_retry_in_flight = True
                threading.Thread(target=self._retry_pending_onionname, daemon=True,
                                 name="onionname-retry").start()

    def hub_registration_allowed(self):
        """Issue #464: nothing registers the address with the OnionHeaven
        hub before WordPress is installed. On a Mac Tor is not started
        before the first run's setup (start-tor below), so the question
        does not arise; on Linux the start brings Tor up at once and a
        headless install may wait days for `onionpress setup`, so the hub
        loops wait for `wp core is-installed` (until #407 a runtime mask
        of the heartbeat unit held by the launcher)."""
        if self.os_name != OS.LINUX:
            return True
        return self._wp_installed is True

    def _check_wordpress_installed(self):
        """First run: once WordPress is installed, on a Mac start Tor (the
        launcher's start-tor; until then the install is reachable only
        through the extension's proxy); on Linux open the hub gate (the
        start brought Tor up already, behind the image's install-page
        rule and the loopback bind)."""
        if self._wp_installed is True:
            return
        if self.os_name == OS.LINUX:
            installed = self.check_wp_installed()
            if installed:
                self._wp_installed = True
                self.log("WordPress is installed: hub registration allowed")
            elif installed is False:
                self._wp_installed = False
                if not self._hub_gate_said:
                    self._hub_gate_said = True
                    self.log("WordPress is not installed: no hub registration until "
                             "setup has run (issue #464)")
            return
        if self.proxy_server is None:
            return
        wp_installed = self.check_wp_installed()
        if wp_installed:
            was_waiting = self._wp_installed is False
            self._wp_installed = True
            if was_waiting:
                self.log("Setup complete — starting Tor")
                threading.Thread(target=lambda: self.run_launcher(["start-tor"], timeout=600),
                                 daemon=True).start()
        elif wp_installed is False:
            self._wp_installed = False

    def check_wp_installed(self):
        return status_writer.wp_installed(self._docker)

    def _mark_setup_complete_once_installed(self):
        """`.setup_complete` for a ready site whose WordPress is installed
        (an install from before the marker, a setup that could not write
        it). Never for an uninstalled WordPress: the start brings Tor up
        before setup, so "reachable" alone is true of a site nobody has
        set up, and with the marker the menubar shows no setup window
        again. Asked on every ready pass until it is written; an answer
        that is not a yes writes nothing."""
        if self._setup_marked:
            return
        setup_marker = self._marker(".setup_complete")
        if os.path.exists(setup_marker):
            self._setup_marked = True
            return
        installed = self._wp_installed
        if installed is None:
            installed = self.check_wp_installed()
        if installed is not True:
            return
        try:
            with open(setup_marker, "w") as f:
                f.write("1")
            self._setup_marked = True
        except OSError:
            pass

    # -- the probe (the menubar's check_tor_reachability) ----------------

    def check_tor_reachability(self, log_result=True):
        self._tor_internally_ready = False
        self._last_probe_code = ""
        self._last_probe_ms = 0
        self._last_probe_why = ""
        self._last_reachability = (None, None)
        if not self._address_known():
            self._last_probe_code = "no_address"
            return False
        try:
            if log_result:
                self.log(f"Checking Tor onion service status for: {self.onion_address}")
            hostname = self._health_checker.check_tor_hostname(self.onion_address)
            if not hostname:
                if log_result:
                    self.log("✗ Onion service hostname file not found")
                self._last_probe_code = "hostname_missing"
                return False
            if hostname != self.onion_address:
                if log_result:
                    self.log(f"✗ Hostname mismatch: {hostname} != {self.onion_address}")
                self._last_probe_code = "hostname_mismatch"
                return False
            bootstrapped, pct = self._health_checker.check_tor_bootstrap()
            if not bootstrapped:
                if log_result:
                    self.log(f"✗ onionpress-tor not fully bootstrapped yet ({pct}%)")
                self._last_probe_code = f"bootstrap_{pct}"
                return False
            if not self._health_checker.check_internal_connectivity():
                if log_result:
                    self.log("✗ WordPress not reachable from Tor container")
                self._last_probe_code = "internal_wp"
                return False
            self._tor_internally_ready = True
            _probe_start = time.monotonic()
            reachable, http_code = self._health_checker.check_external_reachability(self.onion_address)
            self._last_probe_ms = int((time.monotonic() - _probe_start) * 1000)
            self._last_probe_code = http_code or ""
            self._last_probe_why = (
                "" if reachable else
                str(getattr(self._health_checker, "last_probe", {}).get("why") or ""))
            self._last_reachability = (reachable, http_code or None)
            if not reachable:
                if log_result:
                    if http_code == "takeover":
                        self.log("✗ Onion service flagged OnionHeaven takeover (X-OnionHeaven-Takeover header set)")
                    elif http_code == "302":
                        self.log("✗ Onion service returning 302 (OnionHeaven takeover active)")
                    elif http_code.startswith("000"):
                        self.log(f"✗ Our onion service not yet reachable through Tor network ({decode_curl_reason(http_code)})")
                    else:
                        self.log(f"✗ Onion service returned HTTP {http_code}")
                return False
            if log_result:
                self.log(f"✓ Onion service verified: {self.onion_address}")
            return True
        except Exception as e:
            if log_result:
                self.log(f"✗ Tor status check failed: {e}")
            if not self._last_probe_code:
                self._last_probe_code = "exception"
            return False

    def _parse_bootstrap_percentage(self):
        try:
            _bootstrapped, pct = self._health_checker.check_tor_bootstrap()
            return pct
        except Exception:
            return 0

    def _probe_vm_wedge(self):
        """One WARN per wedge episode, probed every 5 minutes."""
        now = time.time()
        if now < self._wedge_probe_next:
            return
        self._wedge_probe_next = now + 300
        signals = self._health_checker.check_vm_wedge()
        if signals is None:
            return
        tier = None
        if signals.loadavg_1min is not None and signals.loadavg_1min >= WEDGE_LOAD_ALARM:
            tier = "alarm"
        elif signals.loadavg_1min is not None and signals.loadavg_1min >= WEDGE_LOAD_WARN:
            tier = "warn"
        elif (signals.wp_health_status == "unhealthy"
              and signals.wp_failing_streak is not None
              and signals.wp_failing_streak >= WEDGE_FAILING_STREAK_ALARM):
            tier = "alarm"
        if tier is None:
            self._wedge_last_episode = None
            return
        episode = (tier, signals.wp_health_status)
        if episode == self._wedge_last_episode:
            return
        self._wedge_last_episode = episode
        load_str = f"{signals.loadavg_1min:.2f}" if signals.loadavg_1min is not None else "?"
        self.log(f"WEDGE {tier}: loadavg1={load_str} wp_health={signals.wp_health_status} "
                 f"wp_failing_streak={signals.wp_failing_streak}")

    def _signal_watchdog(self, container, sig):
        return launcher_ops.signal_watchdog(self._docker, container, sig)

    def _maybe_emit_snapshot(self, force=False, fast=False):
        now = time.time()
        if not force and now - self._last_snapshot_ts < self._snapshot_interval_seconds:
            return
        try:
            host = host_metrics()
            ctn = None
            if not fast and self._docker is not None:
                ctn = container_metrics(self._docker)
            self.log(self._reachability_stats.format_snapshot(host, ctn, now))
        except Exception as e:
            self.log(f"snapshot emit failed: {e}")
        finally:
            self._last_snapshot_ts = now

    # -- sleep / wake (the menubar's handle_sleep / handle_wake) ----------

    def _record_suspend_offline(self, ok, elapsed_ms):
        self.log(f"SUSPEND-RACE: /offline {'landed' if ok else 'MISSED'} in {elapsed_ms}ms")

    def handle_sleep(self):
        """Inside the platform's delay-inhibitor window: snapshot, USR1 to
        the watchdogs (DEL_ONION), /offline to the hub (the handler's
        budget), the sleep inhibitor off."""
        self.log("System going to sleep")
        self._maybe_emit_snapshot(force=True, fast=True)
        self._sleeping = True
        self.hub_client.heartbeat_succeeded = False
        if not self.is_onionheaven:
            for container in ("onionpress-tor", "onionheaven"):
                if self._signal_watchdog(container, "USR1"):
                    self.log(f"Sent USR1 (sleep) to {container} watchdog")
                else:
                    self.log(f"Failed to send USR1 to {container} watchdog")
            if self.is_ready and self.hub_client.registration_succeeded:
                t0 = time.monotonic()
                ok = False
                # Within the platform's delay window: IOKit allows ~30 s,
                # logind 5 s by default (the handler's OFFLINE_MAX_TIME).
                budget = getattr(self._power, "OFFLINE_MAX_TIME", 5)
                try:
                    ok = bool(self.hub_client.notify_offline(max_time=budget))
                except Exception:
                    ok = False
                self._record_suspend_offline(ok, int((time.monotonic() - t0) * 1000))
            self.caffeine.stop()
        self.publish_state()

    def handle_wake(self):
        """Back from sleep: snapshot and fresh counters, the republish
        window reset (a pre-sleep failure must not look like 10 min of
        unreachability), the heartbeat loop superseded, USR2 to the
        watchdogs (ADD_ONION)."""
        self.log("System wake detected — marking Tor as reconnecting")
        self._maybe_emit_snapshot(force=True)
        self._reachability_stats.reset_session(time.time())
        self._recovery.note_wake()
        self._stopping = False
        self._sleeping = False
        self.startup_time = time.time()
        self.caffeine.start()
        self._onionheaven_checked = False
        self.hub_client.wake()
        self._wordpress_confirmed = False
        if self.is_ready:
            self.is_ready = False
            self._last_bootstrap_pct = 0
            self._bootstrap_stall_count = 0
            self._yellow_since = time.time()
        for container in ("onionpress-tor", "onionheaven"):
            if self._signal_watchdog(container, "USR2"):
                self.log(f"Sent USR2 (wake) to {container} watchdog")
            else:
                self.log(f"Failed to send USR2 to {container} watchdog")
        self.publish_state()

    # -- the hub's messages ---------------------------------------------

    def read_healthcheck_address(self):
        try:
            hc_file = self._marker("healthcheck-address")
            if os.path.exists(hc_file):
                with open(hc_file) as f:
                    addr = f.read().strip()
                if key_manager.is_valid_onion_address(addr):
                    self.healthcheck_address = addr
                    self.log(f"Healthcheck address: {addr}")
                    return
            r = self._docker.run(["exec", "onionpress-tor", "cat",
                                  "/var/lib/tor/hidden_service/healthcheck/hostname"],
                                 timeout=10, quiet=True)
            if r.ok:
                addr = r.output.strip()
                if key_manager.is_valid_onion_address(addr):
                    self.healthcheck_address = addr
                    try:
                        with open(hc_file, "w") as f:
                            f.write(addr)
                    except OSError:
                        pass
                    self.log(f"Healthcheck address: {addr}")
        except Exception as e:
            self.log(f"Failed to read healthcheck address: {e}")

    # -- analytics -------------------------------------------------------

    def _manual_analytics_upload(self):
        from . import analytics_sharing
        if not self.check_internet_connectivity() or not self.is_ready:
            self._pending_manual_upload = True
            self.log("Analytics upload queued — will run when online")
            return
        try:
            result = analytics_sharing.upload_cycle(self, include_active=True) or {}
            status = result.get("status", "unknown")
            if status == "ok":
                w, u = result.get("wanted", 0), result.get("uploaded", 0)
                self.log(f"Analytics upload {'complete' if u == w else 'partial'}: {u}/{w} file(s)")
            elif status == "manifest_failed":
                self.log("Analytics upload failed: could not reach OnionHome "
                         "(Tor circuit not ready or hub unreachable)")
            elif status == "none_wanted":
                self.log("Analytics upload: OnionHome already has everything")
            elif status == "no_files":
                self.log("Analytics upload: no logs to share yet")
            elif status == "sign_error":
                self.log("Analytics upload failed: manifest signing error")
            elif status == "no_onion":
                self.log("Analytics upload failed: onion address not yet available")
            else:
                self.log(f"Analytics upload finished (status={status})")
        except Exception as e:
            self.log(f"Analytics upload error: {e}")

    def _reconcile_archive_s3_keys(self):
        """Once per run when the site is up: archive.org keys for the
        Wayback sweep (`onionpress ensure-archive-s3-keys`, the CLI's own
        subcommand: no launcher case has it, and run through the launcher
        it only ever answered usage and exit 1)."""
        try:
            rc, out = self.run_cli(["ensure-archive-s3-keys"], timeout=300)
            if rc is None:
                return
            if rc != 0:
                self.log(f"archive.org keys: ensure-archive-s3-keys exited {rc}")
            elif out:
                self.log(f"archive.org keys: {out.splitlines()[-1][:200]}")
        except Exception as e:
            self.log(f"archive.org keys: {e}")

    # -- settings ----------------------------------------------------------

    def write_config_value(self, key, value):
        """`onionpress config set` through the launcher (the one writer of
        the config file); the marker it leaves is taken at the next tick."""
        rc, out = self.run_launcher(["config", "set", key, value, "--json"], timeout=120)
        if rc != 0:
            self.log(f"config set {key} refused (rc {rc}): {out[-200:] if out else ''}")
            return False
        self.apply_config_changes(op_config.take_config_changes(self.app_support))
        return True

    def apply_config_changes(self, keys):
        """After `onionpress config set` (by anyone: the marker): caffeinate
        follows PREVENT_SLEEP, an analytics upload starts when sharing was
        turned on, the tunnel flag, status.json."""
        if not keys:
            return
        self.log(f"Settings changed: {', '.join(keys)}")
        try:
            if "PREVENT_SLEEP" in keys:
                self.caffeine.stop()
                self.caffeine.start()
            if ("SHARE_ANALYTICS_WITH_ONIONHOME" in keys
                    and self.read_config_value("SHARE_ANALYTICS_WITH_ONIONHOME") == "yes"):
                from .analytics_sharing import trigger_upload
                trigger_upload()
            if "CLOUDFLARE_TUNNEL_TOKEN" in keys:
                self.cloudflare_tunnel_enabled = bool(self.read_config_value("CLOUDFLARE_TUNNEL_TOKEN"))
            if "ONIONHEAVEN_ADDRESS" in keys:
                onionheaven.use_configured_hub(
                    self.read_config_value("ONIONHEAVEN_ADDRESS", ""), self.log)
            if self.is_running:
                self.write_status_to_volume()
            self.publish_state()
        except Exception as e:
            self.log(f"Applying settings change: {e}")

    # -- status.json (the menubar's write_status_to_volume) ----------------

    def write_status_to_volume(self):
        """The status document from this pass (onionpress.status_writer,
        the one writer for both platforms, issue #523): status.json,
        version, config-current.json and recent-logs.txt in the shared
        volume as www-data while the stack runs, the host copy always,
        and the payload the analytics upload and the state file carry."""
        status_writer.write(self)

    def poll_settings_page(self):
        """`onionpress handle-action --json` once per tick, one run at a
        time (a restore or a start can take minutes). A question it stops
        at goes into the state for the menubar to ask."""
        with self._settings_page_lock:
            if self._settings_page_busy:
                return
            self._settings_page_busy = True
        threading.Thread(target=self._settings_page_run, daemon=True).start()

    def _settings_page_run(self):
        try:
            result = self._handle_action([])
            if result is None:
                return
            if result.get("confirm") or result.get("pending"):
                question = dict(result)
                question["confirm"] = question.get("confirm") or question.get("pending")
                if question != self._pending_question:
                    self._pending_question = question
                    self.log(f"Settings page: {question.get('action')} waits for the person "
                             f"at this Mac ({question['confirm']})")
                    self.publish_state()
                return
            if self._pending_question is not None:
                self._pending_question = None
                self.publish_state()
            if result.get("handled") or result.get("config"):
                self.apply_config_changes(op_config.take_config_changes(self.app_support))
                self.write_status_to_volume()
        except Exception as e:
            self.log(f"Settings page: {e}")
        finally:
            self._settings_page_busy = False

    def _handle_action(self, args):
        """One `onionpress handle-action --json` run; its last-line JSON, or
        None when it could not be run or answered (said in the log and
        the state, once an hour)."""
        rc, out = self.run_launcher(["handle-action", "--json", *args], timeout=None)
        if rc is None:
            self._settings_page_failed("could not run onionpress handle-action")
            return None
        result = op_confirm.last_json_line(out or "")
        if rc != 0 or result is None:
            self._settings_page_failed(f"onionpress handle-action failed (rc {rc}): {(out or '')[-400:]}")
            return None
        if self._settings_page_error:
            self._settings_page_error = ""
        return result

    def _settings_page_failed(self, message):
        self.log(f"Settings page: {message}")
        now = time.time()
        if now - self._settings_page_failed_at >= 3600:
            self._settings_page_failed_at = now
            self._settings_page_error = message
            self.publish_state()

    # -- onionname retry (the menubar's _retry_pending_onionname) --------

    def _onionhome_address(self):
        """The OnionHome onionnames are registered with, "" for none."""
        from .onionnames_registrar import configured_onionhome
        return configured_onionhome(self.config_file)

    def _drop_answered_onionname_collision(self):
        """The published collision ends once the owner answered it: another
        name recorded (`onionname set`) or this one left unregistered
        (`onionname skip`). The UIs stop offering it."""
        collision = self._onionname_collision
        if not collision:
            return
        if (self.read_config_value("ONIONNAME", "") != collision.get("name")
                or self.read_config_value("ONIONNAME_REGISTERED", "no") in ("yes", "declined")):
            self._onionname_collision = None
            self.publish_state()

    def _retry_pending_onionname(self):
        """An onionname that did not register during setup: registered now
        that Tor is up, by `onionpress onionname set` (app_commands.
        onionname_set, the one path). A collision is reported in the state
        (onionname_collision); the menubar asks for a new name and sets it
        the same way."""
        try:
            name = self.read_config_value("ONIONNAME", "")
            if not name or not self._read_served_address():
                return
            if not self._onionhome_address():
                return      # no OnionHome configured: nothing to retry
            rc, out = self.run_cli(["onionname", "set", name, "--json"], timeout=120)
            # The marker a deferred `onionname set` leaves is this run's
            # own: taken at a later tick it rearmed the retry after a
            # collision, and the second collision was a second dialog.
            self._take_marker(ONIONNAME_RETRY_MARKER)
            answer = op_confirm.last_json_line(out or "")
            if answer and answer.get("ok") and answer.get("registered"):
                self.log(f"onionname: retry succeeded for '{name}'")
                self._onionname_retry_giveup = True
                self._onionname_collision = None
            elif answer and answer.get("error") == "taken":
                self.log(f"onionname: retry collision for '{name}' — asking for another name")
                self._onionname_collision = {"name": name,
                                             "suggestions": list(answer.get("suggestions") or [])}
                self._onionname_retry_giveup = True
            elif answer and answer.get("error"):
                self.log(f"onionname: retry refused: {answer['error']}")
                self._onionname_retry_giveup = True
            else:
                self.log(f"onionname: retry deferred (rc {rc})")
        except Exception as e:
            self.log(f"onionname: retry thread error: {e}")
        finally:
            self._onionname_retry_in_flight = False
            self.publish_state()

    # -- the extension's proxy ------------------------------------------

    def start_onion_proxy(self):
        if self.proxy_server is not None or self._quitting or self.os_name == OS.LINUX:
            # Linux has no browser extension host (issue #318: the
            # extension is the Mac's); nothing listens.
            return
        php_script = ""
        for candidate in (os.path.join(self.resources_dir, "MenubarApp", "Contents", "Resources", "onion-forward.php"),
                          os.path.join(self.resources_dir, "onion-forward.php")):
            if candidate and os.path.exists(candidate):
                php_script = candidate
                break
        if php_script:
            onion_proxy.install_php_proxy(self._docker, php_script, log_func=self.log)

        def run_proxy():
            try:
                server = onion_proxy.ThreadingHTTPServer(("127.0.0.1", self.proxy_port),
                                                         onion_proxy.OnionProxyHandler,
                                                         ports=lambda: self.ports)
                server.docker = self._docker
                server.onion_address = self.onion_address
                server.healthcheck_address = self.healthcheck_address
                server.version = self.version
                server.data_dir = self.app_support
                server.log_func = self.log
                server.launcher_script = self.launcher_script
                self.proxy_server = server
                self.log(f"Onion proxy listening on http://127.0.0.1:{self.proxy_port}")
                self.publish_state()
                server.serve_forever()
            except Exception as e:
                self.log(f"Onion proxy failed to start: {e}")
                self.proxy_server = None

        self.proxy_thread = threading.Thread(target=run_proxy, daemon=True)
        self.proxy_thread.start()

    def stop_onion_proxy(self):
        if self.proxy_server is not None:
            try:
                self.proxy_server.shutdown()
                self.log("Onion proxy stopped")
            except Exception as e:
                self.log(f"Error stopping onion proxy: {e}")
            finally:
                self.proxy_server = None
                self.proxy_thread = None

    # -- log captures -------------------------------------------------------

    def _web_log_reader_thread(self, process):
        try:
            for line in process.stdout:
                self._wp_access_log.write(line)
                if "OnionPress-HealthCheck" not in line:
                    self._wp_visitors_log.write(line)
        except Exception:
            pass

    def start_web_log_capture(self):
        if self.web_log_process is not None:
            return
        try:
            self.web_log_process = self._docker.popen(
                ["logs", "-f", "--tail", "100", "onionpress-wordpress"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace")
            self.web_log_thread = threading.Thread(
                target=self._web_log_reader_thread, args=(self.web_log_process,), daemon=True)
            self.web_log_thread.start()
            self.log(f"Started web log capture to {self._wp_access_log.current_path()}")
        except Exception as e:
            self.log(f"Error starting web log capture: {e}")
            self.web_log_process = None

    def stop_web_log_capture(self):
        if self.web_log_process is not None:
            try:
                self.web_log_process.terminate()
                self.web_log_process.wait(timeout=5)
            except Exception:
                try:
                    self.web_log_process.kill()
                except Exception:
                    pass
            self.web_log_process = None
            if self.web_log_thread:
                self.web_log_thread.join(timeout=3)
                self.web_log_thread = None

    def _capture_specs(self):
        return {
            "onionpress-tor": self._tor_log,
            "onionheaven": self._onionheaven_log,
            "onionpress-wordpress": self._wp_errors_log,
            "onionpress-db": self._db_log,
            "onionpress-cloudflared": self._cloudflared_log,
            "onionpress-tor-client": self._tor_client_log,
        }

    def start_container_log_capture(self):
        if self._capture_supervisor_thread is not None:
            return
        self._takeover_logs = {}
        self._capture_shutdown = threading.Event()
        self._capture_supervisor_thread = threading.Thread(
            target=self._capture_supervisor_loop, daemon=True, name="container-capture-supervisor")
        self._capture_supervisor_thread.start()

    def _capture_supervisor_loop(self):
        logs_dir = os.path.join(self.app_support, "logs")
        while not self._capture_shutdown.is_set():
            try:
                running = self._docker_ps_names()
                desired = {}
                specs = self._capture_specs()
                for name in running:
                    if name in specs:
                        desired[name] = specs[name]
                    elif name.startswith("onionheaven-takeover"):
                        rot = self._takeover_logs.get(name)
                        if rot is None:
                            rot = RotatingLog(logs_dir, f"container-{name}",
                                              scrub_fn=redact.make_scrub_fn(self.app_support, scrub_ips=False))
                            self._takeover_logs[name] = rot
                        desired[name] = rot
                for container_name, rotating_log in desired.items():
                    entry = self._container_log_processes.get(container_name)
                    if entry is not None and entry["thread"].is_alive():
                        continue
                    self._launch_capture_worker(container_name, rotating_log)
            except Exception as e:
                self.log(f"Capture supervisor: {e}")
            self._capture_shutdown.wait(60)

    def _docker_ps_names(self):
        """The names `docker ps` shows (through the runner), or an empty
        set when it did not answer."""
        try:
            result = self._docker.run(["ps", "--format", "{{.Names}}"], timeout=10, quiet=True)
        except Exception:
            return set()
        if not result.ok:
            return set()
        return {n.strip() for n in result.stdout.split() if n.strip()}

    def _launch_capture_worker(self, container_name, rotating_log):
        entry = {"thread": None, "proc": None, "last_ts": None}
        self._container_log_processes[container_name] = entry
        worker = threading.Thread(target=self._capture_worker,
                                  args=(container_name, rotating_log),
                                  daemon=True, name=f"capture-{container_name}")
        entry["thread"] = worker
        worker.start()

    def _capture_worker(self, container_name, rotating_log):
        while not self._capture_shutdown.is_set():
            entry = self._container_log_processes.get(container_name)
            if entry is None:
                return
            last_ts = entry.get("last_ts")
            cmd = ["logs", "-f"]
            cmd += ["--since", last_ts] if last_ts else ["--tail", "100"]
            cmd.append(container_name)
            try:
                proc = self._docker.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          text=True, encoding="utf-8", errors="replace")
            except Exception:
                time.sleep(10)
                continue
            entry["proc"] = proc
            try:
                for line in proc.stdout:
                    rotating_log.write(line)
                    entry["last_ts"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            if container_name not in self._docker_ps_names():
                self._container_log_processes.pop(container_name, None)
                return
            time.sleep(5)

    def start_clearnet_log_capture(self):
        """The VM's dmesg CLEARNET lines (the egress rules' LOG targets);
        a Mac's only (Colima)."""
        if self.os_name == OS.LINUX:
            return
        limactl = os.path.join(self.bin_dir, "limactl") if self.bin_dir else "limactl"
        lima_env = os.environ.copy()
        lima_env["COLIMA_HOME"] = self.colima_home
        lima_env["LIMA_HOME"] = os.path.join(self.colima_home, "_lima")
        while not self._stop.is_set():
            try:
                result = subprocess.run([limactl, "shell", "colima", "--", "sh", "-c", "sudo dmesg"],
                                        capture_output=True, text=True, encoding="utf-8",
                                        errors="replace", timeout=15, env=lima_env)
                if result.returncode == 0:
                    all_lines = [l for l in result.stdout.splitlines() if "CLEARNET" in l]
                    if len(all_lines) > self._clearnet_last_offset:
                        for line in all_lines[self._clearnet_last_offset:]:
                            self._clearnet_log.write(line + "\n")
                        self._clearnet_last_offset = len(all_lines)
            except Exception:
                pass
            self._stop.wait(60)

    def stop_container_log_capture(self):
        if hasattr(self, "_capture_shutdown"):
            self._capture_shutdown.set()
        for name, entry in list(self._container_log_processes.items()):
            proc = entry.get("proc") if isinstance(entry, dict) else None
            thread = entry.get("thread") if isinstance(entry, dict) else None
            if proc is None:
                continue
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            if thread is not None:
                thread.join(timeout=3)
        self._container_log_processes.clear()
        self._capture_supervisor_thread = None

    # -- thumbnails -------------------------------------------------------

    def start_thumbnail_generator(self):
        """QuickLook thumbnails for My Creations (onionpress.thumbnails
        decides which), one pass a minute; a file qlmanage failed on is
        not retried until it changes."""
        if getattr(self, "_thumbnail_generator_started", False):
            return
        self._thumbnail_generator_started = True
        if self.os_name == OS.LINUX:
            return  # qlmanage is QuickLook's: a Mac feature
        creations_dir = os.path.expanduser("~/OnionPress/Creations/My Creations")

        def generator():
            failed = {}
            warned_unsafe = False
            if self._stop.wait(10):
                return
            while not self._stop.is_set():
                try:
                    if os.path.isdir(creations_dir):
                        if not thumbnails.thumbs_dir_ok(creations_dir):
                            if not warned_unsafe:
                                self.log("My Creations/.thumbs is not a real folder "
                                         "(a link?); no thumbnails until it is removed")
                            warned_unsafe = True
                            self._stop.wait(60)
                            continue
                        warned_unsafe = False
                        stale, orphans, _complete = thumbnails.scan(creations_dir)
                        removed = thumbnails.prune(creations_dir, orphans)
                        if removed:
                            self.log(f"Removed {removed} thumbnail(s) of deleted Creations files")
                        for src, rel, mtime in stale:
                            if failed.get(src) == mtime:
                                continue
                            # Rendered into a private folder, then copied in
                            # through no-follow fds (onionpress.thumbnails, #460).
                            if not thumbnails.source_ok(creations_dir, src):
                                continue
                            with tempfile.TemporaryDirectory(prefix="onionpress-thumb-") as tmp:
                                try:
                                    subprocess.run(["qlmanage", "-t", "-s", "400", "-o",
                                                    tmp, src],
                                                   capture_output=True, timeout=30)
                                except subprocess.TimeoutExpired:
                                    failed[src] = mtime
                                    continue
                                ql_output = os.path.join(tmp, os.path.basename(src) + ".png")
                                if (os.path.isfile(ql_output)
                                        and not os.path.islink(ql_output)
                                        and thumbnails.install(creations_dir, rel, ql_output)):
                                    failed.pop(src, None)
                                else:
                                    failed[src] = mtime
                except Exception as e:
                    self.log(f"Thumbnail generation error: {e}")
                self._stop.wait(60)

        threading.Thread(target=generator, daemon=True, name="thumbnails").start()
