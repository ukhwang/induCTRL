"""RUNNING 일시정지/다시 시작(최대 5번) · 한 실험 기록 · 전력량(Wh) 계산 확인."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import Agent  # noqa: E402
from autoctl import AutoControl, control_settings  # noqa: E402
from local_server import LocalQueue, normalize_command  # noqa: E402
from tests.test_agent import FakeQueue, FakeRunner  # noqa: E402
from tests.test_autoctl import Clock, FakeDb, Pwm, advance  # noqa: E402


def build(mode="fixed"):
    clock = Clock()
    db = FakeDb()
    pwm = Pwm()
    settings = control_settings({"control": {"max_run_seconds": 600, "after_stop_record_s": 0}})
    control = AutoControl(pwm=pwm, db=db, settings=settings, clock=clock, log=lambda _m: None)
    queue = FakeQueue([{"id": 1, "action": "START",
                        "payload": {"material": "caco3_top", "control_mode": mode, "target_rpm_pct": 60,
                                    "water_l": 1.0, "solute_g": 100}}])
    agent = Agent(queue=queue, runner=FakeRunner(), pwm=pwm, mode="observe", db_path=None, clock=clock,
                  sleep=lambda _s: None, log=lambda _m: None, control=control)
    agent.start()
    pwm.stops = 0
    agent.tick()
    return agent, clock, db, pwm, queue


def send(agent, clock, queue, action, cid):
    queue.commands.append({"id": cid, "action": action, "payload": {}})
    clock.t += 0.001
    agent.tick()
    return queue.finished[-1]


def summary(db):
    return [d for k, d in db.events if k == "run_summary"][-1]


class PauseTests(unittest.TestCase):
    def test_pause_resume_stop_is_one_experiment(self):
        agent, clock, db, pwm, queue = build()
        advance(agent, clock, db, 20)
        self.assertEqual(send(agent, clock, queue, "PAUSE", 2)["status"], "COMPLETED")
        self.assertEqual(pwm.stops, 1)
        self.assertEqual(agent.state, "paused")
        advance(agent, clock, db, 30)                     # 멈춘 30초는 켜진 시간에서 빠짐
        self.assertEqual(agent.state, "paused")           # 센서 끊김·최대시간으로 끝나지 않음
        self.assertEqual(send(agent, clock, queue, "RESUME", 3)["status"], "COMPLETED")
        self.assertEqual(pwm.speeds[-1], 60)
        advance(agent, clock, db, 10)
        send(agent, clock, queue, "STOP", 4)
        s = summary(db)
        self.assertAlmostEqual(s["on_s"], 30.0, delta=0.1)
        self.assertEqual((s["pauses"], s["resumes"]), (1, 1))
        self.assertAlmostEqual(s["pause_total_s"], 30.0, delta=0.1)
        self.assertEqual(len([k for k, _ in db.events if k == "run_summary"]), 1)   # 한 실험
        self.assertEqual(agent.state, "idle")

    def test_stop_while_paused_ends_at_last_pause(self):
        agent, clock, db, pwm, queue = build()
        advance(agent, clock, db, 25)
        send(agent, clock, queue, "PAUSE", 2)
        advance(agent, clock, db, 40)
        send(agent, clock, queue, "STOP", 3)
        s = summary(db)
        self.assertAlmostEqual(s["on_s"], 25.0, delta=0.1)
        self.assertAlmostEqual(s["ended_at_s"], 25.0, delta=0.1)
        self.assertEqual(s["stop_reason"], "manual_or_exit")

    def test_resume_limit_is_five(self):
        agent, clock, db, pwm, queue = build()
        cid = 2
        for _ in range(5):
            advance(agent, clock, db, 2)
            self.assertEqual(send(agent, clock, queue, "PAUSE", cid)["status"], "COMPLETED")
            self.assertEqual(send(agent, clock, queue, "RESUME", cid + 1)["status"], "COMPLETED")
            cid += 2
        send(agent, clock, queue, "PAUSE", cid)
        sixth = send(agent, clock, queue, "RESUME", cid + 1)
        self.assertEqual(sixth["status"], "FAILED")
        self.assertIn("최대 5번", sixth["error"])
        self.assertEqual(queue.heartbeats[-1]["detail"]["pause"]["resumes_left"], 0)

    def test_pause_only_in_running_mode(self):
        agent, clock, db, pwm, queue = build("rule")
        result = send(agent, clock, queue, "PAUSE", 2)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(agent.state, "running")


class LocalQueuePauseTests(unittest.TestCase):
    def test_normalize_and_guard(self):
        self.assertEqual(normalize_command({"action": "pause"}), {"action": "PAUSE", "payload": {}})
        self.assertEqual(normalize_command({"action": "RESUME"}), {"action": "RESUME", "payload": {}})
        q = LocalQueue()
        code, body = q.send({"action": "PAUSE"})
        self.assertEqual(code, 409)
        q.heartbeat(state="idle")
        self.assertEqual(q.send({"action": "START", "material": "caco3", "control_mode": "fixed"})[0], 202)
        q.claim()
        self.assertEqual(q.send({"action": "PAUSE"})[0], 202)
        q.heartbeat(state="paused", detail={"pause": {"paused": True, "resumes_left": 5}})
        self.assertTrue(q.status()["mic"]["pause"]["paused"])


class FakePower:
    def __init__(self, clock, watts):
        self.clock = clock
        self.watts = watts

    def latest(self, max_age_s=5.0):
        return self.watts, self.clock(), "raw"


class EnergyTests(unittest.TestCase):
    def test_seven_watts_for_two_minutes_is_about_0_233_wh(self):
        clock = Clock()
        db = FakeDb()
        db.add_reading = lambda *a: None
        settings = control_settings({"control": {"max_run_seconds": 600}})
        ctl = AutoControl(pwm=Pwm(), db=db, settings=settings, clock=clock, log=lambda _m: None,
                          power=FakePower(clock, 7.0))
        ctl.begin("b", {"material": "caco3_top", "control_mode": "fixed", "solute_g": 100})
        for _ in range(121):
            ctl.step()
            clock.t += 1
            db.seq += 1
        s = ctl.summary()
        self.assertTrue(s["energy_measured"])
        self.assertAlmostEqual(s["energy_wh"], 7.0 * 120 / 3600, places=3)   # 0.233 Wh
        self.assertAlmostEqual(s["energy_j"], 840.0, delta=1)


if __name__ == "__main__":
    unittest.main()
