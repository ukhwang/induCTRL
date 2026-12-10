"""caco3_top(상단 탁도만) 시험: 재료 등록, 하한 가드, mock 실행, ML 켜기/끄기 동일성."""
import json
import os
import unittest

from inductrl import config as config_mod
from inductrl.decision import DecisionEngine
from inductrl.models import CH_TURBIDITY_TOP, EV_CANDIDATE, MATERIAL_CHANNELS, ST_OK, Reading

from tests.helpers import TempDirCase, example_cfg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _top_reading(t, value, ok=True):
    return Reading(CH_TURBIDITY_TOP, t, "", "[0]", value if ok else None, "V",
                   ST_OK if ok else "READ_ERROR", None if ok else "x")


def _demo_top_cfg(top_min=None):
    """시연 타이밍(0.5초/5초/10초/2초) + 전압 단위 하한의 caco3_top 설정."""
    cfg = example_cfg()
    dec = cfg["decision"]
    dec["interval_seconds"] = 0.5
    dec["window_seconds"] = 5.0
    dec["min_stir_seconds"] = 10.0
    dec["hold_seconds"] = 2.0
    dec["min_coverage"] = 0.9
    dec["running_rpm_min"] = None
    dec["caco3_top"] = {"turbidity_top_min": top_min,
                        "turbidity_top_max": None,
                        "turbidity_max_range": 0.05}
    return cfg


def _run_top(engine, until, value):
    out = []
    t = 0.0
    while t <= until + 1e-9:
        res = engine.update(t, None, {CH_TURBIDITY_TOP: _top_reading(t, value)})
        out.append((t, res))
        t = round(t + 0.5, 6)
    return out


class Caco3TopRegistrationTest(unittest.TestCase):
    def test_material_registered(self) -> None:
        self.assertEqual(MATERIAL_CHANNELS["caco3_top"], (CH_TURBIDITY_TOP,))

    def test_configs_validate(self) -> None:
        self.assertEqual(config_mod.validate_config(example_cfg()), [])
        with open(os.path.join(ROOT, "config.demo.json"), "r", encoding="utf-8") as f:
            demo = json.load(f)
        self.assertEqual(config_mod.validate_config(demo), [])
        self.assertIn("caco3_top", demo["decision"])
        self.assertIsNone(demo["decision"]["caco3_top"]["turbidity_top_min"])
        # 현장 검증 전에는 mapping_verified가 false여야 함
        self.assertFalse(demo["channels"]["turbidity_top"]["mapping_verified"])


class TopMinGuardTest(unittest.TestCase):
    def test_guard_blocks_flat_baseline(self) -> None:
        """하한(0.5V) 아래에서 평평한 맑은 물 값은 후보가 안 나옴."""
        engine = DecisionEngine(_demo_top_cfg(top_min=0.5), "caco3_top", "launch", 0.0)
        out = _run_top(engine, 30.0, 0.10)
        self.assertFalse(any(r.candidate for _, r in out))
        self.assertIn("below_min:" + CH_TURBIDITY_TOP, out[-1][1].reasons)

    def test_guard_allows_risen_stable(self) -> None:
        """하한 위에서 안정되면 12.0초(최소 10초+확인 2초)에 후보가 나옴."""
        engine = DecisionEngine(_demo_top_cfg(top_min=0.5), "caco3_top", "launch", 0.0)
        out = _run_top(engine, 30.0, 1.20)
        self.assertEqual([t for t, r in out if r.candidate], [12.0])

    def test_guard_dormant_when_null(self) -> None:
        """하한이 null이면 가드가 안 걸려 맑은 물에서도 12.0초에 후보가 나옴.
        그래서 현장에서 숫자를 넣기 전에는 이 후보를 믿으면 안 됨."""
        engine = DecisionEngine(_demo_top_cfg(top_min=None), "caco3_top", "launch", 0.0)
        out = _run_top(engine, 30.0, 0.10)
        self.assertEqual([t for t, r in out if r.candidate], [12.0])


class Caco3TopMockTest(TempDirCase):
    def test_mock_launch_candidate(self) -> None:
        """mock caco3_top, launch 시작, 회전수 없음 — 후보가 나오고 정지까지 확인됨."""
        summary = self.run_mock(material="caco3_top", scenario="normal", samples=200,
                                batch_id="top-01", start_trigger="launch")
        cands = [e for e in self.events("top-01") if e["event_type"] == EV_CANDIDATE]
        self.assertEqual(len(cands), 1)
        self.assertIsNotNone(summary.candidate_t)
        self.assertFalse(cands[0]["detail"]["verified"])  # 임계값·매핑 미검증
        self.assertEqual(summary.final_status, "AUTO_STOP_CONFIRMED")

    def test_ml_on_off_same_candidate(self) -> None:
        """ML을 켜도 끄나 규칙 후보 시각·최종 상태가 같아야 함 (ML은 기록만 함)."""
        off = self.run_mock(material="caco3_top", scenario="normal", samples=200,
                            batch_id="top-ml-off", start_trigger="launch")
        cfg = example_cfg()
        cfg["ml_judge"]["enabled"] = True
        on = self.run_mock(material="caco3_top", scenario="normal", samples=200,
                           batch_id="top-ml-on", start_trigger="launch", cfg=cfg)
        off_cand = [e for e in self.events("top-ml-off") if e["event_type"] == EV_CANDIDATE]
        on_cand = [e for e in self.events("top-ml-on") if e["event_type"] == EV_CANDIDATE]
        self.assertEqual(len(off_cand), 1)
        self.assertEqual(len(on_cand), 1)
        self.assertEqual(off_cand[0]["elapsed_s"], on_cand[0]["elapsed_s"])
        self.assertEqual(off.final_status, on.final_status)


if __name__ == "__main__":
    unittest.main()
