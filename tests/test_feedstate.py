#!/usr/bin/env python3
"""'No answer' must never read as 'healthy'.

A page loaded while the backend was down, or a problem feed that never answered, showed "All systems normal" and
0 outages on both pages. These tests pin the three places that decide it: tour.problem_feed (the server's word on the
problem list), app.py's failed Zabbix poll (keeps the last good answer instead of wiping it) and the two pages' own
state functions (static/nexus.js probFeed, static/hero.js feedState), run through `node` when it is on PATH.

    python3 tests/test_feedstate.py -v
"""
import ast
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
import tour as T  # noqa: E402

NOW = 1_791_600_000.0
NODE = shutil.which("node")
AH = {"mail": {"sev": 4, "n": 1, "unack": 1, "names": ["SMTP service is down"],
               "top": [{"name": "SMTP service is down", "sev": 4}]}}


def lift(path, names):
    """Compile just the named top-level functions of a source file (app.py cannot be imported without Flask)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), path, "exec"), ns)
    return ns


def js_fn(path, name):
    """The source text of one `function name(...) {...}` of a browser script (brace matched)."""
    with open(os.path.join(REPO, path), encoding="utf-8") as f:
        src = f.read()
    i = src.index("function %s(" % name)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("unbalanced " + name)


def re_line(path, pattern):
    """The one statement of a browser script that matches `pattern`."""
    with open(os.path.join(REPO, path), encoding="utf-8") as f:
        m = re.findall(pattern, f.read())
    assert len(m) == 1, (path, pattern, len(m))
    return m[0]


def tv_names():
    """nexus.js's name helpers (cleanName and what it needs) for scripts that run probList."""
    return "\n".join([re_line("static/nexus.js", r"var RAW_NAME = [^\n]*\n[^\n]*\n[^\n]*;"), js_fn("static/nexus.js", "isAddr"),
                      js_fn("static/nexus.js", "cleanName"), js_fn("static/nexus.js", "cap1")])


def wall_names():
    """netscene.js's cleanName and its tables (the wall's scene-label words)."""
    return "\n".join([re_line("static/netscene.js", r"var RAW_RE = [^;]*;"), re_line("static/netscene.js", r"var ACRO = \{[^}]*\};"),
                      re_line("static/netscene.js", r"var IP_RE = [^\n]*;"), js_fn("static/netscene.js", "cleanName")])


def run_node(script):
    p = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(p.stderr)
    return json.loads(p.stdout)


class ServerFeed(unittest.TestCase):
    def setUp(self):
        # a cluster another suite registered would add its own rows: this class is about the Zabbix feed
        p = mock.patch.object(T, "_k8s_parts", return_value=([], []))
        p.start()
        self.addCleanup(p.stop)

    def test_never_answered_is_none(self):
        for z in (None, {}, {"error": "auth"}, {"error": "timeout"}, "x"):
            self.assertEqual(T.problem_feed({"zabbix": z}, NOW), {"state": "none"}, z)
        self.assertEqual(T.problem_feed({}, NOW), {"state": "none"})

    def test_fresh_answer_is_ok(self):
        self.assertEqual(T.problem_feed({"zabbix": {"alert_hosts": {}, "ts": NOW - 20}}, NOW), {"state": "ok"})
        self.assertEqual(T.problem_feed({"zabbix": {"alert_hosts": {}}}, NOW), {"state": "ok"})   # older poller: no ts

    def test_failed_or_quiet_is_stale_with_its_age(self):
        self.assertEqual(T.problem_feed({"zabbix": {"alert_hosts": AH, "ts": NOW - 400, "error": "timeout"}}, NOW),
                         {"state": "stale", "age_s": 400})
        self.assertEqual(T.problem_feed({"zabbix": {"alert_hosts": AH, "ts": NOW - 20, "error": "auth"}}, NOW),
                         {"state": "stale", "age_s": 20})
        self.assertEqual(T.problem_feed({"zabbix": {"alert_hosts": AH, "ts": NOW - 121}}, NOW),
                         {"state": "stale", "age_s": 121})          # the poller thread itself stopped
        self.assertEqual(T.problem_feed({"zabbix": {"alert_hosts": AH, "error": "auth"}}, NOW), {"state": "stale"})

    def test_tour_carries_the_state_and_keeps_the_last_known_rows(self):
        res = T.build({}, None, None, now=NOW)
        self.assertEqual(res["problems"], [])
        self.assertEqual(res["feeds"], {"problems": {"state": "none"}})      # empty AND not trusted
        res = T.build({"zabbix": {"alert_hosts": AH, "ts": NOW - 5}}, None, None, now=NOW)
        self.assertEqual(res["feeds"]["problems"], {"state": "ok"})
        res = T.build({"zabbix": {"alert_hosts": AH, "ts": NOW - 900, "error": "timeout"}}, None, None, now=NOW)
        self.assertEqual(res["feeds"]["problems"], {"state": "stale", "age_s": 900})
        self.assertEqual([p["host"] for p in res["problems"]], ["Mail"])     # last known, marked stale
        mon = [a for a in res["aspects"] if a["key"] == "asp:monitoring"][0]
        self.assertEqual(mon["line"], "Zabbix feed unavailable")             # no "0 problems" from a dead feed


class ZabbixPollFailure(unittest.TestCase):
    def setUp(self):
        self.f = lift(os.path.join(REPO, "app.py"), ("_zbx_failed",))["_zbx_failed"]

    def test_keeps_the_last_good_answer_marked(self):
        prev = {"hosts": 60, "problems": 1, "sev": {4: 1}, "alert_hosts": copy.deepcopy(AH), "ts": NOW - 30}
        out = self.f(prev, "timeout")
        self.assertEqual(out["alert_hosts"], AH)
        self.assertEqual(out["ts"], NOW - 30)                # the age keeps counting from the last good answer
        self.assertEqual(out["error"], "timeout")
        self.assertNotIn("error", prev)                      # a new dict: readers never see a half-written one
        self.assertEqual(self.f(out, "auth")["ts"], NOW - 30)

    def test_nothing_to_keep_is_the_bare_error(self):
        for prev in (None, {}, {"error": "auth"}):
            self.assertEqual(self.f(prev, "auth"), {"error": "auth"})
        self.assertEqual(T.problem_feed({"zabbix": self.f({}, "auth")}, NOW), {"state": "none"})


@unittest.skipUnless(NODE, "node not on PATH")
class PageOrder(unittest.TestCase):
    """Both pages re-sort the server's list; a `lead` row (the UPS on battery) must stay first in its colour."""
    ROWS = [{"host": "UPS", "text": "on battery, 25 min left", "sev": 4, "lab": False, "n": 1, "lead": True},
            {"host": "security-mon", "text": "critical finding", "sev": 5, "lab": False, "n": 3},
            {"host": "FreeRADIUS", "text": "port not responding", "sev": 4, "lab": False, "n": 2},
            {"host": "Mail", "text": "low disk space", "sev": 3, "lab": False, "n": 4}]

    def test_tv(self):
        script = """
          var TOUR = { ok: true, problems: %s, pAt: 1 }, S = {}, THREAT = {}, PROB = {};
          var document = { body: { classList: { contains: function () { return false; } } } };
          %s
          %s
          %s
          console.log(JSON.stringify(probList().map(function (p) { return [p.host, p.cls]; })));
        """ % (json.dumps(self.ROWS), tv_names(), js_fn("static/nexus.js", "probSev"), js_fn("static/nexus.js", "probList"))
        # the host in the scene label's words on both pages ("Security mon", netscene.js cleanName)
        self.assertEqual(run_node(script), [["UPS", "crit"], ["Security mon", "crit"], ["FreeRADIUS", "crit"],
                                            ["Mail", "warn"]])

    def test_wall(self):
        script = """
          %s
          %s
          var window = { NETSCENE: { tourData: { problems: %s, feeds: { problems: { state: 'ok' } } }, tourAt: Date.now(), tourLastAt: Date.now(), cleanName: cleanName } };
          var NETSCENE = window.NETSCENE, FEED_OLD_S = 120, TOUR_STALE_S = 25;
          %s
          %s
          %s
          %s
          %s
          var P = problems();
          console.log(JSON.stringify([P.rows.map(function (r) { return [r.host, r.sev]; }), P.crit, P.warn]));
        """ % (wall_names(), "",
               json.dumps(self.ROWS), js_fn("static/hero.js", "sevCls"), js_fn("static/hero.js", "ago"),
               js_fn("static/hero.js", "feedState"), js_fn("static/hero.js", "feedNote"), js_fn("static/hero.js", "problems"))
        self.assertEqual(run_node(script), [[["UPS", "crit"], ["Security mon", "crit"], ["FreeRADIUS", "crit"],
                                             ["Mail", "warn"]], 3, 1])


@unittest.skipUnless(NODE, "node not on PATH")
class PageOutages(unittest.TestCase):
    """One outage count and one set of words on both pages: no "2 down" on the wall beside "Outages 3" on the TV, no
    "Critical" beside "Severe", no green dot beside "Power \u00b7 On battery"."""
    UNI = {"bodies": [
        {"id": "ip:1", "label": "TP-Link Deco Node 3", "short": "Deco 3", "class": "network_device", "status": "down"},
        {"id": "ip:2", "label": "Deco", "short": "Deco", "class": "network_device", "status": "down",
         "down_why": "offline"},
        {"id": "mac:1", "label": "Bench switch 24", "short": "Bench switch", "class": "switch", "status": "down", "lab": True},
        {"id": "mac:2", "label": "mail", "short": "Mail", "class": "server", "status": "up"}]}

    def rows(self):
        D = {"zabbix": {"alert_hosts": dict(AH, **{"pbs": {"sev": 3, "n": 1, "names": ["Low disk space"]}})}}
        return T.build_problems(D, T.Uni(self.UNI))

    def test_server_tv_wall_and_footer_count_the_same_outages(self):
        rows = self.rows()
        want = sorted(p["host"] for p in rows if p["sev"] >= 4 and not p["lab"])
        self.assertEqual(want, ["Deco", "Deco 3", "Mail"])
        tv = """
          var TOUR = { ok: true, problems: %s, pAt: 1 }, S = {}, THREAT = {}, PROB = {};
          var document = { body: { classList: { contains: function () { return false; } } } };
          %s
          %s
          %s
          %s
          probList(); console.log(JSON.stringify(critHosts().sort()));
        """ % (json.dumps(rows), tv_names(), js_fn("static/nexus.js", "probSev"), js_fn("static/nexus.js", "probList"),
               js_fn("static/nexus.js", "critHosts"))
        self.assertEqual(run_node(tv), want)
        wall = """
          var window = { NETSCENE: { tourData: { problems: %s, feeds: { problems: { state: FSTATE } } }, tourAt: Date.now(), tourLastAt: Date.now() } };
          var NETSCENE = window.NETSCENE, FEED_OLD_S = 120, TOUR_STALE_S = 25;
          %s
          %s
          %s
          %s
          %s
          window.NB_PROBLEMS = problems;
          function plural(n, w) { return n + ' ' + w + (n === 1 ? '' : 's'); }
          %s
          var NS = { U: { active: true, bodies: %s, systems: [] } };
          console.log(JSON.stringify([problems().crit, factsFor({ key: 'over_0' }, NS).join(' | '),
                                      factsFor({ key: 'over_0' }, { U: { active: true, bodies: [], systems: [] } }).join(' | ')]));
        """ % (json.dumps(rows), js_fn("static/hero.js", "sevCls"), js_fn("static/hero.js", "ago"),
               js_fn("static/hero.js", "feedState"), js_fn("static/hero.js", "feedNote"),
               js_fn("static/hero.js", "problems"), js_fn("static/cinema.js", "factsFor"), json.dumps(self.UNI["bodies"]))
        crit, foot, _ = run_node(wall.replace("FSTATE", "'ok'"))
        self.assertEqual(crit, 3)
        self.assertIn('<b class="bad">3 outages</b>', foot)
        self.assertNotIn("down<", foot)
        self.assertIn("1 not seen", foot)                       # the lab switch: counted, never red
        # a list that has not answered: the map's own count, and no "all up" from an empty one
        crit, foot, empty = run_node(wall.replace("FSTATE", "'none'"))
        self.assertIn('<b class="bad">2 down</b>', foot)
        self.assertNotIn("all up", empty)
        self.assertNotIn("no outages", empty)

    def test_threat_words_and_colour_are_the_servers(self):
        words = [T.THREAT[i][0] for i in range(4)]
        script = """
          var ASP = null, window = { NETSCENE: { aspectOf: function () { return ASP; } } }, NETSCENE = window.NETSCENE;
          function aspOf() { return ASP; }
          %s
          %s
          %s
          function both(l) { return [THREAT_WORD[l], threatCls(l), threat(l).word, threat(l).cls]; }
          var out = { none: [0, 1, 2, 3].map(both) };
          ASP = { facts: [{ k: 'Threat', v: 'Severe', s: 'warn' }] }; out.backlog = both(3);
          ASP = { facts: [{ k: 'Threat', v: 'Severe', s: 'crit' }] }; out.fresh = both(3);
          console.log(JSON.stringify(out));
        """ % (re_line("static/nexus.js", r"var THREAT_WORD = \[[^\]]*\];"), js_fn("static/nexus.js", "threatCls"),
               js_fn("static/hero.js", "threat"))
        out = run_node(script)
        self.assertEqual([r[0] for r in out["none"]], words)
        self.assertEqual([r[2] for r in out["none"]], words)
        self.assertEqual([(r[1], r[3]) for r in out["none"]], [("ok", ""), ("warn", "warn"), ("warn", "warn"), ("warn", "warn")])
        self.assertEqual(out["backlog"][1::2], ["warn", "warn"])     # an unacked backlog alone is amber on both
        self.assertEqual(out["fresh"][1::2], ["crit", "bad"])        # a new critical finding today is red on both

    def test_tv_lab_gear_is_never_offline_and_the_caption_dot_follows_the_stop(self):
        script = """
          %s
          var CAP_ST = '', cls = [], el = { textContent: '', classList: { add: function (c) { cls.push(c); }, remove: function (c) { cls.splice(cls.indexOf(c), 1); } } };
          function $() { return el; }
          var D = { subject: { kind: 'asp', id: 'asp:power' } }, SC = { active: false }, TC = { on: false }, THREAT = { capHold: false }, ASP = { status: 'crit' };
          function aspOf() { return ASP; }
          %s
          var out = [bodyOffline({ status: 'down' }), bodyOffline({ status: 'down', lab: true }), bodyOffline({ status: 'down', down_why: 'stopped' })];
          ['crit', 'warn', 'ok', 'unknown'].forEach(function (s) { ASP.status = s; capStatus(); out.push(cls.join(',')); });
          ASP.status = 'crit'; D.subject = { kind: 'sys', id: 'sys:core' }; capStatus(); out.push(cls.join(','));
          el.textContent = '7 switches · 1 access point · 2 down'; capStatus(); out.push(cls.join(','));   // a map stop's own line
          el.textContent = '7 switches · 1 access point · all up'; capStatus(); out.push(cls.join(','));
          console.log(JSON.stringify(out));
        """ % (js_fn("static/nexus.js", "bodyOffline"), js_fn("static/nexus.js", "capStatus"))
        self.assertEqual(run_node(script), [True, False, False, "s-crit", "s-warn", "", "s-unknown", "", "s-crit", ""])


@unittest.skipUnless(NODE, "node not on PATH")
class PageFeed(unittest.TestCase):
    """The two pages decide "ok / wait / none / stale" the same way, and only "ok" may read as healthy."""

    def test_tv(self):
        script = """
          var NOWMS = 1e12, S = {}, TOUR = {};
          Date.now = function () { return NOWMS; };
          %s
          %s
          %s
          %s
          function go(tour, s) { TOUR = tour; S = s; var f = probFeed(); return [f.state, feedNote(f)]; }
          var out = {
            boot: go({ ok: false, problems: null, pAt: 0 }, {}),
            tour_ok: go({ ok: true, problems: [], feeds: { problems: { state: 'ok' } }, pAt: NOWMS - 9000 }, {}),
            tour_old_server: go({ ok: true, problems: [], feeds: null, pAt: NOWMS - 9000 }, {}),
            tour_none: go({ ok: true, problems: [], feeds: { problems: { state: 'none' } }, pAt: NOWMS - 9000 }, {}),
            tour_stale: go({ ok: true, problems: [], feeds: { problems: { state: 'stale', age_s: 600 } }, pAt: NOWMS - 9000 }, {}),
            tour_one_miss: go({ ok: true, problems: [], feeds: { problems: { state: 'ok' } }, pAt: NOWMS - 19000 }, {}),
            tour_quiet: go({ ok: false, problems: [], feeds: { problems: { state: 'ok' } }, pAt: NOWMS - 31000 }, {}),
            tour_gone_quiet: go({ ok: false, problems: [], feeds: { problems: { state: 'ok' } }, pAt: NOWMS - 121000 }, {}),
            no_tour_yet: go({ ok: false, problems: null, pAt: 0 }, { lastAll: NOWMS - 5000, zbx: { alert_hosts: {} } }),
            all_ok: go({ ok: false, problems: null, pAt: 0, gone: true }, { lastAll: NOWMS - 5000, zbx: { alert_hosts: {} } }),
            all_no_zbx: go({ ok: false, problems: null, pAt: 0, gone: true }, { lastAll: NOWMS - 5000, zbx: { error: 'auth' } }),
            all_zbx_err: go({ ok: false, problems: null, pAt: 0, gone: true }, { lastAll: NOWMS - 5000, zbx: { alert_hosts: {}, error: 'timeout' } }),
            all_quiet: go({ ok: false, problems: null, pAt: 0, gone: true }, { lastAll: NOWMS - 7200000, zbx: { alert_hosts: {} } })
          };
          console.log(JSON.stringify(out));
        """ % ("var FEED_OLD_S = 120, TOUR_STALE_S = 25;", js_fn("static/nexus.js", "probFeed"), js_fn("static/nexus.js", "agoShort"),
               js_fn("static/nexus.js", "feedNote"))
        o = run_node(script)
        self.assertEqual(o["boot"], ["wait", "Waiting for data"])
        self.assertEqual(o["tour_ok"], ["ok", ""])
        self.assertEqual(o["tour_old_server"], ["ok", ""])
        self.assertEqual(o["tour_none"], ["none", "Problem feed unavailable"])
        self.assertEqual(o["tour_stale"], ["stale", "Last checked 10 min ago"])
        self.assertEqual(o["tour_one_miss"], ["ok", ""])                         # one missed 10 s beat is not news
        self.assertEqual(o["tour_quiet"], ["stale", "Last checked 31 s ago"])    # marked at 25 s, not 120 s
        self.assertEqual(o["tour_gone_quiet"], ["stale", "Last checked 2 min ago"])
        self.assertEqual(o["no_tour_yet"], ["wait", "Waiting for data"])         # no list of our own before /api/tour answers
        self.assertEqual(o["all_ok"], ["ok", ""])
        self.assertEqual(o["all_no_zbx"], ["none", "Problem feed unavailable"])
        self.assertEqual(o["all_zbx_err"], ["stale", "Problem feed not answering"])
        self.assertEqual(o["all_quiet"], ["stale", "Last checked 2 h ago"])

    def test_wall(self):
        script = """
          var NOWMS = 1e12, window = {}, NETSCENE = {};
          Date.now = function () { return NOWMS; };
          var FEED_OLD_S = 120, TOUR_STALE_S = 25;
          %s
          %s
          %s
          function go(td, tourAt, all, allAt, gone) {
            NETSCENE = { tourData: td, tourLastAt: tourAt, tourGone: !!gone }; window.NETSCENE = NETSCENE; window.NB_ALL = all; window.NB_ALL_AT = allAt;
            var tp = td && Array.isArray(td.problems) ? td.problems : null, f = feedState(td, tp);
            return [f.state, f.state === 'ok' ? '' : feedNote(f)];
          }
          var out = {
            boot: go(null, 0, undefined, 0),
            tour_ok: go({ problems: [], feeds: { problems: { state: 'ok' } } }, NOWMS - 9000, undefined, 0),
            tour_old_server: go({ problems: [] }, NOWMS - 9000, undefined, 0),
            tour_none: go({ problems: [], feeds: { problems: { state: 'none' } } }, NOWMS - 9000, undefined, 0),
            tour_stale: go({ problems: [], feeds: { problems: { state: 'stale', age_s: 600 } } }, NOWMS - 9000, undefined, 0),
            tour_one_miss: go({ problems: [], feeds: { problems: { state: 'ok' } } }, NOWMS - 19000, undefined, 0),
            tour_quiet: go({ problems: [], feeds: { problems: { state: 'ok' } } }, NOWMS - 31000, undefined, 0),
            tour_gone_quiet: go({ problems: [], feeds: { problems: { state: 'ok' } } }, NOWMS - 300000, undefined, 0),
            no_tour_yet: go(null, 0, { zabbix: { alert_hosts: {} } }, NOWMS - 5000),
            all_ok: go(null, 0, { zabbix: { alert_hosts: {} } }, NOWMS - 5000, true),
            all_no_zbx: go(null, 0, { zabbix: { error: 'auth' } }, NOWMS - 5000, true),
            all_zbx_err: go(null, 0, { zabbix: { alert_hosts: {}, error: 'timeout' } }, NOWMS - 5000, true),
            all_quiet: go(null, 0, { zabbix: { alert_hosts: {} } }, NOWMS - 7200000, true)
          };
          console.log(JSON.stringify(out));
        """ % (js_fn("static/hero.js", "ago"), js_fn("static/hero.js", "feedState"), js_fn("static/hero.js", "feedNote"))
        o = run_node(script)
        self.assertEqual(o["boot"], ["wait", "Waiting for data"])
        self.assertEqual(o["tour_ok"], ["ok", ""])
        self.assertEqual(o["tour_old_server"], ["ok", ""])
        self.assertEqual(o["tour_none"], ["none", "Problem feed unavailable"])
        self.assertEqual(o["tour_stale"], ["stale", "Last checked 10 min ago"])
        self.assertEqual(o["tour_one_miss"], ["ok", ""])
        self.assertEqual(o["tour_quiet"], ["stale", "Last checked 31 s ago"])
        self.assertEqual(o["tour_gone_quiet"], ["stale", "Last checked 5 min ago"])
        self.assertEqual(o["no_tour_yet"], ["wait", "Waiting for data"])
        self.assertEqual(o["all_ok"], ["ok", ""])
        self.assertEqual(o["all_no_zbx"], ["none", "Problem feed unavailable"])
        self.assertEqual(o["all_zbx_err"], ["stale", "Problem feed not answering"])
        self.assertEqual(o["all_quiet"], ["stale", "Last checked 2 h ago"])

    def test_healthy_words_only_behind_a_trusted_feed(self):
        """Every "All systems normal" in the page scripts sits behind the feed note (grep-level guard)."""
        for path in ("static/nexus.js", "static/hero.js", "static/hero_viz.js"):
            with open(os.path.join(REPO, path), encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if "All systems normal" in line and not line.lstrip().startswith(("//", "/*", "*")) \
                            and "Healthy = " not in line and "quiet when" not in line.lower():
                        self.assertRegex(line, r"\bnote\b", "%s:%d" % (path, n))


if __name__ == "__main__":
    unittest.main()
