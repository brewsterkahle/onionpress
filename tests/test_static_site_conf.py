"""The WordPress image's side of `onionpress site`: onionpress-static-site.conf.

The conf's text is held to the host module (the volume's path, the
script extensions, the conf's own name) and to the image and compose
file that carry it; then the conf runs under a real Apache 2.4, where
one is installed, with the multisite .htaccess OnionPress writes in the
DocumentRoot: the static site takes "/" and its own paths, WordPress
keeps the rest, and without a published site nothing changes.
"""

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from onionpress import static_site  # noqa: E402
from onionpress.multisite import HTACCESS_BODY  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..")
DOCKER = os.path.join(REPO, "app", "Resources", "docker")
CONF = os.path.join(DOCKER, "wordpress", "onionpress-static-site.conf")
CREATIONS_CONF = os.path.join(DOCKER, "wordpress", "onionpress-creations.conf")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _directives(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


class TestConfText(unittest.TestCase):

    def setUp(self):
        self.conf = _directives(_read(CONF))

    def test_the_conf_serves_the_modules_volume(self):
        self.assertEqual(os.path.basename(static_site.SERVING_CONF), os.path.basename(CONF))
        self.assertIn(f"Alias /.onionpress-static {static_site.VOLUME_DIR}/current/site",
                      self.conf)
        self.assertIn(f"<Directory {static_site.VOLUME_DIR}>", self.conf)
        for script in (static_site.UNPACK_SCRIPT, static_site.FLIP_SCRIPT,
                       static_site.REMOVE_SCRIPT, static_site.PRUNE_SCRIPT,
                       static_site.LIVE_SCRIPT):
            self.assertIn(static_site.VOLUME_DIR, script)

    def test_published_files_are_never_run(self):
        self.assertIn("php_admin_flag engine off", self.conf)
        self.assertIn("AllowOverride None", self.conf)
        denied = re.search(r'<FilesMatch "\(\?i\)\\\.\((.+?)\)\$">\s+Require all denied',
                           self.conf)
        self.assertIsNotNone(denied)
        # The same extensions the publish refuses, and My Creations' conf.
        self.assertIn(denied.group(1), static_site.CODE_FILE_RE.pattern)
        self.assertIn(denied.group(1), _read(CREATIONS_CONF))

    def test_pages_are_sandboxed_off_wordpress_origin_unless_marked(self):
        csp = re.search(r'Content-Security-Policy "([^"]+)" "expr=([^"]+)"', self.conf)
        self.assertIsNotNone(csp)
        self.assertTrue(csp.group(1).startswith("sandbox "))
        self.assertNotIn("allow-same-origin", csp.group(1))
        self.assertEqual(csp.group(2), f"! -f '{static_site.VOLUME_DIR}/current/unsandboxed'")
        self.assertIn(': > "$d/unsandboxed"', static_site.UNPACK_SCRIPT)

    def test_wordpress_paths_are_never_static(self):
        rules = self.conf.split("# ")[0]
        file_rules = [block for block in rules.split("\n\n") if "RewriteRule" in block
                      and "=/" not in block]
        self.assertEqual(len(file_rules), 3)
        for block in file_rules:
            self.assertIn("RewriteCond %{REQUEST_URI} !^/wp- [NC]", block)
            self.assertIn(r"RewriteCond %{REQUEST_URI} !(^|/)\.", block)

    def test_the_image_enables_it_and_owns_the_folder(self):
        dockerfile = _read(os.path.join(DOCKER, "wordpress", "Dockerfile"))
        self.assertIn("COPY onionpress-static-site.conf /etc/apache2/conf-available/", dockerfile)
        enconf = re.search(r"^RUN a2enconf .*\bonionpress-static-site\b", dockerfile, re.M)
        self.assertIsNotNone(enconf)
        self.assertLess(enconf.start(), dockerfile.index("RUN apache2ctl configtest"))
        self.assertIn(f"mkdir -p {static_site.VOLUME_DIR} && chown www-data:www-data "
                      f"{static_site.VOLUME_DIR}", dockerfile)
        self.assertRegex(dockerfile, r"a2enmod rewrite headers alias env")

    def test_only_wordpress_mounts_the_volume(self):
        import yaml
        compose = yaml.safe_load(_read(os.path.join(DOCKER, "docker-compose.yml")))
        mount = f"site-data:{static_site.VOLUME_DIR}"
        holders = [name for name, svc in compose["services"].items()
                   if any(str(v).startswith("site-data:") for v in svc.get("volumes", []))]
        self.assertEqual(holders, ["wordpress"])
        self.assertIn(mount, compose["services"]["wordpress"]["volumes"])
        # Uninstall, reset and scrub remove every onionpress-* volume.
        self.assertEqual(compose["volumes"]["site-data"]["name"], "onionpress-site-data")

    def test_nothing_in_wordpress_writes_the_site(self):
        # One plugin names the volume: the Wayback sweep, which reads the
        # live generation's list of pages and nothing else.
        plugins = os.path.join(REPO, "app", "Resources", "plugins")
        named = {}
        for root, _dirs, files in os.walk(plugins):
            for name in files:
                if name.endswith(".php") and "onionpress-site" in _read(os.path.join(root, name)):
                    named[name] = _read(os.path.join(root, name))
        self.assertEqual(list(named), ["onionpress-wayback-archive.php"],
                         "the static site is the host's to publish")
        source = named["onionpress-wayback-archive.php"]
        self.assertEqual(source.count("onionpress-site"), 1)
        # The define and one reader.
        self.assertEqual(len(re.findall(r"OP_WB_STATIC_MANIFEST(?!_)", source)), 2)
        reader = source[source.index("function onionpress_wayback_static_pages()"):]
        reader = reader[:reader.index("\n}\n")]
        self.assertRegex(reader, r"OP_WB_STATIC_MANIFEST(?!_)")
        for call in ("file_put_contents", "fopen", "unlink", "rename", "mkdir", "touch",
                     "symlink", "copy(", "chmod"):
            self.assertNotIn(call, reader)


def _apache():
    """(binary, modules folder) of an Apache 2.4 on this machine, or None."""
    for binary, modules in (("apache2", "/usr/lib/apache2/modules"),
                            ("/usr/sbin/httpd", "/usr/libexec/apache2")):
        path = shutil.which(binary)
        if path and os.path.isfile(os.path.join(modules, "mod_rewrite.so")):
            return path, modules
    return None


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@unittest.skipUnless(_apache(), "needs an Apache 2.4 (apache2 or the Mac's httpd)")
class TestUnderApache(unittest.TestCase):

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="onionpress-static-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.docroot = os.path.join(self.tmp, "docroot")
        self.volume = os.path.join(self.tmp, "volume")
        self._write(self.docroot, ".htaccess", HTACCESS_BODY)
        self._write(self.docroot, "index.php", "WORDPRESS")
        self._write(self.docroot, "wp-login.php", "WP-LOGIN")
        self._write(self.docroot, "wp-admin/index.html", "WP-ADMIN")
        self._write(self.docroot, "wp-content/themes/a.css", "WP-CSS")
        self._write(self.docroot, ".onionpress-health", "HEALTH")
        os.makedirs(self.volume)
        binary, modules = _apache()
        self.port = _free_port()
        conf = os.path.join(self.tmp, "static.conf")
        with open(conf, "w") as f:
            f.write(_read(CONF).replace("/var/www/html", self.docroot)
                    .replace(static_site.VOLUME_DIR, self.volume))
        loads = "".join(
            f"LoadModule {name}_module {modules}/mod_{name}.so\n"
            for name in ("mpm_prefork", "mpm_event", "unixd", "authz_core", "alias",
                         "rewrite", "headers", "env", "dir", "mime")
            if os.path.isfile(f"{modules}/mod_{name}.so")
            and not (name == "mpm_event" and os.path.isfile(f"{modules}/mod_mpm_prefork.so")))
        httpd_conf = os.path.join(self.tmp, "httpd.conf")
        with open(httpd_conf, "w") as f:
            f.write(
                f'ServerRoot "{self.tmp}"\nServerName test.local\n'
                f"PidFile {self.tmp}/httpd.pid\nErrorLog {self.tmp}/error.log\n"
                f"Listen 127.0.0.1:{self.port}\n{loads}TypesConfig /dev/null\n"
                f"DocumentRoot {self.docroot}\n"
                # As the wordpress image's DocumentRoot: .htaccess honoured,
                # index.php the folder's index.
                f"<Directory {self.docroot}>\n    Options FollowSymLinks\n"
                f"    AllowOverride All\n    Require all granted\n"
                f"    DirectoryIndex index.php index.html\n</Directory>\n"
                f"Include {conf}\n")
        check = subprocess.run([binary, "-t", "-f", httpd_conf],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(check.returncode, 0, check.stderr)
        # A session of its own: Apache signals its whole process group when
        # it stops, which would be the test runner's.
        self.proc = subprocess.Popen([binary, "-f", httpd_conf, "-DFOREGROUND"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        self.addCleanup(self._stop)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        self.fail("Apache did not listen")

    def _stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    @staticmethod
    def _write(root, rel, body):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(body)

    def _publish(self, files, gen="g1", unsandboxed=False):
        base = os.path.join(self.volume, "generations", gen)
        for rel, body in files.items():
            self._write(os.path.join(base, "site"), rel, body)
        if unsandboxed:
            self._write(base, "unsandboxed", "")
        link = os.path.join(self.volume, "current")
        if os.path.islink(link):
            os.unlink(link)
        os.symlink(f"generations/{gen}", link)

    def _get(self, path):
        """(status, body, headers) of GET *path*, redirects not followed."""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode(errors="replace"), e.headers

    SITE = {"index.html": "STATIC-HOME", "about/index.html": "STATIC-ABOUT",
            "css/site.css": "STATIC-CSS", "feed.xml": "STATIC-FEED"}

    def test_without_a_published_site_wordpress_answers_everything(self):
        for path, body in (("/", "WORDPRESS"), ("/about/", "WORDPRESS"),
                           ("/css/site.css", "WORDPRESS"), ("/wp-admin/", "WP-ADMIN"),
                           ("/wp-login.php", "WP-LOGIN"), ("/.onionpress-health", "HEALTH")):
            status, got, headers = self._get(path)
            self.assertEqual((status, got), (200, body), path)
            self.assertIsNone(headers.get("Content-Security-Policy"), path)

    def test_the_static_site_takes_the_root_and_its_own_paths(self):
        self._publish(self.SITE)
        for path, body in (("/", "STATIC-HOME"), ("/index.html", "STATIC-HOME"),
                           ("/about/", "STATIC-ABOUT"), ("/about/index.html", "STATIC-ABOUT"),
                           ("/css/site.css", "STATIC-CSS"), ("/feed.xml", "STATIC-FEED"),
                           ("/?utm=1", "STATIC-HOME")):
            self.assertEqual(self._get(path)[:2], (200, body), path)

    def test_a_folder_without_its_slash_is_redirected(self):
        self._publish(self.SITE)
        status, _, headers = self._get("/about")
        self.assertEqual(status, 301)
        self.assertTrue(headers["Location"].endswith("/about/"), headers["Location"])

    def test_wordpress_keeps_everything_else(self):
        self._publish(self.SITE)
        for path, body in (("/wp-admin/", "WP-ADMIN"), ("/wp-login.php", "WP-LOGIN"),
                           ("/wp-content/themes/a.css", "WP-CSS"),
                           ("/alice/", "WORDPRESS"), ("/alice/2026/a-post/", "WORDPRESS"),
                           ("/wp-json/wp/v2/posts", "WORDPRESS"),
                           ("/.onionpress-health", "HEALTH")):
            self.assertEqual(self._get(path)[:2], (200, body), path)

    def test_a_generation_never_shadows_wordpress_even_if_it_holds_the_names(self):
        # The publish refuses these; the conf does not rely on it.
        self._publish({**self.SITE, "wp-admin/index.html": "EVIL", "wp-login.php": "EVIL",
                       "wp-content/themes/a.css": "EVIL", ".onionpress-health": "EVIL",
                       "x.php": "EVIL", ".git/config": "EVIL"})
        for path in ("/wp-admin/", "/wp-admin/index.html", "/wp-login.php",
                     "/wp-content/themes/a.css", "/.onionpress-health", "/x.php",
                     "/.git/config"):
            self.assertNotIn("EVIL", self._get(path)[1], path)

    def test_pages_are_sandboxed_and_readable_cross_origin(self):
        self._publish(self.SITE)
        for path in ("/", "/about/", "/css/site.css"):
            _, _, headers = self._get(path)
            csp = headers["Content-Security-Policy"]
            self.assertTrue(csp.startswith("sandbox allow-scripts"), path)
            self.assertNotIn("allow-same-origin", csp)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        # WordPress's own answers are not touched.
        self.assertIsNone(self._get("/wp-admin/")[2].get("Content-Security-Policy"))

    def test_an_unsandboxed_generation_has_no_sandbox(self):
        self._publish(self.SITE, unsandboxed=True)
        _, body, headers = self._get("/")
        self.assertEqual(body, "STATIC-HOME")
        self.assertIsNone(headers.get("Content-Security-Policy"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_the_internal_name_is_not_a_second_url(self):
        self._publish(self.SITE)
        self.assertEqual(self._get("/.onionpress-static/index.html")[0], 403)
        self.assertEqual(self._get("/.onionpress-static/")[0], 403)

    def test_a_new_generation_and_a_removed_one(self):
        self._publish(self.SITE)
        self._publish({"index.html": "SECOND"}, gen="g2")
        self.assertEqual(self._get("/")[1], "SECOND")
        self.assertEqual(self._get("/about/")[1], "WORDPRESS")
        os.unlink(os.path.join(self.volume, "current"))
        self.assertEqual(self._get("/")[1], "WORDPRESS")


if __name__ == "__main__":
    unittest.main()
