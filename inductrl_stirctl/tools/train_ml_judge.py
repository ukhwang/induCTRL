#!/usr/bin/env python3
"""상단 탁도 ML 판정 모델 학습 (시뮬레이션 데이터만 사용).

실행: cd inductrl_stirctl && python3 tools/train_ml_judge.py
- sim.py 물리로 궤적 생성 (물·가루·RPM 그리드 + 함정 케이스)
- 특징은 ml_judge와 같은 코드로 계산합니다 (학습·추론 일치).
- 작은 결정 트리 (잎 8개 이하, numpy). 추론은 표준 라이브러리만 씁니다.
  로지스틱 회귀는 먼저 시험했으나 일찍 뜨는 경우가 많아서 트리로 바꿨습니다.
  (선형 경계는 "올랐고 + 평평함"이라는 AND 조건을 날카롭게 못 잡습니다.)
- 따로 뗀 궤적으로 평가합니다 (정확도, 거짓 양성/음성, 후보 시간, 규칙과 비교).
- inductrl/ml_top_judge_v1.json 으로 내보냅니다.

실제 데이터가 없습니다. 이 모델은 시뮬레이션으로만 학습했습니다.
실제 전압 데이터가 나오면 다시 학습해야 합니다.
"""
import json
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402  (학습용. 추론 모듈은 numpy를 쓰지 않습니다.)

from inductrl import sim as sim_mod  # noqa: E402
from inductrl.decision import DecisionEngine  # noqa: E402
from inductrl.ml_judge import FEATURE_NAMES, MlTopJudge, load_model  # noqa: E402
from inductrl.models import (CH_TURBIDITY_BOTTOM, CH_TURBIDITY_TOP, ST_OK, Reading)  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PATH = os.path.join(ROOT, "inductrl", "ml_top_judge_v1.json")
BAND = (400.0, 600.0, 20.0)  # mock caco3 탁도 밴드 (시뮬레이션 단위)
DT = 0.5
T_END = 120.0
MIN_ELAPSED = 10.0

DUMMY_MODEL = {
    "format": "logistic_regression",
    "features": list(FEATURE_NAMES),
    "scaler": {"mean": [0.0, 0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0, 1.0]},
    "coefficients": [0.0, 0.0, 0.0, 0.0],
    "intercept": 0.0,
    "threshold": 0.5,
    "rise_guard_sigma": 5.0,
}


# --------------------------------------------------------------------------- #
# 궤적 생성
# --------------------------------------------------------------------------- #
def rpm_at(t: float, rpm: float) -> float:
    """모터 기동: 1초 대기 후 2초 램프 (MockPlant와 같은 모양)."""
    if t < 1.0:
        return 0.0
    return rpm * min(1.0, (t - 1.0) / 2.0)


def make_run(water: float, solute: float, rpm: float, seed: int, delay_s: float = 0.0,
             stuck: str = "") -> dict:
    """한 배치 궤적. stuck: "" | "baseline" | "mid"."""
    params = sim_mod.SimParams(water_l=water, solute_g=solute)
    rng = random.Random(seed)
    phys = sim_mod.SimPhysics(params, "caco3", 0.0, lambda ch: BAND,
                              random.Random(seed + 101))
    rows = []  # (t, M, top, bot)
    t = 0.0
    while t <= T_END + 1e-9:
        phys.advance(t, lambda x, r=rpm: rpm_at(x, r))
        top = phys.analog_value("turbidity_top", t, rpm_at(t, rpm))
        bot = phys.analog_value("turbidity_bottom", t, rpm_at(t, rpm))
        rows.append((round(t, 3), phys.mix, top, bot))
        t += DT
    base_top = rows[0][2]
    if delay_s > 0.0:
        delayed = []
        for (tt, m, _top, bot) in rows:
            if tt < delay_s:
                delayed.append((tt, m, base_top + rng.uniform(-0.8, 0.8), bot))
            else:
                src = rows[int(round((tt - delay_s) / DT))]
                delayed.append((tt, m, src[2], bot))
        rows = delayed
    if stuck == "baseline":
        rows = [(tt, m, base_top + rng.uniform(-0.8, 0.8), bot) for (tt, m, _t, bot) in rows]
    elif stuck == "mid":
        # 현실적인 도중 멈춤: 8초까지는 정상으로 오르다가 그 값에서 멈춥니다.
        # (처음부터 멈춘 게 아니라, 섞이는 도중에 센서가 멈춘 경우입니다.)
        freeze_t = 8.0
        frozen = rows[int(round(freeze_t / DT))][2]
        rows = [(tt, m, (top if tt < freeze_t else frozen + rng.uniform(-0.8, 0.8)), bot)
                for (tt, m, top, bot) in rows]
    true_t = next((tt for (tt, m, _t, _b) in rows if m >= 0.90), None)
    return {"water": water, "solute": solute, "rpm": rpm, "delay_s": delay_s,
            "stuck": stuck, "rows": rows, "true_t": true_t}


def extract_windows(run: dict):
    """각 시점(t>=10초)의 특징 + 라벨. 판정기(더미 모델)와 같은 상태 기계를 씁니다."""
    judge = MlTopJudge(DUMMY_MODEL, min_elapsed_s=MIN_ELAPSED)
    samples = []
    for (t, m, top, _bot) in run["rows"]:
        out = judge.observe(t, top)
        if out is None or t < MIN_ELAPSED - 1e-9:
            continue
        feats = [out["features"][name] for name in FEATURE_NAMES]
        samples.append((feats, 1 if m >= 0.90 else 0))
    return samples


def rule_config() -> dict:
    """규칙 비교용 설정: 시연 시간(10초/5초/2초) + mock 단위 기준값(400-600/20/15).

    config.demo.json을 그대로 쓰되, 시뮬레이션 단위에 맞는 기준값만 채웁니다.
    running_rpm_min은 null 그대로라 회전수 검사는 안 합니다(시연 설정과 같음).
    """
    with open(os.path.join(ROOT, "config.demo.json"), "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["decision"]["caco3"] = {
        "turbidity_top_min": 400.0, "turbidity_top_max": 600.0,
        "turbidity_bottom_min": 400.0, "turbidity_bottom_max": 600.0,
        "turbidity_max_range": 20.0, "top_bottom_max_diff": 15.0,
    }
    return cfg


def rule_candidate_time(run: dict, cfg: dict):
    """같은 궤적에 진짜 규칙 엔진(DecisionEngine, caco3)을 돌린 후보 시각."""
    engine = DecisionEngine(cfg, "caco3", "launch", 0.0)
    for (t, _m, top, bot) in run["rows"]:
        by_channel = {
            CH_TURBIDITY_TOP: Reading(CH_TURBIDITY_TOP, t, "2026-01-01T00:00:00Z", None,
                                      top, "NTU", ST_OK),
            CH_TURBIDITY_BOTTOM: Reading(CH_TURBIDITY_BOTTOM, t, "2026-01-01T00:00:00Z",
                                         None, bot, "NTU", ST_OK),
        }
        res = engine.update(t, None, by_channel)
        if res.candidate:
            return round(t, 3)
    return None


# --------------------------------------------------------------------------- #
# 작은 결정 트리 (CART, 탐욕 분할, 잎 최대 8개)
# --------------------------------------------------------------------------- #
def _gini(y: np.ndarray) -> float:
    if len(y) == 0:
        return 0.0
    p = float(y.mean())
    return 2.0 * p * (1.0 - p)


def _best_split(X: np.ndarray, y: np.ndarray, min_leaf: int):
    n = len(y)
    base = _gini(y)
    best = None  # (gain, feature, threshold)
    for j in range(X.shape[1]):
        col = X[:, j]
        cands = np.unique(np.percentile(col, [5, 10, 15, 20, 25, 30, 35, 40, 45, 50,
                                              55, 60, 65, 70, 75, 80, 85, 90, 95]))
        for thr in cands:
            left = col <= thr
            n_l = int(left.sum())
            n_r = n - n_l
            if n_l < min_leaf or n_r < min_leaf:
                continue
            gain = base - (n_l / n) * _gini(y[left]) - (n_r / n) * _gini(y[~left])
            if best is None or gain > best[0]:
                best = (float(gain), int(j), float(thr))
    return best


def train_tree(X: np.ndarray, y: np.ndarray, max_leaves: int = 8,
               min_samples_leaf: int = 100) -> dict:
    root = {"value": float(y.mean())}  # type: dict
    leaves = [(root, np.arange(len(y)))]
    while len(leaves) < max_leaves:
        best = None  # (gain, leaf_index, feature, threshold)
        for li, (node, idx) in enumerate(leaves):
            if len(idx) < 2 * min_samples_leaf:
                continue
            split = _best_split(X[idx], y[idx], min_samples_leaf)
            if split is None:
                continue
            gain, j, thr = split
            if best is None or gain > best[0]:
                best = (gain, li, j, thr)
        if best is None or best[0] <= 1e-9:
            break
        _gain, li, j, thr = best
        node, idx = leaves.pop(li)
        left_mask = X[idx, j] <= thr
        left_node = {"value": float(y[idx[left_mask]].mean())}  # type: dict
        right_node = {"value": float(y[idx[~left_mask]].mean())}  # type: dict
        node.clear()
        node.update({"feature": j, "threshold": thr, "left": left_node, "right": right_node})
        leaves.append((left_node, idx[left_mask]))
        leaves.append((right_node, idx[~left_mask]))
    return root


def describe_tree(node: dict, depth: int = 0) -> list:
    """트리를 사람 말 규칙으로 풀어씁니다."""
    lines = []
    pad = "  " * depth
    if "feature" not in node:
        lines.append("{}완료 확률 {:.2f}".format(pad, node["value"]))
        return lines
    name = FEATURE_NAMES[int(node["feature"])]
    lines.append("{}{} <= {:.3g} 이면:".format(pad, name, node["threshold"]))
    lines.extend(describe_tree(node["left"], depth + 1))
    lines.append("{}{} > {:.3g} 이면:".format(pad, name, node["threshold"]))
    lines.extend(describe_tree(node["right"], depth + 1))
    return lines


# --------------------------------------------------------------------------- #
# 평가
# --------------------------------------------------------------------------- #
def evaluate(model: dict, runs: list, cfg: dict):
    """따로 뗀 궤적에 판정기를 돌립니다."""
    tp = fp = tn = fn = 0
    flat_fp = 0
    flat_n = 0
    stuck_fp = 0
    stuck_windows = 0
    stuck_fired = []
    per_run = []
    for run in runs:
        judge = MlTopJudge(model, min_elapsed_s=MIN_ELAPSED)
        ml_t = None
        for (t, m, top, _bot) in run["rows"]:
            out = judge.observe(t, top)
            if out is None:
                continue
            label = 1 if m >= 0.90 else 0
            pred = 1 if out["complete"] else 0
            # 센서 멈춤 배치는 윈도우 지표에서 뺍니다. 멈춤은 "섞임"이 아니라 "고장"이라
            # 라벨(M 기준)이 맞지 않기 때문입니다. 따로 stuck_fp/stuck_fired로 셉니다.
            if run["stuck"]:
                stuck_windows += 1
                if label == 0 and pred == 1:
                    stuck_fp += 1
                if pred == 1 and ml_t is None:
                    ml_t = t
                continue
            if label == 1 and pred == 1:
                tp += 1
            elif label == 0 and pred == 1:
                fp += 1
            elif label == 0 and pred == 0:
                tn += 1
            else:
                fn += 1
            if run["delay_s"] > 0.0 and t < run["delay_s"] + MIN_ELAPSED and label == 0:
                flat_n += 1
                if pred == 1:
                    flat_fp += 1
            if pred == 1 and ml_t is None:
                ml_t = t
        rule_t = rule_candidate_time(run, cfg)
        if run["stuck"] and ml_t is not None:
            stuck_fired.append({"stuck": run["stuck"], "ml_t": ml_t, "true_t": run["true_t"]})
        per_run.append({"water": run["water"], "solute": run["solute"], "rpm": run["rpm"],
                        "delay_s": run["delay_s"], "stuck": run["stuck"],
                        "true_t": run["true_t"], "ml_t": ml_t, "rule_t": rule_t})
    acc = (tp + tn) / max(1, tp + tn + fp + fn)
    fpr = fp / max(1, fp + tn)
    fnr = fn / max(1, fn + tp)
    early = sum(1 for r in per_run
                if not r["stuck"] and r["ml_t"] is not None and r["true_t"] is not None
                and r["ml_t"] < r["true_t"] - 0.5)
    # 못 찾은 배치: 센서가 멈춘(stuck) 배치는 제외합니다. 센서가 멈추면
    # "완료"라고 하면 안 되므로, 안 뜨는 게 맞는 동작입니다.
    missed = sum(1 for r in per_run if not r["stuck"] and r["true_t"] is not None
                 and r["ml_t"] is None)
    stuck_no_fire = sum(1 for r in per_run if r["stuck"] and r["ml_t"] is None)
    # 정상 배치만으로 늦음 분포를 냅니다.
    late = [round(r["ml_t"] - r["true_t"], 1) for r in per_run
            if not r["stuck"] and r["ml_t"] is not None and r["true_t"] is not None]
    late.sort()
    return {"window_accuracy": round(acc, 4), "false_positive_rate": round(fpr, 4),
            "false_negative_rate": round(fnr, 4),
            "tp": tp, "fp": fp, "tn": tn, "fn": fn,
            "flat_trap_fp": flat_fp, "flat_trap_windows": flat_n,
            "early_fires": early, "missed_runs": missed,
            "stuck_no_fire": stuck_no_fire,
            "stuck_fp_windows": stuck_fp, "stuck_windows": stuck_windows,
            "stuck_fired": stuck_fired,
            "late_seconds_sorted": late, "per_run": per_run}


def main() -> int:
    rng = random.Random(20261210)
    # --- 학습용 그리드 ---
    train_runs = []
    for water in (5.0, 7.5, 10.0, 12.5, 15.0):
        for solute in (250.0, 500.0, 750.0, 1000.0):
            for rpm in (200.0, 260.0, 320.0, 400.0):
                seed = 1000 + len(train_runs)
                delay = rng.choice([0.0, 0.0, 0.0, 3.0, 5.0, 8.0, 12.0])
                train_runs.append(make_run(water, solute, rpm, seed, delay_s=delay))
    for water in (5.0, 10.0, 15.0):
        for rpm in (100.0, 140.0):
            train_runs.append(make_run(water, 500.0, rpm, 2000 + len(train_runs)))
    for water in (10.0, 15.0):
        train_runs.append(make_run(water, 500.0, 0.0, 3000 + len(train_runs)))
    for i in range(8):
        train_runs.append(make_run(10.0, 500.0, 320.0, 4000 + i, stuck="baseline"))
    for i in range(4):
        train_runs.append(make_run(10.0, 500.0, 320.0, 5000 + i, stuck="mid"))
    print("학습 궤적: {}개".format(len(train_runs)))

    X_list, y_list = [], []
    for run in train_runs:
        # 도중 멈춤(mid) 배치만 학습에서 뺍니다. 멈춘 뒤에도 숨은 혼합도(M)는 계속 오르는데,
        # 라벨이 M 기준이라 "멈춘 값 = 완료"로 잘못 배우기 때문입니다.
        # 처음부터 멈춘(baseline) 배치는 음성 예제로 남깁니다. "평평하지만 오른 적 없음"을
        # 배우게 해서, 처음 평평한 구간에서 가짜 후보가 안 뜨게 합니다.
        if run["stuck"] == "mid":
            continue
        for feats, label in extract_windows(run):
            X_list.append(feats)
            y_list.append(label)
    X = np.array(X_list, dtype=float)
    y = np.array(y_list, dtype=float)
    n_pos = int(y.sum())
    n_neg = int(len(y) - n_pos)
    print("학습 윈도우: {}개 (양성 {} / 음성 {})".format(len(y), n_pos, n_neg))
    keep = np.ones(len(y), dtype=bool)
    if n_pos > n_neg:
        pos_idx = np.where(y == 1)[0]
        drop = rng.sample(list(pos_idx), n_pos - n_neg)
        keep[drop] = False
    elif n_neg > n_pos:
        neg_idx = np.where(y == 0)[0]
        drop = rng.sample(list(neg_idx), n_neg - n_pos)
        keep[drop] = False
    Xb, yb = X[keep], y[keep]
    print("균형 후: {}개 (양성 {} / 음성 {})".format(len(yb), int(yb.sum()), int(len(yb) - yb.sum())))
    tree = train_tree(Xb, yb, max_leaves=8, min_samples_leaf=100)
    print("트리 규칙:")
    for line in describe_tree(tree):
        print("  " + line)

    model = {
        "format": "decision_tree",
        "trained_on": "sim only (no real data) — retrain on real voltage data before field use",
        "features": list(FEATURE_NAMES),
        "window_s": 5.0,
        "interval_s": 0.5,
        "baseline_s": 2.0,
        "min_elapsed_s": MIN_ELAPSED,
        "rise_guard_sigma": 5.0,
        "confirm_cycles": 2,
        "tree": tree,
        # 임계값 0.9: 트리 잎 확률이 0.99~1.00인 경우에만 완료로 봅니다.
        # 0.95 이하 잎은 "아직 덜 섞였을 수 있음"이라 제외합니다. 늦게 뜨는 쪽(안전한 쪽)입니다.
        "threshold": 0.9,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(model, f, ensure_ascii=False, indent=2)
    print("모델 저장: {}".format(OUT_PATH))

    # --- 따로 뗀 평가용 그리드 (학습에 안 쓴 조합 + 다른 시드) ---
    cfg = rule_config()
    eval_runs = []
    for water in (6.0, 9.0, 11.0, 14.0):
        for solute in (300.0, 600.0, 900.0):
            for rpm in (230.0, 290.0, 360.0):
                seed = 9000 + len(eval_runs)
                delay = rng.choice([0.0, 0.0, 0.0, 4.0, 6.0, 10.0])
                eval_runs.append(make_run(water, solute, rpm, seed, delay_s=delay))
    for water in (9.0, 14.0):
        eval_runs.append(make_run(water, 600.0, 120.0, 9500 + len(eval_runs)))
    eval_runs.append(make_run(11.0, 600.0, 0.0, 9600))
    for i in range(4):
        eval_runs.append(make_run(9.0, 600.0, 290.0, 9700 + i, stuck="baseline"))
    for i in range(2):
        eval_runs.append(make_run(9.0, 600.0, 290.0, 9800 + i, stuck="mid"))
    print("평가 궤적: {}개".format(len(eval_runs)))
    model_loaded = load_model(OUT_PATH)
    metrics = evaluate(model_loaded, eval_runs, cfg)
    print("평가 결과:")
    print("  윈도우 정확도: {}".format(metrics["window_accuracy"]))
    print("  거짓 양성률: {} ({} / {})".format(metrics["false_positive_rate"], metrics["fp"],
                                        metrics["fp"] + metrics["tn"]))
    print("  거짓 음성률: {} ({} / {})".format(metrics["false_negative_rate"], metrics["fn"],
                                        metrics["fn"] + metrics["tp"]))
    print("  평평 구간 거짓 후보: {} / {} 윈도우".format(metrics["flat_trap_fp"],
                                                  metrics["flat_trap_windows"]))
    print("  일찍 뜬 배치: {}개, 못 찾은 배치: {}개 (센서 멈춤 {}개는 안 뜬 게 맞음)".format(
        metrics["early_fires"], metrics["missed_runs"], metrics["stuck_no_fire"]))
    if metrics["stuck_fired"]:
        print("  센서 멈춤에 잘못 뜬 경우: {}".format(metrics["stuck_fired"]))
    late = metrics["late_seconds_sorted"]
    if late:
        print("  후보 늦음 분포(초, 진짜 완료 시각 대비): 최소 {} / 중앙값 {} / 최대 {}".format(
            late[0], late[len(late) // 2], late[-1]))
    for r in metrics["per_run"]:
        print("  물 {}L 가루 {}g RPM {} 지연 {}s {}: 진짜 {}초 / ML {}초 / 규칙 {}초".format(
            r["water"], r["solute"], r["rpm"], r["delay_s"], r["stuck"] or "정상",
            r["true_t"], r["ml_t"], r["rule_t"]))
    model["eval_metrics"] = {k: v for k, v in metrics.items() if k != "per_run"}
    model["eval_per_run"] = metrics["per_run"]
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(model, f, ensure_ascii=False, indent=2)
    print("지표 포함해 다시 저장: {}".format(OUT_PATH))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
