"""결과 비교(C3): 같은 투입량 매칭 · 양 다름 경고 · 에너지 효율(Wh/100g) · 요약 CSV 퓨전 열."""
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
from inductrl import db as stir_db  # noqa: E402


def run(rid, mode, on_s, wh, water, solute, material="caco3_top"):
    return {"id": rid, "material": material, "control_mode": mode, "has_summary": True, "on_s": on_s,
            "energy_wh": wh, "stop_reason": "mix_complete", "water_l": water, "solute_g": solute,
            "wh_per_100g": results.wh_per_100g(wh, solute), "label": "", "created_at": "", "finished": True,
            "final_status": "AUTO_STOP_CONFIRMED", "decided_at_s": None}


class CompareAmountTests(unittest.TestCase):
    def test_compare_prefers_matching_amounts(self):
        runs = [run("r-new", "rule", 50, 0.1, 1.0, 200),          # 최신이지만 양이 다름
                run("r-old", "rule", 60, 0.12, 2.0, 400),         # 기준과 같은 양
                run("f", "fixed", 120, 0.24, 2.0, 400)]
        item = results.compare(runs)[0]
        self.assertEqual(item["rule"]["id"], "r-old")
        self.assertTrue(item["amount_match"]["rule"])
        self.assertFalse(item["amount_mismatch"])
        self.assertEqual(item["amount"], {"water_l": 2.0, "solute_g": 400})
        self.assertEqual(item["time_saved_pct"], 50.0)

    def test_compare_flags_amount_mismatch(self):
        runs = [run("r", "rule", 50, 0.1, 1.0, 200), run("f", "fixed", 120, 0.24, 2.0, 400)]
        item = results.compare(runs)[0]
        self.assertEqual(item["rule"]["id"], "r")
        self.assertTrue(item["amount_mismatch"])
        self.assertFalse(item["amount_match"]["rule"])
        page = results.render_page(runs, {})
        self.assertIn("넣은 양이 다름", page)

    def test_compare_keeps_latest_when_amounts_unknown(self):
        runs = [run("r2", "rule", 50, 0.1, None, None), run("r1", "rule", 70, 0.1, 1.0, 100),
                run("f", "fixed", 120, 0.24, None, None)]
        item = results.compare(runs)[0]
        self.assertEqual(item["rule"]["id"], "r2")
        self.assertFalse(item["amount_mismatch"])
        self.assertTrue(item["amount_unknown"])
        self.assertNotIn("넣은 양이 다름", results.render_page(runs, {}))


class EnergyPer100gTests(unittest.TestCase):
    def test_wh_per_100g(self):
        self.assertEqual(results.wh_per_100g(0.2, 200), 0.1)
        self.assertEqual(results.wh_per_100g(0.05, 50), 0.1)
        self.assertIsNone(results.wh_per_100g(0.2, 0))           # 맑은 물
        self.assertIsNone(results.wh_per_100g(None, 100))
        self.assertIsNone(results.wh_per_100g(0.2, None))

    def test_compare_and_page_show_energy_per_100g(self):
        runs = [run("r", "rule", 60, 0.1, 1.0, 200), run("f", "fixed", 120, 0.2, 1.0, 200)]
        item = results.compare(runs)[0]
        self.assertEqual(item["wh_per_100g"], {"fixed": 0.1, "rule": 0.05, "ai": None})
        page = results.render_page(runs, {})
        self.assertIn("가루 100g당", page)
        self.assertIn("0.050 Wh", page)


class SummaryCsvFusionTests(unittest.TestCase):
    def test_summary_csv_has_fusion_columns_at_end(self):
        path = os.path.join(tempfile.mkdtemp(), "d.sqlite3")
        con = stir_db.connect(path)
        con.execute("INSERT INTO batches (batch_id, material, mode, start_trigger, created_at_utc, finished_at_utc, "
                    "config_json, config_hash, final_status) VALUES ('b','caco3_top','observe','launch','t','t','{}','h',"
                    "'AUTO_STOP_CONFIRMED')")
        summary = {"control_mode": "rule", "material": "caco3_top", "on_s": 40, "energy_wh": 0.08,
                   "solute_g": 100, "water_l": 1, "stop_reason": "mix_complete",
                   "fusion": {"ci": 0.91, "power_var": 0.03, "temp_c": 21.5, "effective_min_stir_s": 35.3}}
        con.execute("INSERT INTO events (batch_id, event_type, at_utc, elapsed_s, detail_json) VALUES "
                    "('b','run_summary','t',40,?)", (json.dumps(summary),))
        con.commit()
        con.close()
        lines = results.summary_csv(path).lstrip("﻿").splitlines()
        self.assertTrue(lines[0].startswith("시작 (한국),이름,재료,물 (L),용질 (g),모드"))
        self.assertTrue(lines[0].endswith("기록 ID,에너지 효율 (Wh/100g),수온 (°C · 판정용),최소 교반 (초 · 온도 보정),전력 변동률,안정 지수(CI)"))
        self.assertTrue(lines[1].endswith(",b,0.08,21.5,35.3,0.03,0.91"))

    def test_event_text_has_fusion_events(self):
        for code in ("fusion_hold", "fusion_ready", "fusion_timeout", "turbidity_saturated"):
            self.assertIn(code, results.EVENT_TEXT)
        self.assertEqual(results.MATERIAL_TEXT["caco3_bottom"], "탄산칼슘(하부 탁도)")

    def test_nullable_fusion_settings(self):
        cfg_path = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"control": {"saturation_v": 0.2}}, fh)
        ok, msg = results.save_settings(cfg_path, {"saturation_v": "", "power_stable_range": "0.2"})
        self.assertTrue(ok, msg)
        cfg = json.load(open(cfg_path))
        self.assertIsNone(cfg["control"]["saturation_v"])
        self.assertEqual(cfg["control"]["power_stable_range"], 0.2)


if __name__ == "__main__":
    unittest.main()


class StaticFilesTests(unittest.TestCase):
    def test_every_public_module_is_served_by_mic(self):
        """index.html·모듈이 부르는 .js 가 MIC 서버 STATIC 목록에 모두 있어야 함(없으면 화면이 통째로 멈춤)."""
        import re
        from local_server import STATIC
        public = HERE.parent / "public"
        names = set(re.findall(r'src="/([\w.-]+\.js)"', (public / "index.html").read_text(encoding="utf-8")))
        for js in public.glob("*.js"):
            names |= set(re.findall(r"from '\./([\w.-]+\.js)'", js.read_text(encoding="utf-8")))
        missing = sorted(n for n in names if "/" + n not in STATIC)
        self.assertEqual(missing, [])


class CycleAiSavingsTests(unittest.TestCase):
    def cycle(self, quality):
        r = run("a", "ai", 60, 0.1, 1.0, 0.5)
        r.update(stop_reason="cycle_matched", quality=quality, ai={"policy": "cycle_ai"})
        return r

    def test_passed_cycle_ai_counts_savings(self):
        item = results.compare([self.cycle("ok"), run("f", "fixed", 120, 0.2, 1.0, 0.5)])[0]
        self.assertEqual(item["vs"]["ai"]["time_saved_pct"], 50.0)
        self.assertEqual(item["energy_saved_pct"], 50.0)

    def test_failed_or_unchecked_cycle_ai_has_no_savings(self):
        item = results.compare([self.cycle("fail"), run("f", "fixed", 120, 0.2, 1.0, 0.5)])[0]
        self.assertTrue(item["vs"]["ai"]["quality_fail"])
        item = results.compare([self.cycle(None), run("f", "fixed", 120, 0.2, 1.0, 0.5)])[0]
        self.assertTrue(item["vs"]["ai"]["quality_unknown"])
