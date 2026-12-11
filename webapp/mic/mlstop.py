"""AI 모드: '지금 멈추면 탁도가 그대로 유지될까?'를 배우는 지도학습 (MIC 안에서, 추가 설치 없이).

학습 데이터 = 모터를 멈춘 순간 하나하나
    RUNNING 의 PAUSE, RULE/AI 의 자동 정지(다시 교반 뒤 정지 포함)마다 샘플 1개.
    한 실험에서 여러 번 멈추면 샘플도 여러 개입니다.

정답(라벨) = 멈춘 뒤 실제로 일어난 일 (센서가 잰 결과. 사람·규칙의 판단을 베끼지 않음)
    멈춘 순간 탁도(직전 3초 평균)와 멈춘 뒤 ai_recheck_seconds(5초) 동안의 값을 비교해
    차이가 recheck_delta(0.3 V) 이하로 유지되면 1(다 섞임, 유지), 넘으면 0(빨리 가라앉음·덜 섞임).
    탄산칼슘은 녹지 않아 멈추면 결국 바닥에 쌓입니다. 그래서 '오래 안 가라앉나'가 아니라
    '멈춘 직후 5초 동안 급하게 떨어지지 않나'(잘 퍼진 고운 입자는 천천히, 덩어리는 빨리 가라앉음)를 봅니다.
    멈춘 뒤 기록이 3초 미만이거나 3개 미만이면 쓰지 않습니다.

특징 = 멈추기 직전 10초
    켜진 시간 · 상부 탁도 평균/흔들림/기울기/처음 5초 대비 변화 · 전력 평균/변동률(+전력 있음) ·
    수온 · 물(L) · 가루(g) · 몇 번째 멈춤인지

모델 = 로지스틱 회귀(유지 확률 0~1). 표준화 + L2 + 양/음 균형 가중치.
    scikit-learn 이 있으면 그것으로, 없으면 표준 라이브러리 구현으로(샘플이 수백 개라 몇 초면 끝).
AI 모드는 1초마다 '지금 멈추면 유지될 확률'을 계산해 기준(기본 0.6)을 연속으로 넘으면 멈추고,
멈춘 뒤 다시 확인해 변하면 다시 교반합니다(최대 ai_max_restirs 번).

검증 = 실험 단위 k-겹(같은 실험이 학습·검증에 같이 안 들어감) 정확도. 발표에는 이 숫자를 씁니다.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

MODEL_VERSION = 2
FEATURES = ("on_s", "turb_mean", "turb_range", "turb_slope", "turb_change",
            "power_mean", "power_var", "has_power", "temp_c", "water_l", "solute_g", "stop_index")
WINDOW_S = 10.0
BASE_S = 5.0
POWER_FLOOR_W = 0.5
DEFAULT_TEMP_C = 25.0
MIN_SAMPLES = 20
RECHECK_S = 5.0
RECHECK_DELTA = 0.3
MIN_POST_S = 3.0


# --------------------------------------------------------------------------- #
# 특징 (학습·실시간이 같은 함수를 씁니다)
# --------------------------------------------------------------------------- #
def _slope(points: Sequence[Tuple[float, float]]) -> float:
    n = len(points)
    if n < 2:
        return 0.0
    mt = sum(p[0] for p in points) / n
    mv = sum(p[1] for p in points) / n
    den = sum((p[0] - mt) ** 2 for p in points)
    return 0.0 if den <= 0 else sum((p[0] - mt) * (p[1] - mv) for p in points) / den


def features(on_s: float, turb: Sequence[Tuple[float, float]], power: Sequence[float],
             temp_c: Optional[float], water_l: Optional[float], solute_g: Optional[float],
             base_turb: Optional[float], stop_index: int = 0) -> Optional[List[float]]:
    """turb = 최근 10초 [(시각, V)], power = 최근 10초 W 값들. 탁도 표본 3개 미만이면 None."""
    if len(turb) < 3:
        return None
    vals = [v for _, v in turb]
    mean = sum(vals) / len(vals)
    on = [w for w in power if w is not None and w > POWER_FLOOR_W]
    p_mean = sum(on) / len(on) if len(on) >= 3 else 0.0
    p_var = (max(on) - min(on)) / max(p_mean, POWER_FLOOR_W) if len(on) >= 3 else 0.0
    return [
        float(on_s), mean, max(vals) - min(vals), _slope(turb),
        0.0 if base_turb is None else mean - base_turb,
        p_mean, p_var, 1.0 if len(on) >= 3 else 0.0,
        DEFAULT_TEMP_C if temp_c is None else float(temp_c),
        float(water_l or 0.0), float(solute_g or 0.0), float(stop_index),
    ]


# --------------------------------------------------------------------------- #
# 데이터: 멈춘 순간마다 샘플 1개
# --------------------------------------------------------------------------- #
def _ro(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect("file:{}?mode=ro".format(Path(db_path).as_posix()), uri=True, timeout=2)


def _off_intervals(con: sqlite3.Connection, batch_id: str, end_s: float) -> List[Tuple[float, float]]:
    """모터가 꺼져 있던 구간 [(멈춘 시각, 다시 켠 시각)]: PAUSE→다시 시작, 자동 정지→다시 교반. 끝까지면 end_s."""
    out = []  # type: List[Tuple[float, float]]
    start = None  # type: Optional[float]
    for kind, at, detail in con.execute(
            "SELECT event_type, elapsed_s, detail_json FROM events WHERE batch_id = ? AND event_type IN "
            "('paused', 'resumed', 'stop_requested', 'restir_started') ORDER BY id", (batch_id,)):
        at = float(at or 0)
        if kind == "stop_requested":
            try:
                reason = (json.loads(detail or "{}") or {}).get("reason")
            except ValueError:
                reason = None
            if reason not in ("mix_complete", "restir_done"):
                continue
        if kind in ("paused", "stop_requested") and start is None:
            start = at
        elif kind in ("resumed", "restir_started") and start is not None:
            out.append((start, max(start, at)))
            start = None
    if start is not None:
        out.append((start, max(start, end_s)))
    return out


def _to_on(t: float, offs: List[Tuple[float, float]]) -> Optional[float]:
    """배치 경과 시간 → 모터 켜진 시간. 꺼져 있던 동안이면 None."""
    off = 0.0
    for a, b in offs:
        if t >= b:
            off += b - a
        elif t > a:
            return None
    return t - off


def batch_samples(db_path: str, batch_id: str, summary: Dict[str, Any], *, recheck_s: float = RECHECK_S,
                  delta: float = RECHECK_DELTA) -> List[Dict[str, Any]]:
    """실험 하나 → 멈춘 순간마다 {features, label, at_s, drift}."""
    con = _ro(db_path)
    try:
        rows = con.execute("SELECT channel, elapsed_s, value FROM readings WHERE batch_id = ? AND status = 'OK' "
                           "AND value IS NOT NULL AND channel IN ('turbidity_top','turbidity_bottom','power_w','temp_c') "
                           "ORDER BY elapsed_s, id", (batch_id,)).fetchall()
        last_t = max([float(r[1] or 0) for r in rows] or [0.0])
        offs = _off_intervals(con, batch_id, last_t)
    finally:
        con.close()
    turb_ch = "turbidity_top" if any(r[0] == "turbidity_top" for r in rows) else "turbidity_bottom"
    turb = [(float(t or 0), float(v)) for ch, t, v in rows if ch == turb_ch]
    power = [(float(t or 0), float(v)) for ch, t, v in rows if ch == "power_w"]
    temp = [(float(t or 0), float(v)) for ch, t, v in rows if ch == "temp_c"]
    base = [v for t, v in turb if t <= BASE_S]
    base_turb = sum(base) / len(base) if base else None
    out = []
    for index, (a, b) in enumerate(offs):
        end = min(b, a + recheck_s)
        post = [v for t, v in turb if a < t <= end]
        before = [v for t, v in turb if a - 3.0 < t <= a]
        if end - a < MIN_POST_S or len(post) < 3 or not before:
            continue
        ref = sum(before) / len(before)
        drift = max(abs(v - ref) for v in post)
        on_a = _to_on(a, offs)
        win = [(t, v) for t, v in turb if a - WINDOW_S < t <= a]
        pw = [v for t, v in power if a - WINDOW_S < t <= a]
        temps = [v for t, v in temp if t <= a]
        f = features(a if on_a is None else on_a, win, pw, temps[-1] if temps else None,
                     summary.get("water_l"), summary.get("solute_g"), base_turb, stop_index=index)
        if f is None:
            continue
        out.append({"batch_id": batch_id, "at_s": round(a, 1), "features": f, "drift": round(drift, 4),
                    "label": 1 if drift <= delta else 0, "mode": summary.get("control_mode")})
    return out


def collect(db_path: str, **kw: Any) -> List[Dict[str, Any]]:
    """모든 실험(RUNNING·RULE·AI, 가루 > 0 g)의 멈춤 샘플."""
    if not os.path.exists(db_path):
        return []
    con = _ro(db_path)
    batches = []
    try:
        for (bid,) in con.execute("SELECT batch_id FROM batches ORDER BY created_at_utc, batch_id").fetchall():
            row = con.execute("SELECT detail_json FROM events WHERE batch_id = ? AND event_type = 'run_summary' "
                              "ORDER BY id DESC LIMIT 1", (bid,)).fetchone()
            try:
                s = json.loads(row[0] or "{}") if row else {}
            except ValueError:
                s = {}
            if s and s.get("solute_g") and s.get("stop_reason") != "no_material":
                batches.append((bid, s))
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out = []  # type: List[Dict[str, Any]]
    for bid, s in batches:
        try:
            out.extend(batch_samples(db_path, bid, s, **kw))
        except sqlite3.Error:
            continue
    return out


# --------------------------------------------------------------------------- #
# 로지스틱 회귀
# --------------------------------------------------------------------------- #
def _sigmoid(z: float) -> float:
    if z < -40:
        return 0.0
    if z > 40:
        return 1.0
    return 1.0 / (1.0 + math.exp(-z))


def _standardize(X: List[List[float]]) -> Tuple[List[float], List[float], List[List[float]]]:
    n, d = len(X), len(X[0])
    mean = [sum(r[j] for r in X) / n for j in range(d)]
    std = [math.sqrt(sum((r[j] - mean[j]) ** 2 for r in X) / n) or 1.0 for j in range(d)]
    return mean, std, [[(r[j] - mean[j]) / std[j] for j in range(d)] for r in X]


def fit(X: List[List[float]], y: List[int], epochs: int = 400, lr: float = 0.3, l2: float = 1e-3) -> Dict[str, Any]:
    """표준 라이브러리 로지스틱 회귀(양/음 균형 가중치)."""
    mean, std, Z = _standardize(X)
    n, d = len(Z), len(Z[0])
    pos = sum(y)
    neg = n - pos
    w_pos = n / (2.0 * pos) if pos else 1.0
    w_neg = n / (2.0 * neg) if neg else 1.0
    w = [0.0] * d
    b = 0.0
    for _ in range(epochs):
        gw = [0.0] * d
        gb = 0.0
        for zi, yi in zip(Z, y):
            p = _sigmoid(b + sum(wj * xj for wj, xj in zip(w, zi)))
            g = (p - yi) * (w_pos if yi else w_neg)
            gb += g
            for j in range(d):
                gw[j] += g * zi[j]
        b -= lr * gb / n
        for j in range(d):
            w[j] -= lr * (gw[j] / n + l2 * w[j])
    return {"mean": mean, "std": std, "weights": w, "bias": b, "engine": "python"}


def _fit_any(X: List[List[float]], y: List[int], epochs: int) -> Dict[str, Any]:
    """scikit-learn 이 있으면 그것으로, 없으면 표준 라이브러리. 저장 모양은 같습니다."""
    try:
        from sklearn.linear_model import LogisticRegression  # type: ignore
    except Exception:
        return fit(X, y, epochs=epochs)
    if len(set(y)) < 2:
        return fit(X, y, epochs=epochs)
    mean, std, Z = _standardize(X)
    clf = LogisticRegression(class_weight="balanced", C=10.0, max_iter=1000).fit(Z, y)
    return {"mean": mean, "std": std, "weights": [float(v) for v in clf.coef_[0]],
            "bias": float(clf.intercept_[0]), "engine": "scikit-learn"}


def predict(model: Dict[str, Any], f: Sequence[float]) -> float:
    z = model["bias"]
    for wj, xj, mj, sj in zip(model["weights"], f, model["mean"], model["std"]):
        z += wj * (xj - mj) / (sj or 1.0)
    return _sigmoid(z)


# --------------------------------------------------------------------------- #
# 학습 · 저장 · 상태
# --------------------------------------------------------------------------- #
def train(db_path: str, model_path: str, *, threshold: float = 0.6, consecutive: int = 2,
          min_samples: int = MIN_SAMPLES, folds: int = 5, epochs: int = 400,
          recheck_s: float = RECHECK_S, delta: float = RECHECK_DELTA, clock: Any = time.time) -> Dict[str, Any]:
    samples = collect(db_path, recheck_s=recheck_s, delta=delta)
    runs = sorted({x["batch_id"] for x in samples})
    holds = sum(x["label"] for x in samples)
    if len(samples) < min_samples:
        return {"ok": False, "reason": "not_enough", "samples": len(samples), "runs": len(runs),
                "min_samples": min_samples,
                "message": "데이터 부족: 멈춤 샘플 {}/{}개 (실험 {}회)".format(len(samples), min_samples, len(runs))}
    if holds == 0 or holds == len(samples):
        return {"ok": False, "reason": "one_class", "samples": len(samples), "runs": len(runs),
                "message": "멈춘 뒤 결과가 전부 '{}' 입니다. 일찍 멈춘(가라앉은) 경우와 다 섞인 경우가 둘 다 있어야 배울 수 있어요."
                .format("유지" if holds else "변함")}
    k = max(2, min(folds, len(runs)))
    correct = total = 0
    for fold in range(k):
        test = set(runs[fold::k])
        tr = [x for x in samples if x["batch_id"] not in test]
        te = [x for x in samples if x["batch_id"] in test]
        if not te or len({x["label"] for x in tr}) < 2:
            continue
        m = _fit_any([x["features"] for x in tr], [x["label"] for x in tr], epochs)
        for x in te:
            correct += int((predict(m, x["features"]) >= 0.5) == bool(x["label"]))
            total += 1
    model = _fit_any([x["features"] for x in samples], [x["label"] for x in samples], epochs)
    info = {
        "version": MODEL_VERSION, "features": list(FEATURES), "threshold": threshold, "consecutive": consecutive,
        "samples": len(samples), "runs": len(runs), "holds": holds, "drifts": len(samples) - holds,
        "recheck_s": recheck_s, "delta": delta, "cv_folds": k,
        "cv_accuracy": round(100.0 * correct / total, 1) if total else None, "cv_tested": total,
        "baseline_accuracy": round(100.0 * max(holds, len(samples) - holds) / len(samples), 1),
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(clock())),
    }
    data = dict(model, **info)
    folder = os.path.dirname(os.path.abspath(model_path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ml-", suffix=".json", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, model_path)
    return dict(info, ok=True, engine=model.get("engine"),
                message="학습 완료: 멈춤 샘플 {}개(실험 {}회) · 검증 정확도 {}%".format(
                    info["samples"], info["runs"], "—" if info["cv_accuracy"] is None else info["cv_accuracy"]))


def load(model_path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not model_path or not os.path.exists(model_path):
        return None
    try:
        with open(model_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if data.get("version") != MODEL_VERSION or data.get("features") != list(FEATURES):
        return None
    if len(data.get("weights") or []) != len(FEATURES):
        return None
    return data


def public_info(model: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not model:
        return None
    keys = ("samples", "runs", "holds", "drifts", "cv_folds", "cv_accuracy", "cv_tested", "baseline_accuracy",
            "recheck_s", "delta", "threshold", "consecutive", "engine", "trained_at")
    out = {k: model.get(k) for k in keys}
    out["weights"] = {name: round(w, 3) for name, w in zip(FEATURES, model.get("weights") or [])}
    return out


def status(db_path: str, model_path: Optional[str], min_samples: int = MIN_SAMPLES, **kw: Any) -> Dict[str, Any]:
    samples = collect(db_path, **kw)
    return {"samples": len(samples), "runs": len({x["batch_id"] for x in samples}),
            "holds": sum(x["label"] for x in samples), "min_samples": min_samples,
            "enough": len(samples) >= min_samples, "model": public_info(load(model_path))}
