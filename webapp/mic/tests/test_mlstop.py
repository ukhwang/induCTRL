"""AI 지도학습: 멈춤마다 샘플 · '멈춘 뒤 유지' 정답 · 학습(데이터 부족/한쪽뿐) · AI 정지 · 다시 교반 5번 · 재교반 최대 도달."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
STIRCTL = HERE.parent.parent / "inductrl_stirctl"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(STIRCTL))

import mlstop  # noqa: E402
from agent import Agent  # noqa: E402
from autoctl import AutoControl, control_settings  # noqa: E402
from inductrl import db as stir_db  # noqa: E402
from tests.test_agent import FakeQueue, FakeRunner  # noqa: E402
from tests.test_autoctl import Clock, FakeDb, Pwm  # noqa: E402


# --------------------------------------------------------------------------- #
# 학습 데이터: 가짜 SQLite 기록
# --------------------------------------------------------------------------- #
REF = {"turb_v": 2.0, "drift_v": 0.05}     # 기준값 2.0 V, 멈춘 뒤 30초 변화 0.05 V → 허용 0.075 V


def add_run(con, bid, stops, solute=100.0, mode="fixed", ref=True):
    """stops = [(멈춘 시각, 다시 켠 시각 또는 None, 멈춘 뒤 탁도 변화 V)].
    맹물 4.0 V, 기준 2.0 V. 처음 40초 동안 3.0 → 2.0 V 로 내려감(15초에 멈추면 도달률 약 69 %)."""
    con.execute("INSERT INTO batches (batch_id, material, mode, start_trigger, created_at_utc, finished_at_utc, "
                "config_json, config_hash, final_status) VALUES (?,?,?,?,?,?,?,?,?)",
                (bid, "caco3_top", "observe", "launch", "t-" + bid, "t", "{}", "h", "AUTO_STOP_CONFIRMED"))
    end = max((b or a + 35) for a, b, _ in stops)
    t = 0.0
    while t <= end:
        drop = 0.0
        for a, b, d in stops:
            if a < t <= (b if b is not None else end):
                drop = d * min(1.0, (t - a) / 3.0)          # 멈추면 3초 동안 d 만큼 떨어짐
        wobble = 0.002 * ((int(t) % 3) - 1)
        con.execute("INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, raw_json, "
                    "value, unit, status) VALUES (?,?,?,?,?,?,?,?,?,'OK')",
                    (bid, int(t), "turbidity_top", "t", t, t, "null",
                     2.0 + max(0.0, 1.0 - t / 40.0) - drop + wobble, "V"))
        t += 1.0
    for a, b, _ in stops:
        con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES (?,?,?,?,?)",
                    (bid, "paused", "t", a, "{}"))
        if b is not None:
            con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES (?,?,?,?,?)",
                        (bid, "resumed", "t", b, "{}"))
    summary = {"control_mode": mode, "material": "caco3_top", "water_l": 1.0, "solute_g": solute,
               "stop_reason": "manual_or_exit", "on_s": 60}
    if ref:
        summary.update(reference=dict(REF), clear_v=4.0)
    con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES (?,?,?,?,?)",
                (bid, "run_summary", "t", end, json.dumps(summary)))


def make_db(runs, ref=True):
    path = os.path.join(tempfile.mkdtemp(), "d.sqlite3")
    con = stir_db.connect(path)
    for bid, stops in runs:
        add_run(con, bid, stops, ref=ref)
    con.commit()
    con.close()
    return path


class SampleTests(unittest.TestCase):
    def test_each_stop_is_one_sample_with_10s_label(self):
        path = make_db([("b1", [(15, 50, 0.8), (70, 105, 0.05), (120, None, 0.05)])])
        samples = mlstop.collect(path)
        self.assertEqual(len(samples), 3)
        self.assertEqual([s["label"] for s in samples], [0, 1, 1])     # 15초: 도달률 69 % → 불합격
        self.assertEqual(samples[0]["allow"], 0.075)
        self.assertGreater(samples[0]["reach_rate"], 105)
        self.assertEqual(mlstop.FEATURES, ("reach_dev", "turb_range", "turb_slope"))
        self.assertAlmostEqual(samples[1]["features"][0], 0.0, delta=0.5)    # |100 − 도달률|
        self.assertGreater(samples[0]["features"][0], 25)

    def test_restart_is_boundary_not_failure_label(self):
        path = make_db([("b", [(50, 59, 0), (70, 84, 0), (100, 118, .3)])])
        samples = mlstop.collect(path)
        self.assertEqual([(s["at_s"], s["label"]) for s in samples], [(50, 1), (70, 1), (100, 0)])

    def test_late_restart_uses_only_pre_command_readings(self):
        path = make_db([("b", [(50, 70, 0), (90, None, 0)])])
        con = stir_db.connect(path)
        con.execute("UPDATE readings SET value=1.6 WHERE elapsed_s IN (68,69)")
        con.execute("UPDATE readings SET value=9 WHERE elapsed_s=70")
        con.commit()
        con.close()
        sample, final = mlstop.collect(path)
        self.assertEqual(sample["reach_rate"], 120)
        self.assertEqual(sample["label"], 0)
        self.assertEqual([label for _, label in sample["actions"]], [1, 0])
        self.assertIsNone(final["restart_s"])
        model_path = os.path.join(os.path.dirname(path), "restart.json")
        result = mlstop.train(path, model_path, min_samples=2, engine="logistic")
        self.assertEqual((result["resumes"], result["waits"]), (1, 2))
        self.assertIn("restart_model", mlstop.load(model_path))

    def test_reached_but_drifting_is_fail(self):
        path = make_db([("b1", [(70, None, 0.3)])])                    # 도달률 100 %, 30초에 0.3 V 변함
        s = mlstop.collect(path)[0]
        self.assertAlmostEqual(s["reach_rate"], 115.0, delta=0.5)
        self.assertEqual(s["label"], 0)

    def test_short_stops_clear_water_and_no_reference_skipped(self):
        path = make_db([("b1", [(15, 18, 0.8)])])                     # 두 구간 겹침
        self.assertEqual(mlstop.collect(path), [])
        path = os.path.join(tempfile.mkdtemp(), "d.sqlite3")
        con = stir_db.connect(path)
        add_run(con, "w", [(15, None, 0.0)], solute=0)                # 맑은 물
        con.commit()
        con.close()
        self.assertEqual(mlstop.collect(path), [])
        path = make_db([("b1", [(50, None, 0.05)])], ref=False)       # 기준값 없음
        self.assertEqual(mlstop.collect(path), [])
        refs = [{"water_l": 1.0, "solute_g": 100.0, "turb_v": 2.0, "drift_v": 0.05}]
        out = mlstop.collect(path, refs=refs, clear_water_v=4.0)      # 저장된 기준값·맹물 값으로 계산
        self.assertEqual([s["label"] for s in out], [1])

    def test_auto_stop_and_restir_events_are_stops_too(self):
        path = os.path.join(tempfile.mkdtemp(), "d.sqlite3")
        con = stir_db.connect(path)
        add_run(con, "r", [(20, 55, 0.6), (75, None, 0.0)], mode="ai")
        con.execute("DELETE FROM events WHERE event_type IN ('paused','resumed')")
        for kind, at, detail in (("stop_requested", 20, {"reason": "mix_complete"}), ("restir_started", 55, {}),
                                 ("stop_requested", 75, {"reason": "restir_done"})):
            con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES "
                        "('r',?,?,?,?)", (kind, "t", at, json.dumps(detail)))
        con.commit()
        con.close()
        self.assertEqual([s["label"] for s in mlstop.collect(path)], [0, 1])


class TrainTests(unittest.TestCase):
    def runs(self, n):
        # 일찍 멈춤(15초) → 많이 변함(불합격), 충분히 돈 뒤(90초) → 합격
        return [("b{:02d}".format(i), [(15, 50, 0.7 + 0.01 * i), (90, None, 0.05)]) for i in range(n)]

    def test_not_enough(self):
        path = make_db(self.runs(3))
        out = mlstop.train(path, os.path.join(tempfile.mkdtemp(), "m.json"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "not_enough")
        self.assertIn("데이터 부족", out["message"])
        st = mlstop.status(path, None)
        self.assertEqual((st["samples"], st["runs"], st["enough"]), (6, 3, False))
        self.assertIn("40개", st["advice"])

    def test_one_class(self):
        path = make_db([("b{:02d}".format(i), [(15, 50, 0.8), (90, None, 0.9)]) for i in range(12)])
        out = mlstop.train(path, os.path.join(tempfile.mkdtemp(), "m.json"))
        self.assertEqual(out["reason"], "one_class")
        self.assertIn("불합격", out["message"])

    def test_train_saves_model_that_separates(self):
        path = make_db(self.runs(12))
        model_path = os.path.join(tempfile.mkdtemp(), "m.json")
        out = mlstop.train(path, model_path, epochs=200, engine="logistic")   # 로지스틱 가중치 확인(신경망은 test_mltorch)
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["samples"], out["runs"], out["holds"]), (24, 12, 12))
        self.assertGreaterEqual(out["cv_accuracy"], 90.0)
        self.assertEqual(out["baseline_accuracy"], 50.0)
        self.assertEqual((out["cv"], out["cv_folds"]), ("leave_one_run_out", 12))   # 실험 1개씩 통째로 뺌
        self.assertEqual(out["tested_fails"], 12)
        self.assertLessEqual(out["false_stops"], 1)
        self.assertIn("권장", out["advice"])                         # 24개 < 40개
        self.assertIn("불합격인데 멈추라 한 횟수", out["message"])
        model = mlstop.load(model_path)
        self.assertIsNotNone(model)
        samples = mlstop.collect(path)
        early = [s for s in samples if s["label"] == 0][0]["features"]
        late = [s for s in samples if s["label"] == 1][0]["features"]
        self.assertLess(mlstop.predict(model, early), 0.5)
        self.assertGreater(mlstop.predict(model, late), 0.5)
        self.assertEqual(set(mlstop.public_info(model)["weights"]), set(mlstop.FEATURES))

    def test_load_rejects_old_model(self):
        p = os.path.join(tempfile.mkdtemp(), "m.json")
        with open(p, "w") as fh:
            json.dump({"version": 2, "features": ["on_s"], "weights": [1]}, fh)
        self.assertIsNone(mlstop.load(p))


# --------------------------------------------------------------------------- #
# AI 모드 동작
# --------------------------------------------------------------------------- #
class MlDb(FakeDb):
    """탁도 흔들림(rng)과 멈춘 뒤 변화(drift)를 테스트가 정함."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.rng = 0.2
        self.drift = 0.0
        self.off = False          # True = 멈춘 뒤 확인 중(값이 drift 만큼 변함)
        self.readings = []

    def window_values(self, batch_id, channel, seconds, now=None):
        return [(self.clock.t - 9 + i, 2.0 + (self.rng if i % 2 else 0.0) - (self.drift if self.off else 0)) for i in range(10)]

    def latest_value(self, batch_id, channel, n=3):
        return 2.0 - self.drift if self.off else 2.0

    def add_reading(self, batch_id, seq, elapsed_s, channel, value, unit, raw=None):
        self.readings.append((channel, value))


def model_file(threshold=0.6):
    w = [0.0] * len(mlstop.FEATURES)
    w[mlstop.FEATURES.index("turb_range")] = -60.0             # 흔들림이 작을수록 '유지'
    data = {"version": mlstop.MODEL_VERSION, "features": list(mlstop.FEATURES), "mean": [0.0] * len(w),
            "std": [1.0] * len(w), "weights": w, "bias": 3.0, "threshold": threshold, "consecutive": 2,
            "samples": 40, "runs": 12, "cv_accuracy": 88.0}
    p = os.path.join(tempfile.mkdtemp(), "m.json")
    with open(p, "w") as fh:
        json.dump(data, fh)
    return p


def build_ai(model_path, **control):
    clock = Clock()
    db = MlDb(clock)
    pwm = Pwm()
    cfg = {"max_run_seconds": 600, "after_stop_record_s": 0, "stale_decision_s": 1000, "clear_water_v": 4.0,
           "references": [{"water_l": 1.0, "solute_g": 100.0, "turb_v": 2.0, "drift_v": 0.05, "n": 3}]}
    cfg.update(control)
    ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": cfg}), clock=clock,
                      log=lambda _m: None, model_path=model_path)
    queue = FakeQueue([{"id": 1, "action": "START", "payload": {
        "material": "caco3_top", "control_mode": "ai", "target_rpm_pct": 60, "water_l": 1.0, "solute_g": 100}}])
    agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                  sleep=lambda _s: None, log=lambda _m: None, control=ctl)
    agent.start()
    pwm.stops = 0
    agent.tick()
    return agent, clock, db, pwm, ctl


def step(agent, clock, db, seconds, hook=None):
    end = clock.t + seconds
    while clock.t < end:
        clock.t += 1.0
        db.seq += 1
        if hook:
            hook()
        agent.tick()


def events(db, kind):
    return [d for k, d in db.events if k == kind]


class AiModeTests(unittest.TestCase):
    def test_early_restart_requires_bad_quality_and_confident_action(self):
        agent, clock, db, pwm, ctl = build_ai(model_file())
        db.rng = 0.01
        step(agent, clock, db, 32)
        self.assertEqual(ctl.phase, "verify")
        ctl.model["restart_model"] = dict(ctl.model, weights=[0, 0, 0], bias=4)
        step(agent, clock, db, 4)
        self.assertEqual(ctl.phase, "verify")
        db.off, db.drift = True, 0.5
        ctl.model["restart_model"]["bias"] = -4
        step(agent, clock, db, 1)
        self.assertEqual(ctl.phase, "verify")
        ctl.model["restart_model"]["bias"] = 4
        step(agent, clock, db, 1)
        self.assertEqual(ctl.phase, "restir")
        self.assertGreater(events(db, "restir_started")[0]["restart_prob"], 0.9)

    def test_confident_model_waits_for_recipe_target(self):
        agent, clock, db, pwm, ctl = build_ai(model_file())
        db.window_values = lambda *a, **kw: [(clock.t-i, 3.0) for i in (2, 1, 0)]
        step(agent, clock, db, 40)
        self.assertGreater(ctl.ml_prob, .6)
        self.assertFalse(events(db, "ml_stop"))
        db.window_values = lambda *a, **kw: [(clock.t-i, 2.0) for i in (2, 1, 0)]
        step(agent, clock, db, 5)
        self.assertTrue(events(db, "ml_stop"))

    def test_ai_stops_by_model_but_not_before_min_stir(self):
        agent, clock, db, pwm, ctl = build_ai(model_file())
        db.rng = 0.01                                              # 처음부터 '유지' 확률 높음
        step(agent, clock, db, 20)
        self.assertEqual(pwm.stops, 0)                             # 최소 교반 30초 전엔 안 멈춤
        self.assertTrue(any(ch == "ml_prob" for ch, _ in db.readings))
        step(agent, clock, db, 12)
        self.assertEqual(pwm.stops, 1)
        stop = events(db, "ml_stop")[0]
        self.assertGreaterEqual(stop["on_s"], 30.0)
        self.assertEqual(stop["min_stir_s"], 30.0)

    def test_ai_keeps_stirring_while_probability_low(self):
        agent, clock, db, pwm, ctl = build_ai(model_file())
        step(agent, clock, db, 60)
        self.assertEqual(pwm.stops, 0)
        self.assertLess(ctl.ml_prob, 0.6)

    def test_ai_restirs_up_to_five_then_restir_limit(self):
        agent, clock, db, pwm, ctl = build_ai(model_file(), max_restirs=5)   # RULE·AI 같은 설정값
        db.rng = 0.01
        db.drift = 0.5                                             # 멈추면 늘 0.5 V 떨어짐

        def hook():
            db.off = ctl.stop_sent and ctl.phase == "verify"       # 멈추는 순간 값 = 2.0, 확인 중엔 1.5

        step(agent, clock, db, 600, hook)
        self.assertEqual(len(events(db, "restir_started")), 5)
        limit = events(db, "restir_limit")
        self.assertEqual(len(limit), 1)
        s = events(db, "run_summary")[-1]
        self.assertEqual(s["stop_reason"], "restir_limit")
        self.assertEqual(s["quality"], "fail")
        self.assertEqual(s["restirs"], 5)
        self.assertEqual(s["stops"], 6)
        self.assertEqual(s["ai"]["restir_stops_by_ml"], 5)          # 다시 교반도 모델이 끝냄(10초 뒤)
        restir_stops = [d for d in events(db, "stop_requested") if d.get("reason") == "restir_done"]
        self.assertTrue(all(d["restir_s"] >= 10 for d in restir_stops))

    def test_ai_completes_when_value_holds(self):
        agent, clock, db, pwm, ctl = build_ai(model_file())
        db.rng = 0.01

        step(agent, clock, db, 90)                                 # 30초 교반 + 30초 확인
        s = events(db, "run_summary")[-1]
        self.assertEqual(s["stop_reason"], "mix_complete")
        self.assertEqual(s["restirs"], 0)
        self.assertEqual(s["quality"], "ok")
        self.assertTrue(s["ai"]["stopped_by_ml"])
        self.assertEqual(len(events(db, "recheck_ok")), 1)

    def test_ai_needs_reference(self):
        agent, clock, db, pwm, ctl = build_ai(model_file(), references=[])
        self.assertIsNone(ctl.model)                               # 기준값 없으면 RULE 판정
        self.assertIn("기준값 없음", events(db, "ml_missing")[0]["message"])

    def test_ai_stop_detail_has_reach_rate_and_10s_check(self):
        agent, clock, db, pwm, ctl = build_ai(model_file())
        db.rng = 0.01
        step(agent, clock, db, 40)
        stop = events(db, "ml_stop")[0]
        self.assertAlmostEqual(stop["reach_rate"], 100.0, delta=1.0)
        self.assertEqual(events(db, "recheck_started")[0]["seconds"], 10.0)

    def test_ai_without_model_logs_missing(self):
        agent, clock, db, pwm, ctl = build_ai(os.path.join(tempfile.mkdtemp(), "none.json"))
        self.assertEqual(len(events(db, "ml_missing")), 1)
        self.assertIsNone(ctl.model)


class QualityCompareTests(unittest.TestCase):
    def run_(self, rid, mode, on_s, wh, quality):
        import results
        return {"id": rid, "material": "caco3_top", "control_mode": mode, "has_summary": True, "on_s": on_s,
                "energy_wh": wh, "stop_reason": "mix_complete" if quality == "ok" else "restir_limit",
                "water_l": 1.0, "solute_g": 100, "wh_per_100g": results.wh_per_100g(wh, 100), "label": "",
                "created_at": "", "finished": True, "final_status": "X", "decided_at_s": None, "quality": quality}

    def test_failed_quality_is_not_counted_as_saving(self):
        import results
        runs = [self.run_("ai-bad", "ai", 20, 0.02, "fail"), self.run_("rule", "rule", 30, 0.05, "fail"),
                self.run_("f", "fixed", 60, 0.1, "ok")]
        item = results.compare(runs)[0]
        self.assertTrue(item["vs"]["ai"]["quality_fail"])
        self.assertIsNone(item["energy_saved_pct"])
        self.assertIn("품질 미달", results.render_page(runs, {}))

    def test_passing_run_preferred_over_newer_failed_run(self):
        import results
        runs = [self.run_("ai-bad", "ai", 20, 0.02, "fail"), self.run_("ai-ok", "ai", 40, 0.07, "ok"),
                self.run_("f", "fixed", 60, 0.1, "ok")]
        item = results.compare(runs)[0]
        self.assertEqual(item["ai"]["id"], "ai-ok")
        self.assertEqual(item["energy_saved_pct"], 30.0)


class ServerTrainTests(unittest.TestCase):
    def test_status_and_background_train(self):
        import time
        from local_server import ResultsContext
        path = make_db(TrainTests().runs(12))
        cfg = os.path.join(os.path.dirname(path), "cfg.json")
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump({"control": {"ref_check_s": 30}}, fh)
        ctx = ResultsContext(path, cfg, str(STIRCTL))
        st = ctx.ml_status()
        self.assertEqual((st["samples"], st["enough"], st["model"]), (24, True, None))
        self.assertTrue(ctx.ml_train())
        for _ in range(200):
            if not ctx.ml_training:
                break
            time.sleep(0.05)
        self.assertTrue(ctx.ml_last["ok"], ctx.ml_last)
        self.assertTrue(os.path.exists(ctx.model_path))
        self.assertEqual(ctx.ml_status()["model"]["samples"], 24)


class RunningNoTimeLimitTests(unittest.TestCase):
    def test_running_has_no_max_time(self):
        clock = Clock()
        db = FakeDb()
        pwm = Pwm()
        ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": {
            "max_run_seconds": 60, "stale_decision_s": 1000}}), clock=clock, log=lambda _m: None)
        queue = FakeQueue([{"id": 1, "action": "START", "payload": {
            "material": "caco3_top", "control_mode": "fixed", "target_rpm_pct": 60}}])
        agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                      sleep=lambda _s: None, log=lambda _m: None, control=ctl)
        agent.start()
        pwm.stops = 0
        agent.tick()
        step(agent, clock, db, 200)
        self.assertEqual(pwm.stops, 0)                             # 작업자가 STOP 할 때까지 계속


if __name__ == "__main__":
    unittest.main()


class DeleteAllTests(unittest.TestCase):
    def test_delete_all_keeps_nothing_finished(self):
        import results
        path = make_db([("a", [(15, None, 0.1)]), ("b", [(15, None, 0.1)])])
        ok, msg = results.delete_all(path)
        self.assertTrue(ok)
        self.assertIn("2개", msg)
        self.assertEqual(mlstop.collect(path), [])
        self.assertIn("기록 전체 삭제", results.render_page([], {}))


class DeleteSelectedTests(unittest.TestCase):
    def test_delete_selected_only(self):
        import results
        path = make_db([("a", [(15, None, 0.1)]), ("b", [(15, None, 0.1)]), ("c", [(15, None, 0.1)])])
        ok, msg = results.delete_many(path, ["a", "c", "zzz"])
        self.assertTrue(ok)
        self.assertIn("2개", msg)
        self.assertEqual({s["batch_id"] for s in mlstop.collect(path)}, {"b"})
        self.assertFalse(results.delete_many(path, [])[0])


class NoiseCalibrationTests(unittest.TestCase):
    def test_noise_median_and_allow(self):
        import results
        pts = [(t * 1.0, 2.68 + (0.02 if t % 2 else 0.0)) for t in range(0, 61)]
        self.assertAlmostEqual(results.turbidity_noise(pts, 60), 0.02)
        self.assertEqual(results.allow_from_noise(0.02), 0.06)
        self.assertEqual(results.allow_from_noise(0.001), 0.01)
        self.assertIsNone(results.turbidity_noise(pts[:10], 9))

    def test_clear_water_run_offers_calibration_button(self):
        import results
        r = {"avg_turbidity_v": 2.68, "stop_turbidity_v": 2.68, "noise_v": 0.03}
        cell = results._turb_cell(r)
        self.assertIn("맹물 기준으로 (허용폭 0.090 V)", cell)
        self.assertIn("name='turbidity_max_range' value='0.090'", cell)
