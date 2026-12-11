"""기준값: 실험 3개 평균 · 저장/삭제 · 도달률 판정(가루 넣음) · 멈춘 뒤 30초 확인 · 실패 · 합격 수."""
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

import results  # noqa: E402
from agent import Agent  # noqa: E402
from autoctl import AutoControl, control_settings, find_reference  # noqa: E402
from inductrl import db as stir_db  # noqa: E402
from tests.test_agent import FakeQueue, FakeRunner  # noqa: E402
from tests.test_autoctl import Clock, FakeDb, Pwm  # noqa: E402


def add_ref_run(con, bid, mixed_v, end=60, post=30, drift=0.05, solute=100.0):
    con.execute("INSERT INTO batches (batch_id, material, mode, start_trigger, created_at_utc, finished_at_utc, "
                "config_json, config_hash, final_status) VALUES (?,?,?,?,?,?,?,?,?)",
                (bid, "caco3_top", "observe", "launch", "t", "t", "{}", "h", "X"))
    for t in range(0, end + post + 1):
        v = mixed_v if t <= end else mixed_v + drift * min(1.0, (t - end) / 10.0)
        con.execute("INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, raw_json, "
                    "value, unit, status) VALUES (?,?,?,?,?,?,?,?,?,'OK')", (bid, t, "turbidity_top", "t", t, t, "null", v, "V"))
    s = {"control_mode": "fixed", "water_l": 1.0, "solute_g": solute, "ended_at_s": end, "on_s": end,
         "stop_reason": "manual_or_exit", "quality": "ok"}
    con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES (?,?,?,?,?)",
                (bid, "run_summary", "t", end + post, json.dumps(s)))


def make(runs):
    path = os.path.join(tempfile.mkdtemp(), "d.sqlite3")
    con = stir_db.connect(path)
    for args in runs:
        add_ref_run(con, *args)
    con.commit()
    con.close()
    return path


class ReferenceFromRunsTests(unittest.TestCase):
    def test_average_of_three_runs_with_post_stop_drift(self):
        path = make([("a", 2.40), ("b", 2.42), ("c", 2.44)])
        ok, msg, ref = results.reference_from_runs(path, ["a", "b", "c"])
        self.assertTrue(ok, msg)
        self.assertAlmostEqual(ref["turb_v"], 2.42, places=3)
        self.assertAlmostEqual(ref["drift_v"], 0.05, places=3)
        self.assertEqual((ref["n"], ref["water_l"], ref["solute_g"]), (3, 1.0, 100.0))

    def test_mixed_amounts_and_clear_water_rejected(self):
        path = make([("a", 2.4), ("b", 2.4, 60, 30, 0.05, 50.0), ("w", 4.1, 60, 30, 0.0, 0.0)])
        self.assertFalse(results.reference_from_runs(path, ["a", "b"])[0])
        self.assertFalse(results.reference_from_runs(path, ["w"])[0])
        self.assertFalse(results.reference_from_runs(path, [])[0])

    def test_save_replace_and_delete_in_config(self):
        cfg = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(cfg, "w") as fh:
            json.dump({"control": {"max_restirs": 2}}, fh)
        results.save_reference(cfg, {"water_l": 1.0, "solute_g": 100.0, "turb_v": 2.4, "n": 3})
        results.save_reference(cfg, {"water_l": 1.0, "solute_g": 100.0, "turb_v": 2.5, "n": 4})   # 같은 양 → 바꿈
        refs = results.current_settings(cfg)["references"]
        self.assertEqual([r["turb_v"] for r in refs], [2.5])
        self.assertEqual(find_reference(refs, 1, 100)["turb_v"], 2.5)
        self.assertIsNone(find_reference(refs, 1, 50))
        self.assertTrue(results.delete_reference(cfg, "1.0", "100.0")[0])
        self.assertEqual(results.current_settings(cfg)["references"], [])

    def test_reference_page_lists_runs(self):
        path = make([("a", 2.4)])
        page = results.render_reference_page(results.list_runs(path), {"references": []})
        self.assertIn("data-id='a'", page)
        self.assertIn("기준값 만들기", page)


class RefDb(FakeDb):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.turb = lambda t: 4.1
        self.off = False
        self.drift = 0.0

    def window_values(self, batch_id, channel, seconds, now=None):
        t = self.clock.t
        return [(t - k, self.turb(t - k)) for k in range(int(seconds) - 1, -1, -1)]

    def latest_value(self, batch_id, channel, n=3):
        return self.turb(self.clock.t) + (self.drift if self.off else 0.0)


def build(mode="rule", refs=None, **control):
    clock = Clock()
    db = RefDb(clock)
    pwm = Pwm()
    cfg = {"max_run_seconds": 600, "after_stop_record_s": 0, "stale_decision_s": 1000, "max_restirs": 2,
           "references": refs if refs is not None else
           [{"water_l": 1.0, "solute_g": 100.0, "turb_v": 2.4, "drift_v": 0.05, "n": 3}]}
    cfg.update(control)
    ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": cfg}), clock=clock, log=lambda _m: None)
    queue = FakeQueue([{"id": 1, "action": "START", "payload": {
        "material": "caco3_top", "control_mode": mode, "target_rpm_pct": 60, "water_l": 1.0, "solute_g": 100}}])
    agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                  sleep=lambda _s: None, log=lambda _m: None, control=ctl)
    agent.start()
    pwm.stops = 0
    agent.tick()
    return agent, clock, db, pwm, ctl, queue


def step(agent, clock, db, seconds, hook=None):
    end = clock.t + seconds
    while clock.t < end:
        clock.t += 1.0
        db.seq += 1
        if hook:
            hook()
        agent.tick()


def ev(db, kind):
    return [d for k, d in db.events if k == kind]


class ReferenceStopTests(unittest.TestCase):
    def test_reach_rate_stop_after_powder(self):
        agent, clock, db, pwm, ctl, queue = build()
        self.assertEqual(len(ev(db, "reference_used")), 1)
        step(agent, clock, db, 15)                                  # 맹물 4.1 V
        queue.commands.append({"id": 2, "action": "POWDER", "payload": {}})
        step(agent, clock, db, 1)
        powder = ev(db, "powder_added")[0]
        self.assertAlmostEqual(powder["clear_v"], 4.1, places=3)
        t0 = clock.t
        db.turb = lambda t: 2.4 if t > t0 + 5 else 3.5              # 5초 뒤 기준값 도달·안정
        step(agent, clock, db, 34)
        self.assertEqual(pwm.stops, 0)                              # 최소 30초 전엔 안 멈춤
        step(agent, clock, db, 8)
        self.assertEqual(pwm.stops, 1)
        stop = [d for d in ev(db, "stop_requested") if d.get("by") == "reference"][0]
        self.assertAlmostEqual(stop["reach_rate"], 100.0, delta=0.5)
        self.assertGreaterEqual(stop["on_s"], 30)

    def test_not_reached_keeps_stirring_even_if_calm(self):
        agent, clock, db, pwm, ctl, queue = build(clear_water_v=4.1)
        db.turb = lambda t: 4.1                                     # 잔잔하지만 맹물 그대로(도달률 0%)
        step(agent, clock, db, 120)
        self.assertEqual(pwm.stops, 0)
        self.assertAlmostEqual(ctl.ref_detail["reach_rate"], 0.0, delta=0.5)

    def test_post_stop_drift_restirs_then_fails_rule(self):
        agent, clock, db, pwm, ctl, queue = build(clear_water_v=4.1)
        db.turb = lambda t: 2.4
        db.drift = 0.3                                              # 기준 0.05 × 1.5 보다 훨씬 빨리 변함

        def hook():
            db.off = ctl.stop_sent and ctl.phase == "verify"
        step(agent, clock, db, 300, hook)
        self.assertEqual(len(ev(db, "restir_started")), 2)          # RULE·AI 같은 max_restirs
        s = ev(db, "run_summary")[-1]
        self.assertEqual(s["stop_reason"], "restir_limit")
        self.assertEqual(s["quality"], "fail")

    def test_post_stop_similar_drift_passes(self):
        agent, clock, db, pwm, ctl, queue = build(clear_water_v=4.1)
        db.turb = lambda t: 2.4
        db.drift = 0.06                                             # 기준 0.05 와 비슷(≤ 0.075)

        def hook():
            db.off = ctl.stop_sent and ctl.phase == "verify"
        step(agent, clock, db, 120, hook)
        s = ev(db, "run_summary")[-1]
        self.assertEqual((s["stop_reason"], s["quality"], s["restirs"]), ("mix_complete", "ok", 0))
        self.assertEqual(ev(db, "recheck_started")[0]["seconds"], 30.0)

    def test_without_reference_logs_missing(self):
        agent, clock, db, pwm, ctl, queue = build(refs=[])
        self.assertEqual(len(ev(db, "reference_missing")), 1)
        self.assertIsNone(ctl.ref)


class ThirdReviewTests(unittest.TestCase):
    def test_allowance_from_reference_noise(self):
        refs = [{"water_l": 1.0, "solute_g": 100.0, "turb_v": 2.4, "drift_v": 0.05, "noise_v": 0.01, "n": 3}]
        agent, clock, db, pwm, ctl, queue = build(refs=refs)
        self.assertAlmostEqual(ev(db, "reference_used")[0]["allow_v"], 0.015)    # 기준 흔들림 × 1.5

    def test_min_stir_clamped_30_to_60(self):
        agent, clock, db, pwm, ctl, queue = build(min_stir_seconds=10)
        self.assertEqual(ctl._ref_min_stir(), 30.0)
        ctl.s["min_stir_seconds"] = 200
        self.assertEqual(ctl._ref_min_stir(), 60.0)

    def test_stop_without_reach_fails_check_and_restirs(self):
        agent, clock, db, pwm, ctl, queue = build(clear_water_v=4.1)
        db.turb = lambda t: 2.4
        step(agent, clock, db, 40)                                   # 기준값 판정으로 정지
        self.assertEqual(pwm.stops, 1)
        db.turb = lambda t: 3.25                                     # (가정) 멈춘 순간 도달률 50 %
        ctl.stop_sent, ctl.phase = True, "verify"
        ctl._begin_verify()
        self.assertFalse(ctl.stop_reach_ok)
        step(agent, clock, db, 1)
        self.assertEqual(len(ev(db, "restir_started")), 1)          # 변화가 없어도 도달률 밖이면 불합격
        self.assertAlmostEqual(ev(db, "restir_started")[0]["reach_rate"], 50.0, delta=1)

    def _timed(self, drift):
        agent, clock, db, pwm, ctl, queue = build(mode="timed", clear_water_v=4.1, timed_seconds=40)
        db.turb = lambda t: 2.4
        db.drift = drift

        def hook():
            db.off = ctl.stop_sent and ctl.phase == "verify"
        step(agent, clock, db, 39, hook)
        self.assertEqual(pwm.stops, 0)                               # 도달·안정이어도 시간 전엔 안 멈춤
        step(agent, clock, db, 60, hook)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(ev(db, "restir_started"), [])               # 고정 시간은 다시 교반 없음
        return ev(db, "run_summary")[-1]

    def test_timed_mode_pass(self):
        s = self._timed(0.0)
        self.assertEqual((s["stop_reason"], s["quality"]), ("fixed_time", "ok"))

    def test_timed_mode_fail_recorded(self):
        s = self._timed(0.3)
        self.assertEqual((s["stop_reason"], s["quality"]), ("fixed_time", "fail"))

    def test_reference_noise_saved(self):
        path = make([("a", 2.40), ("b", 2.42), ("c", 2.44)])
        ok, msg, ref = results.reference_from_runs(path, ["a", "b", "c"])
        self.assertIsNotNone(ref["noise_v"])

    def test_fair_compare_wh_per_pass_and_reference_excluded(self):
        def r(rid, mode, q, wh):
            return {"id": rid, "material": "caco3_top", "control_mode": mode, "has_summary": True, "on_s": 30,
                    "energy_wh": wh, "stop_reason": "x", "water_l": 1.0, "solute_g": 100,
                    "wh_per_100g": wh, "label": "", "created_at": "", "finished": True, "final_status": "X",
                    "decided_at_s": None, "quality": q}
        runs = [r("t1", "timed", "ok", 0.2), r("t2", "timed", "fail", 0.2), r("u1", "rule", "ok", 0.1),
                r("u2", "rule", "fail", 0.1), r("u3", "rule", "ok", 0.1), r("ref", "fixed", "ok", 0.9)]
        settings = {"references": [{"water_l": 1, "solute_g": 100, "turb_v": 2.4, "runs": ["ref"]}]}
        item = results.compare(runs, results.reference_run_ids(settings))[0]
        fair = item["fair"]
        self.assertEqual(fair["modes"]["timed"], {"runs": 2, "passes": 1, "total_wh": 0.4, "wh_per_pass": 0.4})
        self.assertEqual(fair["modes"]["rule"]["wh_per_pass"], 0.15)      # 0.3 Wh ÷ 합격 2회
        self.assertEqual(fair["saved_pct"]["rule"], 62.5)
        self.assertIsNone(item["fixed"])                                   # 기준값 실험은 비교에서 빠짐
        page = results.render_page(runs, settings)
        self.assertIn("합격 1회당 전력량", page)
        self.assertIn("62.5% 절약", page)


class ClearAndSettleTests(unittest.TestCase):
    def test_tabs_map_to_running_with_purpose(self):
        from local_server import normalize_command
        c = normalize_command({"action": "START", "material": "caco3_top", "control_mode": "clear", "solute_g": 50})
        self.assertEqual((c["payload"]["control_mode"], c["payload"]["purpose"], c["payload"]["solute_g"]),
                         ("fixed", "clear", 0))
        r = normalize_command({"action": "START", "material": "caco3_top", "control_mode": "reference"})
        self.assertEqual((r["payload"]["control_mode"], r["payload"]["purpose"]), ("fixed", "reference"))

    def test_clear_mode_stops_after_30s_and_calls_hook(self):
        got = []
        clock = Clock()
        db = RefDb(clock)
        pwm = Pwm()
        ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": {"stale_decision_s": 1000,
                          "after_stop_record_s": 0}}), clock=clock, log=lambda _m: None,
                          on_summary=lambda bid, d: got.append(d))
        queue = FakeQueue([{"id": 1, "action": "START", "payload": {
            "material": "caco3_top", "control_mode": "fixed", "purpose": "clear", "water_l": 1.0, "solute_g": 0}}])
        agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                      sleep=lambda _s: None, log=lambda _m: None, control=ctl)
        agent.start()
        pwm.stops = 0
        agent.tick()
        step(agent, clock, db, 29)
        self.assertEqual(pwm.stops, 0)
        step(agent, clock, db, 3)
        self.assertEqual(ev(db, "stop_requested")[0]["reason"], "clear_done")
        self.assertEqual(got[-1]["purpose"], "clear")
        self.assertIsNone(got[-1]["quality"])

    def test_save_clear_and_settle_time_and_auto_reference(self):
        path = make([("a", 2.40), ("b", 2.42), ("c", 2.44)])
        cfg = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(cfg, "w") as fh:
            json.dump({"control": {"clear_water_v": 2.45}}, fh)
        import sqlite3
        con = sqlite3.connect(path)
        for bid in ("a", "b", "c"):                                  # 기준 모드로 돈 실험으로 표시
            row = con.execute("SELECT id, detail_json FROM events WHERE batch_id=? AND event_type='run_summary'",
                              (bid,)).fetchone()
            d = json.loads(row[1])
            d["purpose"] = "reference"
            con.execute("UPDATE events SET detail_json=? WHERE id=?", (json.dumps(d), row[0]))
        con.commit()
        con.close()
        s = {"water_l": 1.0, "solute_g": 100.0, "ended_at_s": 60, "purpose": "reference"}
        out = results.after_reference_run(path, cfg, "c", s)
        self.assertIn("기준값", out["reference"])                    # 3회 → 자동 저장
        st = results.current_settings(cfg)
        self.assertEqual(len(st["references"]), 1)
        self.assertEqual(out["settle_s"], 1.0)                       # 2.44 + 0.05 → 맹물 2.45 ±0.05 안
        self.assertGreater(st["settle_minutes"], 0)
        self.assertEqual(results.settle_seconds([(0, 3), (5, 3), (10, 2.5), (12, 2.5), (16, 2.5)], 5, 2.5), 5.0)

    def test_settle_batch_counts_down_and_marks_ready(self):
        clock = Clock()
        db = RefDb(clock)
        pwm = Pwm()
        ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": {
            "stale_decision_s": 1000, "after_stop_record_s": 0, "clear_water_v": 4.1, "settle_minutes": 1}}),
            clock=clock, log=lambda _m: None)
        queue = FakeQueue([{"id": 1, "action": "START", "payload": {
            "material": "caco3_top", "control_mode": "fixed", "water_l": 1.0, "solute_g": 100}},
            {"id": 2, "action": "STOP", "payload": {}}])
        agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                      sleep=lambda _s: None, log=lambda _m: None, control=ctl)
        agent.start()
        agent.tick()
        agent.tick()                                                 # STOP → 가라앉히기 시작
        self.assertEqual(ctl.mode, "settle")
        db.turb = lambda t: 2.4 if t < clock.t - 0 and t < 20 else 4.12
        step(agent, clock, db, 30)
        info = ctl.settle_info()
        self.assertTrue(info["near"])
        self.assertIsNotNone(info["settled_at_s"])
        step(agent, clock, db, 40)
        self.assertFalse(ctl.active)                                 # 1분 지나면 끝


class ReferenceAutoStopTests(unittest.TestCase):
    def _run(self, settles=True, **control):
        clock = Clock()
        db = RefDb(clock)
        pwm = Pwm()
        cfg = {"stale_decision_s": 1000, "after_stop_record_s": 0, "clear_water_v": 4.1, "settle_minutes": 5}
        cfg.update(control)
        ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": cfg}), clock=clock,
                          log=lambda _m: None)
        queue = FakeQueue([{"id": 1, "action": "START", "payload": {
            "material": "caco3_top", "control_mode": "fixed", "purpose": "reference", "water_l": 1.0,
            "solute_g": 100}}])
        agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                      sleep=lambda _s: None, log=lambda _m: None, control=ctl)
        agent.start()
        agent.tick()
        db.turb = lambda t: 2.4
        step(agent, clock, db, 20)
        queue.commands.append({"id": 2, "action": "PAUSE", "payload": {}})
        step(agent, clock, db, 1)
        paused_at = clock.t
        # 고운 가루: 40초 동안 2.4 → 3.5 V 로 오르다가 멈춤(맹물 4.1 V 까지는 안 감)
        db.turb = (lambda t: 2.4 + 1.1 * min(1.0, max(0.0, t - paused_at) / 40.0)) if settles else \
            (lambda t: 2.4 + 0.01 * max(0.0, t - paused_at))
        step(agent, clock, db, 30)
        info = ctl.settle_info()
        self.assertEqual(info["kind"], "reference")
        return agent, clock, db, ctl

    def test_auto_stop_when_settling_plateaus(self):
        agent, clock, db, ctl = self._run()
        step(agent, clock, db, 40)
        s = ev(db, "run_summary")[-1]
        self.assertEqual(s["stop_reason"], "reference_settled")
        self.assertEqual(s["purpose"], "reference")
        settled = ev(db, "settled")[0]
        self.assertEqual(settled["how"], "plateau")
        self.assertAlmostEqual(settled["seconds"], 60, delta=3)       # 40초 오른 뒤 20초 평평
        self.assertFalse(ctl.active)                                # 기준 실험 뒤엔 대기 시간 기록 안 함

    def test_timeout_stops_and_notes(self):
        agent, clock, db, ctl = self._run(settles=False, ref_settle_max_s=60)
        step(agent, clock, db, 40)                                   # 계속 변함 → 1분에 STOP
        self.assertEqual(ev(db, "run_summary")[-1]["stop_reason"], "reference_settle_timeout")


class ReferenceAutoSequenceTests(unittest.TestCase):
    def build(self):
        clock = Clock()
        db = RefDb(clock)
        pwm = Pwm()
        ctl = AutoControl(pwm=pwm, db=db, settings=control_settings({"control": {
            "stale_decision_s": 1000, "after_stop_record_s": 0, "clear_water_v": 4.1, "ref_auto_stir_s": 60}}),
            clock=clock, log=lambda _m: None)
        from local_server import normalize_command
        cmd = normalize_command({"action": "START", "material": "caco3_top", "control_mode": "reference",
                                 "water_l": 1, "solute_g": 100})
        queue = FakeQueue([dict(cmd, id=1)])
        agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                      sleep=lambda _s: None, log=lambda _m: None, control=ctl)
        agent.start()
        agent.tick()
        # 켜져 있으면 2.4 V, 멈추고 20초 지나면 맹물 근처(4.12 V)
        db.turb = lambda t: 4.12 if ctl.paused and clock.t - ctl.paused_at > 20 else 2.4
        return agent, clock, db, ctl, queue

    def test_three_cycles_automatically(self):
        agent, clock, db, ctl, queue = self.build()
        step(agent, clock, db, 61)
        self.assertTrue(ctl.paused)                                  # 60초 뒤 자동 PAUSE
        self.assertEqual(agent._ref_info()["phase"], "settle")
        step(agent, clock, db, 32)                                   # 최소 30초 기다린 뒤 STOP
        self.assertEqual(agent._ref_info()["phase"], "gap")           # 가라앉아 STOP → 곧 다음
        step(agent, clock, db, 200)
        sums = ev(db, "run_summary")
        self.assertEqual([s["stop_reason"] for s in sums], ["reference_settled"] * 3)
        self.assertEqual(agent._ref_info()["phase"], "done")
        self.assertEqual([f["status"] for f in queue.finished if f["id"] == 1], ["COMPLETED"])   # 명령 하나로 3번

    def test_stop_aborts_sequence(self):
        agent, clock, db, ctl, queue = self.build()
        step(agent, clock, db, 93)                                   # 1번 끝, 다음 시작 전(쉬는 중)
        self.assertEqual(agent._ref_info()["phase"], "gap")
        queue.commands.append({"id": 9, "action": "STOP", "payload": {}})
        step(agent, clock, db, 1)
        self.assertIsNone(agent._ref_seq)
        step(agent, clock, db, 100)
        self.assertEqual(len(ev(db, "run_summary")), 1)               # 더 시작 안 함
        self.assertFalse(ctl.active)


class RunningUsesReferenceForDisplayTests(unittest.TestCase):
    def test_running_shows_reference_but_never_auto_stops(self):
        agent, clock, db, pwm, ctl, queue = build(mode="fixed", clear_water_v=4.1)
        self.assertEqual(len(ev(db, "reference_used")), 1)
        db.turb = lambda t: 2.4                                      # 도달률 100 %, 안정
        step(agent, clock, db, 120)
        self.assertEqual(pwm.stops, 0)                               # 사람이 판단

    def test_auto_names_in_order(self):
        runs = [{"purpose": "reference", "control_mode": "fixed", "water_l": 1.0, "solute_g": 0.5,
                 "has_summary": True, "label": ""},
                {"purpose": "clear", "control_mode": "fixed", "water_l": 1.0, "solute_g": 0, "has_summary": True,
                 "label": ""},
                {"purpose": None, "control_mode": "rule", "water_l": 1.0, "solute_g": 0.5, "has_summary": True,
                 "label": "내 이름"},
                {"purpose": "reference", "control_mode": "fixed", "water_l": 1.0, "solute_g": 0.5,
                 "has_summary": True, "label": ""}]
        results._auto_names(runs)
        self.assertEqual([r["label"] for r in runs], ["기준 1L 0.5g_2", "맹물 1L 0g_1", "내 이름", "기준 1L 0.5g_1"])


class StartNeedsReferenceTests(unittest.TestCase):
    def test_block_reasons(self):
        from local_server import start_block_reason
        refs = [{"water_l": 1.0, "solute_g": 0.5, "turb_v": 2.4}]
        run = {"control_mode": "fixed", "water_l": 1.0, "solute_g": 0.5}
        self.assertIn("[맹물]", start_block_reason(run, {"references": refs}))
        self.assertIsNone(start_block_reason(dict(run, purpose="clear"), {}))
        self.assertIsNone(start_block_reason(dict(run, purpose="reference"), {"clear_water_v": 2.6}))
        self.assertIsNone(start_block_reason(run, {"clear_water_v": 2.6, "references": refs}))
        self.assertIn("[기준]", start_block_reason(dict(run, solute_g=1.0), {"clear_water_v": 2.6, "references": refs}))

    def test_queue_returns_409(self):
        from local_server import LocalQueue
        q = LocalQueue()
        q.start_guard = lambda p: "기준값이 없어요"
        code, body = q.send({"action": "START", "material": "caco3_top", "control_mode": "rule"})
        self.assertEqual((code, body["error"]), (409, "need_reference"))


class PassCountTests(unittest.TestCase):
    def test_compare_shows_n_of_m(self):
        def r(rid, mode, q):
            return {"id": rid, "material": "caco3_top", "control_mode": mode, "has_summary": True, "on_s": 30,
                    "energy_wh": 0.05, "stop_reason": "mix_complete", "water_l": 1.0, "solute_g": 100,
                    "wh_per_100g": 0.05, "label": "", "created_at": "", "finished": True, "final_status": "X",
                    "decided_at_s": None, "quality": q}
        runs = [r("a", "rule", "ok"), r("b", "rule", "fail"), r("c", "rule", "ok"), r("f", "fixed", "ok")]
        item = results.compare(runs)[0]
        self.assertEqual(item["pass"]["rule"], {"ok": 2, "total": 3})
        self.assertIn("3회 중 2회", results.render_page(runs, {}))


if __name__ == "__main__":
    unittest.main()
