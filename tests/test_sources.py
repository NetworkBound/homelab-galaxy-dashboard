#!/usr/bin/env python3
"""sources.py: the UPS feed against real-shaped Prometheus answers and every way the chain can fail
(a stub HTTP source for the transport cases). Plus the Flask route when Flask is installed.

    python3 tests/test_sources.py -v
"""
import json
import os
import re
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import sources as SRC  # noqa: E402

EMAIL = re.compile(r"[^\s@\"]+@[^\s@\"]+\.[a-z]{2,}", re.I)
IP4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
MAC = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I)
PREFIX = "ups_"                # UPS_METRIC_PREFIX in these tests (the shipped default is empty = off)


class Stub:
    """A real HTTP source: mode ok | down (connection refused after stop) | degraded | junk | slow | big."""

    def __init__(self):
        self.mode, self.doc, self.hits = "ok", {}, 0
        stub = self

        class Hd(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                stub.hits += 1
                if stub.mode == "slow":
                    time.sleep(SRC.TIMEOUT + 1)
                if stub.mode == "junk":
                    body = b"<html>not json"
                elif stub.mode == "degraded":
                    body = json.dumps({"ok": False, "age_s": 95, "err": "database is locked"}).encode()
                elif stub.mode == "big":
                    body = json.dumps({"pad": "x" * (SRC.MAX_BYTES + 10)}).encode()
                elif stub.mode == "500":
                    self.send_response(500)
                    self.end_headers()
                    return
                else:
                    body = json.dumps(stub.doc).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except BrokenPipeError:
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/api/v1/query"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def reset():
    SRC.STATE["ups"] = {"data": None, "ts": None, "err": "starting", "polls": 0}


# A rack UPS as Prometheus answers the instant query (on line: 100 %, 2460 s, 27 % of 900 W).
with open(os.path.join(HERE, "fixtures", "ups_prom_online.json")) as _f:
    UPS_PROM = json.load(_f)
UPS_T = 1797297863.0          # ups_read_timestamp_seconds in the fixture
UPS_KEYS = {"ts", "ok", "age_s", "state", "on_battery", "low_battery", "charge_pct", "runtime_s", "load_pct", "load_w",
            "nominal_w", "input_v", "model"}
UPS_NUMBERS = ("charge_pct", "runtime_s", "load_pct", "load_w", "nominal_w", "input_v")


def ups_prom(status=None, drop=(), **vals):
    """The fixture with a different status word and/or gauge values (charge=84 -> ups_battery_charge_percent)."""
    short = {"charge": "ups_battery_charge_percent", "runtime": "ups_battery_runtime_seconds",
             "load": "ups_load_percent", "read_ok": "ups_read_ok", "read_ts": "ups_read_timestamp_seconds"}
    doc = json.loads(json.dumps(UPS_PROM))
    rows = []
    for r in doc["data"]["result"]:
        name = r["metric"]["__name__"]
        if name in drop:
            continue
        if name == "ups_info" and status is not None:
            r["metric"]["status"] = status
        for k, v in vals.items():
            if short[k] == name:
                r["value"][1] = str(v)
        rows.append(r)
    doc["data"]["result"] = rows
    return doc


def schema_ups(t, b):
    t.assertEqual(set(b), UPS_KEYS | ({"reason"} if not b["ok"] else set()))
    if not b["ok"]:
        for k in UPS_NUMBERS + ("state", "on_battery", "low_battery"):
            t.assertIsNone(b[k], k)                 # never 0, never a stale "on line"


class Ups(unittest.TestCase):
    """The UPS source: real-shaped Prometheus answers and every way the chain can fail."""

    def setUp(self):
        reset()

    def poll(self, doc, at):
        return SRC.poll_ups("http://prom.invalid/q", now=at, fetch=lambda url: doc, prefix=PREFIX)

    def test_never_answered_is_absent_not_zero(self):
        b = SRC.ups_body(UPS_T)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["ts"], b["age_s"]), (False, None, None))
        # the exporter is not installed yet: Prometheus answers an empty vector
        empty = {"status": "success", "data": {"resultType": "vector", "result": []}}
        self.assertFalse(self.poll(empty, UPS_T))
        b = SRC.ups_body(UPS_T)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["ts"], b["age_s"], b["reason"]), (False, None, None, "no reading yet"))

    def test_on_line_reading(self):
        self.assertTrue(self.poll(UPS_PROM, UPS_T + 20))
        b = SRC.ups_body(UPS_T + 20)
        schema_ups(self, b)
        self.assertTrue(b["ok"])
        self.assertEqual((b["state"], b["on_battery"], b["low_battery"]), ("online", False, False))
        self.assertEqual((b["charge_pct"], b["runtime_s"], b["load_pct"], b["nominal_w"], b["input_v"]),
                         (100, 2460, 27, 900, 120))
        self.assertEqual(b["load_w"], 243)                       # 27 % of the 900 W the UPS itself reports
        self.assertEqual((b["ts"], b["age_s"], b["model"]), (UPS_T, 20, "Rack UPS 1500"))

    def test_on_battery_and_low_battery(self):
        self.assertTrue(self.poll(ups_prom("OB DISCHRG", charge=84, runtime=1500), UPS_T + 5))
        b = SRC.ups_body(UPS_T + 5)
        self.assertEqual((b["ok"], b["state"], b["on_battery"], b["low_battery"]), (True, "battery", True, False))
        self.assertEqual((b["charge_pct"], b["runtime_s"]), (84, 1500))
        self.assertTrue(self.poll(ups_prom("OB DISCHRG LB", charge=18, runtime=240), UPS_T + 5))
        b = SRC.ups_body(UPS_T + 5)
        self.assertEqual((b["state"], b["low_battery"], b["charge_pct"]), ("battery", True, 18))
        self.assertTrue(self.poll(ups_prom("OL CHRG", charge=40), UPS_T + 5))       # power back, recharging
        b = SRC.ups_body(UPS_T + 5)
        self.assertEqual((b["state"], b["on_battery"], b["charge_pct"]), ("online", False, 40))

    def test_status_change_newest_info_series_wins(self):
        doc = ups_prom()
        old = next(r for r in doc["data"]["result"] if r["metric"]["__name__"] == "ups_info")
        new = json.loads(json.dumps(old))
        new["metric"]["status"], new["value"][0] = "OB DISCHRG", old["value"][0] + 15
        doc["data"]["result"].insert(0, new)                     # order in the vector must not matter
        self.poll(doc, UPS_T + 20)
        self.assertEqual(SRC.ups_body(UPS_T + 20)["state"], "battery")

    def test_dead_exporter_goes_stale_with_its_age(self):
        """The writer died: node_exporter and Prometheus keep serving its last file. The reading's own time decides."""
        self.assertTrue(self.poll(UPS_PROM, UPS_T + 20))
        self.assertFalse(self.poll(UPS_PROM, UPS_T + 600))
        b = SRC.ups_body(UPS_T + 600)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["age_s"], b["ts"], b["reason"]), (False, 600, UPS_T, "stale"))
        self.assertEqual(b["model"], "Rack UPS 1500")            # a label survives; no reading does
        # a first-ever reading that is already old is stale too, not live
        reset()
        self.assertFalse(self.poll(UPS_PROM, UPS_T + 3600))
        self.assertEqual((SRC.ups_body(UPS_T + 3600)["ok"], SRC.ups_body(UPS_T + 3600)["age_s"]), (False, 3600))

    def test_series_gone_from_prometheus_is_stale_not_zero(self):
        self.poll(UPS_PROM, UPS_T + 20)
        empty = {"status": "success", "data": {"resultType": "vector", "result": []}}
        self.assertFalse(self.poll(empty, UPS_T + 400))
        b = SRC.ups_body(UPS_T + 400)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["age_s"]), (False, 400))

    def test_failed_read_is_degraded_at_once(self):
        """ups_read_ok 0 (the exporter could not read the UPS): the exporter writes that one line and nothing else."""
        self.poll(UPS_PROM, UPS_T + 20)
        failed = ups_prom(read_ok=0, drop=("ups_info", "ups_battery_charge_percent",
                                           "ups_battery_runtime_seconds", "ups_load_percent",
                                           "ups_realpower_nominal_watts", "ups_input_voltage_volts",
                                           "ups_read_timestamp_seconds"))
        self.assertFalse(self.poll(failed, UPS_T + 40))
        b = SRC.ups_body(UPS_T + 40)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["reason"], b["age_s"]), (False, "source degraded", 40))
        self.assertTrue(self.poll(UPS_PROM, UPS_T + 60))         # and recovers
        self.assertTrue(SRC.ups_body(UPS_T + 60)["ok"])

    def test_no_status_word_is_never_guessed_on_line(self):
        for doc in (ups_prom(""), ups_prom("ol; rm -rf"), ups_prom(drop=("ups_info",))):
            reset()
            self.assertFalse(self.poll(doc, UPS_T + 5))
            b = SRC.ups_body(UPS_T + 5)
            schema_ups(self, b)
            self.assertFalse(b["ok"])

    def test_unreachable_is_not_zero(self):
        def boom(url):
            raise OSError("connection refused")
        # never reachable: nothing, not 0 % charge
        self.assertFalse(SRC.poll_ups("http://prom.invalid/q", now=UPS_T, fetch=boom, prefix=PREFIX))
        b = SRC.ups_body(UPS_T)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["ts"]), (False, None))
        self.assertTrue(b["reason"].startswith("unreachable"))
        # one missed poll keeps the last reading (it is 35 s old, still live); a long outage ages it out
        self.poll(UPS_PROM, UPS_T + 20)
        self.assertFalse(SRC.poll_ups("http://prom.invalid/q", now=UPS_T + 35, fetch=boom, prefix=PREFIX))
        b = SRC.ups_body(UPS_T + 35)
        self.assertEqual((b["ok"], b["charge_pct"], b["age_s"]), (True, 100, 35))
        b = SRC.ups_body(UPS_T + 300)
        schema_ups(self, b)
        self.assertEqual((b["ok"], b["age_s"]), (False, 300))

    def test_junk_answers(self):
        for doc in ({"status": "error", "errorType": "bad_data"}, {"status": "success", "data": {}},
                    {"status": "success", "data": {"result": "x"}}, {}):
            self.assertFalse(self.poll(doc, UPS_T))
        self.assertFalse(SRC.ups_body(UPS_T)["ok"])
        # out-of-range and non-numeric gauges are absent, never clamped into a number
        self.assertTrue(self.poll(ups_prom(charge=250, load="NaN", runtime=-5), UPS_T + 5))
        b = SRC.ups_body(UPS_T + 5)
        self.assertEqual((b["ok"], b["charge_pct"], b["load_pct"], b["load_w"], b["runtime_s"]),
                         (True, None, None, None, None))
        # a reading stamped in the future (clock fault on the host) cannot be called live
        reset()
        self.assertFalse(self.poll(ups_prom(read_ts=int(UPS_T + 7200)), UPS_T))
        self.assertFalse(SRC.ups_body(UPS_T)["ok"])

    def test_over_real_http_and_not_configured(self):
        stub = Stub()
        try:
            stub.doc = UPS_PROM
            self.assertTrue(SRC.poll_ups(stub.url, now=UPS_T + 10, prefix=PREFIX))
            self.assertEqual(SRC.ups_body(UPS_T + 10)["charge_pct"], 100)
            stub.mode = "junk"
            self.assertFalse(SRC.poll_ups(stub.url, now=UPS_T + 25, prefix=PREFIX))
            stub.mode = "500"
            self.assertFalse(SRC.poll_ups(stub.url, now=UPS_T + 40, prefix=PREFIX))
            self.assertTrue(SRC.ups_body(UPS_T + 40)["ok"])       # still inside the 120 s window
        finally:
            stub.stop()
        reset()
        self.assertFalse(SRC.poll_ups("", now=UPS_T))
        self.assertEqual(SRC.ups_body(UPS_T)["reason"], "not configured")

    def test_no_addresses_in_the_body(self):
        self.poll(UPS_PROM, UPS_T + 5)
        txt = json.dumps(SRC.ups_body(UPS_T + 5))
        for rx in (EMAIL, IP4, MAC):
            self.assertEqual(rx.findall(txt), [])
        self.assertNotIn("pve1", txt)                            # the instance label is not forwarded


import importlib.util  # noqa: E402

HAVE_FLASK = importlib.util.find_spec("flask") is not None


@unittest.skipUnless(HAVE_FLASK, "flask not installed")
class Routes(unittest.TestCase):
    def test_route(self):
        before = set(sys.modules)                 # real Flask must not leak into test_tour's faked flask
        from flask import Flask
        reset()
        self.addCleanup(lambda: [sys.modules.pop(k, None) for k in set(sys.modules) - before])
        app = Flask("t")
        SRC.install(app)
        r = app.test_client().get("/api/ups")
        self.assertEqual((r.status_code, r.headers["Cache-Control"]), (200, "no-store"))
        schema_ups(self, r.get_json())
        self.assertFalse(r.get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
