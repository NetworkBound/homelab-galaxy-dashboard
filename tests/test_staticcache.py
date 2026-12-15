#!/usr/bin/env python3
"""staticcache.py: which static responses may be cached for a year, what the pages are told to ask for,
and text compression. The rule under test: `immutable` only when ?h= names the bytes in the response.

    python3 tests/test_staticcache.py -v

stdlib unittest. The served-response tests need Flask (skipped without it); the in-page helper is run
under node when node is installed (skipped otherwise).
"""
import gzip
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import staticcache as SC  # noqa: E402

try:
    HAVE_FLASK = importlib.util.find_spec("flask") is not None
except ValueError:          # another test left a faked flask module behind
    HAVE_FLASK = False
NODE = shutil.which("node")


def sha12(b):
    return hashlib.sha256(b).hexdigest()[:12]


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())


class Tree(unittest.TestCase):
    """A throwaway static/ + templates/ tree."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sc-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.static = os.path.join(self.tmp, "static")
        self.js = ("/* scene */\n" + "var x = 1; function f() { return x + 1; }\n" * 400).encode()
        self.png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40
        self.man = json.dumps({"plates": ["a.png"], "pad": "x" * 3000}).encode()
        write(os.path.join(self.static, "nexus.js"), self.js)
        write(os.path.join(self.static, "tiny.js"), b"var t=1;")
        write(os.path.join(self.static, "vendor", "three.min.js"), b"var THREE = {};" * 100)
        write(os.path.join(self.static, "assets", "galaxy2", "a.png"), self.png)
        write(os.path.join(self.static, "assets", "galaxy2", "manifest.json"), self.man)
        write(os.path.join(self.static, "assets", "rocket.json"), b'{"pos":[1,2,3]}')
        write(os.path.join(self.static, "assets", ".hidden"), b"no")
        write(os.path.join(self.tmp, "secret.py"), b"KEY = 'never served'")
        self.settled = SC.Hashes(clock=lambda: time.time() + 60)     # every file counts as long-settled


class Policy(unittest.TestCase):
    def test_immutable_only_when_the_url_names_the_bytes(self):
        self.assertEqual(SC.cache_control("abc", "abc"), SC.IMMUTABLE)
        self.assertIn("immutable", SC.IMMUTABLE)
        self.assertIn("max-age=31536000", SC.IMMUTABLE)
        self.assertIn("public", SC.IMMUTABLE)
        for asked in (None, "", "abd", "ABC", "abc "):
            self.assertEqual(SC.cache_control(asked, "abc"), "no-cache", asked)
        self.assertEqual(SC.cache_control("abc", None), "no-cache")
        self.assertEqual(SC.cache_control("", ""), "no-cache")

    def test_kill_switch(self):
        self.assertEqual(SC.cache_control("abc", "abc", immutable=False), "no-cache")

    def test_accepts_gzip(self):
        yes = ("gzip", "gzip, deflate, br", "br;q=1.0, gzip;q=0.8", "GZIP", "*", "identity, *;q=0.5", "deflate, x-gzip")
        no = (None, "", "identity", "br", "gzip;q=0", "gzip; q=0.0, br", "*;q=0", "gzip;q=nope")
        for h in yes:
            self.assertTrue(SC.accepts_gzip(h), h)
        for h in no:
            self.assertFalse(SC.accepts_gzip(h), h)


class HashCache(Tree):
    def test_hash_is_the_sha256_prefix(self):
        p = os.path.join(self.static, "nexus.js")
        self.assertEqual(self.settled.of(p), sha12(self.js))
        self.assertEqual(len(self.settled.of(p)), SC.HASH_LEN)

    def test_missing_and_directories(self):
        self.assertIsNone(self.settled.of(os.path.join(self.static, "nope.js")))
        self.assertIsNone(self.settled.of(os.path.join(self.static, "assets")))

    def test_settled_file_is_read_once(self):
        p = os.path.join(self.static, "nexus.js")
        self.settled.of(p)
        real, calls = SC.read_file, []
        SC.read_file = lambda path: calls.append(path) or real(path)
        self.addCleanup(setattr, SC, "read_file", real)
        self.assertEqual(self.settled.of(p), sha12(self.js))
        self.assertEqual(calls, [])

    def test_fresh_file_is_never_memoised(self):
        fresh = SC.Hashes()                       # real clock: the file was written a moment ago
        p = os.path.join(self.static, "nexus.js")
        self.assertEqual(fresh.of(p), sha12(self.js))
        self.assertEqual(fresh._c, {})

    def test_changed_content_same_size_and_mtime_is_seen(self):
        """What a deploy that restores timestamps does: same length, same mtime, other bytes."""
        p = os.path.join(self.static, "nexus.js")
        st = os.stat(p)
        self.assertEqual(self.settled.of(p), sha12(self.js))
        other = self.js.replace(b"x + 1", b"x + 2")
        self.assertEqual(len(other), len(self.js))
        tmp = p + ".new"
        write(tmp, other)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, p)
        self.assertEqual(os.stat(p).st_mtime_ns, st.st_mtime_ns)
        self.assertEqual(self.settled.of(p), sha12(other))

    def test_in_place_rewrite_is_seen(self):
        p = os.path.join(self.static, "assets", "rocket.json")
        a = self.settled.of(p)
        time.sleep(0.02)
        with open(p, "r+b") as f:
            f.write(b'{"pos":[9,2,3]}')
        self.assertNotEqual(self.settled.of(p), a)
        self.assertEqual(self.settled.of(p), sha12(b'{"pos":[9,2,3]}'))

    def test_read_file_limits(self):
        self.assertIsNone(SC.read_file(os.path.join(self.static, "assets")))
        self.assertIsNone(SC.read_file(os.path.join(self.static, "nope")))
        old = SC.MAX_INLINE
        SC.MAX_INLINE = 10
        self.addCleanup(setattr, SC, "MAX_INLINE", old)
        self.assertIsNone(SC.read_file(os.path.join(self.static, "nexus.js")))

    def test_asset_map(self):
        m = SC.asset_map(self.static, self.settled)
        self.assertEqual(m, {"assets/galaxy2/a.png": sha12(self.png), "assets/galaxy2/manifest.json": sha12(self.man),
                             "assets/rocket.json": sha12(b'{"pos":[1,2,3]}')})
        self.assertNotIn("nexus.js", m)           # scripts are versioned in the HTML, not in the table


class Html(Tree):
    PAGE = ('<!doctype html><html><head><title>t</title></head><body>\n'
            '<script src="/static/vendor/three.min.js"></script>\n'
            '<script src="/static/nexus.js?v=69"></script>\n'
            "<script src='/static/tiny.js'></script>\n"
            '<script src="/static/gone.js?v=3"></script>\n'
            '<link rel="stylesheet" href="/static/assets/rocket.json?v=1#top">\n'
            '<script src="/static/../secret.py"></script>\n'
            '<img src="/cam/front.jpg"><script>var u = "/static/" + name; im.src=\'/cam/${c}.jpg\';</script>\n'
            '</body></html>')

    def rw(self, html=None):
        return SC.rewrite_html(self.PAGE if html is None else html, self.static, self.settled)

    def test_refs_get_the_content_hash_and_keep_their_version(self):
        out = self.rw()
        self.assertIn('src="/static/nexus.js?v=69&h=%s"' % sha12(self.js), out)
        self.assertIn("src='/static/tiny.js?h=%s'" % sha12(b"var t=1;"), out)
        self.assertIn('href="/static/assets/rocket.json?v=1&h=%s#top"' % sha12(b'{"pos":[1,2,3]}'), out)

    def test_unknown_and_outside_files_are_left_alone(self):
        out = self.rw()
        self.assertIn('src="/static/gone.js?v=3"', out)
        self.assertIn('src="/static/../secret.py"', out)
        self.assertIn('var u = "/static/" + name;', out)
        self.assertIn('<img src="/cam/front.jpg">', out)

    def test_every_versioned_ref_is_still_in_the_page(self):
        """A deploy check can still look for them: each src/href="/static/...?v=N" of the template must be in the served page."""
        want = set(re.findall(r"""(?:src|href)=["'](/static/[^"'{}]+\?v=[^"'{}]+)["']""", self.PAGE))
        self.assertTrue(want)
        out = self.rw()
        self.assertEqual([w for w in want if w.split("#")[0] not in out], [])

    def test_real_templates_keep_every_versioned_ref(self):
        hs = SC.Hashes()
        for name in ("index.html", "nexus.html", "desk.html"):
            src = open(os.path.join(ROOT, "templates", name), encoding="utf-8").read()
            out = SC.rewrite_html(src, os.path.join(ROOT, "static"), hs)
            want = set(re.findall(r"""(?:src|href)=["'](/static/[^"'{}]+\?v=[^"'{}]+)["']""", src))
            self.assertEqual([w for w in want if w not in out], [], name)
            self.assertEqual(out.count(SC.HELPER_MARK), 1, name)
            for w in want:                         # and every one of them now carries a hash
                self.assertRegex(out, re.escape(w) + r"&h=[0-9a-f]{12}[\"']", name)
            self.assertEqual(len(out) - len(src) > 0, True)

    def test_helper_goes_right_after_three(self):
        out = self.rw()
        self.assertEqual(out.count(SC.HELPER_MARK), 1)
        three = re.search(r'<script src="/static/vendor/three\.min\.js\?h=[0-9a-f]{12}"></script>', out)
        self.assertTrue(three)
        self.assertTrue(out[three.end():].startswith("<script>" + SC.HELPER_MARK))
        self.assertLess(out.index(SC.HELPER_MARK), out.index("/static/nexus.js"))

    def test_helper_goes_after_head_without_three(self):
        out = self.rw('<html><head lang="x"><title>t</title></head><body></body></html>')
        self.assertTrue(out.startswith('<html><head lang="x"><script>' + SC.HELPER_MARK))

    def test_no_head_no_helper(self):
        frag = '<div><script src="/static/tiny.js"></script></div>'
        out = self.rw(frag)
        self.assertNotIn(SC.HELPER_MARK, out)
        self.assertIn("tiny.js?h=", out)

    def test_idempotent(self):
        once = self.rw()
        self.assertEqual(self.rw(once), once)

    def test_table_cannot_close_the_script(self):
        write(os.path.join(self.static, "assets", "</script><b>.png"), b"x" * 10)
        tag = SC.helper_script(SC.asset_map(self.static, self.settled))
        self.assertEqual(tag.count("</script>"), 1)
        self.assertTrue(tag.endswith("</script>"))

    def test_page_follows_a_changed_file(self):
        a = self.rw()
        write(os.path.join(self.static, "assets", "galaxy2", "a.png"), self.png + b"!")
        b = self.rw()
        self.assertIn(sha12(self.png), a)
        self.assertNotIn(sha12(self.png), b)
        self.assertIn(sha12(self.png + b"!"), b)


@unittest.skipUnless(NODE, "node not installed")
class Helper(Tree):
    """The injected window.nbAsset, executed for real."""

    def run_js(self, calls):
        tag = SC.helper_script({"assets/a.png": "aaaaaaaaaaaa", "assets/galaxy2/manifest.json": "bbbbbbbbbbbb"})
        js = tag[len("<script>"):-len("</script>")]
        prog = ("var mod=null;var window={THREE:{DefaultLoadingManager:{setURLModifier:function(f){mod=f;}}}};var THREE=window.THREE;\n"
                + js + "\nvar out=" + json.dumps(calls) + ".map(function(u){return window.nbAsset(u);});\n"
                "console.log(JSON.stringify({out:out,hooked:mod===window.nbAsset,num:window.nbAsset(5),nul:window.nbAsset(null),"
                "fallback:(undefined||String)('/static/x')}));")
        r = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_urls(self):
        cases = {
            "/static/assets/a.png": "/static/assets/a.png?h=aaaaaaaaaaaa",
            "/static/assets/a.png?v=2": "/static/assets/a.png?v=2&h=aaaaaaaaaaaa",
            "/static/assets/a.png?v=12%3Ax.png#f": "/static/assets/a.png?v=12%3Ax.png&h=aaaaaaaaaaaa#f",
            "/static/assets/a.png#f": "/static/assets/a.png?h=aaaaaaaaaaaa#f",
            "/static/assets/galaxy2/manifest.json": "/static/assets/galaxy2/manifest.json?h=bbbbbbbbbbbb",
            "/static/assets/a.png?h=cccccccccccc": "/static/assets/a.png?h=cccccccccccc",
            "/static/assets/a.png?v=1&h=cccccccccccc": "/static/assets/a.png?v=1&h=cccccccccccc",
            "/static/assets/unknown.png": "/static/assets/unknown.png",
            # the universe manifest names "../galaxy_nb.png": same file, so the SAME url as the direct reference (one download)
            "/static/assets/galaxy2/../a.png": "/static/assets/a.png?h=aaaaaaaaaaaa",
            "/static/assets/./galaxy2/../a.png?v=3#f": "/static/assets/a.png?v=3&h=aaaaaaaaaaaa#f",
            "/static/assets/galaxy2/./manifest.json": "/static/assets/galaxy2/manifest.json?h=bbbbbbbbbbbb",
            "/static/assets/../assets/a.png": "/static/assets/a.png?h=aaaaaaaaaaaa",
            "/static/../static/assets/a.png": "/static/assets/a.png?h=aaaaaaaaaaaa",
            "/static/assets/../../app.py": "/static/assets/../../app.py",
            "/static/assets/.hidden/a.png": "/static/assets/.hidden/a.png",
            "/static/assets/a.png?": "/static/assets/a.png?&h=aaaaaaaaaaaa",
            "/static/nexus.js": "/static/nexus.js",
            "/api/all": "/api/all",
            "assets/a.png": "assets/a.png",
            "data:image/png;base64,AAAA": "data:image/png;base64,AAAA",
            "blob:http://x/static/assets/a.png": "blob:http://x/static/assets/a.png",
            "": "",
        }
        got = self.run_js(list(cases))
        self.assertEqual(dict(zip(cases, got["out"])), cases)
        self.assertTrue(got["hooked"])            # three.js' loaders now ask nbAsset for every URL
        self.assertEqual(got["num"], 5)
        self.assertIsNone(got["nul"])
        self.assertEqual(got["fallback"], "/static/x")   # what the scene scripts do when the helper is absent

    def test_without_three_it_still_defines_the_helper(self):
        tag = SC.helper_script({"assets/a.png": "aaaaaaaaaaaa"})
        js = tag[len("<script>"):-len("</script>")]
        r = subprocess.run([NODE, "-e", "var window={};" + js + ";console.log(window.nbAsset('/static/assets/a.png'))"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "/static/assets/a.png?h=aaaaaaaaaaaa", r.stderr)


@unittest.skipUnless(HAVE_FLASK, "flask not installed")
class Served(Tree):
    """Through a real Flask app: the headers a browser and a CDN actually see."""

    @classmethod
    def setUpClass(cls):
        cls._before = set(sys.modules)            # real Flask must not leak into test_tour's faked flask
        cls._fake = None
        f = sys.modules.get("flask")
        if f is not None and not hasattr(f, "Flask"):
            cls._fake = sys.modules.pop("flask")

    @classmethod
    def tearDownClass(cls):
        for k in set(sys.modules) - cls._before:
            sys.modules.pop(k, None)
        if cls._fake is not None:
            sys.modules["flask"] = cls._fake

    def app(self, immutable=True, gzip_on=True):
        from flask import Flask, Response, jsonify, render_template
        write(os.path.join(self.tmp, "templates", "nexus.html"), Html.PAGE)
        old = SC._switches
        SC._switches = lambda: (immutable, gzip_on)       # config.STATIC_IMMUTABLE / STATIC_GZIP
        try:
            app = Flask("sc_t", static_folder=self.static, template_folder=os.path.join(self.tmp, "templates"))

            @app.after_request
            def _like_showtime(resp):               # showtime.install() does this in production
                if resp.mimetype == "text/html":
                    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
                return resp

            @app.route("/nexus")
            def nexus():
                return render_template("nexus.html")

            @app.route("/api/big", methods=["GET", "POST"])
            def big():
                return jsonify({"rows": [{"i": i, "name": "guest-%d" % i} for i in range(400)]})

            @app.route("/api/small")
            def small():
                return jsonify({"ok": True})

            @app.route("/api/stream")
            def stream():
                return Response(("data: %s\n\n" % ("x" * 4000) for _ in range(3)), mimetype="text/event-stream",
                                headers={"Cache-Control": "no-cache"})

            @app.route("/cam.jpg")
            def cam():
                return Response(b"\xff\xd8" + b"j" * 5000, mimetype="image/jpeg")

            self.info = SC.install(app, warm=False)
        finally:
            SC._switches = old
        return app.test_client()

    # ---- the caching rule ------------------------------------------------
    def test_hashed_url_is_immutable(self):
        c = self.app()
        for url, body in (("/static/nexus.js", self.js), ("/static/assets/galaxy2/a.png", self.png),
                          ("/static/assets/galaxy2/manifest.json", self.man)):
            r = c.get(url + "?h=" + sha12(body))
            self.assertEqual(r.status_code, 200, url)
            self.assertEqual(r.headers["Cache-Control"], "public, max-age=31536000, immutable", url)
            self.assertEqual(r.data, body, url)
            r = c.get(url + "?v=69&h=" + sha12(body))
            self.assertEqual(r.headers["Cache-Control"], SC.IMMUTABLE, url)

    def test_everything_else_is_no_cache(self):
        c = self.app()
        for q in ("", "?v=69", "?h=000000000000", "?h=", "?h=" + sha12(self.js)[:-1], "?h=" + sha12(self.png)):
            r = c.get("/static/nexus.js" + q)
            self.assertEqual(r.status_code, 200, q)
            self.assertEqual(r.headers["Cache-Control"], "no-cache", q)
            self.assertEqual(r.data, self.js, q)
            self.assertTrue(r.headers.get("ETag"), q)
            self.assertTrue(r.headers.get("Last-Modified"), q)

    def test_changed_file_new_url_and_the_old_url_stops_being_immutable(self):
        c = self.app()
        old = sha12(self.png)
        self.assertEqual(c.get("/static/assets/galaxy2/a.png?h=" + old).headers["Cache-Control"], SC.IMMUTABLE)
        page1 = c.get("/nexus").get_data(as_text=True)
        self.assertIn('"assets/galaxy2/a.png":"%s"' % old, page1)
        new_png = self.png[:-1] + b"\x00"            # same size
        st = os.stat(os.path.join(self.static, "assets", "galaxy2", "a.png"))
        tmp = os.path.join(self.static, "assets", "galaxy2", "a.png.new")
        write(tmp, new_png)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, os.path.join(self.static, "assets", "galaxy2", "a.png"))
        r = c.get("/static/assets/galaxy2/a.png?h=" + old)       # a page that is still open asks with the old hash
        self.assertEqual(r.data, new_png)
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        page2 = c.get("/nexus").get_data(as_text=True)           # the reload learns the new URL
        self.assertIn('"assets/galaxy2/a.png":"%s"' % sha12(new_png), page2)
        self.assertNotIn(old, page2)
        r = c.get("/static/assets/galaxy2/a.png?h=" + sha12(new_png))
        self.assertEqual(r.headers["Cache-Control"], SC.IMMUTABLE)
        self.assertEqual(r.data, new_png)

    def test_rollback_restores_the_old_url_with_the_old_bytes(self):
        c = self.app()
        p = os.path.join(self.static, "nexus.js")
        old = sha12(self.js)
        write(p, b"var broken = 1;" * 200)
        self.assertEqual(c.get("/static/nexus.js?h=" + old).headers["Cache-Control"], "no-cache")
        write(p, self.js)
        r = c.get("/static/nexus.js?h=" + old)
        self.assertEqual((r.headers["Cache-Control"], r.data), (SC.IMMUTABLE, self.js))

    def test_kill_switch_env(self):
        c = self.app(immutable=False)
        self.assertFalse(self.info["immutable"])
        r = c.get("/static/nexus.js?h=" + sha12(self.js))
        self.assertEqual((r.status_code, r.headers["Cache-Control"]), (200, "no-cache"))

    # ---- conditional and range -------------------------------------------
    def test_conditional_304(self):
        c = self.app()
        for url, hdr in (("/static/assets/galaxy2/a.png", {}), ("/static/nexus.js", {}),
                         ("/static/nexus.js", {"Accept-Encoding": "gzip"}), ("/static/nexus.js?h=" + sha12(self.js), {})):
            r = c.get(url, headers=hdr)
            et = r.headers["ETag"]
            r2 = c.get(url, headers=dict(hdr, **{"If-None-Match": et}))
            self.assertEqual(r2.status_code, 304, url)
            self.assertEqual(r2.data, b"")
            self.assertEqual(r2.headers["Cache-Control"], r.headers["Cache-Control"])
            self.assertEqual(r2.headers["ETag"], et)
            r3 = c.get(url, headers=dict(hdr, **{"If-None-Match": '"something-else"'}))
            self.assertEqual(r3.status_code, 200, url)
            r4 = c.get(url, headers=dict(hdr, **{"If-Modified-Since": r.headers["Last-Modified"]}))
            self.assertEqual(r4.status_code, 304, url)

    def test_etag_differs_by_encoding_and_follows_content(self):
        c = self.app()
        plain = c.get("/static/nexus.js").headers["ETag"]
        zipped = c.get("/static/nexus.js", headers={"Accept-Encoding": "gzip"}).headers["ETag"]
        self.assertNotEqual(plain, zipped)
        self.assertEqual(c.get("/static/nexus.js", headers={"Accept-Encoding": "gzip", "If-None-Match": plain}).status_code, 200)
        write(os.path.join(self.static, "nexus.js"), self.js + b"//")
        self.assertEqual(c.get("/static/nexus.js", headers={"If-None-Match": plain}).status_code, 200)

    def test_range(self):
        c = self.app()
        r = c.get("/static/assets/galaxy2/a.png?h=" + sha12(self.png), headers={"Range": "bytes=8-23"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.data, self.png[8:24])
        self.assertEqual(r.headers["Content-Range"], "bytes 8-23/%d" % len(self.png))
        self.assertEqual(c.get("/static/assets/galaxy2/a.png").headers["Accept-Ranges"], "bytes")
        big = c.get("/static/assets/galaxy2/a.png", headers={"Range": "bytes=5000-"})
        self.assertEqual((big.status_code, big.data), (206, self.png[5000:]))
        r = c.get("/static/nexus.js", headers={"Range": "bytes=0-9", "Accept-Encoding": "gzip"})
        self.assertEqual((r.status_code, r.data), (206, self.js[:10]))       # a range is cut from the plain file
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertEqual(c.get("/static/assets/galaxy2/a.png", headers={"Range": "bytes=999999-"}).status_code, 416)

    # ---- compression -----------------------------------------------------
    def test_text_is_gzipped_when_asked(self):
        c = self.app()
        for url, body in (("/static/nexus.js", self.js), ("/static/assets/galaxy2/manifest.json", self.man)):
            r = c.get(url + "?h=" + sha12(body), headers={"Accept-Encoding": "gzip, deflate, br"})
            self.assertEqual(r.headers.get("Content-Encoding"), "gzip", url)
            self.assertIn("Accept-Encoding", r.headers.get("Vary", ""), url)
            self.assertEqual(gzip.decompress(r.data), body, url)
            self.assertLess(len(r.data), len(body) // 2, url)
            self.assertEqual(int(r.headers["Content-Length"]), len(r.data), url)
            self.assertEqual(r.headers["Cache-Control"], SC.IMMUTABLE, url)

    def test_identity_bytes_without_accept_encoding(self):
        """A deploy check hashes what urllib gets (no Accept-Encoding): it must be the file, byte for byte."""
        c = self.app()
        r = c.get("/static/nexus.js")
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertEqual(hashlib.sha256(r.data).hexdigest(), hashlib.sha256(self.js).hexdigest())
        self.assertIn("Accept-Encoding", r.headers.get("Vary", ""))          # so no cache hands the gzip to this client
        self.assertEqual(c.get("/static/nexus.js", headers={"Accept-Encoding": "gzip;q=0"}).data, self.js)

    def test_images_and_small_files_are_not_compressed(self):
        c = self.app()
        r = c.get("/static/assets/galaxy2/a.png", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertNotIn("Vary", r.headers)
        self.assertEqual(r.data, self.png)
        r = c.get("/static/tiny.js", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertEqual(r.data, b"var t=1;")

    def test_gzip_is_compressed_once_per_content(self):
        c = self.app()
        real, n = SC.gzip.compress, []
        SC.gzip.compress = lambda *a, **k: n.append(1) or real(*a, **k)
        self.addCleanup(setattr, SC.gzip, "compress", real)
        for _ in range(3):
            c.get("/static/nexus.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(len(n), 1)
        write(os.path.join(self.static, "nexus.js"), self.js + b"// more")
        r = c.get("/static/nexus.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(gzip.decompress(r.data), self.js + b"// more")
        self.assertEqual(len(n), 2)

    def test_gzip_off_env(self):
        c = self.app(gzip_on=False)
        r = c.get("/static/nexus.js", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertEqual(r.data, self.js)
        r = c.get("/api/big", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", r.headers)

    def test_content_types_match_flask(self):
        c = self.app()
        self.assertEqual(c.get("/static/nexus.js").headers["Content-Type"], "text/javascript; charset=utf-8")
        self.assertEqual(c.get("/static/assets/galaxy2/a.png").headers["Content-Type"], "image/png")
        self.assertEqual(c.get("/static/assets/rocket.json").headers["Content-Type"], "application/json")

    # ---- safety ----------------------------------------------------------
    def test_missing_and_traversal_are_404(self):
        c = self.app()
        for url in ("/static/nope.js", "/static/nope.js?h=abc", "/static/../secret.py", "/static/%2e%2e/secret.py",
                    "/static/assets/../../secret.py", "/static/assets"):
            self.assertEqual(c.get(url).status_code, 404, url)

    def test_precompressed_files_stay_with_flask(self):
        write(os.path.join(self.static, "guide.xml.gz"), gzip.compress(b"<tv/>" * 500))
        c = self.app()
        r = c.get("/static/guide.xml.gz?h=whatever")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("immutable", r.headers.get("Cache-Control", ""))

    def test_head(self):
        c = self.app()
        r = c.head("/static/nexus.js?h=" + sha12(self.js))
        self.assertEqual((r.status_code, r.data), (200, b""))
        self.assertEqual(r.headers["Cache-Control"], SC.IMMUTABLE)
        self.assertEqual(int(r.headers["Content-Length"]), len(self.js))

    # ---- pages and API ---------------------------------------------------
    def test_page_is_no_cache_and_versions_everything(self):
        c = self.app()
        r = c.get("/nexus")
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["Cache-Control"].startswith("no-cache"))
        self.assertNotIn("immutable", r.headers["Cache-Control"])
        self.assertIn('/static/nexus.js?v=69&h=%s"' % sha12(self.js), html)
        self.assertIn(SC.HELPER_MARK, html)
        self.assertIn("Accept-Encoding", r.headers.get("Vary", ""))
        # every URL the page hands out is answered as immutable
        for m in re.finditer(r'(?:src|href)=["\'](/static/[^"\'#]+[?&]h=[0-9a-f]{12})', html):
            self.assertEqual(c.get(m.group(1)).headers["Cache-Control"], SC.IMMUTABLE, m.group(1))
        table = json.loads(re.search(r"var H=(\{.*?\});", html).group(1))
        for rel, h in table.items():
            self.assertEqual(c.get("/static/%s?h=%s" % (rel, h)).headers["Cache-Control"], SC.IMMUTABLE, rel)

    def test_page_304_until_anything_changes(self):
        c = self.app()
        r = c.get("/nexus", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        self.assertIn(SC.HELPER_MARK, gzip.decompress(r.data).decode())
        et = r.headers["ETag"]
        r2 = c.get("/nexus", headers={"Accept-Encoding": "gzip", "If-None-Match": et})
        self.assertEqual(r2.status_code, 304)
        self.assertTrue(r2.headers["Cache-Control"].startswith("no-cache"))
        write(os.path.join(self.static, "assets", "rocket.json"), b'{"pos":[4,5,6]}')
        r3 = c.get("/nexus", headers={"Accept-Encoding": "gzip", "If-None-Match": et})
        self.assertEqual(r3.status_code, 200)       # a texture changed: the page must hand out the new URL
        self.assertIn(sha12(b'{"pos":[4,5,6]}'), gzip.decompress(r3.data).decode())

    def test_api_json_gzip(self):
        c = self.app()
        plain = c.get("/api/big")
        self.assertNotIn("Content-Encoding", plain.headers)
        r = c.get("/api/big", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(r.data), plain.data)
        self.assertEqual(int(r.headers["Content-Length"]), len(r.data))
        self.assertIn("Accept-Encoding", r.headers.get("Vary", ""))
        self.assertNotIn("Cache-Control", r.headers)                         # API caching is not this module's business
        small = c.get("/api/small", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", small.headers)
        self.assertEqual(small.get_json(), {"ok": True})
        post = c.post("/api/big", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", post.headers)

    def test_streams_and_images_are_untouched(self):
        c = self.app()
        r = c.get("/api/stream", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        self.assertEqual(r.data.count(b"data: "), 3)
        r = c.get("/cam.jpg", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertNotIn("Vary", r.headers)

    def test_a_broken_helper_never_takes_a_file_off_the_air(self):
        c = self.app()
        real = SC.digest
        SC.digest = lambda data: (_ for _ in ()).throw(RuntimeError("boom"))
        self.addCleanup(setattr, SC, "digest", real)
        r = c.get("/static/nexus.js?h=" + sha12(self.js))
        self.assertEqual((r.status_code, r.data), (200, self.js))            # Flask's own view answered
        self.assertNotIn("immutable", r.headers.get("Cache-Control", ""))
        r = c.get("/nexus")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/static/nexus.js?v=69", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
