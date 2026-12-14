"""새 회차 학습과 MIC 제어. 모두 임시 DB와 모의 모터로 실행한다."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "inductrl_stirctl"))

import cycle_ai as ca
from agent import Agent
from autoctl import AutoControl, control_settings
from inductrl import db as stir_db
from local_server import LocalQueue, normalize_command
from tests.test_agent import FakeRunner
from tests.test_autoctl import Clock, FakeDb, Pwm

START = {"action": "START", "material": "caco3", "water_l": 1, "solute_g": 0.5, "control_mode": "ai_cycles"}
PAYLOAD = normalize_command(START)["payload"]


def add_run(db, bid, grams=.5, mode="fixed", reason="manual_or_exit", bad_stop=False, shift=0):
    db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?,?,?,?,?)",
               (bid, "caco3_top", "observe", "launch", None, "t", "done", "{}", "h", "CANCELLED"))
    def event(kind, t, **d):
        db.execute("INSERT INTO events(batch_id,event_type,at_utc,monotonic_s,elapsed_s,detail_json) "
                   "VALUES (?,?,?,?,?,?)", (bid, kind, "t", 100 + t + (0.4 if kind == "resumed" else 0),
                                            t, json.dumps(d)))
    event("paused", 10, count=1, motor_off=not bad_stop)
    event("resumed", 22, count=1)
    event("paused", 40, count=2, motor_off=True)
    event("run_summary", 46, control_mode=mode, material="caco3_top", water_l=1.0, solute_g=grams,
          pauses=2, resumes=1, stop_reason=reason)
    for t in range(46):
        # 중간 정지 구간, 재가동 직후, 잘못된 채널은 목표에 섞이지 않아야 한다.
        v = {10: 2, 11: 2, 20: 2.01, 21: 2.01, 40: 1.97, 41: 1.97}.get(t, 4.0)
        db.execute("INSERT INTO readings(batch_id,seq,channel,collected_at_utc,monotonic_s,elapsed_s,value,status)"
                   " VALUES (?,?,?,?,?,?,?,?)", (bid, t, "turbidity_top", "t", 100.2+t, t-0.55, v+shift, "OK"))
    db.commit()


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "data.sqlite3")
        self.model = str(Path(tmp.name) / "ml_model.json")
        self.db = stir_db.connect(self.path)
        self.addCleanup(self.db.close)
        add_run(self.db, "old")

    def train(self):
        ca.train(self.path, self.model)
        return ca.load(self.model)


class Training(Fixture):
    def test_rebuild_from_raw_without_duplicates_or_old_labels(self):
        Path(self.model).write_text('{"samples":9999}', encoding="utf-8")
        add_run(self.db, "timeout", reason="max_run_time")
        add_run(self.db, "ai", mode="ai")
        add_run(self.db, "bad", bad_stop=True)
        add_run(self.db, "zero", grams=0)
        a = self.train()
        self.assertEqual((a["runs"], a["pairs"]), (1, 1))
        self.assertEqual(a["profiles"], self.train()["profiles"])
        self.assertEqual(a["profiles"][0]["stages"][0]["b"][0], 2.01)
        self.assertNotIn("b", a["profiles"][0]["stages"][-1])
        add_run(self.db, "new", shift=.02)
        add_run(self.db, "other", grams=1, shift=.4)
        b = self.train()
        self.assertEqual(b["runs"], 3)
        self.assertAlmostEqual(ca.plan(self.model, PAYLOAD, {})["stages"][0]["a"][0], 2.01)
        self.assertEqual(json.loads(Path(self.model).read_text())["samples"], 9999)
        self.db.execute("DELETE FROM batches")
        self.db.commit()
        self.assertFalse(self.train()["profiles"])
        with self.assertRaises(ValueError):
            ca.plan(self.model, PAYLOAD, {})

    def test_missing_model_and_recipe_never_start(self):
        for grams in (.5, 1.0):
            q, pwm, runner = LocalQueue(), Pwm(), FakeRunner()
            ctrl = AutoControl(pwm=pwm, db=FakeDb(), settings=control_settings({}), model_path=self.model)
            agent = Agent(queue=q, runner=runner, pwm=pwm, mode="observe", control=ctrl, log=lambda _: None)
            agent.start()
            self.assertEqual(q.send(dict(START, solute_g=grams))[0], 202)
            agent.tick()
            self.assertFalse(pwm.speeds)
            self.assertFalse(runner.started)
            self.train()

    def test_first_last_and_safety_limit(self):
        row = [((2 - i * .01, .001), (2 - i * .01, .001)) for i in range(5)] + [((1.9, .001), None)]
        profile = ca.fit({(1, .5): [row]})[0]
        ca.path_for(self.model).write_text(json.dumps(dict(version=ca.VERSION, profiles=[profile],
                                                          engine="Python", trained_at="t")))
        for limit, order in [(0, [6]), (2, [1, 2, 6]), (5, [1, 2, 3, 4, 5, 6])]:
            p = ca.plan(self.model, PAYLOAD, {"max_restirs": limit})
            self.assertEqual([s["index"] for s in p["stages"]], order)
        with self.assertRaises(ValueError):
            ca.plan(self.model, dict(PAYLOAD, solute_g=.2), {})

    def test_no_overlap_or_stage_renumbering(self):
        marks = [("paused", 1, {"motor_off": True}), ("resumed", 4, {}),
                 ("paused", 8, {"motor_off": True}), ("resumed", 16, {}),
                 ("paused", 20, {"motor_off": True})]
        points = [(i, 2.0) for i in range(30)]
        run = ca.extract(points, marks, 24)
        self.assertIsNone(run[0])
        self.assertEqual(run[1][1][0], 2.0)
        self.assertFalse(ca.fit({(1, .2): [run]}))
        self.assertFalse(ca.window([(1, 1), (1, 1)], 0))
        self.assertFalse(ca.window([(1, 1), (1.5, float("nan"))], 0))
        self.assertFalse(ca.extract(points, marks[:-1], 24))

    def test_shorter_histories_keep_their_first_and_last(self):
        pair = ((2, .002), (2.01, .001))
        profile = ca.fit({(1, .5): [[pair, ((1.8, .001), None)],
                                    [pair, pair, ((1.9, .001), None)]]})[0]
        self.assertEqual([s["n"] for s in profile["stages"]], [2, 1, 2])
        self.assertAlmostEqual(profile["stages"][-1]["a"][0], 1.85)

    def test_tolerance_cannot_exceed_eight_percent(self):
        group = [[((v, .001), (v, .002)), ((v, .002), None)] for v in (1, 2, 3)]
        for s in ca.fit({(1, .5): group})[0]["stages"]:
            self.assertAlmostEqual(s["a"][1], .16)


class Motor(Fixture):
    def setUp(self):
        super().setUp()
        self.train()
        self.q, self.pwm, self.runner = LocalQueue(), Pwm(), FakeRunner()
        self.clock, self.store = Clock(), FakeDb()
        self.values = []
        self.store.cycle_points = lambda bid, a, b: [(t, v) for t, v in self.values if a <= t < b]
        self.ctrl = AutoControl(pwm=self.pwm, db=self.store, settings=control_settings({}),
                                clock=self.clock, model_path=self.model)
        self.agent = Agent(queue=self.q, runner=self.runner, pwm=self.pwm, mode="observe",
                           clock=self.clock, control=self.ctrl, log=lambda _: None)
        self.agent.start()
        self.pwm.stops = 0
        self.q.send(START)
        self.agent.tick()

    def feed(self, seconds, value):
        for _ in range(seconds):
            if value is not None:
                self.values.append((self.clock.t+.25, value))
            self.clock.t += 1
            self.store.seq += 1
            self.agent.tick()

    def result(self):
        return [d for name, d in self.store.events if name == "run_summary"][-1]

    def test_stop_restart_final_with_fresh_windows(self):
        self.store.candidate = {"verified": True}
        self.feed(10, 2.4)
        self.assertEqual(self.pwm.stops, 0)
        self.feed(4, 2)
        self.assertEqual(self.ctrl.phase, "verify")
        self.feed(6, 2)
        self.assertEqual(self.pwm.speeds, [60])
        self.feed(4, 2.01)
        self.assertEqual(self.pwm.speeds, [60, 60])
        self.feed(12, 1.97)
        self.feed(6, 1.97)
        result = self.result()
        self.assertEqual((result["stops"], result["restirs"]), (2, 1))
        self.assertEqual(result["stop_reason"], "cycle_matched")
        self.assertTrue(result["ai"]["matched"])
        self.assertIsNone(result["quality"])
        self.assertFalse(self.runner.alive())

    def test_off_window_mismatch_does_not_restart(self):
        self.feed(4, 2)
        self.feed(2, 2.1)
        self.assertEqual(self.result()["stop_reason"], "cycle_unconfirmed")
        self.assertEqual(self.pwm.speeds, [60])

    def test_queued_stop_preempts_matching_restart(self):
        self.feed(6, 2)
        self.feed(3, 2.01)
        self.q.send({"action": "STOP"})
        self.feed(1, 2.01)
        self.assertEqual(self.pwm.speeds, [60])
        self.assertFalse(self.runner.alive())

    def test_stale_data_during_pause(self):
        self.feed(4, 2)
        self.feed(3, None)
        self.assertEqual(self.result()["stop_reason"], "sensor_stale")
        self.assertEqual(self.pwm.speeds, [60])

    def test_unconfirmed_off_never_restarts(self):
        self.pwm.stop_ok = False
        self.feed(4, 2)
        self.assertEqual(self.result()["stop_reason"], "cycle_motor_error")
        self.assertEqual(self.pwm.speeds, [60])

    def test_flat_voltage_does_not_trigger_restart_even_in_overlapping_bands(self):
        self.ctrl.cycle.stage.update(b=[2, .10], delta=[0, .08])
        self.feed(30, 2)
        self.assertEqual(self.pwm.speeds, [60])
        self.assertEqual(self.ctrl.phase, "verify")

    def test_sensor_error_turns_off_without_rearming(self):
        def broken(*args):
            raise OSError("reader failed")
        self.store.progress = broken
        self.feed(2, 2)
        self.assertGreater(self.pwm.stops, 0)
        self.assertFalse(self.runner.alive())
        self.assertEqual(self.result()["stop_reason"], "cycle_interrupted")

    def test_wrong_stage_cannot_finish_by_count(self):
        self.feed(6, 2)
        self.feed(4, 2.01)
        self.feed(61, 2.1)
        self.assertEqual(self.result()["stop_reason"], "cycle_limit")
        self.assertFalse(self.result()["ai"]["matched"])

    def test_timeout_while_paused(self):
        self.ctrl.s["max_run_seconds"] = 8
        self.feed(6, 2)
        self.feed(3, 2.01)
        self.assertEqual(self.result()["stop_reason"], "max_run_time")
        self.assertEqual(self.pwm.speeds, [60])


class Graded(Motor):
    """회차 일치 뒤에도 RULE 과 같은 합격 확인(도달률 95~105% + 정지 후 30초 변화)."""

    def setUp(self):
        super().setUp()
        self.ctrl.ref = {"water_l": 1.0, "solute_g": 0.5, "turb_v": 1.97, "drift_v": 0.01}
        self.ctrl.clear_v = 4.0
        self.store.latest_value = lambda bid, ch, n=3: self.values[-1][1] if self.values else None

    def finish_cycles(self):
        self.store.candidate = {"verified": True}
        self.feed(10, 2.4)
        self.feed(4, 2)
        self.feed(6, 2)
        self.feed(4, 2.01)
        self.feed(12, 1.97)
        self.feed(6, 1.97)

    def test_matched_then_steady_counts_as_pass(self):
        self.finish_cycles()
        self.assertEqual(self.ctrl.phase, "cycle_post")
        self.assertTrue(self.runner.alive())
        self.feed(30, 1.975)
        result = self.result()
        self.assertEqual(result["stop_reason"], "cycle_matched")
        self.assertEqual(result["quality"], "ok")
        self.assertEqual(result["ai"]["quality"], "ok")
        self.assertEqual(self.pwm.speeds, [60, 60])   # 확인 중 모터를 다시 켜지 않음

    def test_matched_but_settles_fast_is_fail(self):
        self.finish_cycles()
        self.feed(30, 2.3)
        self.assertEqual(self.result()["quality"], "fail")
        self.assertFalse(self.result()["ai"]["matched"] is None)

    def test_cycle_limit_is_fail_when_reference_exists(self):
        self.feed(6, 2)
        self.feed(4, 2.01)
        self.feed(61, 2.1)
        self.assertEqual(self.result()["quality"], "fail")

    # 기준값이 있으면 회차 일치 직후 바로 끝나지 않고 30초 확인으로 이어진다(위 합격 테스트가 대신함).
    test_stop_restart_final_with_fresh_windows = test_matched_then_steady_counts_as_pass

    def test_begin_loads_reference_and_clear_value(self):
        s = control_settings({})
        s.update(clear_water_v=4.0, references=[{"water_l": 1.0, "solute_g": 0.5, "turb_v": 1.97, "drift_v": 0.01}])
        ctrl = AutoControl(pwm=Pwm(), db=FakeDb(), settings=s, clock=Clock(), model_path=self.model)
        ctrl.begin("b2", dict(PAYLOAD))
        self.assertIsNotNone(ctrl.cycle)
        self.assertEqual((ctrl.clear_v, ctrl.ref["turb_v"]), (4.0, 1.97))
