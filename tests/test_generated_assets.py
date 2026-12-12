#!/usr/bin/env python3
"""The committed binaries that used to have no build recipe.

build/onionpress-firefox.xpi (since removed), app/Resources/AppIcon.icns, the three menubar
PNGs and build/dmg-assets/* were all committed with nothing in the repo that
could produce them. These tests guard the recipes that now exist, and the few
sharp edges that make each one easy to break silently.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _read(rel_path):
    with open(os.path.join(PROJECT_ROOT, rel_path), "r", encoding="utf-8") as f:
        return f.read()


def _code(rel_path):
    """Shell source with comment lines removed.

    These scripts document the traps they avoid, so the prose contains the
    exact strings some of these checks scan for. An unstripped scan matches
    the warning instead of the command.
    """
    return "\n".join(
        line for line in _read(rel_path).splitlines()
        if not line.lstrip().startswith("#")
    )


class TestIconRecipe(unittest.TestCase):

    SCRIPT = "build/make-icons.sh"

    def test_script_exists_and_is_executable(self):
        path = os.path.join(PROJECT_ROOT, self.SCRIPT)
        self.assertTrue(os.path.exists(path), f"{self.SCRIPT} is missing.")
        self.assertTrue(os.access(path, os.X_OK))

    def test_squashes_rather_than_fits_the_master(self):
        """`sips -z H W` ignores aspect ratio, and that is load-bearing: the
        master is 992x1072 and is deliberately squashed to a square 1024x1024.
        "Fixing" it to `sips -Z 1024` yields 948x1024 and silently changes
        every icon layer and the .icns.
        """
        script = _code(self.SCRIPT)
        self.assertIn(
            "sips -z 1024 1024", script,
            "make-icons.sh must use `sips -z` (exact size), not `sips -Z` "
            "(fit within), for the app icon master.",
        )
        self.assertNotIn("sips -Z", script)

    def test_does_not_round_trip_the_existing_icns(self):
        """Exporting the committed .icns with `iconutil --convert iconset` and
        re-converting is lossy: ic04/ic05 are stored as raw ARGB and get
        re-encoded, yielding a file of identical length that differs in two
        bytes. The iconset must be built from the PNG master.
        """
        script = _code(self.SCRIPT)
        self.assertNotIn(
            "--convert iconset", script,
            "make-icons.sh must build the iconset from app-icon.png, not by "
            "exporting the existing .icns (that round-trip is lossy).",
        )

    @unittest.skipUnless(platform.system() == "Darwin", "needs macOS sips/iconutil")
    @unittest.skipUnless(shutil.which("sips") and shutil.which("iconutil"),
                         "sips/iconutil not available")
    def test_regenerates_the_committed_icons_byte_for_byte(self):
        """The reason to trust this script. --verify rebuilds into a temp dir
        and diffs; it writes nothing.
        """
        result = subprocess.run(
            ["bash", os.path.join(PROJECT_ROOT, self.SCRIPT), "--verify", "--icns"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, timeout=180,
        )
        self.assertEqual(
            0, result.returncode,
            f"make-icons.sh --verify failed:\n{result.stdout}\n{result.stderr}",
        )
        for name in ("app-icon.png", "AppIcon.icns"):
            with self.subTest(name=name):
                self.assertRegex(
                    result.stdout, rf"IDENTICAL\s+app/Resources/{name}",
                    f"{name} no longer regenerates byte-identically:\n"
                    f"{result.stdout}",
                )

    def test_menubar_recipe_is_the_measured_one(self):
        """The menubar recipe was first written as a reconstruction and, once
        ImageMagick was available, measured: `-transparent gray` removed no
        pixels at all (the backdrop is #E0E0E0, not #808080), while a corner
        flood fill at 15% fuzz reproduces the committed alpha exactly.
        """
        script = _code(self.SCRIPT)
        self.assertIn("Rec709Luma", script,
                      "ImageMagick 7's -colorspace Gray is linear-light and "
                      "does not match the committed file; Rec709Luma does.")
        self.assertIn("floodfill", script,
                      "starting must be produced by a corner flood fill.")
        self.assertNotIn("-transparent gray", script,
                         "`-transparent gray` knocks out nothing: the backdrop "
                         "is #E0E0E0.")
        self.assertIn("-strip", script,
                      "outputs must be -strip'd so runs are byte-reproducible.")

    def test_verify_compares_pixels_for_imagemagick_outputs(self):
        """ImageMagick stamps the save time into every PNG, so a fresh render
        is never byte-identical to a committed file. A byte comparison would
        report every menubar icon as different regardless of correctness.
        """
        script = _code(self.SCRIPT)
        self.assertIn("-metric AE", script)
        # compare exits 1 when images differ; under pipefail that aborted
        # --verify after the first identical file.
        self.assertRegex(script, r"-metric AE .*\|\| :",
                         "the compare pipeline must tolerate compare's exit 1.")

    @unittest.skipUnless(platform.system() == "Darwin", "make-icons.sh is macOS-only")
    @unittest.skipUnless(shutil.which("magick") or shutil.which("convert"),
                         "ImageMagick not available")
    def test_menubar_icons_regenerate_to_the_committed_pixels(self):
        """Runs the real recipe. Each icon must come out PIXEL-IDENTICAL or
        EQUIVALENT: the recipe's own bound for ImageMagick's rounding, at
        most 4 pixels differing by at most 0.01 of a channel (under 3/255,
        nothing an eye sees). Which icons round, and by how much, moves
        with the ImageMagick version (7.1.2-36 renders `running` 1/255 off
        in part of one pixel, where the measured version was exact), so no
        icon is held to exact pixels; a wrong recipe is DIFFERS by hundreds
        of pixels and still fails.
        """
        result = subprocess.run(
            ["bash", os.path.join(PROJECT_ROOT, self.SCRIPT), "--verify", "--menubar"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, timeout=180,
        )
        self.assertEqual(0, result.returncode,
                         f"--verify --menubar failed:\n{result.stdout}\n{result.stderr}")
        for name in ("menubar-icon-running.png", "menubar-icon-starting.png",
                     "menubar-icon-stopped.png"):
            with self.subTest(name=name):
                self.assertRegex(
                    result.stdout,
                    rf"(PIXEL-IDENTICAL|EQUIVALENT)\s+app/Resources/{re.escape(name)}",
                    result.stdout)

    def test_equivalent_stays_a_rounding_bound(self):
        """The tolerance the test above leans on is the script's: it must
        not be widened into accepting a different picture."""
        script = _code(self.SCRIPT)
        self.assertIn("a<=4 && p<=0.01", script)


class TestExtensionRecipe(unittest.TestCase):

    SCRIPT = "build/build-extension.sh"

    def test_script_exists_and_is_executable(self):
        path = os.path.join(PROJECT_ROOT, self.SCRIPT)
        self.assertTrue(os.path.exists(path), f"{self.SCRIPT} is missing.")
        self.assertTrue(os.access(path, os.X_OK))

    def test_firefox_manifest_is_the_current_one(self):
        """extension-firefox/manifest.json declares data_collection_permissions,
        which AMO requires from Firefox 142, and none of the broad permissions
        the old extension/manifest.firefox.json requested (removed, #321).
        """
        current = json.loads(_read("extension-firefox/manifest.json"))
        gecko = current["browser_specific_settings"]["gecko"]
        self.assertIn(
            "data_collection_permissions", gecko,
            "extension-firefox/manifest.json must declare "
            "data_collection_permissions — AMO requires it from Firefox 142.",
        )
        for permission in ("webRequest", "webRequestBlocking", "webNavigation",
                           "<all_urls>"):
            with self.subTest(permission=permission):
                self.assertNotIn(
                    permission, current["permissions"],
                    f"The current Firefox manifest must not request "
                    f"{permission}.",
                )

    def test_build_script_uses_the_overlay(self):
        script = _read(self.SCRIPT)
        self.assertIn("extension-firefox", script)
        self.assertIn(
            'rm -f "$stage/manifest.json"', script,
            "The Firefox build must drop extension/'s manifest before "
            "overlaying extension-firefox/'s.",
        )

    def test_leftovers_stay_gone(self):
        """Issue #321: the stale Firefox manifest, the unused content script,
        the committed .xpi nothing could rebuild, and extension-firefox/'s
        copy of background.js, which silently replaced extension/'s."""
        for rel in ("extension/manifest.firefox.json", "extension/content.js",
                    "build/onionpress-firefox.xpi",
                    "extension-firefox/background.js"):
            with self.subTest(rel):
                self.assertFalse(os.path.exists(os.path.join(PROJECT_ROOT, rel)))

    def test_archives_are_reproducible(self):
        """Fixed timestamps, sorted entries and -X (no uid/gid/extra fields),
        so two builds of the same sources match byte for byte.
        """
        script = _read(self.SCRIPT)
        self.assertIn("zip -q -X", script)
        self.assertIn("sort", script)
        self.assertIn("FIXED_DATE", script)

    @unittest.skipUnless(shutil.which("zip") and shutil.which("unzip"),
                         "zip/unzip not available")
    def test_builds_a_wellformed_firefox_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            result = subprocess.run(
                ["bash", os.path.join(PROJECT_ROOT, self.SCRIPT), "firefox"],
                capture_output=True, text=True, cwd=PROJECT_ROOT, env=env,
                timeout=120,
            )
            self.assertEqual(
                0, result.returncode,
                f"build-extension.sh failed:\n{result.stdout}\n{result.stderr}",
            )
            xpi = os.path.join(PROJECT_ROOT, "build/dist/onionpress-firefox.xpi")
            self.assertTrue(os.path.exists(xpi), "no .xpi was produced")

            with zipfile.ZipFile(xpi) as archive:
                names = set(archive.namelist())
                manifest = json.loads(archive.read("manifest.json"))

            # Everything the manifest points at must be in the package. A
            # missing icon or popup installs fine and then misbehaves.
            self.assertIn("offline.js", names,
                          "offline.js must ship — offline.html loads it "
                          "(the extension CSP refuses inline scripts).")
            self.assertNotIn("content.js", names)
            self.assertNotIn("manifest.firefox.json", names)
            with zipfile.ZipFile(xpi) as archive:
                self.assertEqual(archive.read("background.js").decode(),
                                 _read("extension/background.js"))
            self.assertIn(
                "data_collection_permissions",
                manifest["browser_specific_settings"]["gecko"],
            )
            _ = tmp  # temp dir kept for symmetry; the script writes to build/dist


class TestRepoTrackingOfExtensionSources(unittest.TestCase):

    def test_extension_firefox_is_not_gitignored(self):
        """.gitignore listed `extension-firefox/` while four of its files were
        tracked. Ignore rules do not apply to already-tracked files, so the
        entry was inert for those four — but any NEW file added there would
        have been silently untracked, and that directory holds the current
        Firefox manifest.
        """
        self.assertNotIn(
            "extension-firefox/", _read(".gitignore"),
            "extension-firefox/ holds the current Firefox extension sources "
            "and must not be gitignored.",
        )

    def test_generated_extension_output_is_gitignored(self):
        self.assertIn(
            "build/dist/", _read(".gitignore"),
            "build/dist/ is generated by build/build-extension.sh and should "
            "not be committed.",
        )


class TestDmgAssets(unittest.TestCase):

    def test_ds_store_keeps_its_dotless_name(self):
        """The repo ignores `.DS_Store`. Renaming this capture to `.DS_Store`
        makes git ignore it silently, and the next DMG build loses all of its
        window styling with no error.
        """
        self.assertTrue(
            os.path.exists(os.path.join(PROJECT_ROOT, "build/dmg-assets/DS_Store")),
            "build/dmg-assets/DS_Store is missing or was renamed with a "
            "leading dot, which .gitignore would swallow.",
        )

    def test_provenance_is_documented(self):
        """It cannot be regenerated by a script — it is a Finder capture that
        embeds volume metadata and a build-machine path.
        """
        readme = _read("build/dmg-assets/README.md")
        self.assertIn("capture", readme.lower())
        self.assertIn("create-dmg-background.py", readme)


class TestDmgImageTooling(unittest.TestCase):
    """build/build-dmg-simple.sh makes the disk image with `diskutil image`
    (macOS 26+) and falls back to the hdiutil verbs that macOS 27 deprecates.
    Both paths were built and their output compared on macOS 27 — see
    docs/BUILDING.md, "What has been proven by actually running it".
    """

    SCRIPT = "build/build-dmg-simple.sh"

    def test_volume_is_named_onionpress_in_both_paths(self):
        """The window styling hangs on the volume name. The alias inside the
        committed DS_Store points at /Volumes/OnionPress/.background/…, and
        Finder resolves it by volume name on the freshly mounted image (file
        IDs and dates differ on every build). Rename the volume in either
        tool's call and every DMG ships a plain white window, with no error.
        """
        script = _code(self.SCRIPT)
        self.assertIn('--volumeName "OnionPress"', script,
                      "diskutil image create from must name the volume OnionPress.")
        self.assertIn('-volname "OnionPress"', script,
                      "the hdiutil fallback must name the volume OnionPress.")
        with open(os.path.join(PROJECT_ROOT, "build/dmg-assets/DS_Store"), "rb") as f:
            ds_store = f.read()
        # The alias record stores the volume name as a length-prefixed string.
        self.assertIn(b"\x0aOnionPress", ds_store,
                      "the DS_Store background alias no longer names the "
                      "OnionPress volume; the script's volume name must match it.")

    def test_probes_for_diskutil_image_and_uses_it_for_every_step(self):
        """`diskutil image` does not exist before macOS 26, so the script has
        to probe for it rather than assume it. Having it, all four steps must
        go through it, or the deprecation warnings come back one at a time.
        """
        script = _code(self.SCRIPT)
        self.assertIn("diskutil image --help >/dev/null", script,
                      "the script must probe for `diskutil image` support.")
        for step in ("diskutil image create from --format RAW",
                     "diskutil image attach",
                     "diskutil eject",
                     "diskutil image create from --format UDZO"):
            with self.subTest(step=step):
                self.assertIn(step, script)

    def test_hdiutil_verbs_live_only_in_the_fallback_branches(self):
        """A host with `diskutil image` must never run a deprecated verb, so
        every hdiutil call sits in the else-branch of a dmg_* helper. Outside
        the helper block, nothing may call hdiutil.
        """
        script = _code(self.SCRIPT)
        helpers_start = script.index("dmg_create_rw() {")
        helpers_end = script.index('RW_DMG_PATH="$BUILD_DIR/onionpress-rw.dmg"')
        helpers = script[helpers_start:helpers_end]
        outside = script[:helpers_start] + script[helpers_end:]
        verb = re.compile(r"\bhdiutil\s+(create|attach|detach|convert)\b")
        self.assertEqual(
            [], [line for line in outside.splitlines() if verb.search(line)],
            "hdiutil is called outside the dmg_* helpers.",
        )
        self.assertEqual(
            4, helpers.count('if [ "$DMG_TOOL" = diskutil ]'),
            "each of the four dmg_* helpers must branch on DMG_TOOL.",
        )
        self.assertEqual(4, len(verb.findall(helpers)))

    def test_doctor_reports_diskutil_image_not_hdiutil(self):
        doctor = _code("build/doctor.sh")
        self.assertNotIn("report hdiutil", doctor,
                         "hdiutil is no longer the DMG prerequisite.")
        self.assertIn("diskutil image --help", doctor)


if __name__ == "__main__":
    unittest.main()
