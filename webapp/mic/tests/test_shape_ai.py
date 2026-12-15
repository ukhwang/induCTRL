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
    def test_power_trained_classifier_falls_back_to_saved_turbidity_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "ml_model.json")
            model = {"version": sa.VERSION, "limits": {"spread": 0.025},
                     "clf": {"mean": [-4, -3, 0.0, 1.0]}, "clf_info": {"samples": 50}}
            sa.path_for(path).write_text(json.dumps(model))
            self.assertIsNone(sa.classifier(path))
            self.assertIsNone(sa.load(path)["clf_info"])
            self.assertEqual(sa.limits(path)["spread"], 0.025)
            model["clf"]["mean"][3] = 0.0
            sa.path_for(path).write_text(json.dumps(model))
            self.assertEqual(sa.classifier(path), model["clf"])

    def test_shape_input_ignores_power(self):
        f = {"slope": 0.01, "spread": 0.02}
        self.assertEqual(sa.to_x(f, None), sa.to_x(f, 1.5))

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

    def test_early_limit_requires_three_distinct_runs_of_same_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "d.sqlite3")
            db = stir_db.connect(path)
            for i, grams in enumerate((3, 3, 3, 1, 1)):
                bid = "dose{}".format(i)
                add_running(db, bid, 1.0)
                meta = dict(control_mode="fixed", material="caco3_top", water_l=1, solute_g=grams)
                db.execute("UPDATE events SET detail_json=? WHERE event_type='run_summary' AND batch_id=?",
                           (json.dumps(meta), bid))
            db.commit()
            db.close()
            mp = str(Path(tmp) / "ml_model.json")
            sa.train(path, mp)
            self.assertEqual(set(sa.load(mp)["early_limits"]), {"all", "1.000|3.00"})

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
        lim = sa.fit({})
        self.assertEqual((lim["slope"], lim["spread"], lim["drift"]), (0.02, 0.04, 0.05))
        self.assertAlmostEqual(lim["restart"], 0.10)
        self.assertEqual(lim["restir_s"], 30.0)

    def test_learns_restart_from_operator_and_counts_reference_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "d.sqlite3")
            db = stir_db.connect(path)
            for i in range(3):
                bid = "p{}".format(i)
                db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (bid, "caco3_top", "observe", "launch", None, "t", "done", "{}", "h", "CANCELLED"))
                for kind, t in (("paused", 50), ("resumed", 70), ("paused", 95)):
                    db.execute("INSERT INTO events(batch_id,event_type,at_utc,monotonic_s,elapsed_s,detail_json) "
                               "VALUES (?,?,?,?,?,?)", (bid, kind, "t", t, t, "{}"))
                db.execute("INSERT INTO events(batch_id,event_type,at_utc,monotonic_s,elapsed_s,detail_json) "
                           "VALUES (?,?,?,?,?,?)", (bid, "run_summary", "t", 130, 130,
                                                    json.dumps({"control_mode": "fixed", "material": "caco3_top"})))
                for t in range(130):
                    v = 1.0 + (0.012 * (t - 50) if 50 <= t < 70 else 0.0)   # 멈추면 20초에 24% 올라감
                    db.execute("INSERT INTO readings(batch_id,seq,channel,collected_at_utc,monotonic_s,elapsed_s,value,status)"
                               " VALUES (?,?,?,?,?,?,?,?)", (bid, t, "turbidity_top", "t", t, t, v, "OK"))
            add_running(db, "ref", 1.0)
            db.execute("UPDATE events SET detail_json=? WHERE batch_id='ref' AND event_type='run_summary'",
                       (json.dumps({"control_mode": "fixed", "material": "caco3_top", "purpose": "reference"}),))
            db.commit()
            db.close()
            out = sa.train(path, str(Path(tmp) / "ml_model.json"))
            m = sa.load(str(Path(tmp) / "ml_model.json"))
            self.assertEqual((m["runs"], m["ref_runs"], m["restarts"]), (3, 1, 3))
            self.assertAlmostEqual(m["limits"]["restart"], 0.215, places=2)
            self.assertEqual(m["limits"]["restir_s"], 25.0)
            self.assertIn("기준 실험 1회", out["message"])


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

    def test_late_change_is_recorded_separately_after_last_stop(self):
        self.start()
        self.ctrl.s["shape_max_restarts"] = 0
        self.run_trace(lambda s: 1.16 if self.ctrl.stop_sent and self.clock.t - self.ctrl.stopped_at > 15 else 1, 100)
        result = self.ctrl.summary()
        self.assertEqual(result["quality"], "ok")
        self.assertAlmostEqual(result["ai"]["drift_10s"], 0)
        self.assertAlmostEqual(result["ai"]["drift_30s"], 0.16)

    def test_early_instability_not_erased_by_later_recovery(self):
        self.start()
        self.ctrl.s["shape_max_restarts"] = 0
        self.run_trace(lambda s: 1.16 if self.ctrl.stop_sent and 7 <= self.clock.t - self.ctrl.stopped_at < 11 else 1, 100)
        self.assertEqual(self.ctrl.summary()["quality"], "fail")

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

    def test_settles_after_stop_restirs_then_fails_at_limit(self):
        self.start()
        stop_at = []
        def trace(sec):
            # 모터가 꺼져 있으면 가라앉아서 계속 올라감, 켜져 있으면 1.0 근처
            off = self.ctrl.stop_sent and self.ctrl.phase != "restir"
            if off and (not stop_at or stop_at[-1] is None):
                stop_at.append(sec)
            if not off and stop_at and stop_at[-1] is not None:
                stop_at.append(None)
            last = next((x for x in reversed(stop_at) if x is not None), None)
            return 1.0 + (0.02 * (sec - last) if off and last is not None else 0.0)
        done = self.run_trace(trace, 400)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertEqual(self.ctrl.restirs, 5)                 # 멈췄다 돌기 반복, 최대 5번
        self.assertEqual(len(self.pwm.speeds), 5)
        self.assertEqual(self.ctrl.motor_stops, 6)
        self.assertEqual(self.ctrl.summary()["quality"], "fail")
        self.assertGreater(self.ctrl.summary()["restir_extra_s"], 0)

    def test_third_restart_requires_larger_relative_and_absolute_change(self):
        for level, change in ((1.0, 0.06), (0.4, 0.04)):
            with self.subTest(level=level):
                self.setUp()
                self.start()

                def trace(sec):
                    off = self.ctrl.stop_sent and self.ctrl.phase != "restir"
                    return level + change if off else level

                done = self.run_trace(trace, 300)
                self.assertEqual(done["reason"], "shape_mixed")
                self.assertEqual(self.ctrl.restirs, 2)
                self.assertEqual(self.ctrl.summary()["quality"], "fail")

    def test_change_over_limit_restirs_briefly_instead_of_fail(self):
        self.start()
        # 멈춘 뒤 6% 변함(허용 5% 초과) → 불합격으로 끝내지 않고 짧게 다시 교반 → 안정되면 바로 멈춤 → 합격
        done = self.run_trace(lambda s: 1.0 if s < 40 else 1.0 + min(0.06, 0.006 * (s - 40)), 300)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertEqual(self.ctrl.restirs, 1)
        self.assertLessEqual(self.ctrl.summary()["restir_extra_s"], 15)   # 짧게(10초 + 확인 3초)
        self.assertEqual(self.ctrl.summary()["quality"], "ok")

    def test_change_within_limit_does_not_restart(self):
        self.start()
        done = self.run_trace(lambda s: 1.0 if s < 40 else 1.0 + min(0.03, 0.003 * (s - 40)), 300)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertEqual(self.ctrl.restirs, 0)
        self.assertEqual(self.pwm.speeds, [])
        self.assertEqual(self.ctrl.summary()["quality"], "ok")

    def settle_trace(self, level, rate):
        """모터가 꺼지면 가라앉아 rate V/초로 올라가고, 켜면 3초 만에 level 로 돌아옴."""
        st = {"off": None, "on": None, "v": level}
        def trace(sec):
            off = self.ctrl.stop_sent and self.ctrl.phase != "restir"
            if off:
                st["on"] = None
                st["off"] = sec if st["off"] is None else st["off"]
                return level + rate * (sec - st["off"])
            if st["off"] is not None:
                st["on"], st["off"] = sec, None
            if st["on"] is not None:
                return max(level, level + rate * 30 - (sec - st["on"]) * 0.1)
            return level
        return trace

    def test_low_level_noise_does_not_restir(self):
        self.start()
        # 3 g 처럼 탁도가 0.76 V 로 낮음: 멈춘 뒤 0.02 V(2.6%) 변화는 잡음 → 다시 안 돌림, 합격
        done = self.run_trace(lambda s: 0.76 if s < 40 else 0.76 + min(0.02, 0.002 * (s - 40)), 300)
        self.assertEqual(self.ctrl.restirs, 0)
        self.assertEqual(self.ctrl.summary()["quality"], "ok")

    def test_restir_stops_when_back_to_mixed_level(self):
        self.start()
        done = self.run_trace(self.settle_trace(0.76, 0.004), 600)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertGreaterEqual(self.ctrl.restirs, 1)
        per = self.ctrl.summary()["restir_extra_s"] / self.ctrl.restirs
        self.assertLessEqual(per, 14)          # 한 번에 10초 + 확인 3초 정도로 짧게

    def test_restir_then_stays_mixed_passes(self):
        self.start()
        done = self.run_trace(lambda s: 1.0 if s < 45 else (1.2 if s < 52 else 1.0), 300)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertEqual(self.ctrl.restirs, 1)
        self.assertEqual(self.ctrl.summary()["quality"], "ok")

    def test_cold_water_waits_longer(self):
        self.ctrl._latest_temp = lambda: (15.0, "test")          # 25 °C 보다 10도 낮음 → +15초
        self.start()
        self.run_trace(lambda s: 1.0, 40)
        self.assertFalse(self.ctrl.stop_sent)
        self.assertEqual(self.ctrl.shape["min_stir_s"], 45.0)

    def test_unsteady_power_does_not_block_stop(self):
        self.ctrl._power_stats = lambda now: (0.0, {"var": 0.3})   # 전력이 출렁여도(보조) 탁도만 보고 멈춤
        self.start()
        self.run_trace(lambda s: 1.0, 80)
        self.assertTrue(self.ctrl.stop_sent)

    def test_min_stir(self):
        self.start()
        self.run_trace(lambda s: 1.0, 25)
        self.assertFalse(self.ctrl.stop_sent)


if __name__ == "__main__":
    unittest.main()


class UnknownAmount(Control):
    def test_ai_without_amount_records_unknown(self):
        payload = normalize_command({"action": "START", "material": "caco3", "water_l": 1, "solute_g": 0,
                                     "control_mode": "ai_shape", "amount_unknown": True})["payload"]
        self.assertTrue(payload["amount_unknown"])
        self.assertIsNone(start_block_reason(payload, {}))
        self.ctrl.begin("b", payload)
        self.t0 = self.clock.t
        self.run_trace(lambda s: 1.0 + max(0.0, 1 - s / 40.0), 200)
        summary = self.ctrl.summary()
        self.assertIsNone(summary["water_l"])
        self.assertIsNone(summary["solute_g"])
        self.assertTrue(summary["amount_unknown"])
        import results
        runs = [{"control_mode": "ai", "has_summary": True, "water_l": None, "solute_g": None}]
        results._auto_names(runs)
        self.assertEqual(runs[0]["auto_name"], "AI 양 모름_1")


class Classifier(unittest.TestCase):
    def test_learns_mixed_probability_and_controls_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "d.sqlite3")
            db = stir_db.connect(path)
            for i, lvl in enumerate((1.0, 0.6, 1.4, 0.9)):
                add_running(db, "r{}".format(i), lvl, pause_at=70, end=110)
            db.close()
            mp = str(Path(tmp) / "ml_model.json")
            out = sa.train(path, mp)
            m = sa.load(mp)
            self.assertIsNotNone(m["clf"])
            self.assertGreaterEqual(m["clf_info"]["pos"], 4)
            self.assertIsNotNone(m["clf_info"]["accuracy"])
            self.assertIn("정확도", out["message"])
            flat = sa.features([(t, 1.0 + (0.002 if t % 2 else 0)) for t in range(60)], 59)
            moving = sa.features([(t, 2.0 - 0.02 * t) for t in range(60)], 59)
            self.assertGreater(sa.prob(m["clf"], flat, None), sa.prob(m["clf"], moving, None))
            self.assertTrue(sa.mixed(flat, sa.limits(mp), m["clf"], None))
            self.assertFalse(sa.mixed(moving, sa.limits(mp), m["clf"], None))

    def test_thorough_long_runs_still_learn_flat_is_mixed(self):
        # 오래 꼼꼼히 돌린 실험(40초에 이미 평평, 180초에 멈춤): 평평한 앞부분을 '아직' 으로 배우면 안 됨
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "d.sqlite3")
            db = stir_db.connect(path)
            for i, lvl in enumerate((1.0, 0.6, 1.4, 0.9)):
                add_running(db, "r{}".format(i), lvl, pause_at=180, end=220)
            db.close()
            mp = str(Path(tmp) / "ml_model.json")
            sa.train(path, mp)
            m = sa.load(mp)
            lim = sa.limits(mp)
            flat = sa.features([(t, 1.0 + (0.002 if t % 2 else 0)) for t in range(60)], 59)
            if m["clf"] is not None:
                self.assertTrue(sa.mixed(flat, lim, m["clf"], None))
            self.assertEqual(m["human_stop_s"], 180)
            data = sa.collect(path)
            neg = [x for _, x, y in data["samples"] if y == 0]
            self.assertTrue(neg)                              # 원래는 평평한 '아직' 이 많음
            self.assertTrue(any(sa.rule_mixed_x(x, lim) for x in neg))

    def test_rule_assist_stops_when_network_hesitates(self):
        c = Control("test_min_stir")
        c.setUp()
        c.start()
        c.ctrl.shape["clf"] = {"mean": [0, 0, 0, 0], "std": [1, 1, 1, 1], "weights": [0, 0, 0, 0], "bias": -3.0}
        done = c.run_trace(lambda s: 1.0 + max(0.0, 1 - s / 40.0), 200)
        self.assertEqual(done["reason"], "shape_mixed")
        self.assertLess(c.ctrl.summary()["on_s"], 90)         # 10분 끝까지 안 돌고 멈춤

    def test_too_few_samples_no_classifier(self):
        self.assertIsNone(sa.train_classifier([("a", [0, 0, 0, 0], 1)]))
