"""Estimate seconds until five continuous seconds within 95–105% of the reference."""
import csv
import io
import json
import math
import os
import tempfile
from pathlib import Path

import results


def number(value):
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError):
        return None


def examples(text, clear, target):
    """Use the first continuous motor-on interval; consume only past sensor values."""
    if abs(target - clear) < 1e-6:
        return []
    samples = []
    previous = temp = band_start = None
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        t = number(row["경과 시간 (초)"])
        motor, turb, current_temp, power = (number(row[results.CSV_HEADERS[k]]) for k in
                                            ("motor_on", "turbidity_top", "temp_c", "power_w"))
        if motor != 1:
            if previous is not None:
                break
            continue
        if t is None or turb is None:
            return []
        if previous and not 0 < t - previous[0] <= 2:
            return []
        if current_temp is not None:
            temp = (t, current_temp)
        reach = (turb - clear) / (target - clear)
        if .95 <= reach <= 1.05:
            if band_start is None:
                band_start = t
        else:
            band_start = None
        if previous and temp and t - temp[0] <= 5 and power is not None and previous[2] is not None:
            slope = (turb - previous[1]) / (t - previous[0])
            samples.append([t, turb, slope, temp[1], (power + previous[2]) / 2])
        if band_start is not None and t - band_start >= 5:
            return [(x, t - x[0]) for x in samples]
        previous = (t, turb, power)
    return []


def fit(torch, runs):
    # Equal total weight for each experiment, regardless of duration.
    rows = [row for run in runs for row in run]
    x = torch.tensor([r[0] for r in rows], dtype=torch.float64)
    y = torch.tensor([r[1] for r in rows], dtype=torch.float64)
    w = torch.tensor([1 / (len(runs) * len(run)) for run in runs for _ in run], dtype=x.dtype)
    mean = w @ x
    scale = (w @ ((x - mean) ** 2)).sqrt().clamp_min(1e-8)
    z = (x - mean) / scale
    weighted = z.T * w
    coef = torch.linalg.solve(weighted @ z + .01 * torch.eye(5, dtype=x.dtype), weighted @ y)
    return dict(mean=mean.tolist(), scale=scale.tolist(), coef=coef.tolist(), intercept=float(w @ y))


def predict(model, x):
    return max(0., model["intercept"] + sum(c * (v - m) / s for v, m, s, c in
               zip(x, model["mean"], model["scale"], model["coef"])))


def train(db, check, output):
    import torch
    clear = number(check.get("clear_water_v"))
    if clear is None:
        return False, "맹물 기준값을 먼저 저장하세요."
    groups = {}
    for run in results.list_runs(db):
        if not run["finished"] or run["purpose"] in ("clear", "reference"):
            continue
        water, grams = number(run["water_l"]), number(run["solute_g"])
        if water is None or grams is None or min(water, grams) <= 0:
            continue
        target = next((number(ref.get("turb_v")) for ref in check["refs"]
                       if number(ref.get("water_l")) == water and number(ref.get("solute_g")) == grams), None)
        if target is None or run["material"] not in ("caco3", "caco3_top"):
            continue
        data = examples(results.batch_csv(db, run["id"]) or "", clear, target)
        if data:
            groups.setdefault((run["material"], water, grams, target), []).append(data)
    models, notices = [], []
    for (material, water, grams, target), runs in groups.items():
        if len(runs) < 2:
            notices.append("{} L / {} g: 유효 실험 {}회 (최소 2회)".format(water, grams, len(runs)))
            continue
        errors = []
        for i, test in enumerate(runs):
            model = fit(torch, runs[:i] + runs[i + 1:])
            errors.append(sum(abs(predict(model, x) - y) for x, y in test) / len(test))
        mae = sum(errors) / len(errors)
        models.append(dict(material=material, water_l=water, solute_g=grams, target_v=target,
                           clear_v=clear, runs=len(runs), mae_s=mae, model=fit(torch, runs)))
        notices.append("{} L / {} g: {}회 학습, 회차별 교차검증 평균 절대오차 {:.1f}초".format(
            water, grams, len(runs), mae))
    if models:
        with tempfile.NamedTemporaryFile(mode="w", dir=Path(output).parent, delete=False) as f:
            json.dump(dict(features=["elapsed_s","turbidity_v","slope_v_s","temp_c","power_w"], models=models), f)
        os.replace(f.name, output)
    return bool(models), " · ".join(notices) or "학습 가능한 완료 회차가 없습니다. 같은 배합의 기준값과 목표 범위에 도달한 일반 실험을 확인하세요."
