#!/usr/bin/env python3
"""Counts, warm-up, names, stale UPS readings, the no-universe fallback and the TV gaze.

1. One source of truth for counts: both pages count /api/tour's problem list, fetched on one wall-clock beat, and keep
   the last answer (marked stale by its age) through an outage instead of swapping in a list of their own.
2. Warm-up after a restart: no "0 / 0 services running" or "0 switches · all up" from an empty answer.
3. Names: the TV names guests and problem hosts in the wall's words (netscene.js cleanName over the registry short).
5. A stale UPS reading carries no battery / runtime numbers, end to end (sources -> tour).
6. The no-universe fallback: no address on a wall flow label, no raw id on a TV client label.
7. The TV camera's gaze turns in direction space: no 200-340 deg/s re-aim at the start of a leg out of a close shot.

JS parts run through `node` when it is on PATH.

    python3 tests/test_fix3.py -v
"""
import json
import os
import shutil
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
from test_feedstate import js_fn, re_line, run_node, tv_names, wall_names  # noqa: E402

import sources  # noqa: E402
import tour as T  # noqa: E402

NODE = shutil.which("node")
NOW = 1_791_600_000.0
ROWS = [{"host": "UPS", "text": "on battery, 25 min left", "sev": 4, "lab": False, "n": 1, "lead": True},
        {"host": "security-mon", "text": "critical finding", "sev": 5, "lab": False, "n": 3},
        {"host": "FreeRADIUS", "text": "port not responding", "sev": 4, "lab": False, "n": 2},
        {"host": "Deco 3", "text": "not responding", "sev": 4, "lab": False, "n": 1},
        {"host": "Mail", "text": "low disk space", "sev": 3, "lab": False, "n": 4},
        {"host": "pbs", "text": "backup is old", "sev": 2, "lab": False, "n": 1},
        {"host": "lab-gw", "text": "not responding", "sev": 4, "lab": True, "n": 1}]


class StaleUpsEndToEnd(unittest.TestCase):
    """A stale reading shows no battery numbers, pinned from the Prometheus answer to the Power stop."""

    def reading(self, read_age):
        with open(os.path.join(HERE, "fixtures", "ups_prom_online.json")) as f:
            d = json.load(f)
        now = time.time()
        for r in d["data"]["result"]:
            r["value"][0] = now
            if r["metric"]["__name__"] == "ups_read_timestamp_seconds":
                r["value"][1] = str(int(now - read_age))
        sources.poll_ups("http://prom.invalid/q", now=now, fetch=lambda url: d, prefix="ups_")
        return sources.ups_body(now), now

    def test_stale_reading_shows_no_battery_numbers(self):
        live, _ = self.reading(4)
        facts, _, _, ok = T._ups_facts(live)
        self.assertTrue(ok)
        self.assertEqual([f["k"] for f in facts], ["UPS", "Battery", "Load"])
        stale, now = self.reading(400)
        self.assertFalse(stale["ok"])
        for k in ("charge_pct", "runtime_s", "load_pct", "load_w"):
            self.assertIsNone(stale[k], k)
        facts, story, line, ok = T._ups_facts(stale)
        self.assertFalse(ok)
        self.assertEqual([(f["k"], f["v"]) for f in facts], [("UPS", "–")])
        self.assertRegex(facts[0]["u"], r"^\d+ min ago$")
        res = T.build({"ups": stale}, None, None, now=now)
        power = [a for a in res["aspects"] if a["key"] == "asp:power"][0]
        self.assertEqual([f["k"] for f in power["facts"] if f["k"] in ("Battery", "Load")], [])
        self.assertFalse([p for p in res["problems"] if p["host"] == "UPS"])


@unittest.skipUnless(NODE, "node not on PATH")
class OneCount(unittest.TestCase):
    """The wall (hero.js problems / feedState) and the TV (nexus.js probList / probFeed / statusRender's counts) give the
    same outages, warnings and note from the same /api/tour answer at the same instant - fresh, after missed polls
    (the answer kept, marked), and before the first answer (wait, no list of their own)."""

    def both(self, case):
        script = """
          %s
          %s
          var NOWMS = 1e12; Date.now = function () { return NOWMS; };
          var FEED_OLD_S = 120, TOUR_STALE_S = 25, S = {}, THREAT = {}, PROB = {}, TOUR = {};
          var document = { body: { classList: { contains: function () { return false; } } } };
          var window = {}, NETSCENE = {};
          %s %s %s %s %s %s %s
          %s %s %s %s %s
          function tv(c) {
            TOUR = { ok: c.age < 120, problems: c.rows, feeds: c.feeds, pAt: c.rows ? NOWMS - c.age * 1000 : 0, gone: false };
            S = { lastAll: NOWMS - 3000, zbx: { alert_hosts: { 'zbx-only': { sev: 4, names: ['ICMP ping unavailable'] } } } };
            var L = probList(), f = probFeed();
            return [critHosts().length, L.filter(function (p) { return p.cls === 'warn' && p.host !== 'Alert'; }).length, feedNote(f),
                    L.filter(function (p) { return p.cls !== 'lab'; }).map(function (p) { return p.host; })];
          }
          function wall(c) {
            var d = c.rows ? { problems: c.rows, feeds: c.feeds } : null;
            NETSCENE = { tourData: c.age < 60 ? d : null, tourLast: d, tourLastAt: c.rows ? NOWMS - c.age * 1000 : 0, tourGone: false, cleanName: cleanName };
            window.NETSCENE = NETSCENE; window.ALERTS = { 'zbx-only': { sev: 4, names: ['ICMP ping unavailable'] } };
            var P = problems();
            return [P.crit, P.warn, P.note, P.rows.filter(function (r) { return r.sev !== 'info'; }).map(function (r) { return r.host; })];
          }
          var c = CASE;
          console.log(JSON.stringify({ tv: tv(c), wall: wall(c) }));
        """ % (wall_names(), tv_names().replace("function isAddr", "function isAddr_tv").replace("isAddr(s)", "isAddr_tv(s)").replace("function cleanName", "function cleanName_tv"),
               js_fn("static/nexus.js", "probSev"), js_fn("static/nexus.js", "probList").replace("cleanName(", "cleanName_tv("),
               js_fn("static/nexus.js", "critHosts"), js_fn("static/nexus.js", "probFeed"), js_fn("static/nexus.js", "agoShort"),
               js_fn("static/nexus.js", "feedNote"), "var UNI = { recs: {} };",
               js_fn("static/hero.js", "sevCls"), js_fn("static/hero.js", "ago"), js_fn("static/hero.js", "feedState"),
               js_fn("static/hero.js", "feedNote").replace("function feedNote", "function feedNote_w"),
               js_fn("static/hero.js", "problems").replace("feedNote(", "feedNote_w("))
        return run_node(script.replace("CASE", json.dumps(case)))

    def test_fresh_answer(self):
        o = self.both({"rows": ROWS, "feeds": {"problems": {"state": "ok"}}, "age": 4})
        self.assertEqual(o["tv"][:3], [4, 2, ""])
        self.assertEqual(o["wall"][:3], [4, 2, ""])
        self.assertEqual(o["tv"][3], o["wall"][3])                       # the same hosts, in the same words and order
        self.assertIn("Security mon", o["tv"][3])

    def test_backend_down_keeps_the_answer_and_marks_it(self):
        # 72 s into an outage the wall used to swap to its own Zabbix list (5 -> 2) with no mark until 120 s
        for age, note in ((19, ""), (31, "Last checked 31 s ago"), (72, "Last checked 72 s ago"), (130, "Last checked 2 min ago")):
            o = self.both({"rows": ROWS, "feeds": {"problems": {"state": "ok"}}, "age": age})
            self.assertEqual(o["tv"][:3], [4, 2, note], age)
            self.assertEqual(o["wall"][:3], [4, 2, note], age)
            self.assertNotIn("Zbx-only", o["wall"][3] + o["tv"][3])

    def test_zabbix_stale_reads_the_same(self):
        o = self.both({"rows": ROWS, "feeds": {"problems": {"state": "stale", "age_s": 300}}, "age": 4})
        self.assertEqual(o["tv"][:3], [4, 2, "Last checked 5 min ago"])
        self.assertEqual(o["wall"][:3], o["tv"][:3])

    def test_before_the_first_answer_both_wait(self):
        o = self.both({"rows": None, "feeds": None, "age": 999})
        self.assertEqual(o["tv"][:3], [0, 0, "Waiting for data"])
        self.assertEqual(o["wall"][:3], [0, 0, "Waiting for data"])
        self.assertEqual(o["tv"][3], [])
        self.assertEqual(o["wall"][3], [])


@unittest.skipUnless(NODE, "node not on PATH")
class StaleChipTicksInPlace(unittest.TestCase):
    def test_age_change_is_not_a_chip_swap(self):
        # the TV chip cross-faded every second while "Last checked N s ago" counted up
        script = """
          var NOTE = 'Last checked 31 s ago', swaps = 0, fnt = { textContent: '' };
          var el = { innerHTML: '', className: '', classList: { add: function (c) { if (c === 'swap') swaps++; }, contains: function () { return false; } },
                     querySelector: function () { return fnt; } };
          function $() { return el; }
          function probList() { return [{ host: 'Mail', text: 'smtp down', cls: 'crit' }]; }
          function probFeed() { return {}; }
          function feedNote() { return NOTE; }
          function esc(s) { return s; }
          var ALERT = { html: '', cls: '', t: 0 };
          function setTimeout() { return 0; } function clearTimeout() {}
          %s
          alertRefresh(); NOTE = 'Last checked 32 s ago'; alertRefresh(); NOTE = 'Last checked 33 s ago'; alertRefresh();
          var a = [swaps, fnt.textContent];
          probList = function () { return [{ host: 'Mail', text: 'smtp down', cls: 'crit' }, { host: 'UPS', text: 'on battery', cls: 'crit' }]; };
          alertRefresh();
          console.log(JSON.stringify(a.concat([swaps])));
        """ % js_fn("static/nexus.js", "alertRefresh")
        self.assertEqual(run_node(script), [0, "Last checked 33 s ago", 1])     # a real change still fades


@unittest.skipUnless(NODE, "node not on PATH")
class Names(unittest.TestCase):
    SHORTS = ["backup-runner", "zabbix-proxy", "security-mon", "dev-tools 84", "PBS", "Dashboard", "VM", "ha-test",
              "edge relay vps", "log-store", "Deco 3", "FreeRADIUS", "script-runner", "pve1", "10.0.0.5", "aa:bb:cc:dd:ee:ff"]

    def test_tv_names_guests_like_the_wall(self):
        script = """
          %s
          %s
          %s
          function cap1(s) { s = String(s || ''); return s.charAt(0).toUpperCase() + s.slice(1); }
          function clip(s, max) { s = String(s || ''); return s.length > max ? s.slice(0, max - 1) + '…' : s; }
          var SHORT_FIX = {}; %s %s %s
          var UNI = { recs: { 'g:1': { b: { short: 'PBS', label: 'proxmox-backup-server' } }, 'g:2': { b: { short: 'backup-runner', label: 'backup-runner' } },
                              'g:3': { b: { short: 'VM', label: 'VM', anon: true } } } };
          var out = { wall: SH.map(function (s) { return cleanName(s); }), tv: SH.map(function (s) { return cleanName_tv(s); }),
            guests: [guestName({ name: 'proxmox-backup-server', _uid: 'g:1' }), guestName({ name: 'backup-runner', _uid: 'g:2' }),
                     guestName({ name: 'VM 950', _uid: 'g:3' }), guestName({ name: 'homeassistant-stub' })],
            loose: ['idrac-7XK2M41', 'RokuStreamingStick', '10.0.0.7', 'fe80::1:2', 'udm-pro-se-Branch', 'deco-a1b2'].map(function (s) { return looseName(s, 16); }) };
          console.log(JSON.stringify(out));
        """ % (wall_names(), "var SH = %s;" % json.dumps(self.SHORTS),
               tv_names().replace("function isAddr", "function isAddr_tv").replace("isAddr(s)", "isAddr_tv(s)").replace("function cleanName", "function cleanName_tv").replace("function cap1", "function cap1_unused"),
               js_fn("static/nexus.js", "shortText").replace("isAddr(", "isAddr_tv("),
               js_fn("static/nexus.js", "looseName").replace("cleanName(", "cleanName_tv("),
               js_fn("static/nexus.js", "shortName").replace("cleanName(", "cleanName_tv(") + js_fn("static/nexus.js", "guestName"))
        o = run_node(script)
        self.assertEqual(o["tv"], o["wall"])                              # one set of words on both screens
        self.assertEqual(o["wall"][:4], ["Backup runner", "Zabbix proxy", "Security mon", "Dev tools 84"])
        self.assertEqual(o["wall"][-2:], ["", ""])                         # an address is never a name
        self.assertEqual(o["guests"], ["PBS", "Backup runner", "VM", "Homeassistant"])
        self.assertEqual(o["loose"][0], "iDRAC")                           # a serial-number tail is an id, not a name
        self.assertEqual(o["loose"][2:4], ["", ""])
        self.assertEqual(o["loose"][5], "Deco")
        for s in o["loose"]:
            self.assertLessEqual(len(s), 16)

    def test_wall_flow_labels_never_show_an_address(self):
        script = """
          %s
          console.log(JSON.stringify(['203.0.113.188', '203.0.113.1…', '2001:db8:3033::ac43', '2001:db8:…', '10.0.0.7 ×3',
                                      'aa:bb:cc:dd:ee:ff', 'Gatus', 'Cloudflare', 'Work laptop', '3 hosts', 'Gitea'].map(isAddrName)));
        """ % js_fn("static/netscene_flows.js", "isAddrName")
        self.assertEqual(run_node(script), [True] * 6 + [False] * 5)


@unittest.skipUnless(NODE, "node not on PATH")
class WarmUp(unittest.TestCase):
    def test_an_empty_first_answer_is_not_a_zero(self):
        script = """
          var S = {};
          %s
          var out = [];
          S = { lastAll: 1, warm: false }; out.push(haveGuests([]));        // Flask just restarted: /api/all with no nodes
          S = { lastAll: 1, warm: true }; out.push(haveGuests([]));         // the poller answered: a real 0
          S = {}; out.push(haveGuests([{ status: 'running' }]));
          console.log(JSON.stringify(out));
        """ % js_fn("static/nexus.js", "haveGuests")
        self.assertEqual(run_node(script), [False, True, True])

    def test_waiting_for_data_never_has_a_green_dot(self):
        script = """
          var CAP_ST = '', cls = [], sub = { textContent: 'Waiting for data' }, cap = { classList: { add: function (c) { cls.push(c); }, remove: function (c) { cls.splice(cls.indexOf(c), 1); } } };
          function $(id) { return id === 'capsub' ? sub : cap; }
          var D = { subject: { kind: 'fabric' } }, SC = { active: false }, TC = { on: false }, THREAT = { capHold: false };
          function aspOf() { return null; }
          %s
          capStatus(); var a = cls.join(','); sub.textContent = '7 switches · 1 access point · all up'; capStatus();
          console.log(JSON.stringify([a, cls.join(',')]));
        """ % js_fn("static/nexus.js", "capStatus")
        self.assertEqual(run_node(script), ["s-unknown", ""])

    def test_captions_wait_for_a_warm_registry(self):
        src = open(os.path.join(REPO, "static", "nexus.js"), encoding="utf-8").read()
        sub = js_fn("static/nexus.js", "subFor")
        self.assertIn("if (!nsw && !nap) return 'Waiting for data';", sub)
        self.assertIn("if (!S.topoWarm) return 'Waiting for data';", sub)
        self.assertIn("!c.n ? 'Waiting for data'", sub)
        self.assertIn("S.warm = !!(d.nodes && d.nodes.length)", src)


@unittest.skipUnless(NODE, "node not on PATH")
class Gaze(unittest.TestCase):
    """Leaving a close shot for a far look point: the old look-point Bezier front-loaded the turn; the direction-space
    gaze spreads it over the leg, keeps both ends exact and the mid-leg composition unchanged."""

    def run_leg(self, on, move="swoop", hub=False):
        script = """
          var THREE = require(%s);
          var clamp = function (v, a, b) { return v < a ? a : v > b ? b : v; }, lerp = function (a, b, t) { return a + (b - a) * t; };
          var TAU = Math.PI * 2, LEG_T = 2.6, _side = new THREE.Vector3(), _mv = new THREE.Vector3(), _mv2 = new THREE.Vector3();
          var camPos = new THREE.Vector3(), camLook = new THREE.Vector3();
          function overviewShot() { return { pos: new THREE.Vector3(0, 900, 1800), look: new THREE.Vector3(0, 0, 0) }; }
          var MOVES = { glide: 1, swoop: 1, dive: 1, reveal: 1, slingshot: 1, orbit: 1, dolly: 1 };
          %s %s %s %s %s
          %s
          GAZE.on = __ON__;
          var from = { pos: new THREE.Vector3(300, 80, 0), look: new THREE.Vector3(0, 0, 0) };            // 310 units from its subject
          var to = { pos: new THREE.Vector3(-400, 300, 1400), look: new THREE.Vector3(-900, 0, 600) };     // a far look point
          var hubShot = __HUB__ ? { pos: new THREE.Vector3(0, 900, 1800), look: new THREE.Vector3(0, 0, 0) } : null;
          var leg = mkLeg(); legSetup(leg, from, to, hubShot, 1, __MOVE__, 1);
          var N = 156, prev = null, rates = [], first = [], mid = null;      // 2.6 s at 60 fps
          for (var i = 0; i <= N; i++) {
            travelLerp(from, to, i / N, leg);
            var d = camLook.clone().sub(camPos).normalize();
            if (prev) { var r = Math.acos(Math.max(-1, Math.min(1, d.dot(prev)))) * 180 / Math.PI * 60; rates.push(r); if (i <= 24) first.push(r); }
            prev = d;
            if (i === 0) var start = camLook.distanceTo(from.look);
            if (i === N) var end = camLook.distanceTo(to.look);
          }
          var s = rates.slice().sort(function (a, b) { return a - b; }), tot = rates.reduce(function (a, b) { return a + b; }, 0) / 60;
          console.log(JSON.stringify({ peak: Math.max.apply(null, rates), first: Math.max.apply(null, first), turn: tot, start: start, end: end,
                                       rate0: rates[0], rateN: rates[rates.length - 1] }));
        """ % (json.dumps(os.path.join(REPO, "static", "vendor", "three.min.js")),
               js_fn("static/nexus.js", "mkLeg"), js_fn("static/nexus.js", "legSetup"), js_fn("static/nexus.js", "moveRamp"),
               js_fn("static/nexus.js", "legGeom"), js_fn("static/nexus.js", "gazeTurn"),
               js_fn("static/nexus.js", "travelLerp") + re_line("static/nexus.js", r"var _gz0 = [^;]*;") + re_line("static/nexus.js", r"var GAZE = [^;]*;"))
        return run_node(script.replace("__ON__", "true" if on else "false").replace("__MOVE__", json.dumps(move)).replace("__HUB__", "true" if hub else "false"))

    def test_close_shot_leg_turns_evenly(self):
        for move, hub in (("swoop", False), ("glide", False), ("dolly", True), ("dive", True)):
            old, new = self.run_leg(False, move, hub), self.run_leg(True, move, hub)
            self.assertLess(new["start"], 1e-6, move)
            self.assertLess(new["end"], 1e-3, move)                          # lands exactly on the shot
            self.assertLess(new["rate0"], 5, move)                           # and leaves / lands with no angular velocity
            self.assertLess(new["rateN"], 5, move)
            self.assertLess(new["first"], max(old["first"], 60), move)      # the re-aim out of the close shot is gone
            self.assertLess(new["peak"], 140, (move, new, old))


if __name__ == "__main__":
    unittest.main()
