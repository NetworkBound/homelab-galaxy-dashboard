#!/usr/bin/env python3
"""Page flags by URL and the TV look.

/nexus?nxflags=... reaches window.NX_FLAGS before nexus.js reads it.
The TV bulge nucleus is a cusp (no clipped f^40 disc) unless nxflags l2f40; close-up vibrance is keyed on distance.
    The caption dot is hollow beside any "no data" sub-line.
    A stopped guest is red only when the registry holds it offline (guestDown).

    python3 tests/test_final.py -v
"""
import json
import os
import re
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
from test_feedstate import js_fn, run_node  # noqa: E402

NODE = shutil.which("node")


def read(p):
    with open(os.path.join(REPO, p), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(NODE, "node not on PATH")
class NxflagsByUrl(unittest.TestCase):
    def inline(self):
        html = read("templates/nexus.html")
        m = re.search(r"<script>/\* switches by URL.*?</script>", html, re.S)
        self.assertIsNotNone(m)
        return m.group(0)[len("<script>"):-len("</script>")]

    def flags(self, search, ls=None, preset=None):
        js = """
          var window = {}; %s
          var location = { search: %s };
          var localStorage = { getItem: function () { return %s; } };
          %s
          console.log(JSON.stringify(window.NX_FLAGS === undefined ? null : window.NX_FLAGS));
        """ % ("" if preset is None else "window.NX_FLAGS = %s;" % json.dumps(preset), json.dumps(search),
               json.dumps(ls), self.inline())
        return run_node(js)

    def test_url_sets_flags(self):
        self.assertEqual(self.flags("?nxflags=nolook2"), "nolook2")
        self.assertEqual(self.flags("?bed=1&nxflags=nofg,platev4&lite=0"), "nofg,platev4")
        self.assertEqual(self.flags("?nxflags=nolook2%2Crs%3D0.7"), "nolook2,rs=0.7")

    def test_local_storage_still_applies_and_no_param_sets_nothing(self):
        self.assertEqual(self.flags("?nxflags=nofg", ls="nosky"), "nofg,nosky")
        self.assertIsNone(self.flags("?reel=1"))
        self.assertEqual(self.flags("?nxflags=nofg", preset="x"), "x")    # a page that set NX_FLAGS itself wins

    def test_mapping_runs_before_nexus_js(self):
        html = read("templates/nexus.html")
        self.assertLess(html.index("switches by URL"), html.index("'/static/nexus.js"))


class TvLook(unittest.TestCase):
    def test_nucleus_is_a_cusp_by_default(self):
        src = read("static/nexus.js")
        self.assertIn("NXF.l2f40 ?", src)
        self.assertIn("exp(-rr / 0.06)", src)
        self.assertIn("mix(mix(uL2Dev.w, uL2ClS, uL2Cl), uL2Warm.w, wg)", src)
        self.assertIn("gal.discMat.userData.uL2Cl.value = smooth((L2CL.d1 - gal.dn) / (L2CL.d1 - L2CL.d0))", src)

    @unittest.skipUnless(NODE, "node not on PATH")
    def test_no_green_dot_beside_no_data(self):
        script = """
          var CAP_ST = '', cls = [], sub = { textContent: '' }, cap = { classList: { add: function (c) { cls.push(c); }, remove: function (c) { cls.splice(cls.indexOf(c), 1); } } };
          function $(id) { return id === 'capsub' ? sub : cap; }
          var D = { subject: { kind: 'stream' } }, SC = { active: false }, TC = { on: false }, THREAT = { capHold: false };
          function aspOf() { return null; }
          %s
          var out = [];
          ['Waiting for data', 'Stream not measured right now', 'not reported yet', 'Feed unavailable', '78.3 Mb/s'].forEach(function (t) {
            sub.textContent = t; capStatus(); out.push(cls.join(','));
          });
          console.log(JSON.stringify(out));
        """ % js_fn("static/nexus.js", "capStatus")
        self.assertEqual(run_node(script), ["s-unknown", "s-unknown", "s-unknown", "s-unknown", ""])

    @unittest.skipUnless(NODE, "node not on PATH")
    def test_stopped_guest_is_red_only_when_meant_to_run(self):
        script = """
          var UNI = { recs: { a: { b: { status: 'down', down_why: 'stopped' } }, b: { b: { status: 'down', down_why: 'offline' } },
                              c: { b: { status: 'down' } }, d: { b: { status: 'down', lab: true } } } };
          %s
          %s
          console.log(JSON.stringify(['a', 'b', 'c', 'd', 'zz'].map(function (k) { return guestDown({ _uid: k }); })));
        """ % (js_fn("static/nexus.js", "bodyOffline"), js_fn("static/nexus.js", "guestDown"))
        self.assertEqual(run_node(script), [False, True, True, False, False])


if __name__ == "__main__":
    unittest.main()
