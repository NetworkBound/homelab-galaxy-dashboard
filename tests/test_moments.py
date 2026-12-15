#!/usr/bin/env python3
"""moments.py: limits, storm, coalescing, replay, presence routing at the engine,
every detector, and the text rules. stdlib unittest only; the engine runs on an injected clock.

    python3 tests/test_moments.py -v
"""
import copy
import json
import os
import re
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import moments as M  # noqa: E402
import tour as T  # noqa: E402

IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
MAC = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I)
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", re.I)
T0 = 1796200000.0

UNI = {
    "systems": [{"id": "sys:pve2", "short": "PVE2"}, {"id": "sys:pve1", "short": "PVE1"}, {"id": "sys:core", "short": "CORE"},
                {"id": "sys:home", "short": "HOME"}],
    "bodies": [
        {"id": "pve:pve2", "label": "pve2", "short": "PVE2", "class": "pve_host",
         "system": "sys:pve2", "status": "up", "first_seen": 1.7e9},
        {"id": "pve:pve1", "label": "pve1", "short": "PVE1", "class": "pve_host", "system": "sys:pve1", "status": "up",
         "first_seen": 1.7e9},
        {"id": "vm:pve2:101", "label": "zabbix", "short": "Zabbix", "class": "guest_vm",
         "system": "sys:pve2", "status": "up", "first_seen": 1.7e9, "m": {"vmid": 101}},
        {"id": "vm:pve2:102", "label": "cloudflared", "short": "Cloudflared", "class": "guest_lxc",
         "system": "sys:pve2", "status": "up", "first_seen": 1.7e9, "m": {"vmid": 102}},
        {"id": "mac:aa:bb:cc:dd:ee:01", "label": "Samsung TV", "short": "Samsung TV", "class": "tv_av",
         "system": "sys:home", "status": "down", "first_seen": 1.7e9},
        {"id": "name:internet", "label": "Internet", "short": "Internet", "class": "edge", "system": "sys:core",
         "status": "up", "first_seen": 1.7e9},
    ],
}


def uni(extra=None, traffic=None):
    u = copy.deepcopy(UNI)
    u["bodies"] += extra or []
    if traffic is not None:
        u["traffic"] = traffic
    return T.Uni(u)


class Clock:
    def __init__(self):
        self.pres = {"effective": True}

    def presence(self):
        return dict(self.pres)


def engine():
    c = Clock()
    return M.Engine(presence=c.presence), c


def cand(kind, key=None, **kw):
    c = {"kind": kind, "target": {"sys": "sys:pve2"}, "a": {}, "key": key or kind}
    c.update(kw)
    return c


def all_text(m):
    return " ".join(str(m.get(k) or "") for k in ("text", "short")) + json.dumps(m.get("target"))


def run(E, start, end, offers=None, dt=0.25):
    """Advance the engine from start to end; offers(t) -> list of candidates offered at t. Returns emitted."""
    out, t = [], start
    while t < end:
        for c in (offers(t) if offers else []):
            E.offer(c, t)
        out += E.step(t)
        t += dt
    return out


# ------------------------------------------------------------------ limits ----
class Limits(unittest.TestCase):
    def test_tier1_spacing_and_coalescing(self):
        E, _ = engine()
        em = run(E, T0, T0 + 120, lambda t: [cand("alert", key="h%d" % int(t))] if int(t * 4) % 40 == 0 else [])
        t1 = [m["emit"] for m in em if m["tier"] == 1]
        self.assertTrue(all(b - a >= M.T1_GAP - 1e-6 for a, b in zip(t1, t1[1:])), t1)

    def test_three_bans_in_60s_are_one_moment(self):
        E, _ = engine()
        E.last_t1 = T0 - 5                       # a tier 1 just played: the bans wait and coalesce
        for i, t in enumerate((0, 20, 40)):
            E.offer(cand("ban", key="edge", a={"ips": 1, "ccs": ["NL"]}), T0 + t)
        em = run(E, T0, T0 + 100)
        bans = [m for m in em if m["kind"] == "ban"]
        self.assertEqual(len(bans), 1)
        self.assertEqual(bans[0]["count"], 3)
        self.assertEqual(bans[0]["text"], "New ban: 3 IPs from the Netherlands")
        # and follow-ups within 60 s of an emitted ban are absorbed, not a second moment
        E2, _ = engine()
        em2 = run(E2, T0, T0 + 100, lambda t: [cand("ban", key="edge", a={"ips": 1, "ccs": ["US"]})] if t in (T0, T0 + 30, T0 + 50) else [])
        self.assertEqual(len([m for m in em2 if m["kind"] == "ban"]), 1)

    def test_tier2_gap_and_separation(self):
        E, _ = engine()
        em = run(E, T0, T0 + 600, lambda t: ([cand("visitor", key="v%d" % int(t), a={"ccs": ["FI"], "n": 1})] if int(t * 4) % 12 == 0 else [])
                 + ([cand("alert", key="a%d" % int(t))] if int(t * 4) % 100 == 0 else []))
        t1 = [m["emit"] for m in em if m["tier"] == 1]
        t2 = [m["emit"] for m in em if m["tier"] == 2]
        self.assertTrue(t2)
        self.assertTrue(all(b - a >= M.T2_GAP - 1e-6 for a, b in zip(t2, t2[1:])))
        for x in t2:
            self.assertTrue(all(abs(x - y) >= M.T12_SEP - 1e-6 for y in t1), (x, t1))

    def test_tier3_per_system(self):
        E, _ = engine()
        em = run(E, T0, T0 + 20, lambda t: [cand("ping", target={"sys": "sys:pve2"}),
                                            cand("ping", target={"sys": "sys:pve1"})], dt=0.25)
        for sysid in ("sys:pve2", "sys:pve1"):
            ts = [m["emit"] for m in em if m["target"]["sys"] == sysid]
            self.assertTrue(all(b - a >= M.T3_GAP - 1e-6 for a, b in zip(ts, ts[1:])))
            self.assertGreaterEqual(len(ts), 9)
        self.assertTrue(all("text" not in m for m in em))      # tier 3: no story

    def test_hard_cap(self):
        E, _ = engine()
        # never > 6 tier-1 candidates in 5 min (no storm), mixed with tier 2: still <= 6 emitted per 5 min
        em = run(E, T0, T0 + 1800, lambda t: ([cand("alert", key="a%d" % int(t))] if int(t * 4) % 220 == 0 else [])
                 + ([cand("visitor", key="v%d" % int(t))] if int(t * 4) % 84 == 0 else []))
        ts = [m["emit"] for m in em if m["tier"] < 3]
        self.assertTrue(ts)
        for i, x in enumerate(ts):
            self.assertLessEqual(sum(1 for y in ts if x - M.CAP_WIN < y <= x), M.CAP_N)


class Flood(unittest.TestCase):
    """10 synthetic tier-1 per second for 10 min never exceeds the caps."""

    @staticmethod
    def flood(E, mix=False):
        kinds = ("alert", "warn", "ban", "backup", "device", "recover")

        def offers(t):
            out = []
            if abs(t - round(t)) < 1e-9:
                for i in range(10):
                    k = kinds[(int(t) * 10 + i) % len(kinds)]
                    out.append(cand(k, key="%s-%d-%d" % (k, int(t), i)))
                if mix:
                    out += [cand("visitor", key="v%d" % int(t)), cand("ping", target={"sys": "sys:pve2"})]
            return out
        return run(E, T0, T0 + 600, offers)

    def check(self, em):
        t12 = [m for m in em if m["tier"] < 3]
        t1 = [m["emit"] for m in em if m["tier"] == 1]
        for x in [m["emit"] for m in t12]:
            self.assertLessEqual(sum(1 for y in t12 if x - M.CAP_WIN < y["emit"] <= x), M.CAP_N)
        self.assertTrue(all(b - a >= M.T1_GAP - 1e-6 for a, b in zip(t1, t1[1:])))
        storms = [m for m in em if m["kind"] == "storm"]
        self.assertEqual(len(storms), 1, [m["kind"] for m in em])
        self.assertRegex(storms[0]["text"], r"^\d+ new (problems|bans|events) in 5 min$")
        for m in t12:
            self.assertTrue(M.text_ok(m["text"]), m)
        return t12

    def test_flood_tier1(self):
        E, _ = engine()
        t12 = self.check(self.flood(E))
        self.assertLessEqual(len(t12), 2)                     # the storm swallows the rest
        self.assertGreater(E.stats["absorbed_storm"], 5900)

    def test_flood_mixed(self):
        E, _ = engine()
        em = self.flood(E, mix=True)
        self.check(em)
        t1 = [m["emit"] for m in em if m["tier"] == 1]
        for x in [m["emit"] for m in em if m["tier"] == 2]:
            self.assertTrue(all(abs(x - y) >= M.T12_SEP - 1e-6 for y in t1))

    def test_storm_ends_and_tour_resumes(self):
        E, _ = engine()
        em = run(E, T0, T0 + 1500, lambda t: [cand("alert", key="s%d-%d" % (int(t), i)) for i in range(10)]
                 if T0 <= t < T0 + 30 and abs(t - round(t)) < 1e-9 else
                 ([cand("alert", key="late")] if abs(t - (T0 + 1200)) < 1e-9 else []))
        self.assertEqual([m["kind"] for m in em if m["tier"] == 1].count("storm"), 1)
        self.assertTrue(any(m["kind"] == "alert" and m["emit"] >= T0 + 1200 for m in em))


# ---------------------------------------------------------------- presence ----
class Presence(unittest.TestCase):
    def collect(self, E, bed, stop):
        out = []

        def go():
            for fr in E.sse(bed=bed, keepalive=0.05, stop=stop.is_set):
                if fr.startswith("data: "):
                    out.append(json.loads(fr[6:]))
        th = threading.Thread(target=go, daemon=True)
        th.start()
        return out, th

    def test_engine_absent_emits_nothing_to_the_room(self):
        """Presence false, 100 injected tier-1/2 moments -> 0 SSE events to the room
        subscribers, the replay buffer grew; the second-room stream (?bed=1) still gets them."""
        E, c = engine()
        c.pres = {"effective": False}
        stop = threading.Event()
        room, th1 = self.collect(E, False, stop)
        bed, th2 = self.collect(E, True, stop)
        time.sleep(0.1)
        kinds = ("alert", "warn", "ban", "backup", "visitor", "spike", "device")
        now = time.time()
        for i in range(100):
            k = kinds[i % len(kinds)]
            E.offer(cand(k, key="%s-%d" % (k, i), target={"sys": "sys:pve1" if i % 2 else "sys:pve2"}), now + i * 30)
            E.step(now + i * 30)
            E.step(now + i * 30 + 15)
        time.sleep(0.3)
        stop.set()
        th1.join(1)
        th2.join(1)
        self.assertEqual(room, [])
        self.assertEqual(E.stats["sse_sent"], 0)
        self.assertEqual(E.stats["emitted_present"], 0)
        self.assertGreater(len(bed), 0)
        snap = E.snapshot(now + 100 * 30)
        self.assertGreater(len(snap["replay"]), 0)
        self.assertLessEqual(len(snap["replay"]), M.REPLAY_MAX)
        self.assertTrue(all(r["replay"] for r in snap["replay"]))
        self.assertEqual(snap["recent"], [])

    def test_present_room_gets_them(self):
        E, c = engine()
        stop = threading.Event()
        room, th = self.collect(E, False, stop)
        time.sleep(0.1)
        now = time.time()
        E.offer(cand("alert", key="x"), now)
        E.step(now)
        time.sleep(0.2)
        stop.set()
        th.join(1)
        self.assertEqual([m["kind"] for m in room], ["alert"])
        self.assertEqual(E.snapshot(now)["recent"][0]["kind"], "alert")

    def test_replay_span_dedupe_and_order(self):
        E, c = engine()
        E.step(T0)
        c.pres = {"effective": False}
        E.step(T0 + 1)
        self.assertEqual(E.snapshot(T0 + 1)["empty_since"], T0 + 1)
        t = T0 + 10
        for i in range(40):                     # bans from 3 countries + alerts on several hosts + visitors
            E.offer(cand("ban", key="edge", a={"ips": 1, "ccs": [("NL", "US", "FI")[i % 3]]}), t)
            E.offer(cand("alert", key="h%d" % (i % 25), target={"sys": "sys:pve1", "node": "n%d" % (i % 25)}), t)
            E.offer(cand("visitor", key="web", a={"ccs": ["FI"], "n": 1}), t)
            for k in range(8):
                E.step(t + k * 5)
            t += 40
        snap = E.snapshot(t)
        R = snap["replay"]
        self.assertLessEqual(len(R), M.REPLAY_MAX)
        self.assertTrue(all(t - r["t"] <= M.REPLAY_S for r in R))
        prios = [(r["tier"], r["prio"], -r["sev"], -r["t"]) for r in R]
        self.assertEqual(prios, sorted(prios))
        bans = [r for r in R if r["kind"] == "ban"]
        self.assertLessEqual(len(bans), 1)                      # deduped by kind + target
        for r in R:
            self.assertTrue(M.text_ok(r["text"]), r)
            self.assertLessEqual(len(r.get("short") or ""), M.SHORT_MAX)
        # 60 min later nothing is left; a wake keeps the buffer, the next empty span clears it
        self.assertEqual(E.snapshot(t + 3700)["replay"], [])
        c.pres = {"effective": True}
        E.offer(cand("alert", key="z"), t + 3800)
        E.step(t + 3800)
        self.assertEqual(E.snapshot(t + 3800)["wake_id"], 1)
        c.pres = {"effective": False}
        E.step(t + 3810)
        self.assertEqual(E.snapshot(t + 3810)["replay"], [])

    def test_replay_absorbs_follow_ups(self):
        E, c = engine()
        c.pres = {"effective": False}
        for i, t in enumerate((0, 20, 40)):
            E.offer(cand("ban", key="edge", target={"sys": "sys:pve2", "stop": "asp:security"},
                         a={"ips": 1, "ccs": ["NL"]}), T0 + t)
            E.step(T0 + t)
        R = E.snapshot(T0 + 50)["replay"]
        self.assertEqual([(r["kind"], r["count"]) for r in R], [("ban", 3)])
        self.assertEqual(R[0]["text"], "New ban: 3 IPs from the Netherlands")
        self.assertEqual(R[0]["age_s"], 10)

    def test_no_moment_text_breaks_the_rules(self):
        bad = {"host": "10.0.0.5", "problem": "link aa:bb:cc:dd:ee:ff down", "category": "mail jo@example.com",
               "model": "Bob's iPhone", "from": "sys:pve1", "to": "fe80::1", "sysname": "x?",
               "ccs": ["ZZ"], "ips": 2, "n": 3, "bps": 3e8, "ok": 1, "guests": 2, "failed": 1, "took": 60, "mark": 10000,
               "word": "phone", "where": "Wi-Fi", "now": 3}
        for k in M.KINDS:
            if M.TIER[k] == 3:
                continue
            for count in (1, 3):
                text, short = M.render(k, dict(bad), count)
                self.assertTrue(text, k)
                self.assertTrue(M.text_ok(text), (k, text))
                self.assertTrue(short and len(short) <= M.SHORT_MAX, (k, short))
                for rx in (IP, MAC, EMAIL):
                    self.assertIsNone(rx.search(text + " " + short), (k, text, short))


# --------------------------------------------------------------- detectors ----
def snap(**kw):
    d = {"zabbix": {"alert_hosts": {}}, "edge": {"threats": {"up": True, "events": []},
                                                "audience": {"up": True, "ts": T0, "by_country": []},
                                                "cloudflare": {"up": True, "ts": T0, "total_requests": 1000}},
         "backups": {"runs": []}}
    for k, v in kw.items():
        d[k] = v
    return d


class Detect(unittest.TestCase):
    def two(self, a, b, Ua=None, Ub=None, S=(None, None), dt=30):
        D = M.Detectors()
        first = D.run(a, Ua or uni(), S[0], T0)
        self.assertEqual(first, [], "a baseline never fires")
        return D.run(b, Ub or uni(), S[1], T0 + dt)

    def kinds(self, cands):
        return sorted(c["kind"] for c in cands)

    def test_zabbix_alert_warn_recover(self):
        ah = {"zabbix": {"n": 1, "top": [{"name": "Linux: Zabbix agent is not available (for 3m)", "sev": 4}]}}
        out = self.two(snap(), snap(zabbix={"alert_hosts": ah}))
        self.assertEqual(self.kinds(out), ["alert"])
        a = out[0]["a"]
        text, short = M.render("alert", a, 1)
        self.assertTrue(M.text_ok(text), text)
        ah3 = {"zabbix": {"n": 1, "top": [{"name": "FreeRADIUS port 1812 not responding", "sev": 3},
                                          {"name": "Linux: High CPU utilization (over 90% for 5m)", "sev": 3}]}}
        self.assertEqual(self.kinds(self.two(snap(), snap(zabbix={"alert_hosts": ah3}))), ["warn"])
        # a TV switched off is not an outage; a stopped guest is not either; lab gear never
        tv = {"Samsung TV": {"n": 1, "top": [{"name": "ICMP: Unavailable by ICMP ping", "sev": 4}]},
              "lab-switch1": {"n": 1, "lab": True, "top": [{"name": "ICMP: Unavailable by ICMP ping", "sev": 4}]}}
        self.assertEqual(self.two(snap(), snap(zabbix={"alert_hosts": tv})), [])
        # recover with the measured duration
        D = M.Detectors()
        D.run(snap(), uni(), None, T0)
        D.run(snap(zabbix={"alert_hosts": ah}), uni(), None, T0 + 10)
        rec = D.run(snap(), uni(), None, T0 + 250)
        self.assertEqual(self.kinds(rec), ["recover"])
        self.assertAlmostEqual(rec[0]["a"]["took"], 240)
        # "Zabbix: agent unavailable cleared after 4 min" is 45 chars but wider than the 556 px box: next form
        self.assertEqual(M.render("recover", rec[0]["a"], 1)[0], "Zabbix recovered after 4 min")

    def test_flapping_does_not_refire(self):
        ah = {"Zabbix server": {"n": 1, "top": [{"name": "Unavailable by ICMP ping", "sev": 4}]}}
        D = M.Detectors()
        D.run(snap(), uni(), None, T0)
        n = 0
        for i in range(10):
            n += len([c for c in D.run(snap(zabbix={"alert_hosts": ah}), uni(), None, T0 + 60 * i + 10) if c["kind"] == "alert"])
            D.run(snap(), uni(), None, T0 + 60 * i + 40)
        self.assertEqual(n, 1)

    def test_secmon_and_bans(self):
        ev0 = [{"id": "sm:1", "src": "secmon", "kind": "HIGH"}]
        ev1 = ev0 + [{"id": "sm:2", "src": "secmon", "kind": "CRITICAL"},
                     {"id": "cs:203.0.113.9@1", "src": "crowdsec", "kind": "BLOCKED", "cc": "NL"},
                     {"id": "cs:203.0.113.9@2", "src": "crowdsec", "kind": "BLOCKED", "cc": "NL"},
                     {"id": "cs:198.51.100.7@3", "src": "crowdsec", "kind": "BLOCKED", "cc": "NL"}]
        a = snap(edge={"threats": {"up": True, "events": ev0}})
        b = snap(edge={"threats": {"up": True, "events": ev1}})
        out = self.two(a, b)
        self.assertEqual(self.kinds(out), ["alert", "ban"])
        ban = [c for c in out if c["kind"] == "ban"][0]
        self.assertEqual(ban["a"], {"ips": 2, "ccs": ["NL"]})
        self.assertEqual(M.render("ban", ban["a"], 1)[0], "New ban: 2 IPs from the Netherlands")
        self.assertNotIn("203.0.113", json.dumps(ban))

    def test_visitors(self):
        a = snap(edge={"audience": {"up": True, "ts": T0, "by_country": [{"cc": "US", "uniques": 3}]}})
        b = snap(edge={"audience": {"up": True, "ts": T0 + 30, "by_country": [{"cc": "US", "uniques": 3}, {"cc": "FI", "uniques": 1}]}})
        out = self.two(a, b)
        self.assertEqual(self.kinds(out), ["visitor"])
        self.assertEqual(M.render("visitor", out[0]["a"], 1)[0], "Visitor from Finland")
        self.assertEqual(out[0]["target"]["cc"], "FI")
        same = self.two(a, a)
        self.assertEqual(same, [])

    def test_backups(self):
        run1 = {"node": "pve2", "start": T0 - 50081, "end": T0 - 1, "duration_s": 50081, "ok": 40,
                "guests": 40, "failed": 0, "state": "ok"}
        out = self.two(snap(), snap(backups={"runs": [run1]}))
        self.assertEqual(self.kinds(out), ["backup"])
        self.assertEqual(M.render("backup", out[0]["a"], 1)[0], "40 guests backed up in 13 h 55 min")
        bad = dict(run1, node="pve1", ok=30, guests=32, failed=2, state="failed")
        out = self.two(snap(), snap(backups={"runs": [bad]}))
        self.assertEqual(out[0]["color"], "alert")
        self.assertEqual(M.render("backup", out[0]["a"], 1)[0], "Backup failed for 2 of 32 guests on PVE1")

    def test_spike(self):
        D = M.Detectors()
        out = []
        for i in range(12):
            bps = 312e6 if i == 11 else 10e6
            tr = {"ts": T0 + 30 * i, "pairs": [{"a": "sys:core", "b": "sys:pve1", "bps": bps,
                                                "a_to_b_bps": bps * 0.1, "b_to_a_bps": bps * 0.9}]}
            out += D.run(snap(), uni(traffic=tr), None, T0 + 30 * i)
        self.assertEqual(self.kinds(out), ["spike"])
        self.assertEqual(out[0]["target"]["lane"], "pve1>core")
        self.assertEqual(M.render("spike", out[0]["a"], 1)[0], "281 Mb/s from PVE1 to Core")
        D2 = M.Detectors()                  # 3x the median but under 20 Mb/s: not a spike
        n = 0
        for i in range(12):
            tr = {"ts": T0 + 30 * i, "pairs": [{"a": "sys:core", "b": "sys:pve1", "bps": 15e6 if i == 11 else 1e6}]}
            n += len(D2.run(snap(), uni(traffic=tr), None, T0 + 30 * i))
        self.assertEqual(n, 0)

    def test_device(self):
        pixel = {"id": "mac:aa:bb:cc:dd:ee:09", "label": "Pixel 9", "short": "Pixel 9", "class": "phone",
                 "system": "sys:home", "status": "up", "first_seen": T0 + 20, "m": {"wired": False}}
        named = dict(pixel, id="mac:aa:bb:cc:dd:ee:0a", label="Sarahs-iPhone", short="Sarahs-iPhone")
        guest = {"id": "vm:pve1:190", "label": "shop", "class": "guest_lxc", "system": "sys:pve1",
                 "status": "up", "first_seen": T0 + 20}
        out = self.two(snap(), snap(), Ub=uni([pixel, named, guest]))
        texts = sorted(M.render("device", c["a"], 1)[0] for c in out)
        self.assertEqual(texts, ["New container on PVE1", "New device on Wi-Fi: Pixel 9", "New phone on Wi-Fi"])
        old = dict(pixel, id="mac:aa:bb:cc:dd:ee:0b", first_seen=T0 - 86400)
        self.assertEqual(self.two(snap(), snap(), Ub=uni([old])), [])

    def test_pings(self):
        a = snap(edge={"cloudflare": {"up": True, "ts": T0, "total_requests": 1000}})
        b = snap(edge={"cloudflare": {"up": True, "ts": T0 + 30, "total_requests": 1007}})
        out = self.two(a, b)
        self.assertEqual([c["kind"] for c in out], ["ping"] * 3)
        self.assertEqual([c["due"] - (T0 + 30) for c in out], [0.0, 2.0, 4.0])
        fa = {"frigate": {"up": True, "events": [{"id": "1.1-abcd", "label": "person"}]}}
        fb = {"frigate": {"up": True, "events": [{"id": "1.1-abcd", "label": "person"}, {"id": "2.2-efgh", "label": "person"},
                                                  {"id": "3.3-ijkl", "label": "car"}]}}
        out = self.two(snap(), snap(), S=(fa, fb))
        self.assertEqual([(c["kind"], c["count"]) for c in out], [("ping", 1)])

    def test_every_baseline_is_silent(self):
        """A rich first reading of every feed fires nothing (the backlog is not news)."""
        ah = {"Zabbix server": {"n": 1, "top": [{"name": "Unavailable by ICMP ping", "sev": 4}]}}
        d = snap(zabbix={"alert_hosts": ah},
                 edge={"threats": {"up": True, "events": [{"id": "sm:9", "src": "secmon", "kind": "CRITICAL"},
                                                          {"id": "cs:x@1", "src": "crowdsec", "cc": "US"}]},
                       "audience": {"up": True, "ts": T0, "by_country": [{"cc": "FI", "uniques": 4}]},
                       "cloudflare": {"up": True, "ts": T0, "total_requests": 5}},
                 backups={"runs": [{"node": "pve1", "start": T0 - 900, "end": T0 - 100, "ok": 3, "guests": 3}]})
        self.assertEqual(M.Detectors().run(d, uni(), {"frigate": {"up": True, "events": [{"id": "1.1-abcd"}]}}, T0), [])


# --------------------------------------------------------------- end to end ---
class EndToEnd(unittest.TestCase):
    def test_detect_to_moment(self):
        """Detectors -> engine -> moment JSON: the contract fields, the text rule, no PII."""
        E, _ = engine()
        Dt = M.Detectors()
        ah = {"zabbix": {"n": 1, "top": [{"name": "Linux: Zabbix agent is not available (for 3m)", "sev": 4}]}}
        Dt.run(snap(), uni(), None, T0)
        for c in Dt.run(snap(zabbix={"alert_hosts": ah}), uni(), None, T0 + 5):
            E.offer(c, T0 + 5)
        m = E.step(T0 + 5)[0]
        self.assertEqual(set(m), {"id", "kind", "tier", "sev", "t", "emit", "replay", "age_s", "count", "color", "prio",
                                  "target", "text", "short"})
        self.assertRegex(m["id"], r"^m-\d+-\d+$")
        self.assertEqual((m["kind"], m["tier"], m["color"], m["target"]["sys"]), ("alert", 1, "alert", "sys:pve2"))
        self.assertEqual(m["target"]["node"], "vm:pve2:101")
        self.assertEqual(m["text"], "Zabbix: agent unavailable")
        self.assertTrue(M.text_ok(m["text"]))
        for rx in (IP, MAC, EMAIL):
            self.assertIsNone(rx.search(all_text(m)))


if __name__ == "__main__":
    unittest.main()


import importlib.util  # noqa: E402


@unittest.skipUnless(importlib.util.find_spec("flask") is not None, "flask not installed")
class Routes(unittest.TestCase):
    """GET /api/moments and the SSE through Flask: presence-gated for the room, ?bed=1 for the second-room stream."""

    def test_routes_and_stream(self):
        before = set(sys.modules)
        self.addCleanup(lambda: [sys.modules.pop(k, None) for k in set(sys.modules) - before])
        from flask import Flask
        pres = {"effective": False, "wake_id": 3, "empty_since": T0}
        app = Flask("t")
        M._svc["started"] = True                       # no background loop in the test: we drive the engine
        E = M.install(app, {}, presence=lambda: dict(pres))
        c = app.test_client()
        body = c.get("/api/moments").get_json()
        self.assertEqual(set(body), {"now", "presence", "wake_id", "empty_since", "replay", "recent"})
        self.assertEqual((body["presence"], body["wake_id"], body["empty_since"]), (False, 3, T0))
        room = c.get("/api/moments/stream", buffered=False)
        bed = c.get("/api/moments/stream?bed=1", buffered=False)
        self.assertEqual(room.mimetype, "text/event-stream")
        ri, bi = iter(room.response), iter(bed.response)
        self.assertEqual(next(ri), b"retry: 3000\n\n")
        self.assertEqual(next(bi), b"retry: 3000\n\n")
        got = {"room": [], "bed": []}

        def pull(it, key, n):
            for _ in range(n):
                fr = next(it).decode()
                got[key].append(fr)
        now = time.time()
        E.offer(cand("alert", key="x"), now)
        E.step(now)
        tb = threading.Thread(target=pull, args=(bi, "bed", 1))
        tr = threading.Thread(target=pull, args=(ri, "room", 1))
        tb.start(); tr.start(); tb.join(5); tr.join(20)
        self.assertTrue(got["bed"][0].startswith("data: "), got)
        self.assertEqual(got["room"], [": ka\n\n"])           # the room saw only a keepalive while empty
        self.assertEqual(len(c.get("/api/moments").get_json()["replay"]), 1)
        self.assertEqual(c.get("/api/moments/stats").get_json()["sse_withheld"], 1)
        room.close(); bed.close()
