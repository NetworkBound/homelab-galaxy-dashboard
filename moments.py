"""moments.py: real events -> rate-limited "moments" for the screens.

Installed from app.py:  moments.install(app, DATA, presence=showtime.presence_state)

CONTRACT (consumers: the wall, the TV page, the light drivers via the wall's lightstate)
------------------------------------------------------------------------------------------------
GET /api/moments
    {"now": ts, "presence": bool, "wake_id": int, "empty_since": ts|null,
     "replay": [moment...],     # what happened during the CURRENT/LAST empty span: last 60 min, <= 20, deduped,
                                # highest priority first (tier, then sev, then newest). Read it at wake.
     "recent": [moment...]}     # the last <= 20 moments emitted to the room (newest first, 60 min)
SSE /api/moments/stream          data: moment   one frame per emitted moment; ": ka" keepalive every 15 s.
    Default subscribers (the wall, the TV in the same room) get moments ONLY while presence is effective: while
    the room is empty they get nothing and the moment goes to `replay` instead.
    `?bed=1` (a screen in another room): every emitted moment, regardless of the wall room's presence.
moment = {"id": "m-1796192001-3", "kind": KIND, "tier": 1|2|3, "sev": 0-5, "t": event_ts, "emit": emit_ts,
          "replay": bool, "age_s": int, "count": int, "color": "alert|warn|ok|info", "prio": int,
          "target": {"sys": "sys:pve1", "node": "<universe id>"?, "lane": "pve1>core"?, "cc": "FI"?, "stop": "asp:..."?},
          "text": "Visitor from Finland",      # <= 48 chars, final; absent for tier 3
          "short": "Visitor from FI"}          # <= 30 chars, for the replay age prefix ("12 min ago · ..."); tier 1/2
KIND = alert | warn | ban | visitor | backup | recover | spike | device | ping | storm
`target.stop` is additive: the tour stop the moment belongs to (asp:security, asp:web, asp:storage, asp:monitoring,
asp:cameras) when there is one, so the director can cut to it.

Clients never synthesise moments. The WALL tells the rest of the page when a moment actually starts on screen
(after its own visibility/cutaway rules) with
    window.dispatchEvent(new CustomEvent('nb:moment', {detail: {m: <moment>, t0: <epoch s>, dur: <s>}}))
lightsync.js publishes it in lightstate v14 (`moment` = {id, kind, tier, t0, dur, rgb, dir, host?, port?}, only while
presence is effective; `host` = target.sys without "sys:", e.g. "pve1", `port` = target.port when a moment knows
its switch port, for the light drivers) and story.js shows its text for that bar. NB_STORY.moment(m, {dur}) is
the same thing as a call.

Rate limits (server side, the contract):
  tier 1  <= 1 per 12 s globally; same-key events within 60 s coalesce into one moment with a count
  tier 2  <= 1 per 20 s, never within 6 s of a tier 1 (either side)
  tier 3  <= 1 spark per 2 s per system
  tier 1+2 hard cap 6 per 5 min (sliding)
  storm   > 6 tier-1 events in 5 min collapse into ONE "storm" moment ("9 new problems in 5 min") per episode
Every detector baselines on its first reading (a backlog never fires), and re-baselines after its source was
down (a reply after an outage is not news: a failed probe is not a zero).
Text: the tour's story rule (tour.story_ok: <= 48 chars, one line, no ?/!/slogan/IP) plus no MAC, no email and
no IPv6. Hosts are named by the universe's short name (only for infrastructure), client device names are never
used (only a product model such as "Pixel 9"), countries by name or ISO code.
"""
import collections
import json
import re
import threading
import time

import tour

KINDS = ("alert", "warn", "ban", "visitor", "backup", "recover", "spike", "device", "ping", "storm")
TIER = {"alert": 1, "warn": 1, "ban": 1, "visitor": 2, "backup": 1, "recover": 1, "spike": 2, "device": 1,
        "ping": 3, "storm": 1}
# lower = more important (the director and the replay play the most important first)
PRIO = {"storm": 0, "alert": 1, "ban": 3, "warn": 4, "backup": 5, "recover": 6, "device": 7,
        "visitor": 10, "spike": 11, "ping": 20}

T1_GAP, T2_GAP, T12_SEP, T3_GAP = 12.0, 20.0, 6.0, 2.0
CAP_N, CAP_WIN = 6, 300.0
STORM_N, STORM_WIN = 6, 300.0
COALESCE_S = 60.0
MAX_WAIT = {1: 90.0, 2: 30.0, 3: 2.0}         # a pending moment older than this is dropped, not shown late
REPLAY_S, REPLAY_MAX = 3600.0, 20
RECENT_S, RECENT_MAX = 3600.0, 20
TEXT_MAX, SHORT_MAX = 48, 30
REALERT_S = 600.0                               # the same host problem flapping does not re-fire inside this

_MAC = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I)
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", re.I)
_IPV6 = re.compile(r"\b[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,7}\b", re.I)
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def text_ok(t, limit=TEXT_MAX):
    """The moment text rule: tour.story_ok + no MAC / email / IPv6 / IPv4, and <= limit chars."""
    if not isinstance(t, str):
        return False
    t2 = " ".join(t.split())
    return (bool(t2) and len(t2) <= limit and tour.story_ok(t2) and not _MAC.search(t2) and not _EMAIL.search(t2)
            and not _IPV6.search(t2) and not _IPV4.search(t2))


# ----------------------------------------------------------------- vocabulary --
CC_NAME = {
    "US": "the US", "GB": "the UK", "NL": "the Netherlands", "DE": "Germany", "FR": "France", "FI": "Finland",
    "SE": "Sweden", "NO": "Norway", "DK": "Denmark", "IE": "Ireland", "BE": "Belgium", "CH": "Switzerland",
    "AT": "Austria", "ES": "Spain", "PT": "Portugal", "IT": "Italy", "PL": "Poland", "CZ": "Czechia",
    "RO": "Romania", "BG": "Bulgaria", "UA": "Ukraine", "RU": "Russia", "LT": "Lithuania", "LV": "Latvia",
    "EE": "Estonia", "GR": "Greece", "TR": "Turkey", "IL": "Israel", "IN": "India", "CN": "China", "HK": "Hong Kong",
    "TW": "Taiwan", "JP": "Japan", "KR": "South Korea", "SG": "Singapore", "VN": "Vietnam", "TH": "Thailand",
    "ID": "Indonesia", "MY": "Malaysia", "PH": "the Philippines", "AU": "Australia", "NZ": "New Zealand",
    "CA": "Canada", "MX": "Mexico", "BR": "Brazil", "AR": "Argentina", "CL": "Chile", "CO": "Colombia",
    "ZA": "South Africa", "NG": "Nigeria", "EG": "Egypt", "IR": "Iran", "PK": "Pakistan", "BD": "Bangladesh",
    "SA": "Saudi Arabia", "AE": "the UAE", "HU": "Hungary", "SK": "Slovakia", "SI": "Slovenia", "HR": "Croatia",
    "RS": "Serbia", "MD": "Moldova", "BY": "Belarus", "KZ": "Kazakhstan", "SC": "Seychelles", "PA": "Panama",
}
_CC = re.compile(r"^[A-Z]{2}$")


def cc_ok(cc):
    cc = str(cc or "").upper()
    return cc if _CC.match(cc) and cc not in ("??", "XX", "ZZ", "EU", "AP") else None


def cc_name(cc):
    return CC_NAME.get(cc, cc)


# device names that are product models, never a person's name ("Pixel 9", "iPhone 15", "Galaxy S24")
_MODEL = re.compile(r"^(?:iPhone|iPad|Pixel|Galaxy|MacBook|iMac|Mac mini|Apple TV|HomePod|Chromecast|Echo|Kindle|"
                    r"Fire TV|Roku|Nest|Shield|PlayStation|PS5|Xbox|Switch|Steam Deck|Quest|Sonos)\b[\w .+-]{0,14}$")
_CLASS_WORD = {"phone": "phone", "computer": "computer", "tv_av": "TV", "camera": "camera", "printer": "printer",
               "iot": "smart device", "appliance": "appliance", "switch": "switch", "ap": "access point",
               "network_device": "network device", "storage": "storage device", "guest_lxc": "container",
               "guest_vm": "VM", "pve_host": "host", "gateway": "gateway"}
_INFRA = set(tour._INFRA_CLASSES)


def _plural(n, word, many=None):
    n = int(n)
    return "%d %s" % (n, word if n == 1 else (many or word + "s"))


def _dur(s):
    s = max(0, int(round(s)))
    if s < 90:
        return "%d s" % s
    m = int(round(s / 60.0))
    if m < 60:
        return "%d min" % m
    h, m = divmod(m, 60)
    return ("%d h %d min" % (h, m)) if m else ("%d h" % h)


# ---------------------------------------------------------------------- texts --
def _host_cap(h):
    h = str(h or "").strip()
    return h[:1].upper() + h[1:] if h else h


def render(kind, a, count):
    """(text, short) for a kind, its attributes and its coalesced count. Both obey text_ok, or a generic line."""
    try:
        text, short = _render(kind, a or {}, count)
    except Exception:
        text, short = None, None
    g = GENERIC.get(kind)
    if g:
        text = text or g[0]
        short = short or g[1]
    return text, short


def _render(kind, a, count):
    c = max(1, int(count or 1))
    cands = []
    if kind in ("alert", "warn"):
        h, p = a.get("host"), a.get("problem")
        if a.get("secmon"):
            cands = ["New critical security finding" if c == 1 else "%d new critical security findings" % c,
                     "Critical security finding"]
            return _fit(cands, ["Security finding"])
        if c > 1 and h:
            cands = ["%s: %d new problems" % (h, c)]
        if h and p:
            cands += ["%s: %s" % (h, p)] if a.get("pk") not in ("unreachable", "no_ping_response") else \
                     ["%s is not responding" % h, "%s: %s" % (h, p)]
        if h:
            cands += ["%s: new problem" % h, "New problem on %s" % h]
        short = ["%s down" % h if a.get("pk") in ("unreachable", "no_ping_response") else "%s: %s" % (h, p),
                 "%s problem" % h, "New problem"] if h else ["New problem"]
        return _fit(cands + ["New problem on %s" % a.get("sysname", "the estate")], short)
    if kind == "recover":
        h, took = a.get("host"), a.get("took")
        if h and took:
            cands.append("%s back up after %s" % (h, _dur(took)) if a.get("pk") in ("unreachable", "no_ping_response")
                         else "%s: %s cleared after %s" % (h, a.get("problem"), _dur(took)))
            cands.append("%s recovered after %s" % (h, _dur(took)))
        if h:
            cands.append("%s recovered" % h)
        return _fit(cands + ["Problem cleared"], ["%s recovered" % h if h else "Problem cleared", "Recovered"])
    if kind == "ban":
        n, ccs = int(a.get("ips") or c), sorted(a.get("ccs") or [])
        if len(ccs) == 1:
            cands = ["New ban: %s from %s" % (_plural(n, "IP"), cc_name(ccs[0])), "New ban: %s from %s" % (_plural(n, "IP"), ccs[0])]
            short = ["Ban: %s from %s" % (_plural(n, "IP"), ccs[0])]
        elif ccs:
            cands = ["New bans: %s from %d countries" % (_plural(n, "IP"), len(ccs))]
            short = ["Bans: %s, %d countries" % (_plural(n, "IP"), len(ccs))]
        else:
            cands, short = ["New ban: %s at the edge" % _plural(n, "IP")], ["Ban: %s" % _plural(n, "IP")]
        return _fit(cands + ["New ban at the edge"], short + ["New ban"])
    if kind == "visitor":
        ccs = sorted(a.get("ccs") or [])
        n = int(a.get("n") or c)
        if len(ccs) == 1:
            cands = ["Visitor from %s" % cc_name(ccs[0]) if n == 1 else "%d visitors from %s" % (n, cc_name(ccs[0]))]
            short = ["Visitor from %s" % ccs[0] if n == 1 else "%d visitors from %s" % (n, ccs[0])]
        elif ccs:
            cands = ["%d visitors from %d countries" % (n, len(ccs))]
            short = ["%d visitors" % n]
        else:
            cands, short = ["New visitor on the websites" if n == 1 else "%d new visitors on the websites" % n], ["%s" % _plural(n, "visitor")]
        return _fit(cands, short + ["New visitor"])
    if kind == "backup":
        node, ok, tot, failed, took = a.get("sysname"), a.get("ok"), a.get("guests"), a.get("failed"), a.get("took")
        if failed:
            cands = ["Backup failed for %d of %d guests on %s" % (failed, tot or failed, node),
                     "Backup failed for %s on %s" % (_plural(failed, "guest"), node), "Backup failed on %s" % node]
            short = ["Backup failed on %s" % node, "Backup failed"]
        else:
            cands = ["%s backed up in %s" % (_plural(ok or 0, "guest"), _dur(took)) if took else None,
                     "%s backed up on %s" % (_plural(ok or 0, "guest"), node), "Backup finished on %s" % node]
            short = ["%s backed up" % _plural(ok or 0, "guest"), "Backup finished"]
        return _fit([x for x in cands if x], short)
    if kind == "spike":
        r = tour._bps_text(a.get("bps") or 0)
        return _fit(["%s from %s to %s" % (r, a.get("from"), a.get("to")), "%s on the %s lane" % (r, a.get("from"))],
                    ["%s %s to %s" % (r, a.get("from"), a.get("to")), "Traffic spike"])
    if kind == "device":
        w, where, model = a.get("word", "device"), a.get("where", "the network"), a.get("model")
        if c > 1:
            cands = ["%d new devices on %s" % (c, where)]
        elif model:
            cands = ["New device on %s: %s" % (where, model)]
        cands += ["New %s on %s" % (w, where), "New device on %s" % where]
        return _fit(cands, ["New %s" % w, "New device"])
    if kind == "storm":
        n, what = int(a.get("n") or c), a.get("what", "events")
        return _fit(["%d new %s in 5 min" % (n, what)], ["%d new %s" % (n, what), "Many new events"])
    return None, None


GENERIC = {"alert": ("New problem", "New problem"), "warn": ("New warning", "New warning"),
           "ban": ("New ban at the edge", "New ban"), "visitor": ("New visitor on the websites", "New visitor"),
           "backup": ("Backup finished", "Backup finished"), "recover": ("Problem cleared", "Recovered"),
           "spike": ("Traffic spike", "Traffic spike"), "device": ("New device on the network", "New device"),
           "storm": ("Many new events in 5 min", "Many new events")}


def _fit(cands, shorts):
    text = next((" ".join(t.split()) for t in cands if t and text_ok(t)), None)
    short = next((" ".join(t.split()) for t in shorts if t and text_ok(t, SHORT_MAX)), None)
    if short is None and text and len(text) <= SHORT_MAX:
        short = text
    return text, short


COLOR = {"alert": "alert", "warn": "warn", "ban": "alert", "visitor": "info", "recover": "ok", "spike": "info",
         "device": "info", "ping": "info", "storm": "alert"}


# --------------------------------------------------------------------- engine --
class Engine:
    """Detected candidates -> coalesced, rate-limited, presence-routed moments. Thread-safe; `now` injectable."""

    def __init__(self, presence=None):
        self.presence = presence or (lambda: {"effective": True})
        self.lock = threading.Condition()
        self.pending = []                    # candidates waiting for the limiter
        self.absorb = {}                     # coalesce key -> (until, emitted moment)  (follow-ups within 60 s)
        self.t1_times = collections.deque()  # tier-1 CANDIDATE times (storm detector)
        self.emits = collections.deque()     # tier 1+2 emit times (hard cap)
        self.last_t1 = -1e9
        self.last_t2 = -1e9
        self.last_t3 = {}                    # sys -> last spark
        self.storm = None                    # {"since", "n", "emitted"} while a storm episode lasts
        self.events = collections.deque(maxlen=200)    # (seq, moment, present)  for the SSE
        self.seq = 0
        self.recent = collections.deque(maxlen=RECENT_MAX)
        self.replay = []
        self.pres = None                     # last presence effective seen
        self.wake_id = 0
        self.empty_since = None
        self.n = 0
        self.stats = collections.Counter()

    # -- presence --------------------------------------------------------
    def _presence(self, now):
        try:
            p = self.presence() or {}
        except Exception:
            p = {}
        eff = bool(p.get("effective", True))
        if self.pres is None:
            self.pres = eff
            if not eff:
                self.empty_since = p.get("empty_since") or now
        elif eff != self.pres:
            self.pres = eff
            if eff:
                self.wake_id += 1
                self.stats["wakes"] += 1
            else:
                self.empty_since = now
                self.replay = []             # a new empty span: its replay starts empty
        if p.get("wake_id") is not None:
            self.wake_id = int(p["wake_id"])
        if p.get("empty_since") is not None and not eff:
            self.empty_since = p["empty_since"]
        return eff

    # -- intake ------------------------------------------------------------
    def offer(self, cand, now=None):
        """One detected event: {"kind", "t", "target", "a"(attrs), "key"?, "count"?, "sev"?}."""
        now = time.time() if now is None else now
        kind = cand.get("kind")
        if kind not in TIER:
            return False
        tier = TIER[kind]
        c = {"kind": kind, "tier": tier, "sev": int(cand.get("sev") or (4 if kind in ("alert", "storm") else 0)),
             "t": float(cand.get("t") or now), "first": now, "target": dict(cand.get("target") or {}),
             "a": dict(cand.get("a") or {}), "count": int(cand.get("count") or 1),
             "key": kind + ":" + str(cand.get("key") or (cand.get("target") or {}).get("sys") or ""),
             "color": cand.get("color") or COLOR.get(kind, "info"), "due": float(cand.get("due") or 0)}
        with self.lock:
            self.stats["offered"] += 1
            self.stats["offered_" + kind] += 1
            if tier == 1 and kind != "storm":
                self.t1_times.append(now)
                while self.t1_times and now - self.t1_times[0] > STORM_WIN:
                    self.t1_times.popleft()
                if self.storm is None and len(self.t1_times) > STORM_N:
                    self.storm = {"since": now, "n": 0, "emitted": False, "kinds": collections.Counter(),
                                  "sys": collections.Counter()}
                    # everything tier 1 still waiting folds into the storm
                    for p in [p for p in self.pending if p["tier"] == 1]:
                        self.storm["n"] += p["count"]
                        self.storm["kinds"][p["kind"]] += p["count"]
                        self.storm["sys"][p["target"].get("sys") or "sys:core"] += 1
                        self.pending.remove(p)
                    self.stats["storms"] += 1
                if self.storm is not None:
                    self.storm["n"] += c["count"]
                    self.storm["kinds"][kind] += c["count"]
                    self.storm["sys"][c["target"].get("sys") or "sys:core"] += 1
                    self.stats["absorbed_storm"] += 1
                    return True
            ab = self.absorb.get(c["key"])
            if ab and now < ab[0]:
                m, r = ab[1], ab[2]
                m["count"] += c["count"]
                self._merge_attrs(m["_a"], c["a"], kind)
                if r is not None:
                    r["count"] += c["count"]
                    r["t"] = max(r["t"], c["t"])
                    self._merge_attrs(r["_a"], c["a"], kind)
                    r["text"], r["short"] = render(r["kind"], r["_a"], r["count"])
                self.stats["absorbed"] += 1
                return True
            for p in self.pending:
                if tier < 3 and p["key"] == c["key"] and now - p["first"] <= COALESCE_S:
                    p["count"] += c["count"]
                    p["t"] = max(p["t"], c["t"])
                    p["sev"] = max(p["sev"], c["sev"])
                    self._merge_attrs(p["a"], c["a"], kind)
                    self.stats["coalesced"] += 1
                    return True
            self.pending.append(c)
            return True

    @staticmethod
    def _merge_attrs(dst, src, kind):
        for k in ("ccs",):
            if src.get(k):
                dst[k] = sorted(set(dst.get(k) or []) | set(src[k]))
        for k in ("ips", "n"):
            if src.get(k) is not None:
                dst[k] = int(dst.get(k) or 0) + int(src[k])
        for k in ("now", "mark", "bps", "took"):
            if src.get(k) is not None:
                dst[k] = max(dst.get(k) or 0, src[k])

    # -- limiter -------------------------------------------------------------
    def step(self, now=None):
        """Emit what the limits allow. Returns the list of moments emitted by this call."""
        now = time.time() if now is None else now
        out = []
        with self.lock:
            eff = self._presence(now)
            # storm episode bookkeeping
            while self.t1_times and now - self.t1_times[0] > STORM_WIN:
                self.t1_times.popleft()
            if self.storm is not None and not self.storm["emitted"]:
                k = self.storm["kinds"]
                probs = k["alert"] + k["warn"]
                what = "problems" if probs * 2 >= sum(k.values()) else ("bans" if k["ban"] * 2 >= sum(k.values()) else "events")
                self.pending.append({"kind": "storm", "tier": 1, "sev": 4, "t": now, "first": now,
                                     "target": {"sys": (self.storm["sys"].most_common(1) or [("sys:core", 0)])[0][0],
                                                "stop": "asp:monitoring" if what == "problems" else "asp:security"},
                                     "a": {"what": what}, "count": 1, "key": "storm:", "color": "alert", "_storm": True,
                                     "due": 0, "wait": CAP_WIN})
                self.storm["emitted"] = True
            if self.storm is not None and self.storm["emitted"] and len(self.t1_times) <= STORM_N:
                self.storm = None            # the 5-min window calmed down: the episode is over
            for p in self.pending:
                if p.get("_storm") and self.storm is not None:
                    p["a"]["n"] = self.storm["n"]
            # expire
            keep = []
            for p in self.pending:
                if now - max(p["first"], p.get("due") or 0) > p.get("wait", MAX_WAIT[p["tier"]]):
                    self.stats["dropped_late"] += 1
                else:
                    keep.append(p)
            self.pending = keep
            for k in [k for k, v in self.absorb.items() if now >= v[0]]:
                del self.absorb[k]
            while self.emits and now - self.emits[0] > CAP_WIN:
                self.emits.popleft()
            # tier 3: sparks, per system, never queued
            for p in [p for p in self.pending if p["tier"] == 3 and now >= (p.get("due") or 0)]:
                sysid = p["target"].get("sys", "")
                if now - self.last_t3.get(sysid, -1e9) >= T3_GAP:
                    self.last_t3[sysid] = now
                    out.append(self._emit(p, now, eff))
                else:
                    self.stats["dropped_spark"] += 1
                self.pending.remove(p)
            # tier 1 first (most important), then tier 2
            cap_ok = len(self.emits) < CAP_N
            t1 = sorted((p for p in self.pending if p["tier"] == 1), key=lambda p: (PRIO.get(p["kind"], 9), -p["sev"], p["first"]))
            if t1 and cap_ok and now - self.last_t1 >= T1_GAP and now - self.last_t2 >= T12_SEP:
                p = t1[0]
                self.pending.remove(p)
                self.last_t1 = now
                self.emits.append(now)
                out.append(self._emit(p, now, eff))
                cap_ok = len(self.emits) < CAP_N
            t2 = sorted((p for p in self.pending if p["tier"] == 2), key=lambda p: (PRIO.get(p["kind"], 9), p["first"]))
            if t2 and cap_ok and now - self.last_t2 >= T2_GAP and now - self.last_t1 >= T12_SEP:
                p = t2[0]
                self.pending.remove(p)
                self.last_t2 = now
                self.emits.append(now)
                out.append(self._emit(p, now, eff))
            self._prune(now)
            if out:
                self.lock.notify_all()
        return out

    def _emit(self, p, now, eff):
        self.n += 1
        a = p["a"]
        m = {"id": "m-%d-%d" % (int(now), self.n), "kind": p["kind"], "tier": p["tier"], "sev": p["sev"],
             "t": round(p["t"], 3), "emit": round(now, 3), "replay": False, "age_s": 0, "count": p["count"],
             "color": p["color"], "prio": PRIO.get(p["kind"], 9), "target": p["target"]}
        if p["tier"] < 3:
            text, short = render(p["kind"], a, p["count"])
            if not text:                     # no line passes the rule: the moment still plays, the story stays quiet
                self.stats["no_text"] += 1
            else:
                m["text"] = text
                if short:
                    m["short"] = short
        m["_a"] = a
        self.seq += 1
        pub = self.public(m)
        self.events.append((self.seq, pub, eff))
        self.stats["emitted"] += 1
        self.stats["emitted_" + p["kind"]] += 1
        if eff:
            self.stats["emitted_present"] += 1
            if p["tier"] < 3:
                self.recent.appendleft(m)
        else:
            self.stats["emitted_empty"] += 1
            if p["tier"] < 3:
                r = self._to_replay(m, now)
        if p["tier"] < 3:      # follow-ups of the same key within 60 s join this moment (and its replay entry)
            self.absorb[p["key"]] = (now + COALESCE_S, m, None if eff else r)
        return pub

    def _to_replay(self, m, now):
        key = m["kind"] + ":" + json.dumps(m["target"], sort_keys=True)
        for r in self.replay:
            if r["_rk"] == key:
                r["count"] += m["count"]
                r["t"] = max(r["t"], m["t"])
                self._merge_attrs(r["_a"], m["_a"], m["kind"])
                r["text"], r["short"] = render(r["kind"], r["_a"], r["count"])
                return r
        r = dict(m, replay=True, _rk=key, _a=dict(m["_a"]))
        self.replay.append(r)
        return r

    def _prune(self, now):
        self.replay = [r for r in self.replay if now - r["t"] <= REPLAY_S]
        self.replay.sort(key=lambda r: (r["tier"], r["prio"], -r["sev"], -r["t"]))
        del self.replay[REPLAY_MAX:]
        while self.recent and now - self.recent[-1]["emit"] > RECENT_S:
            self.recent.pop()

    @staticmethod
    def public(m, now=None):
        out = {k: v for k, v in m.items() if not k.startswith("_")}
        out["target"] = dict(out.get("target") or {})
        if now is not None:
            out["age_s"] = max(0, int(round(now - out["t"])))
        return out

    # -- read side -----------------------------------------------------------
    def snapshot(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            eff = self._presence(now)
            self._prune(now)
            return {"now": round(now, 3), "presence": eff, "wake_id": self.wake_id,
                    "empty_since": self.empty_since,
                    "replay": [self.public(r, now) for r in self.replay],
                    "recent": [self.public(r, now) for r in self.recent]}

    def stats_doc(self):
        with self.lock:
            return dict(self.stats, pending=len(self.pending), replay=len(self.replay), seq=self.seq,
                        storm=bool(self.storm))

    def sse(self, bed=False, keepalive=15.0, stop=None):
        """Generator of SSE frames. Default subscribers get only moments emitted while presence was effective."""
        with self.lock:
            last = self.seq
        yield "retry: 3000\n\n"
        while stop is None or not stop():
            with self.lock:
                self.lock.wait_for(lambda: self.seq != last, timeout=keepalive)
                fresh = [(s, m, e) for (s, m, e) in self.events if s > last]
                last = self.seq
            sent = False
            for s, m, e in fresh:
                if bed or e:
                    self.stats["sse_sent_bed" if bed else "sse_sent"] += 1
                    yield "data: " + json.dumps(m, separators=(",", ":")) + "\n\n"
                    sent = True
                elif not bed:
                    self.stats["sse_withheld"] += 1
            if not sent:
                yield ": ka\n\n"


# ------------------------------------------------------------------- detectors --
def _num(v):
    return tour._num(v)


class Detectors:
    """Deltas of the data the dashboard already polls -> candidates. Every detector baselines on its first
    reading and after its source was down; nothing that existed at the baseline fires."""

    def __init__(self):
        self.skips = collections.deque(maxlen=2000)   # (t, feed, reason): raw deltas deliberately not moments
        self.base = {}                # detector -> state
        self.spike_hist = collections.defaultdict(collections.deque)   # lane -> deque[(ts, bps)]
        self.spike_last = {}
        self.cf_last = None
        self.boot = None

    # each detector: (D, U, S, now) -> list of candidates
    def run(self, D, U, S, now):
        D = D if isinstance(D, dict) else {}
        U = U if isinstance(U, tour.Uni) else tour.Uni(U)
        out = []
        if self.boot is None:
            self.boot = now
        for name in ("zabbix", "secmon", "bans", "visitors", "backups", "spike", "device", "pings_web",
                     "pings_frigate"):
            try:
                out += getattr(self, "d_" + name)(D, U, S, now) or []
            except Exception as e:                # one broken feed never stops the others
                print("[moments] %s: %s: %s" % (name, type(e).__name__, e), flush=True)
        return out

    # -- helpers
    def _first(self, name, value):
        """True when `name` has no baseline yet (and stores `value` as it)."""
        if name not in self.base:
            self.base[name] = value
            return True
        return False

    def _reset(self, name):
        self.base.pop(name, None)

    def _skip(self, now, feed, reason):
        self.skips.append((now, feed, reason))

    @staticmethod
    def _sys_of(U, b, default=None):
        s = (b or {}).get("system")
        return s if s else (default or U.featured())

    @staticmethod
    def _sysname(U, sid):
        return tour._sys_name(U.systems.get(sid) or {"id": sid})

    def _anchor(self, U, key):
        for k, name, after, cands in tour.ASPECTS:
            if k == key:
                try:
                    return U.resolve(cands)
                except Exception:
                    return None
        return None

    def _at(self, U, key, **extra):
        """The target of a moment that belongs to a tour aspect: its anchor, the system the anchor
        sits in (else the featured node's) and the stop itself."""
        node = self._anchor(U, key)
        sid = node if node in U.systems else (U.bodies.get(node) or {}).get("system")
        return dict({"sys": sid or U.featured(), "node": node, "stop": key}, **extra)

    # -- zabbix: alert / warn / recover
    def d_zabbix(self, D, U, S, now):
        z = D.get("zabbix") or {}
        ah = z.get("alert_hosts") if isinstance(z, dict) else None
        if not isinstance(ah, dict):
            self._reset("zbx")
            return []
        cur, raw, why = {}, set(), {}
        for host, a in ah.items():
            if not isinstance(a, dict):
                continue
            hshort, hb = tour._host_short(host, U)
            lab = bool(a.get("lab")) or bool(hb and hb.get("lab")) or bool(re.match(r"(?i)(lab|demo)[-_]", host))
            top = a.get("top") if isinstance(a.get("top"), list) else [
                {"name": n, "sev": a.get("sev")} for n in (a.get("names") or [])]
            for t in top:
                if not isinstance(t, dict):
                    continue
                sev = int(_num(t.get("sev")) or 0)
                name = str(t.get("name") or "")
                raw.add((host, name))
                if lab:
                    why[(host, name)] = "lab"
                    continue
                if hb is not None and hb.get("class") not in _INFRA:
                    why[(host, name)] = "not infrastructure (%s)" % hb.get("class")
                    continue                 # a TV off, a laptop asleep or a phone out of the house is not an outage
                if re.search(r"\(synthetic\)|^DEMO:", name, re.I):
                    why[(host, name)] = "synthetic"
                    continue
                text, vmid, pk = tour.problem_text(name, host)
                if pk == "not_running":
                    g = U.guest(vmid) if vmid else None
                    if g is None or g.get("down_why") in ("stopped", "gone"):
                        why[(host, name)] = "stopped guest"
                        continue             # a stopped guest is not an outage
                if sev < 4 and re.match(r"^High CPU\b", tour._PREFIX.sub("", name), re.I):
                    why[(host, name)] = "busy, not broken (High CPU)"
                    continue                 # "busy", not "broken" (like ALERT_IGNORE)
                cur[(host, name)] = {"sev": sev, "host": _host_cap(hshort), "problem": text, "pk": pk,
                                     "sys": self._sys_of(U, hb), "node": (hb or {}).get("id")}
        prev_raw = self.base.get("zbx_raw")
        self.base["zbx_raw"] = raw
        if prev_raw is not None and self.base.get("zbx") is not None:
            for k in raw - prev_raw:
                if k in why:
                    self._skip(now, "zabbix", why[k])
        prev = self.base.get("zbx")
        self.base["zbx"] = {"cur": cur, "since": (prev or {}).get("since", {}), "fired": (prev or {}).get("fired", {})}
        st = self.base["zbx"]
        if prev is None:
            for k in cur:
                st["since"][k] = None        # existed at the baseline: start unknown
            return []
        out = []
        for k, v in cur.items():
            if k in prev["cur"]:
                continue
            st["since"][k] = now
            if now - st["fired"].get(k, -1e9) < REALERT_S:
                self._skip(now, "zabbix", "flapping (again inside 10 min)")
                continue                     # flapping: the same problem again inside 10 min
            st["fired"][k] = now
            kind = "alert" if v["sev"] >= 4 else ("warn" if v["sev"] >= 2 else None)
            if not kind:
                self._skip(now, "zabbix", "info severity")
                continue
            tgt = {"sys": v["sys"], "stop": "asp:monitoring"}
            if v["node"]:
                tgt["node"] = v["node"]
            out.append({"kind": kind, "t": now, "sev": v["sev"], "target": tgt, "key": k[0],
                        "a": {"host": v["host"], "problem": v["problem"], "pk": v["pk"],
                              "sysname": self._sysname(U, v["sys"])}})
        for k, v in prev["cur"].items():
            if k in cur or v["sev"] < 4:
                continue
            took = (now - st["since"][k]) if st["since"].get(k) else None
            st["since"].pop(k, None)
            tgt = {"sys": v["sys"], "stop": "asp:monitoring"}
            if v["node"]:
                tgt["node"] = v["node"]
            out.append({"kind": "recover", "t": now, "sev": 0, "target": tgt, "key": k[0],
                        "a": {"host": v["host"], "problem": v["problem"], "pk": v["pk"], "took": took}})
        for k in [k for k in st["fired"] if now - st["fired"][k] > 4 * REALERT_S]:
            del st["fired"][k]
        return out

    # -- secmon CRITICAL findings -> alert
    def d_secmon(self, D, U, S, now):
        th = ((D.get("edge") or {}).get("threats")) or {}
        if not th.get("up"):
            self._reset("secmon")
            return []
        ids = {e.get("id"): e for e in th.get("events") or [] if isinstance(e, dict) and e.get("src") == "secmon"}
        if self._first("secmon", set(ids)):
            return []
        prev, out = self.base["secmon"], []
        for i, e in ids.items():
            if i in prev:
                continue
            if str(e.get("kind")).upper() != "CRITICAL":
                self._skip(now, "secmon", "%s finding (only CRITICAL is a moment)" % str(e.get("kind")).upper())
                continue
            out.append({"kind": "alert", "t": now, "sev": 4, "key": "secmon",
                        "target": self._at(U, "asp:security"), "a": {"secmon": True}})
        self.base["secmon"] = prev | set(ids)
        if len(self.base["secmon"]) > 4000:
            self.base["secmon"] = set(ids)
        return out

    # -- crowdsec blocks -> ban (counted per IP, never shown)
    def d_bans(self, D, U, S, now):
        th = ((D.get("edge") or {}).get("threats")) or {}
        if not th.get("up"):
            self._reset("bans")
            return []
        evs = [e for e in th.get("events") or [] if isinstance(e, dict) and e.get("src") == "crowdsec"]
        ids = {e.get("id") for e in evs}
        if self._first("bans", ids):
            return []
        prev = self.base["bans"]
        new = [e for e in evs if e.get("id") not in prev]
        self.base["bans"] = (prev | ids) if len(prev) < 4000 else ids
        if not new:
            return []
        ips = {str(e.get("id", "")).split("@")[0] for e in new}
        ccs = sorted({c for c in (cc_ok(e.get("cc")) for e in new) if c})
        tgt = self._at(U, "asp:security")
        if len(ccs) == 1:
            tgt["cc"] = ccs[0]
        return [{"kind": "ban", "t": now, "sev": 3, "key": "edge", "target": tgt, "a": {"ips": len(ips), "ccs": ccs}}]

    # -- edge.audience by_country uniques rising -> visitor
    def d_visitors(self, D, U, S, now):
        a = (D.get("edge") or {}).get("audience") or {}
        if not tour._fresh(a, now) or not isinstance(a.get("by_country"), list):
            self._reset("aud")
            return []
        cur = {}
        for r in a["by_country"]:
            cc = cc_ok((r or {}).get("cc"))
            n = _num((r or {}).get("uniques"))
            if cc and n is not None:
                cur[cc] = int(n)
        if self._first("aud", {"cur": cur, "ts": a.get("ts")}):
            return []
        prev = self.base["aud"]
        if a.get("ts") == prev["ts"]:
            return []                         # the same reading again
        self.base["aud"] = {"cur": cur, "ts": a.get("ts")}
        out = []
        for cc, n in cur.items():
            d = n - prev["cur"].get(cc, 0)
            if d > 0:
                tgt = self._at(U, "asp:web", cc=cc)
                out.append({"kind": "visitor", "t": now, "sev": 0, "key": "web", "target": tgt,
                            "a": {"ccs": [cc], "n": d}, "count": d})
        if len(out) > 1:                     # several countries in one reading: one candidate (coalesced anyway)
            n = sum(o["a"]["n"] for o in out)
            ccs = sorted(cc for o in out for cc in o["a"]["ccs"])
            out = [{"kind": "visitor", "t": now, "sev": 0, "key": "web",
                    "target": self._at(U, "asp:web"),
                    "a": {"ccs": ccs, "n": n}, "count": n}]
        return out

    # -- backups.runs: a run's end is new -> backup (ok / failed)
    def d_backups(self, D, U, S, now):
        b = D.get("backups") or {}
        if not isinstance(b, dict) or b.get("error") or not isinstance(b.get("runs"), list):
            self._reset("bk")
            return []
        runs = {}
        for r in b["runs"]:
            if not isinstance(r, dict) or not _num(r.get("start")) or not _num(r.get("end")):
                continue
            if str(r.get("state") or "ok") == "running":
                continue
            runs["%s@%d" % (r.get("node"), int(_num(r["start"])))] = r
        if self._first("bk", set(runs)):
            return []
        prev, out = self.base["bk"], []
        for k, r in runs.items():
            if k in prev:
                continue
            node = str(r.get("node") or "")
            sid = "sys:" + node if ("sys:" + node) in U.systems or not U.known else U.featured()
            failed = int(_num(r.get("failed")) or 0)
            bad = failed > 0 or str(r.get("state") or "ok") not in ("ok",)
            tgt = {"sys": sid, "stop": "asp:storage"}
            hb = next((x for x in U.by_class("pve_host", sid)), None)
            if hb:
                tgt["node"] = hb["id"]
            out.append({"kind": "backup", "t": float(_num(r["end"])), "sev": 3 if bad else 0, "key": node,
                        "color": "alert" if bad else "ok", "target": tgt,
                        "a": {"sysname": self._sysname(U, sid), "ok": int(_num(r.get("ok")) or 0),
                              "guests": int(_num(r.get("guests")) or 0), "failed": failed or (1 if bad else 0),
                              "took": _num(r.get("duration_s"))}})
        self.base["bk"] = prev | set(runs)
        return out

    # -- universe traffic: lane > 3x its 10-min median and > 20 Mb/s -> spike
    def d_spike(self, D, U, S, now):
        tr = U.traffic or {}
        ts = _num(tr.get("ts"))
        if not ts or now - ts > 120:
            return []
        if self.base.get("spike_ts") == ts:
            return []
        self.base["spike_ts"] = ts
        out = []
        for p in tr.get("pairs") or []:
            if not isinstance(p, dict) or not p.get("a") or not p.get("b"):
                continue
            bps = _num(p.get("bps"))
            if bps is None:
                continue
            lane = "%s>%s" % (p["a"], p["b"])
            h = self.spike_hist[lane]
            med = sorted(x for _, x in h)[len(h) // 2] if len(h) >= 6 else None
            h.append((ts, bps))
            while h and ts - h[0][0] > 600:
                h.popleft()
            if med is None or bps < 20e6 or bps < 3 * med:
                continue
            if now - self.spike_last.get(lane, -1e9) < 600:
                self._skip(now, "traffic", "same lane spiked inside 10 min")
                continue
            self.spike_last[lane] = now
            ab, ba = _num(p.get("a_to_b_bps")) or 0, _num(p.get("b_to_a_bps")) or 0
            a, b = (p["a"], p["b"]) if ab >= ba else (p["b"], p["a"])
            short = lambda s: s.split(":", 1)[-1]
            out.append({"kind": "spike", "t": now, "sev": 0, "key": lane,
                        "target": {"sys": a, "lane": "%s>%s" % (short(a), short(b))},
                        "a": {"bps": max(ab, ba) or bps, "from": self._sysname(U, a), "to": self._sysname(U, b)}})
        return out

    # -- universe bodies: a first-seen id after the baseline -> device
    def d_device(self, D, U, S, now):
        if not U.known:
            return []
        ids = {i for i, b in U.bodies.items() if not b.get("lab")}
        if self._first("dev", ids):
            return []
        prev, out = self.base["dev"], []
        for i in ids - prev:
            b = U.bodies[i]
            fs = _num(b.get("first_seen"))
            if fs is not None and now - fs > 3600:
                self._skip(now, "universe", "known body re-entering the registry")
                continue                     # an old body re-entering the registry is not new
            if b.get("status") != "up":
                self._skip(now, "universe", "new body not up")
                continue
            cls = b.get("class") or ""
            sid = b.get("system") or "sys:core"
            wifi = (b.get("m") or {}).get("wired") is False
            where = "Wi-Fi" if wifi else (self._sysname(U, sid) if cls.startswith("guest_") or cls == "pve_host" else "the LAN")
            model = None
            if cls in ("phone", "computer", "tv_av", "iot", "unknown"):
                for nm in (b.get("label"), b.get("short")):
                    nm = " ".join(str(nm or "").split())
                    if nm and _MODEL.match(nm) and not re.search(r"\d{3,}|'s\b", nm):
                        model = nm
                        break
            out.append({"kind": "device", "t": fs or now, "sev": 0, "key": sid,
                        "target": {"sys": sid, "node": i},
                        "a": {"word": _CLASS_WORD.get(cls, "device"), "where": where, "model": model}})
        self.base["dev"] = prev | ids
        return out

    # -- tier 3: real web requests (Cloudflare request counter) -> one spark per 2 s on Websites
    def d_pings_web(self, D, U, S, now):
        cf = (D.get("edge") or {}).get("cloudflare") or {}
        tot, ts = _num(cf.get("total_requests")), _num(cf.get("ts"))
        if not cf.get("up") or tot is None or not ts or now - ts > 120:
            self.cf_last = None
            return []
        last, self.cf_last = self.cf_last, (ts, tot)
        if not last or ts == last[0] or tot <= last[1] or tot - last[1] > 100000:
            return []
        n = int(tot - last[1])
        tgt = self._at(U, "asp:web")
        # real requests since the last reading, spread on the 2 s spark grid until the next one (5 s)
        return [{"kind": "ping", "t": now, "count": 1, "key": "web", "due": now + 2.0 * i, "target": dict(tgt)}
                for i in range(min(n, 3))]

    # -- tier 3: Frigate person events -> one spark on Cameras
    def d_pings_frigate(self, D, U, S, now):
        f = (S or {}).get("frigate") or {}
        if not f.get("up"):
            self._reset("frig")
            return []
        evs = {e.get("id"): e for e in (f.get("events") or []) if isinstance(e, dict) and e.get("id")}
        ids = {i for i, e in evs.items() if str(e.get("label") or "person") == "person"}
        if self._first("frig", ids):
            return []
        new = ids - self.base["frig"]
        self.base["frig"] = (self.base["frig"] | ids) if len(self.base["frig"]) < 2000 else ids
        if not new:
            return []
        return [{"kind": "ping", "t": now, "count": len(new), "key": "cam",
                 "target": self._at(U, "asp:cameras")}]



# --------------------------------------------------------------------- service --
ENGINE = None
DET = None
_svc = {"started": False}


def _universe_body(app, max_age=60.0):
    """The cached /api/universe body, rebuilt through its own route when older than max_age (the screens are
    dark when the room is empty, so nobody else asks for it then; device/spike detection must keep working)."""
    try:
        import universe
        c = getattr(universe, "_cache", None) or {}
        if app is not None and (c.get("body") is None or time.time() - (c.get("at") or 0) > max_age):
            fn = app.view_functions.get("api_universe")
            if fn:
                with app.app_context():
                    fn()
        return tour._universe_now()
    except Exception as e:
        print("[moments] universe:", e, flush=True)
        return tour.Uni(None)


def _loop(app, DATA):
    last_detect = 0.0
    while True:
        now = time.time()
        try:
            if now - last_detect >= 5.0:
                last_detect = now
                U = _universe_body(app)
                S = tour._show_now()
                for c in DET.run(DATA, U, S, now):
                    ENGINE.offer(c, now)
            ENGINE.step(now)
        except Exception as e:
            print("[moments] loop: %s: %s" % (type(e).__name__, e), flush=True)
        time.sleep(1.0)


def install(app, DATA, presence=None):
    """GET /api/moments, SSE /api/moments/stream, and the engine thread."""
    global ENGINE, DET
    from flask import Response, jsonify, request
    ENGINE = Engine(presence=presence)
    DET = Detectors()

    @app.route("/api/moments")
    def api_moments():
        return Response(json.dumps(ENGINE.snapshot(), separators=(",", ":")), mimetype="application/json",
                        headers={"Cache-Control": "no-store"})

    @app.route("/api/moments/stream")
    def api_moments_stream():
        bed = request.args.get("bed") in ("1", "true")
        return Response(ENGINE.sse(bed=bed), mimetype="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})

    @app.route("/api/moments/stats")
    def api_moments_stats():
        return jsonify(ENGINE.stats_doc())

    if not _svc["started"]:
        _svc["started"] = True
        threading.Thread(target=_loop, args=(app, DATA), daemon=True, name="moments").start()
    return ENGINE
