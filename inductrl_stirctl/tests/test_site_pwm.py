"""전시장 실물 설정(config.site.json): RPM 센서 없이 'PWM 가동'으로 판정이 끝까지 가는지."""
import io
import json
import os
import unittest

from inductrl import config as config_mod
from inductrl import decode
from inductrl.acquisition import SampleSource
from inductrl.actuator import NoWriteActuator
from inductrl.probe import floats_from_registers, plausible
from inductrl.runner import BatchRunner, RunOptions
from inductrl.timeutil import SimClock

from tests.helpers import ROOT, TempDirCase

SITE_CONFIG = os.path.join(ROOT, "config.site.json")


def site_cfg():
    with open(SITE_CONFIG, "r", encoding="utf-8") as f:
        return json.load(f)


class FakeAdam(SampleSource):
    """AI_0 / AI_2 를 float32(big) 로 돌려줍니다. 처음엔 흔들리다가 안정됩니다."""

    def __init__(self, clock, settle_at_s=40.0):
        self.clock = clock
        self.t0 = clock()
        self.settle_at = settle_at_s
        self.calls = []

    def read_channel(self, name, ch_cfg):
        self.calls.append(name)
        t = self.clock() - self.t0
        wobble = 0.4 if (t < self.settle_at and int(t * 2) % 2) else 0.0
        value = 2.0 + wobble
        return decode.encode_registers(value, "float32", ch_cfg["word_order"])

    def read_feedback(self, fb_cfg):
        raise AssertionError("피드백은 쓰지 않습니다")

    def close(self):
        pass


class SiteRunner(BatchRunner):
    def _build_io(self):
        self.source = FakeAdam(self.clock)
        self.actuator = NoWriteActuator()


class SiteConfigTests(TempDirCase):
    def test_site_config_is_valid(self):
        cfg = site_cfg()
        self.assertEqual(config_mod.validate_config(cfg), [])
        self.assertEqual(cfg["host"], "192.168.1.100")
        self.assertEqual(cfg["channels"]["turbidity_top"]["address_zero_based"], 0)
        self.assertTrue(cfg["channels"]["turbidity_top"]["mapping_verified"])
        self.assertIsNone(cfg["channels"]["turbidity_bottom"]["address_zero_based"])
        self.assertEqual(cfg["motor_do"]["coil_address"], 2)
        self.assertEqual(cfg["actuator"]["stop_coil_address"], 2)
        self.assertIs(cfg["actuator"]["stop_value"], False)
        self.assertEqual(cfg["channels"]["conductivity"]["address_zero_based"], 2)
        self.assertEqual(cfg["decision"]["running_signal"], "pwm")

    def test_bad_running_signal_rejected(self):
        cfg = site_cfg()
        cfg["decision"]["running_signal"] = "magic"
        cfg["decision"]["ignore_channels"] = ["rpm"]
        errors = config_mod.validate_config(cfg)
        self.assertTrue(any("running_signal" in e for e in errors))
        self.assertTrue(any("ignore_channels" in e for e in errors))

    def _run(self, material):
        clock = SimClock()
        opts = RunOptions(mode="observe", material=material, batch_id="site-" + material, samples=200,
                          db_path=self.db_path, status_every=0)
        runner = SiteRunner(site_cfg(), opts, clock=clock.now, sleep=clock.sleep,
                            out=io.StringIO(), err=io.StringIO())
        return runner.run(), runner

    def test_caco3_top_only_reaches_candidate_without_rpm(self):
        summary, runner = self._run("caco3_top")
        self.assertIsNotNone(summary.candidate_t)
        self.assertFalse(summary.stop_requested)          # observe: 쓰기 없음, 정지는 MIC 에이전트 몫
        self.assertIn("turbidity_top", runner.source.calls)
        self.assertNotIn("turbidity_bottom", runner.source.calls)
        events = [e["event_type"] for e in self.events("site-caco3_top")]
        self.assertIn("candidate", events)
        # 흔들리는 동안(40초 전)에는 완료로 보지 않습니다.
        self.assertGreater(summary.candidate_t - 0.0, 40.0)

    def test_saltwater_reaches_candidate_without_rpm(self):
        summary, _ = self._run("saltwater")
        self.assertIsNotNone(summary.candidate_t)


class ProbeTests(unittest.TestCase):
    def test_both_word_orders_shown(self):
        regs = decode.encode_registers(2.5, "float32", "little")
        floats = floats_from_registers(regs)
        self.assertAlmostEqual(floats["little"], 2.5, places=5)
        self.assertTrue(plausible(floats["little"]))
        self.assertFalse(plausible(floats["big"]))


if __name__ == "__main__":
    unittest.main()
