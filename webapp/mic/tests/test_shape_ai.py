"""양 모르는 AI(모양): 가루 양과 무관하게 '섞인 모양'이면 멈춤."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "inductrl_stirctl"))

import shape_ai as sa
from autoctl import AutoControl, control_settings
from inductrl import db as stir_db
from local_server import normalize_command, start_block_reason
from tests.test_autoctl import Clock, FakeDb, Pwm


def add_running(db, bid, level, pause_at=60, end=100, pause=True):
    db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?,?,?,?,?)",
               (bid, "caco3_top", "observe", "launch", None, "t", "done", "{}", "h", "CANCELLED"))
    for kind, t in ((("paused", pause_at),) if pause else ()):
        db.execute("INSERT INTO events(batch_id,event_type,at_utc,monotonic_s,elapsed_s,detail_json) "
                   "VALUES (?,?,?,?,?,?)", (bid, kind, "t", t, t, json.dumps({"count": 1, "motor_off": True})))
    db.execute("INSERT INTO events(batch_id,event_type,at_utc,monotonic_s,elapsed_s,detail_json) VALUES (?,?,?,?,?,?)",
               (bid, "run_summary", "t", end, end, json.dumps({"control_mode": "fixed", "material": "caco3_top"})))
    for t in range(end):
        v = level + (2.0 - level) * max(0.0, 1 - t / 40.0) + (0.002 if t % 2 else 0)  # 40초 동안 내려가고 평평
        db.execute("INSERT INTO readings(batch_id,seq,channel,collected_at_utc,monotonic_s,elapsed_s,value,status)"
                   " VALUES (?,?,?,?,?,?,?,?)", (bid, t, "turbidity_top", "t", t, t, v, "OK"))
    db.commit()


class Train(unittest.TestCase):
    def test_learns_relative_limits_from_running_pauses(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "d.sqlite3")
            db = stir_db.connect(path)
            for i, lvl in enumerate((1.0, 0.6, 1.4)):
                add_running(db, "r{}".format(i), lvl)
            db.close()
            out = sa.train(path, str(Path(tmp) / "ml_model.json"))
            m = sa.load(str(Path(tmp) / "ml_model.json"))
            self.assertTrue(out["ok"])
            self.assertTrue(m["learned"])
            self.assertEqual((m["runs"], m["stops"], m["drifts"]), (3, 3, 3))
            self.assertLess(m["limits"]["slope"], sa.DEFAULTS["slope"])

    def test_stop_only_runs_count_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "d.sqlite3")
            db = stir_db.connect(path)
            for i, lvl in enumerate((1.0, 0.6, 1.4)):
                add_running(db, "s{}".format(i), lvl, end=80, pause=False)
            db.close()
            sa.train(path, str(Path(tmp) / "ml_model.json"))
            m = sa.load(str(Path(tmp) / "ml_model.json"))
            self.assertEqual((m["runs"], m["stops"], m["drifts"]), (3, 3, 0))
            self.assertTrue(m["learned"])

    def test_no_data_uses_defaults(self):
        self.assertEqual(sa.fit([], []), sa.DEFAULTS)


class Control(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock, self.store, self.pwm = Clock(), FakeDb(), Pwm()
        self.values = []
        self.store.cycle_points = lambda bid, a, b: [(t, v) for t, v in self.values if a <= t < b]
        self.ctrl = AutoControl(pwm=self.pwm, db=self.store, settings=control_settings({}), clock=self.clock,
                                model_path=str(Path(tmp.name) / "ml_model.json"))

    def start(self, grams=0):
        payload = normalize_command({"action": "START", "material": "caco3", "water_l": 1, "solute_g": grams,
                                     "control_mode": "ai_shape"})["payload"]
        self.assertTrue(payload["shape_ai"])
        self.assertIsNone(start_block_reason(payload, {}))     # 맹물·기준값 없어도 시작
        self.ctrl.begin("b", payload)
        self.t0 = self.clock.t

    def run_trace(self, fn, seconds):
        done = None
        for _ in range(seconds):
            t = self.clock.t
            self.values.append((t, fn(t - self.t0)))
            self.clock.t += 1
            self.store.seq += 1
            done = self.ctrl.step()
            if done:
                return done
        return done

    def test_stops_when_flat_regardless_of_level(self):
        for level in (0.4, 2.2):           # 아주 탁함 / 조금 탁함 — 양 모름
            self.setUp()
            self.start()
            done = self.run_trace(lambda s, L=level: L + max(0.0, 1 - s / 40.0) * 1.0, 200)
            self.assertEqual(done["reason"], "shape_mixed")
            stop = self.ctrl.summary()["on_s"]
            self.assertGreater(stop, 40)
            self.assertLess(stop, 60)
            self.assertEqual(self.ctrl.summary()["quality"], "ok")

    def test_keeps_stirring_while_still_changing_then_max_time(self):
        self.ctrl.s["max_run_seconds"] = 90
        self.start()
        done = self.run_trace(lambda s: 3.0 - 0.02 * s, 200)   # 계속 내려감
        self.assertEqual(done["reason"], "max_run_time")
        self.assertEqual(self.ctrl.summary()["quality"], "fail")

    def test_settles_after_stop_is_fail(self):
        self.start()
        done = self.run_trace(lambda s: 1.0 if s < 45 else 1.0 + 0.01 * (s - 45), 200)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertEqual(self.ctrl.summary()["quality"], "fail")
        self.assertEqual(self.pwm.speeds, [])     # 확인 중 다시 켜지 않음

    def test_cold_water_waits_longer(self):
        self.ctrl._latest_temp = lambda: (15.0, "test")          # 25 °C 보다 10도 낮음 → +15초
        self.start()
        self.run_trace(lambda s: 1.0, 40)
        self.assertFalse(self.ctrl.stop_sent)
        self.assertEqual(self.ctrl.shape["min_stir_s"], 45.0)

    def test_unsteady_power_blocks_stop(self):
        self.ctrl._power_stats = lambda now: (0.0, {"var": 0.3})
        self.start()
        self.run_trace(lambda s: 1.0, 80)
        self.assertFalse(self.ctrl.stop_sent)
        self.assertIn("전력", self.ctrl.shape["message"])

    def test_min_stir(self):
        self.start()
        self.run_trace(lambda s: 1.0, 25)
        self.assertFalse(self.ctrl.stop_sent)


if __name__ == "__main__":
    unittest.main()
