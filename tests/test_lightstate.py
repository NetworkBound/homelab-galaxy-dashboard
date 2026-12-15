#!/usr/bin/env python3
"""Tests for the /api/lightstate whitelist (app.py _ls_sanitize). The pure `_ls_*` helpers
are lifted out of app.py's source, so nothing here needs Flask or a configured service;
tests/test_demo_smoke.py covers the same fields over HTTP.

    python3 tests/test_lightstate.py -v
"""
import ast
import math
import os
import re
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def lift(path, want_fn, want_names=()):
    """Compile just the named top-level functions / assignments of a source file."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    def wanted(node):
        if isinstance(node, ast.FunctionDef):
            return want_fn(node.name)
        return isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in want_names for t in node.targets)

    keep = [node for node in tree.body if wanted(node)]
    ns = {"re": re, "math": math, "time": time}
    exec(compile(ast.Module(body=keep, type_ignores=[]), path, "exec"), ns)
    return ns


APP = lift(os.path.join(REPO, "app.py"), lambda n: n.startswith("_ls_"),
           ("LS_SHOTS", "LS_STORY_MAX", "_LS_CTRL", "LS_PHASES", "LS_MOMENT_KINDS", "LS_MOMENT_ID",
            "LS_MOMENT_HOST", "LS_MOMENT_DUR_MAX", "LS_T0_PAST", "LS_T0_FUTURE"))
sanitize = APP["_ls_sanitize"]

BASE = {"rgb": [10, 200, 255], "hue": 190, "lit": 1, "mode": "tour", "phase": "hold", "beat": 7, "bri": 80,
        "stop": "host:pve:pve1", "stop_name": "PVE1", "from": "asp:media", "to": "host:pve:pve1", "to_name": "PVE1",
        "idx": 17, "n": 26, "prog": 1, "travel_s": 1.6, "hold_s": 3.2, "manual": False,
        "stops": [{"key": "over:0", "name": "Overview"}], "bpm": 150, "move": "arc", "move_dir": -1}


def post(**kw):
    return dict(BASE, **kw)


class Whitelist(unittest.TestCase):
    def test_v12_fields_unchanged(self):
        s = sanitize(post())
        self.assertEqual({k: s[k] for k in ("bpm", "move", "move_dir", "beat", "bri", "stop", "idx", "n", "phase")},
                         {"bpm": 150.0, "move": "arc", "move_dir": -1, "beat": 7, "bri": 80,
                          "stop": "host:pve:pve1", "idx": 17, "n": 26, "phase": "hold"})
        self.assertNotIn("story", s)
        self.assertNotIn("shot", s)

    def test_story_and_shot_pass(self):
        s = sanitize(post(story="15 containers and 4 VMs running on PVE1", shot="core"))
        self.assertEqual((s["story"], s["shot"]), ("15 containers and 4 VMs running on PVE1", "core"))
        for shot in ("wide", "core", "planet", "stream", "edge"):
            self.assertEqual(sanitize(post(shot=shot))["shot"], shot)
        self.assertEqual(sanitize(post(shot=" Stream "))["shot"], "stream")
        self.assertEqual(sanitize(post(story="ZFS 48 TB · 7 % used"))["story"], "ZFS 48 TB · 7 % used")

    def test_story_is_cleaned(self):
        self.assertEqual(sanitize(post(story="  3 hosts\tup\r\n now\x00\x1b[31m \u202e\u200b "))["story"], "3 hosts up now [31m")
        self.assertEqual(len(sanitize(post(story="x" * 500))["story"]), 64)
        self.assertEqual(sanitize(post(story="a" * 63 + " b"))["story"], "a" * 63)      # no trailing space after the cut

    def test_bad_story_and_shot_are_dropped(self):
        for bad in ("", "   ", "\x00\x01", None, 5, 1.5, True, ["a"], {"text": "a"}):
            self.assertNotIn("story", sanitize(post(story=bad)), repr(bad))
        for bad in ("", "close", "wide;drop", None, 3, ["wide"], {"wide": 1}, "WIDE SHOT"):
            self.assertNotIn("shot", sanitize(post(shot=bad)), repr(bad))

    def test_unknown_fields_are_dropped(self):
        s = sanitize(post(story="3 hosts up", shot="wide", evil="x", story_html="<b>x</b>", shots=["wide"],
                          __proto__={"a": 1}, ts=1))
        self.assertEqual(set(s), {"rgb", "hue", "lit", "mode", "phase", "beat", "bri", "stop", "stop_name", "from", "to",
                                  "to_name", "idx", "n", "prog", "travel_s", "hold_s", "manual", "stops", "ts",
                                  "move", "move_dir", "bpm", "story", "shot"})
        self.assertGreater(s["ts"], 1e9)                                             # the server's clock, never the client's

    def test_no_rgb_is_ignored_and_garbage_raises(self):
        self.assertIsNone(sanitize({"story": "3 hosts up"}))
        self.assertIsNone(sanitize(["rgb"]))
        with self.assertRaises((TypeError, ValueError)):
            sanitize(post(rgb=["a", 1, 2]))

    def test_story_change_is_a_change(self):
        ch = APP["_ls_changed"]
        a, b = sanitize(post(story="3 hosts up")), sanitize(post(story="4 hosts up"))
        self.assertTrue(ch(a, b))
        self.assertTrue(ch(a, sanitize(post())))          # the line clearing reaches the TV too
        self.assertFalse(ch(a, sanitize(post(story="3 hosts up"))))


def moment(**kw):
    m = {"id": "m-1796192001-3", "kind": "alert", "tier": 1, "t0": time.time(), "dur": 1.6, "rgb": [255, 48, 40], "dir": 1}
    m.update(kw)
    return m


V14_CASES = [
    dict(phase="dark"), dict(phase="wake", t0=time.time()), dict(phase="wake"), dict(phase="WAKE", t0="soon"),
    dict(phase="sleep"), dict(phase="travel", moment=moment()), dict(moment=moment(kind="visitor", tier=2, dir=-1)),
    dict(moment=moment(dur=11)), dict(moment=moment(dur=0)), dict(moment=moment(dur=True)), dict(moment=moment(t0="x")),
    dict(moment=moment(t0=time.time() - 60)), dict(moment=moment(t0=time.time() + 60)), dict(moment=moment(kind="disco")),
    dict(moment=moment(tier=4)), dict(moment=moment(tier=True)), dict(moment=moment(id="m-1-2; drop")),
    dict(moment=moment(id=5)), dict(moment=moment(rgb=[1, 2])), dict(moment=moment(rgb=[1, 2, "x"])),
    dict(moment=moment(rgb=[999, -5, 3.7])), dict(moment=moment(dir=0)), dict(moment=moment(dir=True)),
    dict(moment=dict(moment(), evil="x", text="no text in the lights")), dict(moment="alert"), dict(moment=None),
    dict(phase="dark", moment=moment()), dict(phase="wake", t0=time.time(), moment=moment()),
    dict(moment=moment(t0=time.time() - 5, dur=1.0)),                              # already over
    dict(moment=moment(host="pve1", port=7)), dict(moment=moment(host="PVE1", port=-1)),
]


class V14(unittest.TestCase):
    """lightstate v14 (docs/contracts.md): phase dark|wake + t0, optional moment, presence gate."""

    def test_phases(self):
        now = time.time()
        self.assertEqual(sanitize(post(phase="dark"))["phase"], "dark")
        s = sanitize(post(phase="wake", t0=now), now=now)
        self.assertEqual((s["phase"], s["t0"]), ("wake", round(now, 3)))
        self.assertNotIn("t0", sanitize(post(phase="wake", t0=now - 3600), now=now))    # far past: no t0
        self.assertNotIn("t0", sanitize(post(phase="hold", t0=now), now=now))           # t0 only rides with wake
        self.assertEqual(sanitize(post(phase="sleep"))["phase"], "hold")
        self.assertEqual(sanitize(post(phase="travel"))["phase"], "travel")

    def test_moment_passes_whitelisted(self):
        now = time.time()
        s = sanitize(post(moment=dict(moment(t0=now), text="x", target={"sys": "sys:pve1"})), now=now)
        self.assertEqual(s["moment"], {"id": "m-1796192001-3", "kind": "alert", "tier": 1, "t0": round(now, 3),
                                       "dur": 1.6, "rgb": [255, 48, 40], "dir": 1})
        self.assertEqual(sanitize(post(moment=moment(rgb=[999, -5, 3.7])), now=now)["moment"]["rgb"], [255, 0, 3])

    def test_bad_moment_is_dropped_post_kept(self):
        now = time.time()
        for kw in V14_CASES:
            m = kw.get("moment")
            s = sanitize(post(**kw), now=now)
            self.assertIsNotNone(s, kw)                                  # a bad moment never fails the post
            rgb = m.get("rgb") if isinstance(m, dict) else None
            rgb_ok = isinstance(rgb, list) and len(rgb) == 3 and all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in rgb)
            good = (isinstance(m, dict) and m.get("kind") in ("alert", "visitor") and m.get("dur") == 1.6
                    and m.get("tier") in (1, 2) and not isinstance(m.get("tier"), bool) and rgb_ok
                    and m.get("dir") in (1, -1) and not isinstance(m.get("dir"), bool) and m.get("id") == "m-1796192001-3"
                    and isinstance(m.get("t0"), float) and abs(m["t0"] - now) < 5 and kw.get("phase", "hold") not in ("dark", "wake"))
            self.assertEqual("moment" in s, good, kw)

    def test_moment_host_and_port(self):
        now = time.time()
        s = sanitize(post(moment=moment(t0=now, host="pve1", port=13)), now=now)
        self.assertEqual((s["moment"]["host"], s["moment"]["port"]), ("pve1", 13))
        s = sanitize(post(moment=moment(t0=now)), now=now)
        self.assertNotIn("host", s["moment"])
        self.assertNotIn("port", s["moment"])
        for bad in ({"host": "PVE1"}, {"host": "sys:pve1"}, {"host": "a" * 40}, {"host": 5}, {"host": "pve1; rm"},
                    {"port": 0}, {"port": 99999}, {"port": "13"}, {"port": True}, {"port": 1.5}):
            s = sanitize(post(moment=dict(moment(t0=now), **bad)), now=now)
            self.assertIn("moment", s, bad)                     # a bad host/port never drops the moment
            for k in bad:
                self.assertNotIn(k, s["moment"], bad)

    def test_presence_false_strips_moment_and_wake(self):
        now = time.time()
        s = sanitize(post(moment=moment(t0=now)), present=False, now=now)
        self.assertNotIn("moment", s)
        s = sanitize(post(phase="wake", t0=now), present=False, now=now)
        self.assertEqual(s["phase"], "dark")
        self.assertNotIn("t0", s)
        for _ in range(100):                                            # at the whitelist: 100 of 100
            self.assertNotIn("moment", sanitize(post(moment=moment(t0=time.time())), present=False))

    def test_expired_moment_is_not_served(self):
        live = APP["_ls_live"]
        now = time.time()
        s = sanitize(post(moment=moment(t0=now, dur=1.0)), now=now)
        self.assertIn("moment", live(s, now + 0.5))
        self.assertNotIn("moment", live(s, now + 1.5))
        self.assertIn("moment", s)                                      # the stored doc is not mutated

    def test_v14_key_set(self):
        now = time.time()
        s = sanitize(post(phase="wake", t0=now, moment=moment(t0=now), evil=1), now=now)
        self.assertEqual(set(s) - {"rgb", "hue", "lit", "mode", "phase", "beat", "bri", "stop", "stop_name", "from",
                                   "to", "to_name", "idx", "n", "prog", "travel_s", "hold_s", "manual", "stops",
                                   "ts", "move", "move_dir", "bpm"}, {"t0"})


if __name__ == "__main__":
    unittest.main()
