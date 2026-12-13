"""PyTorch AI: 증강(실측에서만) · 기준값 보간 · PyTorch 없을 때 자동 대체 · 신경망 저장/예측.
torch 가 없는 곳에서도 모두 돕니다(PyTorch 로 실제 학습하는 테스트만 건너뜀)."""
import json
import os
import tempfile
import unittest
from unittest import mock

from tests.test_mlstop import add_run, make_db  # noqa: F401 (경로 설정 포함)
import mlstop  # noqa: E402
from autoctl import find_reference  # noqa: E402
from inductrl import db as stir_db  # noqa: E402

try:
    import mltorch  # noqa: E402
except Exception:   # torch 없음
    mltorch = None

AMOUNTS = (50.0, 100.0, 200.0)


def multi_amount_db(per_amount=6):
    """가루 양 3가지 × 실험 6회, 실험마다 일찍 멈춤(불합격) + 늦게 멈춤(합격)."""
    path = os.path.join(tempfile.mkdtemp(), "d.sqlite3")
    con = stir_db.connect(path)
    for g in AMOUNTS:
        for i in range(per_amount):
            add_run(con, "g{:g}-{:02d}".format(g, i), [(15, 50, 0.7 + 0.01 * i), (90, None, 0.05)], solute=g)
    con.commit()
    con.close()
    return path


def no_torch():
    return mock.patch.object(mlstop, "torch_engine", return_value=(None, "PyTorch 없음(ImportError) → 기본 로지스틱 회귀로 학습"))


class AugmentTests(unittest.TestCase):
    def real(self):
        out = []
        for g, lab, f in ((50.0, 1, [1.0, 0.01, 0.0]), (50.0, 0, [30.0, 0.2, -0.02]),
                          (100.0, 1, [2.0, 0.02, 0.0]), (100.0, 0, [25.0, 0.3, -0.03])):
            out.append({"batch_id": "r{:g}{}".format(g, lab), "features": f, "label": lab, "solute_g": g,
                        "water_l": 1.0})
        return out

    def test_only_from_real_labeled_and_capped(self):
        real = self.real()
        aug = mlstop.augment(real, seed=1)
        self.assertTrue(aug)
        self.assertLessEqual(len(aug), mlstop.AUG_MAX_RATIO * len(real))
        self.assertTrue(all(a["augmented"] and a["aug"] in ("jitter", "mix") for a in aug))
        self.assertTrue(all(a["features"][0] >= 0 and a["features"][1] >= 0 for a in aug))
        self.assertEqual(aug, mlstop.augment(real, seed=1))               # 같은 시드 → 같은 결과

    def test_mix_keeps_label_and_lies_between_amounts(self):
        mixes = [a for a in mlstop.augment(self.real(), seed=3, max_ratio=100) if a["aug"] == "mix"]
        self.assertTrue(mixes)
        for a in mixes:
            self.assertTrue(50.0 < a["solute_g"] < 100.0)
            lo = 1.0 if a["label"] else 25.0
            hi = 2.0 if a["label"] else 30.0
            self.assertTrue(lo - 1e-9 <= a["features"][0] <= hi + 1e-9)   # 합격끼리/불합격끼리만 섞음

    def test_too_few(self):
        self.assertEqual(mlstop.augment(self.real()[:1]), [])


class InterpolateTests(unittest.TestCase):
    REFS = [{"water_l": 1.0, "solute_g": 0.2, "turb_v": 2.4, "drift_v": 0.02, "noise_v": 0.01, "n": 3},
            {"water_l": 1.0, "solute_g": 0.5, "turb_v": 1.9, "drift_v": 0.05, "noise_v": 0.04, "n": 4},
            {"water_l": 2.0, "solute_g": 0.3, "turb_v": 9.0, "n": 3}]

    def test_between_neighbours(self):
        r = mlstop.interpolate_reference(self.REFS, 1.0, 0.3)
        self.assertTrue(r["interpolated"])
        self.assertEqual(r["from_g"], [0.2, 0.5])
        self.assertAlmostEqual(r["turb_v"], 2.4 - 0.5 / 3, places=3)
        self.assertAlmostEqual(r["drift_v"], 0.03, places=3)
        self.assertAlmostEqual(r["noise_v"], 0.02, places=3)
        self.assertEqual(r["n"], 3)

    def test_no_extrapolation_and_exact_wins(self):
        self.assertIsNone(mlstop.interpolate_reference(self.REFS, 1.0, 1.0))
        self.assertIsNone(mlstop.interpolate_reference(self.REFS, 1.0, 0.1))
        self.assertIs(find_reference(self.REFS, 1.0, 0.5), self.REFS[1])
        self.assertTrue(find_reference(self.REFS, 1.0, 0.3)["interpolated"])   # START 허용·RULE/AI 판정에 씀
        self.assertIsNone(find_reference(self.REFS, 1.0, 1.0))


class EngineTests(unittest.TestCase):
    def test_fallback_to_logistic_without_torch(self):
        path = multi_amount_db()
        model_path = os.path.join(tempfile.mkdtemp(), "m.json")
        with no_torch():
            out = mlstop.train(path, model_path, epochs=150)
        self.assertTrue(out["ok"], out)
        self.assertNotEqual(out["engine"], "pytorch")
        self.assertIn("PyTorch 없음", out["message"])
        self.assertEqual(out["real_samples"], 36)
        self.assertGreater(out["aug_samples"], 0)
        self.assertEqual(out["train_samples"], 36 + out["aug_samples"])
        self.assertIn("실측 36 + 증강", out["message"])
        self.assertGreaterEqual(out["cv_accuracy"], 90.0)                 # 실측만으로 잰 정확도
        self.assertEqual(out["cv_tested"], 36)
        self.assertEqual(set(out["amount_cv"]), {"50", "100", "200"})    # 양 하나씩 빼고 시험
        self.assertIsNotNone(out["amount_cv_accuracy"])
        self.assertFalse(os.path.exists(model_path[:-5] + ".pt"))
        model = mlstop.load(model_path)
        self.assertEqual(model["version"], mlstop.MODEL_VERSION)
        info = mlstop.public_info(model)
        self.assertEqual(info["kind"], "logistic")
        self.assertTrue(info["fallback"])

    def test_logistic_forced_and_no_augment(self):
        path = multi_amount_db(4)
        out = mlstop.train(path, os.path.join(tempfile.mkdtemp(), "m.json"), epochs=100,
                           engine="logistic", use_augment=False)
        self.assertEqual(out["aug_samples"], 0)
        self.assertIsNone(out["fallback"])

    def test_mlp_json_predict_and_load(self):
        """PyTorch 로 학습한 가중치를 표준 라이브러리가 같은 식으로 계산."""
        m = {"version": mlstop.MLP_VERSION, "kind": "mlp", "features": list(mlstop.FEATURES),
             "mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0],
             "w1": [[-1.0, 0.0, 0.0], [0.0, -1.0, 0.0]], "b1": [0.0, 0.0], "w2": [2.0, 2.0], "b2": 0.0}
        p = os.path.join(tempfile.mkdtemp(), "m.json")
        with open(p, "w") as fh:
            json.dump(m, fh)
        model = mlstop.load(p)
        self.assertIsNotNone(model)
        self.assertGreater(mlstop.predict(model, [0.0, -1.0, 0.0]), 0.5)
        self.assertLess(mlstop.predict(model, [5.0, 1.0, 0.0]), 0.1)
        self.assertEqual(mlstop.public_info(model)["kind"], "mlp")
        bad = dict(m, w2=[1.0])
        with open(p, "w") as fh:
            json.dump(bad, fh)
        self.assertIsNone(mlstop.load(p))

    def test_status_reports_torch(self):
        path = multi_amount_db(1)
        with no_torch():
            st = mlstop.status(path, None)
        self.assertFalse(st["torch"]["ok"])
        self.assertIn("PyTorch 없음", st["torch"]["message"])


@unittest.skipIf(mltorch is None, "PyTorch 없음")
class TorchTests(unittest.TestCase):
    def test_trains_mlp_saves_pt_and_matches_torch(self):
        path = multi_amount_db()
        model_path = os.path.join(tempfile.mkdtemp(), "ml_model.json")
        out = mlstop.train(path, model_path, epochs=300)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["engine"], "pytorch")
        self.assertIn("PyTorch", out["message"])
        self.assertIsNone(out["fallback"])
        self.assertGreaterEqual(out["cv_accuracy"], 90.0)
        self.assertTrue(os.path.exists(os.path.join(os.path.dirname(model_path), "ml_model.pt")))
        model = mlstop.load(model_path)
        self.assertEqual((model["kind"], model["version"]), ("mlp", mlstop.MLP_VERSION))
        samples = mlstop.collect(path)
        for s in samples[:6]:
            self.assertAlmostEqual(mlstop.predict(model, s["features"]), mltorch.predict_torch(model, s["features"]),
                                   places=5)
        early = [s for s in samples if s["label"] == 0][0]["features"]
        late = [s for s in samples if s["label"] == 1][0]["features"]
        self.assertLess(mlstop.predict(model, early), 0.5)
        self.assertGreater(mlstop.predict(model, late), 0.5)
        info = mlstop.public_info(model)
        self.assertEqual(info["model_file"], "ml_model.pt")
        self.assertTrue(info["torch_version"])


if __name__ == "__main__":
    unittest.main()


class SmallAmountTests(unittest.TestCase):
    """가루 0.01 g 단위: 0.01 과 0.02 가 다른 양으로 구분되고, 입력은 소수점 2자리로."""

    def test_reference_keys_two_decimals(self):
        import results
        refs = [{"water_l": 1.0, "solute_g": 0.01, "turb_v": 2.6, "n": 3},
                {"water_l": 1.0, "solute_g": 0.05, "turb_v": 2.4, "n": 3}]
        self.assertIs(find_reference(refs, 1.0, 0.01), refs[0])
        r = find_reference(refs, 1.0, 0.02)                     # 0.01 과 같은 양으로 보지 않고 보간
        self.assertTrue(r["interpolated"])
        self.assertAlmostEqual(r["turb_v"], 2.55, places=3)
        self.assertIs(mlstop._find_ref(refs, 1.0, 0.01), refs[0])
        self.assertNotEqual(results._amount({"water_l": 1, "solute_g": 0.01}),
                            results._amount({"water_l": 1, "solute_g": 0.02}))

    def test_command_rounds_to_two_decimals(self):
        from local_server import normalize_command
        cmd = normalize_command({"action": "START", "material": "caco3_top", "control_mode": "rule",
                                 "water_l": 1, "solute_g": 0.014})
        self.assertEqual(cmd["payload"]["solute_g"], 0.01)
