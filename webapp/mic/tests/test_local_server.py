"""오프라인 로컬 서버(local_server) 테스트 — 표준 라이브러리만."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import Agent  # noqa: E402
from local_server import LocalQueue, LocalStore, make_handler, normalize_command  # noqa: E402
from tests.test_agent import FakePwm, FakeRunner  # noqa: E402


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class NormalizeTests(unittest.TestCase):
    def test_same_rules_as_web(self):
        self.assertEqual(normalize_command({"action": "stop"}), {"action": "STOP", "payload": {}})
        cmd = normalize_command({"action": "START", "material": "caco3", "control_mode": "ai",
                                 "target_rpm_pct": "72.4"})
        self.assertEqual(cmd["payload"]["target_rpm_pct"], 72)
        self.assertIsNone(normalize_command({"action": "START", "material": "sugar"}))
        self.assertIsNone(normalize_command({"action": "START", "material": "caco3", "water_l": 99}))


class LocalQueueTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.queue = LocalQueue(clock=self.clock)
        self.runner = FakeRunner()
        self.pwm = FakePwm()
        self.agent = Agent(queue=self.queue, runner=self.runner, pwm=self.pwm, mode="observe",
                           clock=self.clock, sleep=lambda _s: None, log=lambda _m: None)
        self.agent.start()

    def start(self, **extra):
        return self.queue.send(dict({"action": "START", "material": "saltwater", "control_mode": "rule"}, **extra))

    def test_start_runs_through_agent(self):
        status, body = self.start()
        self.assertEqual(status, 202)
        self.agent.tick()
        state = self.queue.status()
        self.assertEqual(state["mode"], "mic_local")
        self.assertTrue(state["running"])
        self.assertEqual(state["active"]["status"], "RUNNING")
        self.assertEqual(self.pwm.speeds, [60])
        self.assertEqual(self.start()[0], 409)              # 이미 운전 중

    def test_stop_wins_and_finishes(self):
        self.start()
        self.agent.tick()
        self.assertEqual(self.queue.send({"action": "STOP"})[0], 202)
        self.agent.tick()
        state = self.queue.status()
        self.assertFalse(state["running"])
        self.assertEqual([r["status"] for r in state["recent"]], ["COMPLETED", "COMPLETED"])

    def test_offline_agent_refuses_start(self):
        self.clock.t = 100.0
        status, body = self.start()
        self.assertEqual(status, 503)
        self.assertEqual(body["error"], "mic_offline")

    def test_pin(self):
        queue = LocalQueue(pin="1234", clock=self.clock)
        queue.heartbeat(state="idle")
        self.assertEqual(queue.send({"action": "STOP"})[0], 401)
        self.assertEqual(queue.send({"action": "STOP"}, pin="1234")[0], 202)


class HttpTests(unittest.TestCase):
    def setUp(self):
        stirctl = Path(__file__).resolve().parents[3] / "inductrl_stirctl"
        sys.path.insert(0, str(stirctl))
        from inductrl import db as db_mod
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "x.sqlite3")
        con = db_mod.connect(self.db)
        con.execute("INSERT INTO batches VALUES ('b1','caco3','observe','rpm',NULL,'2026-12-09T12:00:00Z',NULL,'{}','h','RUNNING')")
        con.execute("INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, value, unit, status) "
                    "VALUES ('b1', 1, 'turbidity_bottom', '2026-12-09T12:00:01Z', 1, 1.0, 2.31, 'V', 'OK')")
        con.execute("INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, value, unit, status) "
                    "VALUES ('b1', 1, 'temp_c', '2026-12-09T12:00:01Z', 1, 1.0, 22.5, '°C', 'OK')")
        con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) "
                    "VALUES ('b1','stop_requested','t', 40, '{\"reason\": \"mix_complete\"}')")
        con.commit()
        con.close()
        self.queue = LocalQueue()
        self.queue.heartbeat(state="idle")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.queue, LocalStore(self.db)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:{}".format(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as resp:
            return resp.status, resp.read()

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_snapshot_shape(self):
        status, raw = self.get("/api/snapshot")
        snap = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertTrue(snap["control_enabled"])
        live = snap["live"]
        self.assertEqual(live["id"], "b1")
        self.assertEqual(live["latest"]["turbidity_bottom"]["value"], 2.31)
        self.assertEqual(live["latest"]["temp_c"]["value"], 22.5)
        self.assertIn("temp_c", live["metrics"])
        self.assertEqual(live["events"][0]["detail"], "다 섞임 판정")

    def test_static_and_status(self):
        status, raw = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", raw.lower())
        state = json.loads(self.get("/api/command/status")[1])
        self.assertEqual(state["batch"]["id"], "b1")
        self.assertTrue(state["mic"]["online"])

    def test_sim_goes_to_browser_engine(self):
        code, body = self.post("/api/sim/start", {})
        self.assertEqual((code, body["error"]), (503, "sim_disabled"))

    def test_command_post(self):
        code, body = self.post("/api/command", {"action": "START", "material": "caco3"})
        self.assertEqual(code, 202)
        self.assertTrue(body["ok"])


if __name__ == "__main__":
    unittest.main()
