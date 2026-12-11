"""센서 퓨전 설정(SENSOR_FUSION_SPEC 6장) 회귀 가드: 현장 설정 검증 통과 · 널 필터 · 판정 시각 불변."""
import copy
import json
import os
import sys
import unittest

from inductrl import config as config_mod
from inductrl.decision import DecisionEngine
from inductrl.models import CH_TURBIDITY_TOP, ST_OK, Reading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIC = os.path.join(os.path.dirname(ROOT), "webapp", "mic")
if MIC not in sys.path:
    sys.path.insert(0, MIC)

from autoctl import control_settings  # noqa: E402

FUSION_KEYS = ("power_window_seconds", "power_min_samples", "power_stable_range", "power_floor_w",
               "power_score_min", "power_settle_seconds", "turb_baseline_seconds", "turb_min_baseline_v",
               "turb_rel_ratio", "turb_score_min", "composite_min", "temp_ref_c", "temp_min_stir_per_c",
               "temp_min_stir_max_extra_s", "temp_max_age_s", "saturation_v", "saturation_side",
               "require_power_when_saturated", "no_material_min_v", "fusion_max_hold_seconds")


def _site():
    with open(os.path.join(ROOT, "config.site.json"), "r", encoding="utf-8") as f:
        return json.load(f)


class FusionConfigTest(unittest.TestCase):
    def test_site_config_has_fusion_keys_and_validates(self) -> None:
        cfg = _site()
        for key in FUSION_KEYS:
            self.assertIn(key, cfg["control"])
        self.assertEqual(config_mod.validate_config(cfg), [])
        self.assertFalse(cfg["decision"]["thresholds_verified"])          # 미검증 표시 유지

    def test_control_settings_reads_fusion_and_min_stir(self) -> None:
        cfg = _site()
        s = control_settings(cfg)
        self.assertEqual(s["power_stable_range"], 0.15)
        self.assertEqual(s["min_stir_seconds"], cfg["decision"]["min_stir_seconds"])
        self.assertIsNone(s["saturation_v"])
        self.assertEqual(s["_decision"]["caco3_top"]["turbidity_max_range"], 0.05)

    def test_null_filter(self) -> None:
        s = control_settings({"control": {"power_stable_range": None, "clear_water_v": None,
                                          "saturation_v": None, "saturation_side": "sideways"}})
        self.assertEqual(s["power_stable_range"], 0.15)                   # None 이 기본값을 덮지 않음
        self.assertIsNone(s["clear_water_v"])
        self.assertIsNone(s["saturation_v"])
        self.assertEqual(s["saturation_side"], "below")                   # 잘못된 값은 기본값
        self.assertEqual(s["min_stir_seconds"], 30.0)


def _reading(t, value):
    return Reading(CH_TURBIDITY_TOP, t, "", "[0]", value, "V", ST_OK, None)


class CandidateTimingTest(unittest.TestCase):
    def _cfg(self, with_fusion):
        cfg = copy.deepcopy(_site())
        dec = cfg["decision"]
        dec.update({"interval_seconds": 0.5, "window_seconds": 5.0, "min_stir_seconds": 10.0,
                    "hold_seconds": 2.0, "min_coverage": 0.9, "running_rpm_min": None})
        if not with_fusion:
            cfg["control"] = {k: v for k, v in cfg["control"].items() if k not in FUSION_KEYS}
        return cfg

    def _cand_times(self, cfg):
        engine = DecisionEngine(cfg, "caco3_top", "launch", 0.0)
        out, t = [], 0.0
        while t <= 30.0 + 1e-9:
            if engine.update(t, None, {CH_TURBIDITY_TOP: _reading(t, 1.2)}).candidate:
                out.append(t)
            t = round(t + 0.5, 6)
        return out

    def test_candidate_timing_unchanged_with_fusion_keys(self) -> None:
        self.assertEqual(self._cand_times(self._cfg(True)), [12.0])
        self.assertEqual(self._cand_times(self._cfg(True)), self._cand_times(self._cfg(False)))


if __name__ == "__main__":
    unittest.main()
