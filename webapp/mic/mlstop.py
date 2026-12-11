"""AI 모드: '지금 멈추면 30초 동안 기준만큼 안정적일까?'를 배우는 지도학습 (MIC 안에서, 추가 설치 없이).

기준값(같은 물·가루 양, 실험 3회 이상 평균)이 있어야 씁니다. 없으면 AI 모드 = RULE 판정.

학습 데이터 = 모터를 멈춘 순간 하나하나
    RUNNING 의 PAUSE, RULE/AI 의 자동 정지(다시 교반 뒤 정지 포함)마다 샘플 1개.
    RUNNING 에서는 [가루 넣음] 뒤 PAUSE 를 30초 이상 해야 샘플이 됩니다.

정답(라벨) = 합격/불합격 (RULE·AI·고정 시간의 정지 후 확인과 같은 기준)
    합격 = 멈춘 순간(직전 3초 평균) 도달률 95~105 %
           그리고 멈춘 뒤 30초 값의 최대 차이(drift) ≤ max(기준값 drift × 1.5, 0.02 V).
    (변화만 보면 가루가 바닥에 깔린 채 일찍 멈춰도 '합격'이 되므로 도달률을 같이 봅니다.)

특징 = 멈추기 직전 10초, 3개만
    |100 − 도달률| (120 % 도 좋은 값으로 보지 않게) · 10초 흔들림(최대-최소) · 탁도 기울기
    온도·가루 양·경과 시간은 넣지 않습니다(같은 조건 실험에선 배울 수 없고, 시간은 타이머가 되어 버림).
    온도는 최소 교반 시간(30~60초) 계산에만 씁니다. 전력은 모터 확인·전력량 계산에만 씁니다.

모델 = 로지스틱 회귀(합격 확률 0~1). 표준화 + L2 + 양/음 균형 가중치.
    scikit-learn 이 있으면 그것으로, 없으면 표준 라이브러리 구현으로(샘플이 수백 개라 몇 초면 끝).
AI 모드는 1초마다 '지금 멈추면 합격할 확률'을 계산해 기준(기본 0.6)을 연속으로 넘으면 멈춥니다.
최소 교반 시간(온도 보정, 30초 이상)은 안전장치로 꼭 지키고, 멈춘 뒤 30초 확인·다시 교반 횟수는 RULE 과 같습니다.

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

MODEL_VERSION = 3
FEATURES = ("reach_dev", "turb_range", "turb_slope")
WINDOW_S = 10.0
DEFAULT_TEMP_C = 25.0
MIN_SAMPLES = 20        # 이보다 적으면 학습 안 함
REC_SAMPLES = 40        # 권장: 40개, 합격·불합격 각각 15개 이상
REC_EACH = 15
REACH_PCT = 5.0         # 합격: 멈춘 순간 도달률 100 ± 5 % (ref_reach_pct)
THRESHOLD = 0.9         # AI 멈춤: 합격 확률 ≥ 0.9 가 3초 연속 (ml_threshold / ml_consecutive)
CONSECUTIVE = 3
CHECK_S = 30.0          # 멈춘 뒤 확인 시간(ref_check_s)
DRIFT_FACTOR = 1.5      # 기준 drift × 1.5 (ref_drift_factor)
DRIFT_MIN_V = 0.02      # 최소 허용 (ref_drift_min_v)
POST_SLACK_S = 2.0      # 확인 시간이 이만큼 모자라도 씀(기록 주기 오차)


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


def reach_rate(now_v: float, clear_v: Optional[float], ref_v: Optional[float]) -> Optional[float]:
    """도달률 % = (맹물 − 현재) ÷ (맹물 − 기준) × 100. 계산 못 하면 None."""
    if clear_v is None or ref_v is None or abs(clear_v - ref_v) < 1e-6:
        return None
    return (clear_v - now_v) / (clear_v - ref_v) * 100.0


def features(turb: Sequence[Tuple[float, float]], clear_v: Optional[float],
             ref_v: Optional[float]) -> Optional[List[float]]:
    """turb = 최근 10초 [(시각, V)] → [|100 − 도달률|, 흔들림, 기울기]. 탁도 3개 미만이거나 도달률 못 구하면 None."""
    if len(turb) < 3:
        return None
    vals = [v for _, v in turb]
    tail = vals[-3:]
    rate = reach_rate(sum(tail) / len(tail), clear_v, ref_v)
    if rate is None:
        return None
    return [abs(100.0 - rate), max(vals) - min(vals), _slope(turb)]


def drift_allow(ref_drift_v: Optional[float], factor: float = DRIFT_FACTOR, min_v: float = DRIFT_MIN_V) -> float:
    """멈춘 뒤 30초 허용 변화 = max(기준 drift × 1.5, 0.02 V). RULE 의 정지 후 확인과 같음."""
    if ref_drift_v is None:
        return float(min_v)
    return max(float(ref_drift_v) * float(factor), float(min_v))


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


def _amount(v: Any) -> Optional[float]:
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return None


def _find_ref(refs: Any, water_l: Any, solute_g: Any) -> Optional[Dict[str, Any]]:
    w, g = _amount(water_l), _amount(solute_g)
    for r in refs or []:
        if isinstance(r, dict) and _amount(r.get("water_l")) == w and _amount(r.get("solute_g")) == g:
            return r
    return None


def batch_samples(db_path: str, batch_id: str, summary: Dict[str, Any], *, refs: Any = None,
                  clear_water_v: Optional[float] = None, check_s: float = CHECK_S,
                  factor: float = DRIFT_FACTOR, min_v: float = DRIFT_MIN_V,
                  reach_pct: float = REACH_PCT) -> List[Dict[str, Any]]:
    """실험 하나 → 멈춘 순간마다 {features, label, at_s, drift}. 기준값·맹물 값이 없으면 []."""
    ref = summary.get("reference") if isinstance(summary.get("reference"), dict) else None
    saved = _find_ref(refs, summary.get("water_l"), summary.get("solute_g"))
    if ref is None or ref.get("turb_v") is None:
        ref = saved
    elif ref.get("drift_v") is None and saved:
        ref = dict(ref, drift_v=saved.get("drift_v"))
    if not ref or ref.get("turb_v") is None:
        return []
    con = _ro(db_path)
    try:
        rows = con.execute("SELECT channel, elapsed_s, value FROM readings WHERE batch_id = ? AND status = 'OK' "
                           "AND value IS NOT NULL AND channel IN ('turbidity_top','turbidity_bottom') "
                           "ORDER BY elapsed_s, id", (batch_id,)).fetchall()
        last_t = max([float(r[1] or 0) for r in rows] or [0.0])
        offs = _off_intervals(con, batch_id, last_t)
        powder = con.execute("SELECT elapsed_s, detail_json FROM events WHERE batch_id = ? AND "
                             "event_type = 'powder_added' ORDER BY id LIMIT 1", (batch_id,)).fetchone()
    finally:
        con.close()
    clear_v = summary.get("clear_v")
    powder_at = 0.0
    if powder:
        powder_at = float(powder[0] or 0)
        try:
            clear_v = (json.loads(powder[1] or "{}") or {}).get("clear_v") or clear_v
        except ValueError:
            pass
    if clear_v is None:
        clear_v = clear_water_v
    if clear_v is None:
        return []
    allow = drift_allow(ref.get("drift_v"), factor, min_v)
    turb_ch = "turbidity_top" if any(r[0] == "turbidity_top" for r in rows) else "turbidity_bottom"
    turb = [(float(t or 0), float(v)) for ch, t, v in rows if ch == turb_ch]
    out = []
    for a, b in offs:
        if powder and a <= powder_at:
            continue
        end = min(b, a + check_s)
        post = [v for t, v in turb if a < t <= end]
        before = [v for t, v in turb if a - 3.0 < t <= a]
        if end - a < check_s - POST_SLACK_S or len(post) < 5 or not before:
            continue
        base = sum(before) / len(before)
        drift = max(abs(v - base) for v in post)
        win = [(t, v) for t, v in turb if a - WINDOW_S < t <= a]
        f = features(win, float(clear_v), float(ref["turb_v"]))
        if f is None:
            continue
        rate = reach_rate(base, float(clear_v), float(ref["turb_v"]))
        reached = rate is not None and abs(rate - 100.0) <= reach_pct
        out.append({"batch_id": batch_id, "at_s": round(a, 1), "features": f, "drift": round(drift, 4),
                    "allow": round(allow, 4), "reach_rate": None if rate is None else round(rate, 1),
                    "label": 1 if reached and drift <= allow else 0,
                    "mode": summary.get("control_mode")})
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
def advice(samples: int, passes: int) -> Optional[str]:
    """권장(40개, 합격·불합격 각 15개 이상)에 못 미치면 안내 문구. 학습은 20개부터 됩니다."""
    fails = samples - passes
    if samples >= REC_SAMPLES and passes >= REC_EACH and fails >= REC_EACH:
        return None
    return "권장: 샘플 {}개 이상, 합격·불합격 각각 {}개 이상 (지금 {}개 · 합격 {} · 불합격 {})".format(
        REC_SAMPLES, REC_EACH, samples, passes, fails)


def train(db_path: str, model_path: str, *, threshold: float = THRESHOLD, consecutive: int = CONSECUTIVE,
          min_samples: int = MIN_SAMPLES, epochs: int = 400,
          clock: Any = time.time, **kw: Any) -> Dict[str, Any]:
    samples = collect(db_path, **kw)
    runs = sorted({x["batch_id"] for x in samples})
    holds = sum(x["label"] for x in samples)
    if len(samples) < min_samples:
        return {"ok": False, "reason": "not_enough", "samples": len(samples), "runs": len(runs),
                "min_samples": min_samples,
                "message": "데이터 부족: 멈춤 샘플 {}/{}개 (실험 {}회)".format(len(samples), min_samples, len(runs))}
    if holds == 0 or holds == len(samples):
        return {"ok": False, "reason": "one_class", "samples": len(samples), "runs": len(runs),
                "message": "멈춘 뒤 확인 결과가 전부 '{}' 입니다. 일찍 멈춘(불합격) 경우와 충분히 섞인(합격) 경우가 둘 다 있어야 배울 수 있어요."
                .format("합격" if holds else "불합격")}
    # 정확도: 실험 1개를 통째로 빼고 나머지로 학습 → 뺀 실험을 맞혀 봄 (같은 실험 샘플이 섞이면 부풀려짐)
    correct = total = false_stops = tested_fails = 0
    for run in runs:
        tr = [x for x in samples if x["batch_id"] != run]
        te = [x for x in samples if x["batch_id"] == run]
        if not te or len({x["label"] for x in tr}) < 2:
            continue
        m = _fit_any([x["features"] for x in tr], [x["label"] for x in tr], epochs)
        for x in te:
            p = predict(m, x["features"])
            correct += int((p >= 0.5) == bool(x["label"]))
            total += 1
            if not x["label"]:
                tested_fails += 1
                false_stops += int(p >= threshold)      # 불합격인데 '멈춰도 된다'고 한 횟수
    model = _fit_any([x["features"] for x in samples], [x["label"] for x in samples], epochs)
    info = {
        "version": MODEL_VERSION, "features": list(FEATURES), "threshold": threshold, "consecutive": consecutive,
        "samples": len(samples), "runs": len(runs), "holds": holds, "drifts": len(samples) - holds,
        "check_s": float(kw.get("check_s", CHECK_S)), "cv": "leave_one_run_out", "cv_folds": len(runs),
        "cv_accuracy": round(100.0 * correct / total, 1) if total else None, "cv_tested": total,
        "baseline_accuracy": round(100.0 * max(holds, len(samples) - holds) / len(samples), 1),
        "false_stops": false_stops, "tested_fails": tested_fails,
        "advice": advice(len(samples), holds),
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(clock())),
    }
    data = dict(model, **info)
    folder = os.path.dirname(os.path.abspath(model_path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ml-", suffix=".json", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, model_path)
    msg = "학습 완료: 샘플 {}개(실험 {}회) · 정확도 {}% (모두 '{}'로 찍으면 {}%) · 불합격인데 멈추라 한 횟수 {}/{}".format(
        info["samples"], info["runs"], "—" if info["cv_accuracy"] is None else info["cv_accuracy"],
        "합격" if holds * 2 >= len(samples) else "불합격", info["baseline_accuracy"], false_stops, tested_fails)
    if info["advice"]:
        msg += " · " + info["advice"]
    return dict(info, ok=True, engine=model.get("engine"), message=msg)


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
    keys = ("samples", "runs", "holds", "drifts", "cv", "cv_folds", "cv_accuracy", "cv_tested", "baseline_accuracy",
            "false_stops", "tested_fails", "advice", "check_s", "threshold", "consecutive", "engine", "trained_at")
    out = {k: model.get(k) for k in keys}
    out["weights"] = {name: round(w, 3) for name, w in zip(FEATURES, model.get("weights") or [])}
    return out


def status(db_path: str, model_path: Optional[str], min_samples: int = MIN_SAMPLES, **kw: Any) -> Dict[str, Any]:
    samples = collect(db_path, **kw)
    holds = sum(x["label"] for x in samples)
    return {"samples": len(samples), "runs": len({x["batch_id"] for x in samples}),
            "holds": holds, "min_samples": min_samples, "rec_samples": REC_SAMPLES, "rec_each": REC_EACH,
            "advice": advice(len(samples), holds),
            "enough": len(samples) >= min_samples, "model": public_info(load(model_path))}
