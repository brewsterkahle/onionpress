#!/usr/bin/env python3
"""A VM made by Colima 0.8.1 / Lima 2.0.3 under Colima 0.10.3 / Lima 2.3.2
(live-tested 2026-12-30 on throwaway VMs), and back.

* Colima 0.8.3+ switches Docker to the containerd image store unless the
  profile's docker section has features: an existing VM's containers and
  images vanished from Docker, its volumes stayed. keep_vm_image_store
  writes the old store into the profile of a VM made before that.
* A PID file left by a Mac restart, its number since given to another
  program, made Lima refuse every start; Lima 2.2.1+ sees through it only
  for files it wrote itself. clear_recycled_vm_pids removes such a file.
* A VM made by Colima 0.9+ keeps Docker's data on a disk of its own,
  which 0.8.1 ignores: it starts with an empty Docker and reports success.
  updater.downgrade_problem refuses those releases.

The bash runs as the launcher has it, under /bin/bash (3.2 on a Mac).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))

from onionpress import updater  # noqa: E402

FUNCTIONS = ("clear_recycled_vm_pids", "keep_vm_image_store", "colima_start_with_vm_settings",
             "docs_mount_args")


def _launcher():
    with open(os.path.join(PROJECT_ROOT, "app/MacOS/onionpress"), encoding="utf-8") as f:
        return f.read()


def _function(text, name):
    start = text.index(f"\n{name}() {{")
    return text[start:text.index("\n}\n", start) + 3]


class _Vm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.colima = os.path.join(self.tmp, "colima")
        self.vm = os.path.join(self.colima, "_lima", "colima")
        self.profile = os.path.join(self.colima, "default", "colima.yaml")
        os.makedirs(self.vm)
        os.makedirs(os.path.dirname(self.profile))
        os.makedirs(os.path.join(self.tmp, "bin"))
        stub = os.path.join(self.tmp, "bin", "colima")
        self.write(stub, '#!/bin/sh\necho "$*" >> "$COLIMA_HOME/../calls"\n')
        os.chmod(stub, 0o755)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def bash(self, snippet):
        text = _launcher()
        script = ('log() { echo "$*"; }\n' + "".join(_function(text, n) for n in FUNCTIONS) + snippet)
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": self.tmp, "DATA_DIR": self.tmp,
               "COLIMA_HOME": self.colima, "LIMA_HOME": os.path.join(self.colima, "_lima"),
               "BIN_DIR": os.path.join(self.tmp, "bin"), "LOG_FILE": os.path.join(self.tmp, "log"),
               "VM_ARCH": "aarch64"}
        r = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        return r.stdout


class TestRecycledPids(_Vm):
    def pid_file(self, name, argv0):
        """*name* naming a live process whose command line is *argv0*."""
        p = subprocess.Popen(["/bin/bash", "-c", f"exec -a '{argv0}' sleep 30"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        path = os.path.join(self.vm, name)
        self.write(path, f"{p.pid}\n")
        for _ in range(100):
            out = subprocess.run(["ps", "-ww", "-p", str(p.pid), "-o", "command="],
                                 capture_output=True, text=True).stdout
            if argv0 in out:
                return path
        self.fail("the stand-in process never got its name")

    def test_a_pid_another_program_has_is_forgotten(self):
        for name in ("vz.pid", "ha.pid", "qemu.pid"):
            with self.subTest(name=name):
                path = self.pid_file(name, "mdbulkimport --secret-argument")
                out = self.bash("clear_recycled_vm_pids")
                self.assertFalse(os.path.exists(path))
                self.assertIn(f"{name} is left from before a restart", out)
                self.assertNotIn("secret-argument", out, "another program's arguments are not logged")

    def test_a_running_vms_pid_files_stay(self):
        for name, argv0 in (("vz.pid", "/x/bin/limactl hostagent colima"),
                            ("ha.pid", "/x/bin/limactl hostagent colima"),
                            ("qemu.pid", "/x/bin/qemu-system-x86_64 -m 2048")):
            with self.subTest(name=name):
                path = self.pid_file(name, argv0)
                self.assertEqual(self.bash("clear_recycled_vm_pids"), "")
                self.assertTrue(os.path.exists(path))

    def test_a_dead_pid_or_no_number_is_limas_to_clean_up(self):
        p = subprocess.Popen(["/usr/bin/true"])
        p.wait()
        path = os.path.join(self.vm, "vz.pid")
        for text in (f"{p.pid}\n", "", "a[$(touch pwned)]\n"):
            self.write(path, text)
            self.assertEqual(self.bash("clear_recycled_vm_pids"), "")
            self.assertTrue(os.path.exists(path))

    def test_it_runs_before_anything_that_trusts_the_files(self):
        text = _launcher()
        start = _function(text, "start_vm")
        self.assertLess(start.index("take_vm_start_lock"), start.index("clear_recycled_vm_pids"))
        self.assertLess(start.index("clear_recycled_vm_pids"), start.index("detect_container_runtime"))
        self.assertLess(start.index("keep_vm_image_store"), start.index("detect_container_runtime"))
        recover = _function(text, "recover_lima_vm")
        self.assertLess(recover.index("clear_recycled_vm_pids"), recover.index("stop -f colima"))


class TestImageStore(_Vm):
    OLD = {"features": {"buildkit": True, "containerd-snapshotter": False}}

    def keep(self, docker, vm=True):
        if vm:
            self.write(os.path.join(self.vm, "lima.yaml"), "vmType: vz\n")
        self.write(self.profile, f"cpu: 2\n# docker: a comment\n{docker}\nvmType: vz\n")
        out = self.bash("keep_vm_image_store")
        return out, yaml.safe_load(self.read(self.profile))

    def test_an_old_vm_keeps_its_store(self):
        for docker in ("docker: {}", "docker: null", "docker:"):
            with self.subTest(docker=docker):
                out, conf = self.keep(docker)
                self.assertEqual(conf, {"cpu": 2, "docker": self.OLD, "vmType": "vz"})
                self.assertIn("keeping its Docker image store", out)

    def test_the_owners_docker_settings_stay(self):
        for indent in ("  ", "    "):
            out, conf = self.keep(f"docker:\n{indent}insecure-registries:\n{indent}{indent}- a:5000")
            self.assertEqual(conf["docker"], {**self.OLD, "insecure-registries": ["a:5000"]})
            self.assertEqual(conf["vmType"], "vz")

    def test_once_is_enough(self):
        self.keep("docker: {}")
        before = self.read(self.profile)
        self.assertEqual(self.bash("keep_vm_image_store"), "")
        self.assertEqual(self.read(self.profile), before)

    def test_features_of_the_owners_are_not_touched(self):
        for docker in ("docker:\n  features:\n    buildkit: false",
                       "docker:\n  debug: true\n  features:\n    buildkit: false",
                       "docker: {debug: true}"):
            with self.subTest(docker=docker):
                out, conf = self.keep(docker)
                self.assertEqual(conf["docker"], yaml.safe_load(docker)["docker"])
                self.assertIn("WARNING: could not keep", out)
                self.assertEqual(os.listdir(os.path.dirname(self.profile)), ["colima.yaml"])

    def test_a_restart_through_colima_keeps_it_too(self):
        body = _function(_launcher(), "recover_docker_socket_forward")
        self.assertLess(body.index("keep_vm_image_store"), body.index("colima_start_with_vm_settings"))

    def test_no_vm_or_a_new_one_is_left_alone(self):
        self.assertEqual(self.keep("docker: {}", vm=False), ("", {"cpu": 2, "docker": {}, "vmType": "vz"}))
        os.makedirs(os.path.join(self.colima, "_lima", "_disks", "colima"))
        self.assertEqual(self.keep("docker: {}"), ("", {"cpu": 2, "docker": {}, "vmType": "vz"}))


class TestDiskSize(_Vm):
    def start(self, **disks):
        for path, gib in disks.items():
            path = os.path.join(self.colima, "_lima", {"diff": "colima/diffdisk", "system": "colima/disk",
                                                       "data": "_disks/colima/datadisk"}[path])
            self.write(path, "")
            os.truncate(path, gib * 1024 ** 3)
        self.bash("colima_start_with_vm_settings 2 2 50")
        return re.search(r"--disk (\d+)", self.read(os.path.join(self.tmp, "calls"))).group(1)

    def test_a_new_vm_has_the_configs_size(self):
        self.assertEqual(self.start(), "50")

    def test_an_old_vm_starts_at_its_disks_size(self):
        self.assertEqual(self.start(diff=100), "100")

    def test_a_vm_with_a_data_disk_starts_at_that_disks_size(self):
        self.assertEqual(self.start(system=20, data=70), "70")


class TestDowngrade(_Vm):
    def test_a_vm_with_a_data_disk_takes_no_single_disk_release(self):
        os.makedirs(os.path.join(self.colima, "_lima", "_disks", "colima"))
        for version in ("2.8.2", "2.6.0"):
            self.assertIn(f"{version} cannot open this Mac's VM", updater.downgrade_problem(version, self.colima))
        self.assertIsNone(updater.downgrade_problem("2.8.3", self.colima))
        self.assertIsNone(updater.downgrade_problem("2.10.0", self.colima))

    def test_an_older_vm_goes_back_as_before(self):
        self.assertIsNone(updater.downgrade_problem("2.8.2", self.colima))
        self.assertIsNone(updater.downgrade_problem("2.8.2", None))


if __name__ == "__main__":
    unittest.main()
