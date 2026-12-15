"""sources.py: small extra feeds for the screens. Today: the rack UPS.

Installed from app.py:  sources.start(DATA); sources.install(app)

  GET /api/ups      {"ts","ok","age_s","state":"online"|"battery"|null,"on_battery","low_battery","charge_pct",
                     "runtime_s","load_pct","load_w","nominal_w","input_v","model"}

The UPS is read from Prometheus (PROM_URL), not from NUT directly, so NUT can stay on loopback on the
host the UPS is plugged into. A small exporter there writes gauges for node_exporter's textfile
collector and this module asks Prometheus for every series whose name starts with UPS_METRIC_PREFIX
(config.py; empty turns the source off). With the prefix `ups_` the gauges are:

    ups_info{model="...",status="OL"} 1        # NUT ups.status flags: OL, OB, LB, FSD, CHRG, ...
    ups_battery_charge_percent                 # battery.charge
    ups_battery_runtime_seconds                # battery.runtime
    ups_load_percent                           # ups.load
    ups_realpower_nominal_watts                # ups.realpower.nominal
    ups_input_voltage_volts                    # input.voltage
    ups_read_ok                                # 1 when the exporter reached the UPS, else 0
    ups_read_timestamp_seconds                 # when the exporter last read it

`ts` is the UPS reading's OWN time (..._read_timestamp_seconds), because Prometheus keeps serving a
dead writer's last sample. Before the exporter exists the query answers an empty vector: ok:false, ts
null, "no reading yet" (the Power stop then shows no UPS facts at all). Refresh 15 s; a reading older
than 120 s is not live.

Honesty rules: a source that does not answer, answers a failed read, or whose data is too old is
`ok:false` with `age_s` = age of the last good reading, and EVERY number is null (never 0, never a
stale number dressed as live). The UI shows "–" plus the age.

Every field is whitelisted and type-checked here; the model text must match a short plain-word
pattern or it is dropped. Nothing from the source that is not named above is ever forwarded.
"""
import json
import math
import re
import threading
import time
import urllib.parse
import urllib.request

import config

UPS_PREFIX = (config.UPS_METRIC_PREFIX or "").strip()
if not re.match(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$", UPS_PREFIX):
    UPS_PREFIX = ""
UPS_URL = (config.PROM_URL + "/api/v1/query?query=" + urllib.parse.quote('{__name__=~"' + UPS_PREFIX + '.+"}')
           if config.PROM_URL and UPS_PREFIX else "")
UPS_S = 15.0
UPS_STALE_S = 120.0    # exporter 15 s + scrape 15 s + this poll 15 s, with room for one missed round
TIMEOUT = 5.0
MAX_BYTES = 256 * 1024

_lock = threading.Lock()
# the normalised reading + bookkeeping, one slot per source
STATE = {
    "ups": {"data": None, "ts": None, "err": "not configured" if not UPS_URL else "starting", "polls": 0},
}

_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .:+'&()/-]{0,23}$")
_PII = re.compile(r"@.*\.|\b(?:\d{1,3}\.){3}\d{1,3}\b|(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){3,}",
                  re.I)


# ------------------------------------------------------------------ helpers --
def _n(v, lo=0.0, hi=1e12, integer=True):
    """A finite, clamped number or None (bools, strings, NaN and junk are absent, never 0)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < lo or f > hi:
        return None
    return int(round(f)) if integer else round(f, 1)


def _word(v):
    if not isinstance(v, str):
        return None
    t = " ".join(v.split())
    if not t or not _WORD.match(t) or _PII.search(t):
        return None
    return t


def _d(v):
    return v if isinstance(v, dict) else {}


def _src_age(slot, now):
    return None if slot["ts"] is None else max(0, int(round(now - slot["ts"])))


def _fetch(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "galaxy-dashboard/sources"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("response too large")
    d = json.loads(data)
    if not isinstance(d, dict):
        raise ValueError("not an object")
    return d


# ----------------------------------------------------------------------- UPS --
_UPS_FLAGS = re.compile(r"^[A-Z]{2,8}(?: [A-Z]{2,8}){0,7}$")
UPS_EMPTY = {"state": None, "on_battery": None, "low_battery": None, "charge_pct": None, "runtime_s": None,
             "load_pct": None, "load_w": None, "nominal_w": None, "input_v": None, "model": None}


def norm_ups(raw, prefix=None):
    """Prometheus instant-query answer for the UPS gauges -> (reading, read_ts, read_ok).
    reading is None when the vector holds no UPS series (the exporter is not installed, or its series went
    stale in Prometheus). Raises ValueError on anything that is not a successful vector answer."""
    prefix = UPS_PREFIX if prefix is None else prefix
    if raw.get("status") != "success":
        raise ValueError("query failed")
    res = _d(raw.get("data")).get("result")
    if not isinstance(res, list):
        raise ValueError("no result vector")
    val, info, info_at = {}, None, -1.0
    for row in res[:64]:
        m, v = _d(_d(row).get("metric")), _d(row).get("value")
        name = m.get("__name__")
        if not prefix or not isinstance(name, str) or not name.startswith(prefix) \
                or not isinstance(v, list) or len(v) != 2:
            continue
        at = _n(v[0], 0, 4e9, integer=False) or 0.0
        if name == prefix + "info":
            if at >= info_at:                      # a status change makes a new series: the newest one wins
                info, info_at = m, at
            continue
        try:
            val.setdefault(name[len(prefix):], float(v[1]))
        except (TypeError, ValueError):
            pass
    if info is None and not val:
        return None, None, None
    flags = str(_d(info).get("status") or "").strip().upper()
    flags = flags.split() if _UPS_FLAGS.match(flags) else []
    if "OB" in flags:
        state = "battery"
    elif "OL" in flags:
        state = "online"
    else:
        state = None                               # no status word: never guess "on line"
    charge = _n(val.get("battery_charge_percent"), 0, 100)
    runtime = _n(val.get("battery_runtime_seconds"), 0, 7 * 86400)
    load = _n(val.get("load_percent"), 0, 200)
    nominal = _n(val.get("realpower_nominal_watts"), 1, 100000)
    out = {
        "state": state,
        "on_battery": None if state is None else state == "battery",
        "low_battery": None if state is None else bool({"LB", "FSD"} & set(flags)),
        "charge_pct": charge,
        "runtime_s": runtime,
        "load_pct": load,
        "load_w": int(round(load * nominal / 100.0)) if load is not None and nominal is not None else None,
        "nominal_w": nominal,
        "input_v": _n(val.get("input_voltage_volts"), 0, 600),
        "model": _word(_d(info).get("model")),
    }
    return out, _n(val.get("read_timestamp_seconds"), 1e9, 4e9, integer=False), _n(val.get("read_ok"), 0, 1)


def ups_body(now=None):
    """GET /api/ups from the last reading. Never raises. Not ok -> every reading is null (never 0, never a
    stale "on line"); `age_s` is the age of the last good UPS reading, or null when there never was one."""
    now = time.time() if now is None else now
    with _lock:
        slot = dict(STATE["ups"])
    age = _src_age(slot, now)
    ok = (slot["data"] is not None and age is not None and age <= UPS_STALE_S
          and slot["err"] != "source degraded" and slot["data"].get("state") is not None)
    out = dict(UPS_EMPTY)
    if ok:
        out.update(slot["data"])
    elif slot["data"] is not None:
        out["model"] = slot["data"].get("model")        # a label, not a reading
    res = {"ts": slot["ts"], "ok": bool(ok), "age_s": age}
    res.update(out)
    if not ok:
        res["reason"] = slot["err"] or ("stale" if age is not None else "no reading yet")
    return res


def poll_ups(url=None, now=None, fetch=None, prefix=None):
    """One poll of the UPS gauges into STATE["ups"]. Returns True on a good reading. Exposed for tests.
    An unreachable Prometheus keeps the last reading until it ages out (UPS_STALE_S); a reading the exporter
    itself marks failed (..._read_ok 0: it could not reach the UPS) is degraded at once."""
    url = UPS_URL if url is None else url
    now = time.time() if now is None else now
    slot = STATE["ups"]
    if not url:
        with _lock:
            slot["err"] = "not configured"
        return False
    try:
        data, read_ts, read_ok = norm_ups((fetch or _fetch)(url), prefix)
    except Exception as e:
        with _lock:
            slot["err"] = f"unreachable: {type(e).__name__}"
            slot["polls"] += 1
        return False
    with _lock:
        slot["polls"] += 1
        if data is None:
            slot["err"] = "no reading yet" if slot["ts"] is None else "stale"
            return False
        if read_ok == 0 or data["state"] is None:
            slot["err"] = "source degraded"
            return False
        ts = read_ts if read_ts is not None and read_ts <= now + 60 else None
        if ts is None:                                  # no usable reading time: cannot call it live
            slot["err"] = "source degraded"
            return False
        slot.update(data=data, ts=ts, err=None)
    return now - ts <= UPS_STALE_S                      # an old reading is stored (for its age) but is not good


def _loop(period):
    while True:
        try:
            poll_ups()
        except Exception as e:                      # never let a poller die
            print(f"[sources] ups: {e}", flush=True)
        time.sleep(period)


_started = {"on": False}


def start(DATA=None):
    """The poller (a daemon thread, only when the UPS is configured). DATA, when given, gets
    DATA["ups"] = the /api/ups body, refreshed every 5 s, so the tour reads it like every other feed."""
    if _started["on"]:
        return
    _started["on"] = True
    if not UPS_URL:
        return
    threading.Thread(target=_loop, args=(UPS_S,), daemon=True, name="sources-ups").start()
    if DATA is not None:
        def pub():
            while True:
                try:
                    DATA["ups"] = ups_body(time.time())
                except Exception as e:
                    print("[sources] publish:", e, flush=True)
                time.sleep(5)
        threading.Thread(target=pub, daemon=True, name="sources-publish").start()


def install(app):
    from flask import Response

    app.add_url_rule("/api/ups", "api_ups", lambda: Response(
        json.dumps(ups_body(), separators=(",", ":")), mimetype="application/json",
        headers={"Cache-Control": "no-store"}))
