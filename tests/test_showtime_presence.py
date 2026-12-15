#!/usr/bin/env python3
"""showtime.py presence: empty_since / wake_id, fail-dark, and exactly one ntfy message after 15 min of
silence - sent to a stub ntfy server here, never a real topic.

    python3 tests/test_showtime_presence.py -v
"""
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import showtime as ST  # noqa: E402


class NtfyStub:
    def __init__(self):
        self.posts = []
        stub = self

        class Hd(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                stub.posts.append({"path": self.path, "headers": dict(self.headers), "body": self.rfile.read(n).decode()})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def reset(active=True, ts=None):
    now = time.time()
    with ST._lock:
        ST.PRESENCE.update({"active": active, "id": 0, "ts": now if ts is None else ts, "by": "test", "hold_until": 0.0})
        ST.EFF.update({"eff": active, "empty_since": None, "wake_id": 0})
        ST.SILENT.update({"notified": False, "sent": 0, "last_err": None})


class FailDark(unittest.TestCase):
    def test_stale_reading_keeps_last_state(self):
        reset(active=False, ts=time.time() - 7200)           # 2 h without a POST, last said "empty"
        self.assertFalse(ST.is_presence_active())             # no stale fail-open
        reset(active=True, ts=time.time() - 7200)
        self.assertTrue(ST.is_presence_active())

    def test_one_message_per_silence(self):
        sent = []
        reset(active=False)
        t0 = ST.PRESENCE["ts"]
        for s in range(0, 3600, 1):                          # one hour of silence, checked every second
            ST._silence_check(now=t0 + s, send=lambda silent: sent.append(silent))
            self.assertFalse(ST.is_presence_active(now=t0 + s))
        self.assertEqual(len(sent), 1)
        self.assertGreater(sent[0], ST.PRESENCE_SILENT_S)
        self.assertLess(sent[0], ST.PRESENCE_SILENT_S + 2)
        ST._set_presence(False, "test")                     # HA is back: the silence ends ...
        t1 = ST.PRESENCE["ts"]
        for s in range(0, 1000, 5):                          # ... and a later silence gets its own one message
            ST._silence_check(now=t1 + s, send=lambda silent: sent.append(silent))
        self.assertEqual(len(sent), 2)

    def test_failed_send_is_not_retried(self):
        reset()
        t0 = ST.PRESENCE["ts"]

        def boom(_):
            raise OSError("down")
        for s in range(900, 1200):
            ST._silence_check(now=t0 + s, send=boom)
        self.assertEqual((ST.SILENT["sent"], ST.SILENT["last_err"]), (0, "OSError"))

    def test_real_post_to_stub_ntfy(self):
        stub = NtfyStub()
        old = (ST.NTFY_URL, ST.NTFY_TOPIC, ST.NTFY_TOKEN)
        try:
            ST.NTFY_URL, ST.NTFY_TOPIC, ST.NTFY_TOKEN = stub.url, "dashboard", "tk_test_not_a_real_token"
            reset()
            t0 = ST.PRESENCE["ts"]
            for s in range(0, 1800, 10):
                ST._silence_check(now=t0 + s)
            self.assertEqual(len(stub.posts), 1)
            p = stub.posts[0]
            self.assertEqual(p["path"], "/dashboard")
            self.assertEqual(p["headers"].get("Title"), "Dashboard presence feed silent")
            self.assertEqual(p["headers"].get("Authorization"), "Bearer tk_test_not_a_real_token")
            self.assertIn("15 min", p["body"])
            self.assertNotIn("tk_test", p["body"])
        finally:
            ST.NTFY_URL, ST.NTFY_TOPIC, ST.NTFY_TOKEN = old
            stub.stop()


class Edges(unittest.TestCase):
    def test_empty_since_and_wake_id(self):
        reset(active=True)
        ST._set_presence(False, "test", 0)                   # explicit sleep: effective false at once
        b = ST._presence_body()
        self.assertFalse(b["effective"])
        self.assertAlmostEqual(b["empty_since"], time.time(), delta=1)
        self.assertEqual(b["wake_id"], 0)
        ST._set_presence(True, "test")
        b = ST._presence_body()
        self.assertTrue(b["effective"])
        self.assertEqual(b["wake_id"], 1)
        self.assertIsNotNone(b["empty_since"])                # when it last went false
        for k in ("active", "effective", "hold_s", "grace_s", "ts", "by", "id"):
            self.assertIn(k, b)

    def test_grace_expiry_is_an_edge(self):
        reset(active=True)
        ST._set_presence(True, "test", hold=2)
        ST._set_presence(False, "test")                      # still inside the hold: effective stays true
        self.assertTrue(ST._eff_update())
        later = time.time() + 3
        self.assertFalse(ST._eff_update(later))
        self.assertAlmostEqual(ST.EFF["empty_since"], later, delta=0.01)
        st = ST.presence_state()
        self.assertEqual(set(st), {"effective", "empty_since", "wake_id"})


if __name__ == "__main__":
    unittest.main()
