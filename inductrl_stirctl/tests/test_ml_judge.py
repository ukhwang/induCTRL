"""상단 탁도 ML 판정(ml_judge) 테스트. 하드웨어·네트워크 없이 동작합니다."""
import copy
import math
import os
import random
import unittest

from inductrl import config as config_mod
from inductrl import db as db_mod
from inductrl.ml_judge import FEATURE_NAMES, MlTopJudge, judge_top, load_model
from inductrl.runner import BatchRunner
from tests.helpers import TempDirCase, example_cfg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _series_rising_flat(seed=7, t_end=60.0):
    """맑은 물 330에서 시작해 500 쪽으로 서서히 오르다 평평해지는 상단 탁도."""
    rng = random.Random(seed)
    out = []
    t = 0.0
    while t <= t_end + 1e-9:
        m = 0.0 if t < 1.0 else 1.0 - math.exp(-(t - 1.0) / 12.0)
        out.append((round(t, 3), 330.0 + 170.0 * m + rng.uniform(-0.8, 0.8)))
        t += 0.5
    return out


class TestMlJudgeUnit(unittest.TestCase):
    def test_load_model(self):
        model = load_model()
        self.assertEqual(model["format"], "decision_tree")
        self.assertEqual(list(model["features"]), list(FEATURE_NAMES))
        self.assertGreaterEqual(float(model["threshold"]), 0.9)
        self.assertIn("tree", model)
        # 학습 때 측정한 지표를 모델 파일이 같이 갖고 있습니다 (회귀 방지).
        metrics = model["eval_metrics"]
        self.assertEqual(metrics["flat_trap_fp"], 0)
        self.assertEqual(metrics["missed_runs"], 0)

    def test_flat_start_never_complete(self):
        samples = [(round(t * 0.5, 3), 330.0) for t in range(121)]
        out = judge_top(samples, 60.0)
        self.assertIsNotNone(out)
        self.assertFalse(out["complete"])
        self.assertIn("오른 적이 없음", out["reason"])

    def test_rising_then_flat_completes(self):
        samples = _series_rising_flat()
        judge = MlTopJudge(load_model())
        first = None
        last = None
        for (t, v) in samples:
            out = judge.observe(t, v)
            if out is not None:
                last = out
                if out["complete"] and first is None:
                    first = t
        self.assertIsNotNone(last)
        self.assertTrue(last["complete"])
        self.assertIsNotNone(first)
        self.assertGreater(first, 15.0)  # 오르는 도중이 아니라, 거의 다 섞인 뒤에 뜹니다.

    def test_exact_frozen_sensor_never_complete(self):
        # 8초까지 330→400으로 오르다가, 그 뒤로는 한 자리도 안 바뀌는 센서.
        samples = []
        t = 0.0
        while t <= 60.0 + 1e-9:
            v = 330.0 + (70.0 / 8.0) * t if t < 8.0 else 400.0
            samples.append((round(t, 3), v))
            t += 0.5
        out = judge_top(samples, 60.0)
        self.assertIsNotNone(out)
        self.assertFalse(out["complete"])
        self.assertIn("안 바뀜", out["reason"])

    def test_config_validation(self):
        cfg = example_cfg()
        cfg["ml_judge"] = {"enabled": False, "mode": "advisory",
                           "model": "ml_top_judge_v1.json", "min_elapsed_s": 10.0,
                           "confirm_cycles": 2}
        self.assertEqual(config_mod.validate_config(cfg), [])
        bad_mode = copy.deepcopy(cfg)
        bad_mode["ml_judge"]["mode"] = "live"
        self.assertTrue(config_mod.validate_config(bad_mode))
        bad_elapsed = copy.deepcopy(cfg)
        bad_elapsed["ml_judge"]["min_elapsed_s"] = -1.0
        self.assertTrue(config_mod.validate_config(bad_elapsed))
        not_dict = copy.deepcopy(cfg)
        not_dict["ml_judge"] = "on"
        self.assertTrue(config_mod.validate_config(not_dict))


class TestMlJudgeRunner(TempDirCase):
    def _ml_cfg(self):
        cfg = example_cfg()
        cfg["ml_judge"] = {"enabled": True, "mode": "advisory",
                           "model": "ml_top_judge_v1.json", "min_elapsed_s": 10.0,
                           "confirm_cycles": 2}
        return cfg

    def _run_sim(self, cfg, batch_id):
        """sim 물리를 쓰는 mock 실행. sim이 없으면 mock은 감쇠 진동 프로파일이라
        ML 모델이 학습한 모양(330→500 상승)과 달라서, 이 테스트는 sim을 씁니다."""
        import io as _io
        from inductrl.runner import BatchRunner, RunOptions
        from inductrl.sim import SimParams
        from inductrl.timeutil import SimClock
        sim = SimClock()
        params = SimParams(water_l=10.0, solute_g=500.0, control_mode="rule")
        opts = RunOptions(mode="mock", material="caco3", batch_id=batch_id,
                          samples=240, db_path=self.db_path, status_every=0, sim=params,
                          stop_grace_s=6.0, fast=True)
        return BatchRunner(cfg, opts, sim.now, sim.sleep, _io.StringIO(), _io.StringIO()).run()

    def test_ml_on_off_same_final_status(self):
        off = self._run_sim(example_cfg(), "ml-off")
        on = self._run_sim(self._ml_cfg(), "ml-on")
        # ML을 켜도 규칙 판정·최종 상태는 똑같아야 합니다.
        self.assertEqual(off.final_status, on.final_status)
        self.assertEqual(off.candidate_t, on.candidate_t)
        con = self.con()
        self.assertEqual(db_mod.list_ml_judgments(con, "ml-off"), [])
        rows = db_mod.list_ml_judgments(con, "ml-on")
        self.assertGreater(len(rows), 0)
        self.assertTrue(any(r["complete"] == 1 for r in rows))
        events = [e["event_type"] for e in self.events("ml-on")]
        self.assertIn("ml_complete", events)
        self.assertNotIn("ml_complete", [e["event_type"] for e in self.events("ml-off")])

    def test_ml_missing_model_fails_fast(self):
        cfg = self._ml_cfg()
        cfg["ml_judge"]["model"] = "no-such-model.json"
        with self.assertRaises(config_mod.ConfigError):
            self.run_mock(material="caco3", samples=10, batch_id="ml-bad", cfg=cfg)


if __name__ == "__main__":
    unittest.main()
