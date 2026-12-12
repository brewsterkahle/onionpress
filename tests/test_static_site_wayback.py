#!/usr/bin/env python3
"""The Wayback sweep archives a published static site's pages.

`onionpress site publish` (src/onionpress/static_site.py) lists the
generation's HTML pages, each with its file's sha256, in pages.json
beside the generation; onionpress-wayback-archive.php reads the live
generation's list and runs those URLs through the sweep's own gates,
polling, CDX rescue and submit, their state in one network option.

Here: the two sides agree on the file, the cap and the shape, and the
plugin's static functions run under php (where one is installed) with
WordPress and every network call stubbed: no WordPress, no Tor.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

from onionpress import static_site  # noqa: E402

PLUGIN = os.path.join(REPO, "app", "Resources", "plugins", "onionpress-wayback-archive.php")

with open(PLUGIN, encoding="utf-8") as _f:
    SOURCE = _f.read()


def define(name):
    m = re.search(r"define\(\s*'%s',\s*(.+?)\s*\);" % re.escape(name), SOURCE)
    assert m, name
    return m.group(1)


class TestTheTwoSidesAgree(unittest.TestCase):

    def test_the_list_is_read_where_the_publish_puts_it(self):
        self.assertEqual(
            define("OP_WB_STATIC_MANIFEST"),
            "'%s/current/%s'" % (static_site.VOLUME_DIR, static_site.PAGES_FILE))
        self.assertIn('"$d/%s"' % static_site.PAGES_FILE, static_site.UNPACK_SCRIPT)
        self.assertIn(static_site.PAGES_MEMBER, static_site.UNPACK_SCRIPT)

    def test_the_cap_is_one_number(self):
        self.assertEqual(int(define("OP_WB_STATIC_MAX_PAGES")), static_site.MAX_WAYBACK_PAGES)

    def test_the_list_member_is_a_name_no_site_file_has(self):
        self.assertTrue(static_site.PAGES_MEMBER.startswith("."))

    def test_the_state_is_the_networks_and_goes_through_its_helpers(self):
        # One sweep for the network (issue #322): no blog option holds it.
        body = SOURCE[SOURCE.index("the static site's pages (network-wide)"):
                      SOURCE.index("network-wide sweep state")]
        self.assertIn("onionpress_wayback_net_get( OP_WB_NET_STATIC", body)
        self.assertIn("onionpress_wayback_net_set( OP_WB_NET_STATIC", body)
        for name in ("get_option(", "update_option(", "get_blog_option("):
            self.assertNotIn(name, body)

    def test_the_static_pass_is_the_sweeps_own_iteration(self):
        # No second submit, poll or gate: the loop runs the one iteration.
        self.assertIn("onionpress_wayback_sweep_iteration( true )", SOURCE)
        self.assertEqual(SOURCE.count("onionpress_wayback_submit_parallel( $to_submit )"), 1)
        self.assertEqual(SOURCE.count("onionpress_wayback_poll_parallel( $ripe_job_ids )"), 1)


HARNESS = r"""<?php
define( 'ABSPATH', '/' );
$GLOBALS['opts'] = array();
$GLOBALS['mocks'] = array();
function add_action() {}
function add_filter() {}
function apply_filters( $name, $value, ...$args ) {
    return isset( $GLOBALS['mocks'][ $name ] ) ? $GLOBALS['mocks'][ $name ]( $value, ...$args ) : $value;
}
function is_multisite() { return false; }
function wp_cache_delete() {}
function get_site_option( $k, $d = false ) { return $GLOBALS['opts'][ $k ] ?? $d; }
function update_site_option( $k, $v ) { $GLOBALS['opts'][ $k ] = $v; }
function delete_site_option( $k ) { unset( $GLOBALS['opts'][ $k ] ); }
function get_posts() { throw new Exception( 'the static pass read a blog' ); }
function get_option() { throw new Exception( 'the static pass read a blog' ); }
ini_set( 'error_log', '/dev/null' );
require $argv[1];
$manifest = $argv[2];
const ONION = 'abcdefghijklmnopqrstuvwxyz234567abcdefghijklmnopqrstuvwx.onion';
$GLOBALS['mocks']['onionpress_wayback_static_manifest'] = function () use ( $manifest ) { return $manifest; };
$GLOBALS['mocks']['onionpress_wayback_onion_addr_mock'] = function () { return ONION; };
$GLOBALS['mocks']['onionpress_wayback_user_status_mock'] = function () { return array( 'available' => 10, 'processing' => 0 ); };
$out = array();

if ( $argv[3] === 'pages' ) {
    $out = array_keys( onionpress_wayback_static_pages() );
}

if ( $argv[3] === 'sweep' ) {
    $submitted = array();
    $polled = array();
    $GLOBALS['mocks']['onionpress_wayback_submit_parallel_mock'] = function ( $v, $urls ) use ( &$submitted ) {
        $r = array();
        foreach ( $urls as $key => $url ) { $submitted[] = $url; $r[ $key ] = 'job-' . md5( $url ); }
        return $r;
    };
    $GLOBALS['mocks']['onionpress_wayback_poll_parallel_mock'] = function ( $v, $ids ) use ( &$polled ) {
        $polled = $ids;
        $r = array();
        foreach ( $ids as $id ) {
            if ( $id === 'job-' . md5( 'http://' . ONION . '/' ) ) {
                $r[] = array( 'job_id' => $id, 'status' => 'success', 'timestamp' => '20261204000000',
                              'resources' => array( 'a', 'b' ), 'duration_sec' => 3 );
            } elseif ( $id === 'job-' . md5( 'http://' . ONION . '/about/' ) ) {
                $r[] = array( 'job_id' => $id, 'status' => 'error', 'status_ext' => 'error:gone' );
            } else {
                $r[] = array( 'job_id' => $id, 'status' => 'pending' );
            }
        }
        return $r;
    };
    $GLOBALS['mocks']['onionpress_wayback_cdx_lookup_parallel_mock'] = function ( $v, $urls ) {
        $r = array();
        foreach ( $urls as $jid => $url ) { $r[ $jid ] = '20261203000000'; }
        return $r;
    };
    $out['before'] = onionpress_wayback_static_totals();
    $out['first'] = onionpress_wayback_sweep_iteration( true );
    $out['submitted'] = $submitted;
    $out['after_submit'] = onionpress_wayback_static_totals();
    // Young jobs are not polled: a second pass now asks SPN nothing.
    onionpress_wayback_sweep_iteration( true );
    $out['polled_young'] = $polled;
    foreach ( $GLOBALS['opts'][ OP_WB_NET_STATIC ] as $path => $entry ) {
        $GLOBALS['opts'][ OP_WB_NET_STATIC ][ $path ]['submitted_at'] -= 100;
    }
    $submitted = array();
    $out['second'] = onionpress_wayback_sweep_iteration( true );
    $out['resubmitted'] = $submitted;
    $out['after_poll'] = onionpress_wayback_static_totals();
    $out['state'] = $GLOBALS['opts'][ OP_WB_NET_STATIC ];
    // The next publish: "/" changed, "/about/" is gone, "/new.html" is new.
    file_put_contents( $manifest, $argv[4] );
    $out['after_publish'] = onionpress_wayback_static_totals();
    $submitted = array();
    onionpress_wayback_sweep_iteration( true );
    sort( $submitted );
    $out['third_submitted'] = $submitted;
    // No static site any more: nothing to do, and the state is kept.
    unlink( $manifest );
    $out['after_remove'] = onionpress_wayback_static_totals();
    $out['kept'] = count( $GLOBALS['opts'][ OP_WB_NET_STATIC ] );
}
echo json_encode( $out );
"""

ONION = "abcdefghijklmnopqrstuvwxyz234567abcdefghijklmnopqrstuvwx.onion"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


@unittest.skipUnless(shutil.which("php"), "php is not installed")
class TestUnderPhp(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="op-static-wayback-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.manifest = os.path.join(self.dir, "pages.json")
        self.harness = os.path.join(self.dir, "harness.php")
        with open(self.harness, "w", encoding="utf-8") as f:
            f.write(HARNESS)

    def write(self, pages):
        with open(self.manifest, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "pages": pages}, f)

    def run_php(self, *args):
        proc = subprocess.run(["php", self.harness, PLUGIN, self.manifest, *args],
                              text=True, capture_output=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_only_this_sites_plain_paths_are_taken_from_the_list(self):
        good = {"/": sha("a"), "/about/": sha("b"), "/notes/a%20b.html": sha("c")}
        bad = {
            "http://example.com/": sha("x"), "//example.com/": sha("x"),
            "about/": sha("x"), "/wp-admin/": sha("x"), "/WP-login.html": sha("x"),
            "/.git/x.html": sha("x"), "/a/.b.html": sha("x"), "/a b.html": sha("x"),
            "/a?b": sha("x"), "/a#b": sha("x"), "/a\\b": sha("x"), "/café.html": sha("x"),
            "/a\nb.html": sha("x"), "/nohash.html": "", "/short.html": "abc",
            "/upper.html": sha("x").upper(), "/list.html": ["x"],
        }
        self.write({**bad, **good})
        self.assertEqual(sorted(self.run_php("pages")), sorted(good))

    def test_a_list_that_is_no_list_is_no_pages(self):
        for body in ("", "not json", "[]", '{"pages": "x"}', '{"version": 1}'):
            with open(self.manifest, "w", encoding="utf-8") as f:
                f.write(body)
            self.assertEqual(self.run_php("pages"), [], body)
        os.unlink(self.manifest)
        self.assertEqual(self.run_php("pages"), [])

    def test_no_more_pages_than_the_cap(self):
        self.write({"/p%d.html" % i: sha(str(i))
                    for i in range(static_site.MAX_WAYBACK_PAGES + 5)})
        self.assertEqual(len(self.run_php("pages")), static_site.MAX_WAYBACK_PAGES)

    def test_the_pages_go_through_the_sweep(self):
        self.write({"/": sha("home"), "/about/": sha("about"), "/x.html": sha("x")})
        republished = json.dumps({"version": 1, "pages": {
            "/": sha("home, edited"), "/x.html": sha("x"), "/new.html": sha("new")}})
        out = self.run_php("sweep", republished)

        self.assertEqual(out["before"], {"archived": 0, "in_flight": 0, "remaining": 3, "total": 3})
        self.assertEqual(out["first"]["submitted"], 3)
        self.assertEqual(sorted(out["submitted"]),
                         ["http://%s/" % ONION, "http://%s/about/" % ONION,
                          "http://%s/x.html" % ONION])
        self.assertEqual(out["after_submit"],
                         {"archived": 0, "in_flight": 3, "remaining": 0, "total": 3})
        self.assertEqual(out["polled_young"], [])

        # SPN: "/" succeeded, "/about/" errored but CDX has it, "/x.html" pending.
        self.assertEqual((out["second"]["success"], out["second"]["cdx"],
                          out["second"]["error"]), (1, 1, 0))
        self.assertEqual(out["resubmitted"], [])
        self.assertEqual(out["after_poll"],
                         {"archived": 2, "in_flight": 1, "remaining": 0, "total": 3})
        state = out["state"]
        self.assertEqual(state["/"]["snapshot_ts"], "20261204000000")
        self.assertEqual(state["/"]["h"], sha("home"))
        self.assertNotIn("job_id", state["/"])
        self.assertEqual(state["/about/"]["snapshot_ts"], "20261203000000")
        self.assertIn("job_id", state["/x.html"])
        # Only the outcome is kept per page.
        self.assertLessEqual(set(state["/"]), {"h", "archived_at", "snapshot_ts"})

        # A publish archives again only what changed or is new.
        self.assertEqual(out["after_publish"],
                         {"archived": 0, "in_flight": 1, "remaining": 2, "total": 3})
        self.assertEqual(out["third_submitted"],
                         ["http://%s/" % ONION, "http://%s/new.html" % ONION])

        self.assertEqual(out["after_remove"],
                         {"archived": 0, "in_flight": 0, "remaining": 0, "total": 0})
        self.assertEqual(out["kept"], 3)


if __name__ == "__main__":
    unittest.main()
