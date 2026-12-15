"""실물 자동 제어(autoctl) 테스트 — 하드웨어·Neon 없이."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import Agent  # noqa: E402
from autoctl import (AdamDoDriver, AutoControl, BatchDb, TempReader, control_settings,  # noqa: E402
                     parse_temp_line)
from tests.test_agent import FakeQueue, FakeRunner  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeDb:
    def __init__(self):
        self.state = "MIN_STIR"
        self.seq = 0
        self.candidate = None
        self.events = []
        self.temps = []
        self.final = {}

    def progress(self, batch_id):
        return {"state": self.state, "seq": self.seq, "candidate": self.candidate}

    def add_event(self, batch_id, event_type, elapsed_s, detail):
        self.events.append((event_type, detail))

    def add_temp(self, batch_id, seq, elapsed_s, value, raw):
        self.temps.append(value)

    def set_final_status(self, batch_id, status):
        self.final[batch_id] = status


class Pwm:
    def __init__(self, stop_ok=True):
        self.speeds = []
        self.stops = 0
        self.enabled = True
        self.stop_ok = stop_ok

    def set_speed(self, pct):
        self.speeds.append(pct)
        return pct

    def stop(self):
        self.stops += 1
        return self.stop_ok

    def close(self):
        pass


SETTINGS = control_settings({"control": {"high_pct": 90, "cruise_pct": 45, "boost_seconds": 20,
                                         "max_run_seconds": 300, "stale_decision_s": 15,
                                         "after_stop_record_s": 5, "fixed_auto_stop": True}})


def build(mode="rule", stop_ok=True, exit_code=None):
    clock = Clock()
    db = FakeDb()
    pwm = Pwm(stop_ok)
    control = AutoControl(pwm=pwm, db=db, settings=SETTINGS, clock=clock, log=lambda _m: None)
    queue = FakeQueue([{"id": 7, "action": "START",
                        "payload": {"material": "saltwater", "control_mode": mode, "target_rpm_pct": 65}}])
    runner = FakeRunner(exit_code=exit_code)
    agent = Agent(queue=queue, runner=runner, pwm=pwm, mode="observe", db_path=None, clock=clock,
                  sleep=lambda _s: None, log=lambda _m: None, control=control)
    agent.start()
    pwm.stops = 0
    agent.tick()
    return agent, clock, db, pwm, queue, runner


def advance(agent, clock, db, seconds, step=1.0):
    end = clock.t + seconds
    while clock.t < end:
        clock.t += step
        db.seq += 1
        agent.tick()


class AutoControlTests(unittest.TestCase):
    def test_rule_runs_selected_speed_then_stops_on_complete(self):
        agent, clock, db, pwm, queue, runner = build("rule")
        self.assertEqual(pwm.speeds, [65])
        advance(agent, clock, db, 30)
        self.assertEqual(pwm.stops, 0)
        db.candidate = {"verified": False, "since_t0_s": 31.0}
        advance(agent, clock, db, 1)
        self.assertEqual(pwm.stops, 1)
        kinds = [e[0] for e in db.events]
        self.assertEqual(kinds, ["stop_requested", "stop_confirmed"])
        self.assertEqual(agent.state, "running")         # 정지 후 몇 초 더 기록
        advance(agent, clock, db, 6)
        self.assertEqual(agent.state, "idle")
        self.assertEqual(runner.stops, 1)
        self.assertEqual(pwm.stops, 1)                   # 배치당 정지 1회
        done = queue.finished[-1]
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(done["result"]["auto_stop"]["reason"], "mix_complete")
        self.assertEqual(db.final["live-saltwater-test"], "AUTO_STOP_CONFIRMED")

    def test_ai_starts_fast_slows_then_stops(self):
        agent, clock, db, pwm, queue, _ = build("ai")
        self.assertEqual(pwm.speeds, [90])
        advance(agent, clock, db, 25)
        self.assertEqual(pwm.speeds, [90, 45])
        self.assertIn("speed_change", [e[0] for e in db.events])
        db.candidate = {"verified": True}
        advance(agent, clock, db, 7)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(queue.finished[-1]["status"], "COMPLETED")

    def test_ai_slows_early_when_nearly_mixed(self):
        agent, clock, db, pwm, _, _ = build("ai")
        db.state = "HOLDING"
        advance(agent, clock, db, 2)
        self.assertEqual(pwm.speeds, [90, 45])

    def test_fixed_never_auto_stops_until_time_limit(self):
        agent, clock, db, pwm, queue, _ = build("fixed")
        db.candidate = {"verified": True}
        advance(agent, clock, db, 100)
        self.assertEqual(pwm.stops, 0)
        advance(agent, clock, db, 210)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(queue.finished[-1]["result"]["auto_stop"]["reason"], "fixed_time")

    def test_fixed_stops_at_fixed_seconds_and_writes_summary(self):
        agent, clock, db, pwm, queue, _ = build("fixed")
        db.candidate = {"verified": True}             # 다 섞여도 FIXED 는 시간까지 돎
        advance(agent, clock, db, 118)
        self.assertEqual(pwm.stops, 0)
        advance(agent, clock, db, 12)
        self.assertEqual(pwm.stops, 1)
        summary = [d for e, d in db.events if e == "run_summary"]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["control_mode"], "fixed")
        self.assertEqual(summary[0]["stop_reason"], "fixed_time")
        self.assertAlmostEqual(summary[0]["on_s"], 120, delta=1.5)
        self.assertAlmostEqual(summary[0]["energy_wh"], 24.0 * summary[0]["on_s"] / 3600, places=3)
        self.assertIsNotNone(summary[0]["decided_at_s"])

    def test_rule_summary_records_decision_time(self):
        agent, clock, db, pwm, queue, _ = build("rule")
        advance(agent, clock, db, 40)
        db.candidate = {"verified": True}
        advance(agent, clock, db, 10)
        summary = [d for e, d in db.events if e == "run_summary"]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["stop_reason"], "mix_complete")
        self.assertLess(summary[0]["on_s"], 45)

    def test_web_stop_still_writes_summary(self):
        agent, clock, db, pwm, queue, _ = build("rule")
        advance(agent, clock, db, 20)
        queue.commands.append({"id": 8, "action": "STOP", "payload": {}})
        advance(agent, clock, db, 2)
        summary = [d for e, d in db.events if e == "run_summary"]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["stop_reason"], "manual_or_exit")

    def test_settings_loader_applies_from_next_batch(self):
        clock = Clock()
        loaded = dict(SETTINGS, fixed_seconds=7)
        control = AutoControl(pwm=Pwm(), db=FakeDb(), settings=SETTINGS, clock=clock, log=lambda _m: None,
                              settings_loader=lambda: loaded)
        control.begin("b1", {"control_mode": "fixed", "material": "saltwater"})
        self.assertEqual(control.s["fixed_seconds"], 7)

    def test_sensor_stale_stops_motor(self):
        agent, clock, db, pwm, queue, _ = build("rule")
        for _ in range(20):           # seq 가 늘지 않음 = stirctl/ADAM 기록 멈춤
            clock.t += 1.0
            agent.tick()
        self.assertEqual(pwm.stops, 1)
        self.assertEqual([e[1].get("reason") for e in db.events][0], "sensor_stale")

    def _running(self, pwm=None):
        clock, db = Clock(), FakeDb()
        pwm = pwm or Pwm()
        settings = control_settings({"control": {"stale_decision_s": 15, "after_stop_record_s": 5}})
        control = AutoControl(pwm=pwm, db=db, settings=settings, clock=clock, log=lambda _m: None)
        control.begin("b1", {"control_mode": "fixed", "material": "caco3_top", "target_rpm_pct": 60})
        return control, clock, db, pwm

    def test_running_marks_short_data_gap_and_keeps_going(self):
        control, clock, db, pwm = self._running()
        for _ in range(50):           # 50초 동안 판정 기록이 안 늘어도
            clock.t += 1.0
            self.assertIsNone(control.step())
        self.assertEqual(pwm.stops, 0)
        self.assertFalse(control.stop_sent)
        warns = [e for e in db.events if e[0] == "sensor_stale_warn"]
        self.assertEqual(len(warns), 1)
        db.seq += 1
        clock.t += 1.0
        control.step()
        self.assertIn("sensor_back", [e[0] for e in db.events])
        self.assertFalse(control.stop_sent)

    def test_running_stops_safely_after_long_data_gap(self):
        control, clock, db, pwm = self._running()
        for _ in range(61):
            clock.t += 1.0
            control.step()
        self.assertTrue(control.stop_sent)
        self.assertEqual(control.stop_reason, "sensor_stale")
        self.assertEqual(pwm.stops, 1)

    def test_motor_on_is_resent_while_running_but_not_when_paused(self):
        pwm = Pwm()
        pwm.keeps = 0
        def keep():
            pwm.keeps += 1
            return True
        pwm.keepalive = keep
        control, clock, db, _ = self._running(pwm)
        for _ in range(20):
            clock.t += 1.0
            db.seq += 1
            control.step()
        self.assertEqual(pwm.keeps, 4)                 # 5초마다
        control.pause()
        for _ in range(20):
            clock.t += 1.0
            db.seq += 1
            control.step()
        self.assertEqual(pwm.keeps, 4)                 # 일시정지 중엔 안 켬

    def test_failed_stop_is_marked_and_retried_once_at_finish(self):
        agent, clock, db, pwm, queue, _ = build("rule", stop_ok=False)
        db.candidate = {"verified": True}
        advance(agent, clock, db, 7)
        self.assertIn("stop_unconfirmed", [e[0] for e in db.events])
        self.assertEqual(pwm.stops, 2)                   # 자동 정지 1회 + 배치 종료 시 안전 정지
        self.assertEqual(db.final["live-saltwater-test"], "STOP_UNCONFIRMED")

    def test_web_stop_still_works_during_auto_control(self):
        agent, clock, db, pwm, queue, runner = build("rule")
        queue.commands.append({"id": 8, "action": "STOP", "payload": {}})
        clock.t += 1
        agent.tick()
        self.assertEqual(agent.state, "idle")
        self.assertFalse(agent.control.active)
        self.assertEqual(pwm.stops, 1)

    def test_temperature_is_recorded_while_running(self):
        agent, clock, db, pwm, _, _ = build("rule")
        reader = TempReader("/dev/null")
        agent.control.temp = reader
        reader.feed("TEMP 23.50\n")
        advance(agent, clock, db, 2)
        self.assertEqual(db.temps, [23.5])               # 같은 값은 한 번만
        reader.feed("23.75")
        advance(agent, clock, db, 1)
        self.assertEqual(db.temps, [23.5, 23.75])


class FakeResp:
    def __init__(self, error=False):
        self.error = error

    def isError(self):
        return self.error


class FakeModbus:
    def __init__(self, fail_times=0, connect_ok=True):
        self.calls = []
        self.fail_times = fail_times
        self.connect_ok = connect_ok

    def connect(self):
        return self.connect_ok

    def write_coil(self, address, value, slave=0):
        self.calls.append((address, value, slave))
        if self.fail_times > 0:
            self.fail_times -= 1
            return FakeResp(error=True)
        return FakeResp()

    def close(self):
        pass


class AdamDoTests(unittest.TestCase):
    CFG = {"host": "192.168.1.100", "port": 502, "unit_id": 1, "write_timeout_s": 1.0,
           "motor_do": {"coil_address": 16, "on_value": True}}

    def make(self, **kw):
        client = FakeModbus(**kw)
        return AdamDoDriver.from_config(self.CFG, client_factory=lambda: client, log=lambda _m: None), client

    def test_on_off(self):
        drv, client = self.make()
        self.assertEqual(drv.set_speed(60), 100)
        self.assertTrue(drv.stop())
        self.assertEqual(client.calls, [(16, True, 1), (16, False, 1)])

    def test_stop_retries_once(self):
        drv, client = self.make(fail_times=1)
        self.assertTrue(drv.stop())
        self.assertEqual(len(client.calls), 2)

    def test_stop_frees_adam_connection_first(self):
        drv, client = self.make(fail_times=3)
        drv._sleep = lambda _s: None
        order = []
        drv.release_bus = lambda: order.append(("release", len(client.calls)))
        self.assertTrue(drv.stop())
        self.assertEqual(order, [("release", 1)])      # 첫 끄기가 안 들어가면 읽기 연결을 비우고
        self.assertEqual(len(client.calls), 4)          # 새 연결로 빠르게 다시 보냄

    def test_on_failure_reports_none(self):
        drv, client = self.make(connect_ok=False)
        self.assertIsNone(drv.set_speed(60))
        self.assertFalse(drv.stop())
        self.assertEqual(client.calls, [])

    def test_pause_retries_off_without_killing_the_recording(self):
        drv, client = self.make()
        released = []
        drv.release_bus = lambda: released.append(1)
        drv._sleep = lambda _s: None
        fails = {"n": 2}
        real = drv._write_once
        def flaky(value):
            if fails["n"] > 0:
                fails["n"] -= 1
                return False
            return real(value)
        drv._write_once = flaky
        self.assertTrue(drv.stop_keep_reading())
        self.assertEqual(released, [])                  # stirctl(기록) 은 살아 있음

    def test_missing_address_is_clear_error(self):
        with self.assertRaises(ValueError):
            AdamDoDriver.from_config({"host": "h", "motor_do": {"coil_address": None}})

    def test_ai_mode_skips_slowdown_with_on_off_motor(self):
        drv, client = self.make()
        clock = Clock()
        db = FakeDb()
        ctl = AutoControl(pwm=drv, db=db, settings=SETTINGS, clock=clock, log=lambda _m: None)
        ctl.begin("b", {"control_mode": "ai"})
        for _ in range(30):
            clock.t += 1
            db.seq += 1
            ctl.step()
        self.assertTrue(all(c[1] is True for c in client.calls))   # 감속 쓰기 없음(켜기 유지만)
        self.assertEqual(len(client.calls), 6)                     # 5초마다 켜기 다시 보냄
        client.calls.clear()
        db.candidate = {"verified": True}
        clock.t += 1
        db.seq += 1
        ctl.step()
        self.assertEqual(client.calls, [(16, False, 1)])  # 완료 → 끄기 1회


class TempParseTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(parse_temp_line("TEMP 23.50"), 23.5)
        self.assertEqual(parse_temp_line("T=21.0C"), 21.0)
        self.assertEqual(parse_temp_line("24.06"), 24.06)
        self.assertIsNone(parse_temp_line("-127.00"))   # 센서 끊김
        self.assertIsNone(parse_temp_line("85.00"))     # 전원 직후 값
        self.assertIsNone(parse_temp_line("hello"))


class BatchDbTests(unittest.TestCase):
    def test_reads_stirctl_tables(self):
        stirctl = Path(__file__).resolve().parents[3] / "inductrl_stirctl"
        sys.path.insert(0, str(stirctl))
        from inductrl import db as db_mod
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "x.sqlite3")
        con = db_mod.connect(path)
        con.execute("INSERT INTO batches VALUES ('b1','saltwater','observe','rpm',NULL,'t',NULL,'{}','h','RUNNING')")
        con.execute("INSERT INTO decision_log (batch_id, seq, monotonic_s, elapsed_s, state) "
                    "VALUES ('b1', 4, 1, 1, 'HOLDING')")
        con.execute("INSERT INTO events (batch_id, event_type, at_utc, detail_json) "
                    "VALUES ('b1','candidate','t', ?)", (json.dumps({"verified": False}),))
        con.commit()
        con.close()
        db = BatchDb(path)
        self.assertEqual(db.progress("b1"), {"state": "HOLDING", "seq": 4, "candidate": {"verified": False}})
        db.add_temp("b1", 4, 1.0, 22.5, "TEMP 22.5")
        db.add_event("b1", "stop_confirmed", 1.0, {"method": "pwm_ack"})
        db.set_final_status("b1", "AUTO_STOP_CONFIRMED")
        with sqlite3.connect(path) as check:
            self.assertEqual(check.execute("SELECT value, unit FROM readings WHERE channel='temp_c'").fetchone(),
                             (22.5, "°C"))
            self.assertEqual(check.execute("SELECT final_status FROM batches").fetchone()[0], "AUTO_STOP_CONFIRMED")


class RecheckDb(FakeDb):
    def __init__(self):
        super().__init__()
        self.value = 2.0

    def latest_value(self, batch_id, channel, n=3):
        return self.value

    def add_reading(self, *args):
        pass


class RecheckTests(unittest.TestCase):
    def build(self):
        clock = Clock()
        db = RecheckDb()
        pwm = Pwm()
        settings = control_settings({"control": {"recheck_seconds": 10, "recheck_delta": 0.3,
                                                 "restir_seconds": 20, "max_restirs": 2,
                                                 "after_stop_record_s": 0, "max_run_seconds": 600}})
        control = AutoControl(pwm=pwm, db=db, settings=settings, clock=clock, log=lambda _m: None)
        control.begin("b1", {"material": "caco3_top", "control_mode": "rule", "target_rpm_pct": 60})
        return control, clock, db, pwm

    def run_for(self, control, clock, db, seconds):
        out = None
        for _ in range(int(seconds)):
            clock.t += 1
            db.seq += 1
            out = control.step() or out
        return out

    def test_stays_stopped_when_values_hold(self):
        control, clock, db, pwm = self.build()
        db.candidate = {"verified": False}
        self.run_for(control, clock, db, 1)
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(control.phase, "verify")
        done = self.run_for(control, clock, db, 12)
        self.assertIsNotNone(done)
        self.assertEqual(control.restirs, 0)
        self.assertIn("recheck_ok", [e[0] for e in db.events])

    def test_restirs_when_value_drifts_and_caps_count(self):
        control, clock, db, pwm = self.build()
        db.candidate = {"verified": False}
        self.run_for(control, clock, db, 1)
        db.value = 1.5                                  # 멈춘 뒤 값이 크게 바뀜 → 덜 섞임
        self.run_for(control, clock, db, 2)
        self.assertEqual(control.phase, "restir")
        self.assertEqual(pwm.speeds[-1], 60)
        self.run_for(control, clock, db, 21)            # 20초 다시 돌리고 다시 멈춤
        self.assertEqual(pwm.stops, 2)
        self.assertEqual(control.phase, "verify")
        db.value = 0.5                                  # 또 바뀜 → 2회째
        self.run_for(control, clock, db, 23)
        db.value = 3.0                                  # 또 바뀌어도 최대 2회라 더는 안 돌림
        done = self.run_for(control, clock, db, 15)
        self.assertEqual(control.restirs, 2)
        self.assertIsNotNone(done)
        self.assertEqual(control.summary()["restirs"], 2)
        self.assertGreaterEqual(control.summary()["restir_extra_s"], 40)


class NoMaterialTests(unittest.TestCase):
    def build(self, spread, clear=None):
        clock = Clock()
        db = RecheckDb()
        db.channel_stats = lambda b, c: {"min": 1.0, "max": 1.0 + spread, "avg": 1.0 + spread / 2, "n": 30}
        pwm = Pwm()
        settings = control_settings({"control": {"after_stop_record_s": 0, "no_material_range": 0.1,
                                                 "clear_water_v": clear, "recheck_seconds": 5}})
        control = AutoControl(pwm=pwm, db=db, settings=settings, clock=clock, log=lambda _m: None)
        control.begin("b1", {"material": "caco3_top", "control_mode": "rule"})
        db.candidate = {"verified": False}
        clock.t += 1
        control.step()
        return control, db

    def test_flat_signal_means_nothing_to_mix(self):
        control, db = self.build(0.02)
        self.assertEqual(control.stop_reason, "no_material")
        self.assertIn("no_material", [e[0] for e in db.events])
        self.assertEqual(control.phase, "run")            # 다시 확인 안 함

    def test_moving_signal_is_real_mix(self):
        control, _ = self.build(1.5)
        self.assertEqual(control.stop_reason, "mix_complete")

    def test_near_clear_water_value(self):
        control, _ = self.build(0.5, clear=1.2)
        self.assertEqual(control.stop_reason, "no_material")


class PowerParseTests(unittest.TestCase):
    def test_common_ina226_lines(self):
        from autoctl import parse_power_line, PowerReader
        self.assertAlmostEqual(parse_power_line("POWER 4.20"), 4.2)
        self.assertAlmostEqual(parse_power_line("Power: 4200 mW"), 4.2)
        self.assertAlmostEqual(parse_power_line("power_mW: 4200"), 4.2)
        self.assertAlmostEqual(parse_power_line("12.0V 0.35A 4.2W"), 4.2)
        self.assertIsNone(parse_power_line("TEMP 23.5"))
        r = PowerReader()
        r.feed("Bus Voltage: 12.0 V")
        r.feed("Current: 350 mA")
        self.assertAlmostEqual(r.latest()[0], 4.2)

    def test_low_side_ina226_uses_supply_voltage(self):
        from autoctl import PowerReader
        r = PowerReader(supply_v=12.0, offset_a=0.038)
        r.feed("Voltage: 0.245 V | Current: -0.365 A | Power: -0.090 W")
        self.assertAlmostEqual(r.latest()[0], 12.0 * (0.365 - 0.038), places=3)

    def test_wrong_baud_after_banner_reprobes(self):
        """인사 줄만 오고 전력 줄이 안 오면 다른 속도로 다시 찾아 값을 받습니다(2026-12-15 현장)."""
        import time as _t
        from autoctl import PowerReader

        class Port:
            def __init__(self, lines):
                self.lines = list(lines)

            def readline(self):
                _t.sleep(0.01)
                return self.lines.pop(0).encode() if self.lines else b""

            def close(self):
                pass

        r = PowerReader("auto", "auto", log=lambda _m: None, supply_v=24.0, offset_a=0.038)
        r.SILENT_S = 0.3
        r.candidates = lambda: ["/dev/ttyUSB0"]

        def open_port(port):
            if r.baud == 9600:
                return Port(["INA226 CONNECTED\n"] + ["\x8f\x02garbage\n"] * 200)
            return Port(["Voltage: 0.000 V | Current: -0.400 A | Power: 0.000 W\n"] * 2000)
        r._open_port = open_port
        r.start()
        try:
            deadline = _t.monotonic() + 15
            while r.latest() is None and _t.monotonic() < deadline:
                _t.sleep(0.05)
            self.assertIsNotNone(r.latest())
            self.assertEqual(r.baud, 115200)
            self.assertAlmostEqual(r.latest()[0], 24.0 * (0.4 - 0.038), places=3)
        finally:
            r.close()


if __name__ == "__main__":
    unittest.main()
