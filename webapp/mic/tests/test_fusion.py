"""센서 퓨전 게이트(SENSOR_FUSION_SPEC 9.1) — 하드웨어 없이 시계·가짜 DB·가짜 전력으로."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autoctl import AutoControl, BatchDb, control_settings  # noqa: E402
from tests.test_autoctl import Clock, Pwm, RecheckDb  # noqa: E402

STABLE = [7.0, 7.05, 6.98, 7.02]
UNSTABLE = [6.0, 7.9, 6.1, 7.8]          # (7.9−6.0)/6.95 ≈ 0.27 > 0.15 → 안정도 0


class FusionDb(RecheckDb):
    """RecheckDb + 퓨전용 선택 메서드(window_stats · latest_temp)."""

    def __init__(self):
        super().__init__()
        self.win = None
        self.temp = None

    def window_stats(self, batch_id, channel, seconds, now=None):
        return self.win

    def latest_temp(self, batch_id, max_age_s=10.0, now=None):
        return self.temp


class FakePower:
    def __init__(self, clock, values):
        self.clock = clock
        self.values = list(values)
        self.i = 0

    def latest(self, max_age_s=5.0):
        value = self.values[self.i % len(self.values)]
        self.i += 1
        return value, self.clock(), "raw"


class FakeTemp:
    def __init__(self, clock, value):
        self.clock = clock
        self.value = value

    def latest(self):
        return self.value, self.clock(), "TEMP"


def make(mode="rule", power=None, temp=None, db=None, **control):
    clock = Clock()
    db = db or FusionDb()
    pwm = Pwm()
    cfg = {"after_stop_record_s": 0, "max_run_seconds": 600, "max_restirs": 0}
    cfg.update(control)
    settings = control_settings({"control": cfg})
    ctl = AutoControl(pwm=pwm, db=db, settings=settings, clock=clock, log=lambda _m: None,
                      power=FakePower(clock, power) if power else None,
                      temp=FakeTemp(clock, temp) if temp is not None else None)
    ctl.begin("b1", {"material": "caco3_top", "control_mode": mode, "target_rpm_pct": 60})
    return ctl, clock, db, pwm


def run(ctl, clock, db, seconds):
    for _ in range(int(seconds)):
        clock.t += 1
        db.seq += 1
        ctl.step()


def kinds(db):
    return [e[0] for e in db.events]


def holds(db):
    return [g for e in db.events if e[0] == "fusion_hold" for g in e[1]["gates"]]


class PowerGateTests(unittest.TestCase):
    def test_power_unstable_blocks_stop_until_stable(self):
        ctl, clock, db, pwm = make(power=UNSTABLE)
        run(ctl, clock, db, 35)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 3)
        self.assertEqual(pwm.stops, 0)
        self.assertIn("power_unstable", holds(db))
        ctl.power.values = STABLE                       # 덩어리가 풀려 부하가 안정
        run(ctl, clock, db, 12)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(ctl.stop_reason, "mix_complete")
        self.assertIn("fusion_ready", kinds(db))

    def test_power_missing_falls_back_to_turbidity_only(self):
        ctl, clock, db, pwm = make(power=None)
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)
        self.assertIsNone(ctl.summary()["fusion"]["s_power"])

    def test_power_settling_after_speed_change_passes_power_gate(self):
        ctl, clock, db, pwm = make("ai", power=UNSTABLE, boost_seconds=20)
        run(ctl, clock, db, 21)                          # 20초에 감속
        self.assertTrue(ctl.slowed)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)                   # 감속 계단은 '불안정'으로 안 봄
        self.assertTrue(ctl.summary()["fusion"]["power"].get("settling"))

    def test_power_gate_returns_after_settle_window(self):
        ctl, clock, db, pwm = make("ai", power=UNSTABLE, boost_seconds=20)
        run(ctl, clock, db, 28)                          # 감속 8초 뒤(유예 6초 지남)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 0)
        self.assertIn("power_unstable", holds(db))

    def test_fusion_timeout_bypasses_gate(self):
        ctl, clock, db, pwm = make(power=UNSTABLE, fusion_max_hold_seconds=10)
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 9)
        self.assertEqual(pwm.stops, 0)
        run(ctl, clock, db, 3)
        self.assertEqual(pwm.stops, 1)
        self.assertIn("fusion_timeout", kinds(db))
        self.assertTrue(ctl.summary()["fusion"]["bypassed"])


class TempGateTests(unittest.TestCase):
    def test_low_temp_extends_min_stir(self):
        ctl, clock, db, pwm = make(temp=15.0)            # 25−15 = 10°C × 1.5 = +15초 → 45초
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 13)                          # 44초
        self.assertEqual(pwm.stops, 0)
        self.assertIn("temp_min_stir", holds(db))
        run(ctl, clock, db, 1)                           # 45초
        self.assertEqual(pwm.stops, 1)
        ready = [e[1] for e in db.events if e[0] == "fusion_ready"]
        self.assertEqual(ready[0]["effective_min_stir_s"], 45.0)

    def test_high_temp_no_extension(self):
        ctl, clock, db, pwm = make(temp=26.0)
        run(ctl, clock, db, 29)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)

    def test_temp_from_db_when_reader_missing(self):
        db = FusionDb()
        db.temp = 20.0                                   # +7.5초 → 37.5초
        ctl, clock, db, pwm = make(db=db)
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 6)
        self.assertEqual(pwm.stops, 0)
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(ctl.summary()["fusion"]["temp_source"], "db")

    def test_db_without_latest_temp_keeps_base_min_stir(self):
        ctl, clock, db, pwm = make(db=RecheckDb())       # latest_temp 없음 → getattr 폴백
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)


class TurbidityGateTests(unittest.TestCase):
    SAT = {"min": 0.035, "max": 0.042, "avg": 0.038, "n": 9}

    def test_live_window_not_settled_holds_then_stops(self):
        ctl, clock, db, pwm = make()
        db.win = {"min": 2.0, "max": 2.045, "avg": 2.02, "n": 10}   # 0.045 V → 안정도 0.1 < 0.2
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 2)
        self.assertEqual(pwm.stops, 0)
        self.assertIn("turbidity_not_settled", holds(db))
        db.win = {"min": 2.0, "max": 2.01, "avg": 2.005, "n": 10}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)

    def test_saturated_turbidity_requires_power(self):
        ctl, clock, db, pwm = make(power=UNSTABLE, saturation_v=0.2, saturation_side="below")
        db.win = dict(self.SAT)
        db.channel_stats = lambda b, c: {"min": 0.030, "max": 0.040, "avg": 0.035, "n": 30}
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 3)
        self.assertEqual(pwm.stops, 0)
        self.assertIn("turbidity_saturated", holds(db))
        self.assertIn("turbidity_saturated", kinds(db))
        ctl.power.values = STABLE
        run(ctl, clock, db, 12)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(ctl.stop_reason, "mix_complete")   # 포화 대역에서는 '맑은 물' 오판 금지

    def test_saturated_without_power_never_stops_by_candidate(self):
        ctl, clock, db, pwm = make(saturation_v=0.2, max_run_seconds=300)
        db.win = dict(self.SAT)
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 200)
        self.assertEqual(pwm.stops, 0)
        self.assertNotIn("fusion_timeout", kinds(db))
        run(ctl, clock, db, 80)
        self.assertEqual(ctl.stop_reason, "max_run_time")

    def test_saturation_above_side(self):
        ctl, _, _, _ = make(saturation_v=4.8, saturation_side="above")
        self.assertTrue(ctl._is_saturated(4.9))
        self.assertFalse(ctl._is_saturated(4.1))


class NoMaterialGuardTests(unittest.TestCase):
    def _stop_reason(self, avg, **control):
        db = FusionDb()
        db.channel_stats = lambda b, c: {"min": avg - 0.005, "max": avg + 0.005, "avg": avg, "n": 30}
        ctl, clock, db, pwm = make(db=db, no_material_range=0.1, **control)
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        return ctl.stop_reason

    def test_no_material_min_v_guard(self):
        self.assertEqual(self._stop_reason(0.5, no_material_min_v=1.0), "mix_complete")
        self.assertEqual(self._stop_reason(3.0, no_material_min_v=1.0), "no_material")

    def test_no_material_blocked_in_saturation_band(self):
        self.assertEqual(self._stop_reason(0.035, saturation_v=0.2), "mix_complete")
        self.assertEqual(self._stop_reason(0.035), "no_material")        # 설정 없으면 기존 동작


class SummaryTests(unittest.TestCase):
    def test_summary_carries_fusion_block(self):
        ctl, clock, db, pwm = make(power=STABLE, temp=24.0)
        db.win = {"min": 2.0, "max": 2.01, "avg": 2.005, "n": 10}
        run(ctl, clock, db, 31)
        db.candidate = {"verified": False}
        run(ctl, clock, db, 1)
        self.assertEqual(pwm.stops, 1)
        fusion = ctl.summary()["fusion"]
        for key in ("ci", "s_turb", "s_power", "power_var", "temp_c", "effective_min_stir_s", "bypassed"):
            self.assertIn(key, fusion)
        self.assertFalse(fusion["bypassed"])
        self.assertAlmostEqual(fusion["ci"], 0.6 * fusion["s_turb"] + 0.4 * fusion["s_power"], places=2)
        self.assertEqual(fusion["temp_c"], 24.0)

    def test_summary_without_fusion_data_is_safe(self):
        ctl, _, _, _ = make()
        fusion = ctl.summary()["fusion"]
        self.assertIsNone(fusion["ci"])
        self.assertEqual(fusion["gates_held_at_stop"], [])


class BatchDbFusionTests(unittest.TestCase):
    def test_window_temp_and_baseline_queries(self):
        stirctl = Path(__file__).resolve().parents[3] / "inductrl_stirctl"
        sys.path.insert(0, str(stirctl))
        from inductrl import db as db_mod
        path = os.path.join(tempfile.mkdtemp(), "x.sqlite3")
        db_mod.connect(path).close()
        db = BatchDb(path)
        for i, v in enumerate([2.0, 2.3, 2.1, 2.05]):
            db.add_reading("b1", i, float(i * 5), "turbidity_top", v, "V")
        db.add_temp("b1", 1, 1.0, 21.0, "T")
        db.add_temp("b1", 2, 2.0, 23.0, "T")
        now = time.monotonic()
        st = db.window_stats("b1", "turbidity_top", 60, now=now)
        self.assertEqual(st["n"], 4)
        self.assertAlmostEqual(st["max"] - st["min"], 0.3)
        self.assertIsNone(db.window_stats("b1", "conductivity", 60, now=now))   # 미연결 채널
        self.assertAlmostEqual(db.latest_temp("b1", 10.0, now=now), 22.0)
        self.assertIsNone(db.latest_temp("b1", 10.0, now=now + 60))            # 오래된 값은 버림
        base = db.channel_stats_until("b1", "turbidity_top", 6.0)
        self.assertEqual(base["n"], 2)
        with sqlite3.connect(path) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 6)


if __name__ == "__main__":
    unittest.main()
