"""실험 결과 화면·CSV·비교·설정 저장, 가짜 ADAM 테스트 — 하드웨어 없이."""
import json
import os
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
STIRCTL = HERE.parent.parent / "inductrl_stirctl"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(STIRCTL))

import fake_adam  # noqa: E402
import results  # noqa: E402
from inductrl import db as stir_db  # noqa: E402
from inductrl.mbtcp import SimpleModbusTcpClient  # noqa: E402
from local_server import LocalQueue, LocalStore, ResultsContext, make_handler  # noqa: E402


def make_db(path):
    con = stir_db.connect(path)

    def batch(bid, created, material, mode, on_s, energy, reason, label=""):
        con.execute("INSERT INTO batches (batch_id, material, mode, start_trigger, created_at_utc, finished_at_utc, "
                    "config_json, config_hash, final_status) VALUES (?,?,?,?,?,?,?,?,?)",
                    (bid, material, "observe", "launch", created, created, "{}", "h", "AUTO_STOP_CONFIRMED"))
        summary = {"control_mode": mode, "material": material, "on_s": on_s, "energy_wh": energy,
                   "stop_reason": reason, "decided_at_s": 50.0, "label": label}
        con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES (?,?,?,?,?)",
                    (bid, "run_summary", created, on_s, json.dumps(summary)))
        for seq in range(3):
            for ch, val in (("conductivity", 1.0 + seq), ("temp_c", 23.0), ("motor_on", 1.0)):
                con.execute("INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, "
                            "value, unit, status) VALUES (?,?,?,?,?,?,?,?,?)",
                            (bid, seq, ch, created, seq * 0.5, seq * 0.5, val, "V", "OK"))

    batch("b-fixed", "2026-12-09T01:00:00Z", "saltwater", "fixed", 120.0, 0.8, "fixed_time")
    batch("b-rule", "2026-12-09T02:00:00Z", "saltwater", "rule", 60.0, 0.4, "mix_complete", label="1회차")
    con.commit()
    con.close()


class ResultsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "data.sqlite3")
        make_db(self.db)

    def test_runs_and_comparison(self):
        runs = results.list_runs(self.db)
        self.assertEqual([r["id"] for r in runs], ["b-rule", "b-fixed"])
        self.assertEqual(runs[0]["label"], "1회차")
        cmp = {c["material"]: c for c in results.compare(runs)}
        self.assertEqual(cmp["saltwater"]["time_saved_pct"], 50.0)
        self.assertEqual(cmp["saltwater"]["energy_saved_pct"], 50.0)
        self.assertNotIn("caco3", cmp)

    def test_csv_is_wide_by_seq(self):
        text = results.batch_csv(self.db, "b-rule")
        self.assertTrue(text.startswith("\ufeff"))
        lines = text.lstrip("\ufeff").splitlines()
        self.assertTrue(lines[0].startswith("경과 시간 (초),시각 (한국),상부 탁도 (V),전도도 (V),온도 (°C),모터 전력 (W"))
        self.assertEqual(len(lines), 4)
        self.assertIn(",3.0,23.0,,1,", lines[3])
        self.assertIsNone(results.batch_csv(self.db, "nope"))

    def test_nullable_target_and_hint(self):
        cfg_path = os.path.join(self.dir, "c.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"decision": {"caco3_top": {"turbidity_top_min": 1.0}}, "control": {}}, fh)
        ok, _ = results.save_settings(cfg_path, {"turbidity_top_min": "", "clear_water_v": "4.1"})
        self.assertTrue(ok)
        cfg = json.load(open(cfg_path))
        self.assertIsNone(cfg["decision"]["caco3_top"]["turbidity_top_min"])
        self.assertEqual(cfg["control"]["clear_water_v"], 4.1)
        runs = [{"control_mode": "rule", "stop_turbidity_v": 2.0, "id": "a"},
                {"control_mode": "fixed", "stop_turbidity_v": 3.5, "id": "b", "label": "", "created_at": "", "on_s": 40}]
        self.assertEqual(results.running_hint(runs)["stop_turbidity_v"], 3.5)

    def test_rename_and_delete(self):
        ok, _ = results.rename_batch(self.db, "b-rule", "  첫 실험  ")
        self.assertTrue(ok)
        self.assertEqual(results.list_runs(self.db)[0]["label"], "첫 실험")
        self.assertIn("첫 실험", results.summary_csv(self.db))
        ok, _ = results.delete_batch(self.db, "b-fixed")
        self.assertTrue(ok)
        self.assertEqual([r["id"] for r in results.list_runs(self.db)], ["b-rule"])
        self.assertIsNone(results.batch_csv(self.db, "b-fixed"))

    def test_save_settings_validates_and_writes(self):
        cfg_path = os.path.join(self.dir, "cfg.json")
        with open(cfg_path, "w") as fh:
            json.dump({"decision": {"saltwater": {"conductivity_max_range": 0.05}}, "control": {}}, fh)
        ok, msg = results.save_settings(cfg_path, {"conductivity_max_range": "0.08", "max_run_seconds": "90"})
        self.assertTrue(ok, msg)
        cfg = json.load(open(cfg_path))
        self.assertEqual(cfg["decision"]["saltwater"]["conductivity_max_range"], 0.08)
        self.assertEqual(cfg["control"]["max_run_seconds"], 90.0)
        ok, msg = results.save_settings(cfg_path, {"max_run_seconds": "-3"})
        self.assertFalse(ok)
        ok, msg = results.save_settings(cfg_path, {"hold_seconds": "abc"})
        self.assertFalse(ok)

    def test_save_settings_against_real_site_config(self):
        src = STIRCTL / "config.site.json"
        cfg_path = os.path.join(self.dir, "site.json")
        with open(str(src), encoding="utf-8") as fh, open(cfg_path, "w", encoding="utf-8") as out:
            out.write(fh.read())
        validator = results.stirctl_validator(str(STIRCTL))
        ok, msg = results.save_settings(cfg_path, {"window_seconds": "12", "motor_rated_w": "30"}, validator)
        self.assertTrue(ok, msg)
        self.assertEqual(results.current_settings(cfg_path)["window_seconds"], 12.0)

    def test_page_renders(self):
        page = results.render_page(results.list_runs(self.db), {"fixed_seconds": 120})
        self.assertIn("50.0% 절약", page)
        self.assertIn("/api/csv?id=b-rule", page)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "data.sqlite3")
        make_db(self.db)
        self.cfg = os.path.join(self.dir, "cfg.json")
        with open(self.cfg, "w") as fh:
            json.dump({"decision": {"window_seconds": 10}, "control": {"fixed_seconds": 120}}, fh)
        ctx = ResultsContext(self.db, self.cfg, "/nonexistent")
        ctx.validator = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(LocalQueue(), LocalStore(self.db), ctx))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:{}".format(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_routes(self):
        with urllib.request.urlopen(self.base + "/") as r:
            self.assertIn('href="/results"', r.read().decode("utf-8"))
        with urllib.request.urlopen(self.base + "/results") as r:
            self.assertIn("실험 결과", r.read().decode("utf-8"))
        with urllib.request.urlopen(self.base + "/api/csv?id=b-fixed") as r:
            self.assertIn("attachment", r.headers["Content-Disposition"])
        with urllib.request.urlopen(self.base + "/api/results") as r:
            body = json.loads(r.read().decode("utf-8"))
            self.assertEqual(body["compare"][0]["time_saved_pct"], 50.0)
        req = urllib.request.Request(self.base + "/api/settings", data=b"max_run_seconds=60&window_seconds=",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req) as r:
            self.assertIn("저장했습니다", r.read().decode("utf-8"))
        self.assertEqual(json.load(open(self.cfg))["control"]["max_run_seconds"], 60.0)


class FakeAdamTests(unittest.TestCase):
    def test_coil_on_makes_values_settle(self):
        clock = [0.0]
        plant = fake_adam.FakePlant(clock=lambda: clock[0], seed=1)
        server = fake_adam.make_server(plant, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = SimpleModbusTcpClient("127.0.0.1", server.server_address[1], timeout=2)
            self.assertTrue(client.connect())
            before = client.read_input_registers(2, count=2, slave=1).registers
            cond0 = struct.unpack(">f", struct.pack(">HH", *before))[0]
            self.assertAlmostEqual(cond0, 1.0, delta=0.02)
            setter = getattr(client, "write_coil")
            self.assertFalse(setter(2, True, slave=1).isError())
            self.assertEqual(client.read_coils(2, count=1, slave=1).bits[0], True)
            clock[0] = 200.0
            vals = []
            for _ in range(10):
                regs = client.read_input_registers(2, count=2, slave=1).registers
                vals.append(struct.unpack(">f", struct.pack(">HH", *regs))[0])
            self.assertAlmostEqual(sum(vals) / len(vals), 2.5, delta=0.02)
            self.assertLess(max(vals) - min(vals), 0.05)
            client.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_fake_temp(self):
        t = fake_adam.FakeTemp()
        value, at, raw = t.latest()
        self.assertTrue(20 < value < 26)
        self.assertIn("TEMP", raw)


if __name__ == "__main__":
    unittest.main()
