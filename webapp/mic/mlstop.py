"""AI 모드: 정지 후 품질과 작업자의 재시작 판단을 별도로 학습.

기준값(같은 물·가루 양, 실험 3회 이상 평균)이 있어야 씁니다. 없으면 AI 모드 = RULE 판정.

학습 데이터 = 모터를 멈춘 순간 하나하나
    RUNNING 의 PAUSE, RULE/AI 의 자동 정지(다시 교반 뒤 정지 포함)마다 샘플 1개.
    재시작이 있으면 정지 직후와 재시작 직전 각 2초 평균을 비교. 마지막 정지는 10초에 확인.
    품질 합격 = 마지막 평균 도달률 95~105 % 및 평균 차이 ≤ max(기준 drift × 1.5, 0.02 V).
    작업자의 재시작/대기는 별도 모델의 행동 라벨.
    (변화만 보면 가루가 바닥에 깔린 채 일찍 멈춰도 '합격'이 되므로 도달률을 같이 봅니다.)

특징 = 멈추기 직전 10초, 3개만
    |100 − 도달률| (120 % 도 좋은 값으로 보지 않게) · 10초 흔들림(최대-최소) · 탁도 기울기
    온도·가루 양·경과 시간은 넣지 않습니다(같은 조건 실험에선 배울 수 없고, 시간은 타이머가 되어 버림).
    온도는 최소 교반 시간(30~60초) 계산에만 씁니다. 전력은 모터 확인·전력량 계산에만 씁니다.

모델 = PyTorch 작은 신경망(MLP 3→8→1, mltorch.py)을 MIC 에서 학습. 합격 확률 0~1.
    PyTorch 가 없으면(설치 안 됨) 자동으로 로지스틱 회귀(scikit-learn 또는 표준 라이브러리)로 대신하고 화면에 그렇게 표시.
    예측(1초마다)은 저장된 가중치로 표준 라이브러리가 같은 계산을 함 → 교반 제어가 torch 에 묶이지 않음.

데이터 늘리기(증강) = 실측 샘플에서만 만듦(LLM·가짜 데이터 없음). 학습에만 쓰고 정확도는 실측으로만 잼.
    ① 흔들기: 실측 샘플 특징에 아주 작은 잡음(특징별 표준편차의 5 %)을 더한 복사본 2개
    ② 이웃 양 섞기: 같은 물 양·같은 정답(합격끼리/불합격끼리)인 이웃 가루 양(예: 0.2 g 와 0.5 g) 샘플을 30~70 % 비율로 섞음
    증강 샘플은 학습 가중치 0.5, 실측의 3배를 넘지 않음. 검증 때는 '빼 둔 실험'으로 증강하지 않음(새어 나감 방지).

처음 보는 양(예: 0.3 g): 기준값이 없으면 같은 물 양의 양쪽 이웃 기준값(0.2 g·0.5 g)을 직선으로 이어서 씀(interpolate_reference).
    검증 = '가루 양 하나를 통째로 빼고 학습 → 그 양을 맞혀 보기' 정확도(양이 3가지 이상일 때).
AI 모드는 최소 교반 시간 이후 합격 확률이 기준을 연속으로 넘으면 정지 후 품질을 확인합니다.

검증 = 실험 단위 k-겹(같은 실험이 학습·검증에 같이 안 들어감) 정확도. 발표에는 이 숫자를 씁니다.
"""
from __future__ import annotations

import json
import math
import os
import random
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

MODEL_VERSION = 5        # 로지스틱(대체용)
MLP_VERSION = 6          # PyTorch 신경망
PAIR_S = 2.0
AUG_WEIGHT = 0.5        # 증강 샘플 학습 가중치(실측 = 1)
AUG_MAX_RATIO = 3       # 증강 ≤ 실측 × 3
JITTER_COPIES = 2
JITTER_SCALE = 0.05     # 특징별 표준편차의 5 %
FEATURES = ("reach_dev", "turb_range", "turb_slope")
WINDOW_S = 10.0
DEFAULT_TEMP_C = 25.0
MIN_SAMPLES = 20        # 이보다 적으면 학습 안 함
REC_SAMPLES = 40        # 권장: 40개, 합격·불합격 각각 15개 이상
REC_EACH = 15
REACH_PCT = 5.0         # 합격: 멈춘 순간 도달률 100 ± 5 % (ref_reach_pct)
THRESHOLD = 0.9         # AI 멈춤: 합격 확률 ≥ 0.9 가 3초 연속 (ml_threshold / ml_consecutive)
CONSECUTIVE = 3
CHECK_S = 10.0          # 멈춘 뒤 확인 시간(ref_check_s)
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


def _off_intervals(con, batch_id, end_s):
    """Return stop time, end time and closing event (None for the final hold)."""
    out = []
    start = None  # type: Optional[float]
    for kind, at, detail in con.execute(
            "SELECT event_type, elapsed_s, detail_json FROM events WHERE batch_id = ? AND event_type IN "
            "('paused', 'resumed', 'stop_requested', 'stop_unconfirmed', 'restir_started') ORDER BY id", (batch_id,)):
        at = float(at or 0)
        if kind == "stop_unconfirmed":
            start = None
            continue
        if kind in ("paused", "resumed", "restir_started"):
            try:
                event = json.loads(detail or "{}")
                if event.get("ok") is False or event.get("motor_off") is False:
                    continue
            except (ValueError, AttributeError):
                continue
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
            out.append((start, max(start, at), kind))
            start = None
    if start is not None:
        out.append((start, max(start, end_s), None))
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


def _grams(v: Any) -> Optional[float]:
    """가루 양은 0.01 g 단위로 비교(autoctl·results 와 같음)."""
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def interpolate_reference(refs: Any, water_l: Any, solute_g: Any) -> Optional[Dict[str, Any]]:
    """같은 양 기준값이 없을 때: 같은 물 양에서 바로 아래·위 가루 양 기준값을 직선으로 이음(밖으로 늘리지는 않음).
    예) 0.2 g 2.40 V, 0.5 g 1.90 V → 0.3 g 2.233 V. drift·noise 도 같은 비율. n = 두 기준 중 적은 횟수."""
    w, g = _amount(water_l), _amount(solute_g)
    if w is None or not g or not isinstance(refs, list):
        return None
    pts = []
    for r in refs:
        if isinstance(r, dict) and _amount(r.get("water_l")) == w and _amount(r.get("solute_g")) \
                and isinstance(r.get("turb_v"), (int, float)) and r["turb_v"] > 0:
            pts.append((_amount(r.get("solute_g")), r))
    lo = max((p for p in pts if p[0] < g), default=None, key=lambda p: p[0])
    hi = min((p for p in pts if p[0] > g), default=None, key=lambda p: p[0])
    if lo is None or hi is None:
        return None
    k = (g - lo[0]) / (hi[0] - lo[0])
    a, b = lo[1], hi[1]
    out = {"water_l": a.get("water_l"), "solute_g": solute_g, "interpolated": True, "from_g": [lo[0], hi[0]],
           "turb_v": round(float(a["turb_v"]) + k * (float(b["turb_v"]) - float(a["turb_v"])), 4),
           "n": min(int(a.get("n") or 0), int(b.get("n") or 0))}
    for key in ("drift_v", "noise_v"):   # 멈춘 뒤 변화 · 다 섞였을 때 흔들림도 같은 비율
        da, db = a.get(key), b.get(key)
        if isinstance(da, (int, float)) and isinstance(db, (int, float)):
            out[key] = round(float(da) + k * (float(db) - float(da)), 4)
        elif isinstance(da, (int, float)) or isinstance(db, (int, float)):
            out[key] = float(da if isinstance(da, (int, float)) else db)
    return out


def _find_ref(refs: Any, water_l: Any, solute_g: Any) -> Optional[Dict[str, Any]]:
    w, g = _amount(water_l), _grams(solute_g)
    for r in refs or []:
        if isinstance(r, dict) and _amount(r.get("water_l")) == w and _grams(r.get("solute_g")) == g:
            return r
    return interpolate_reference(refs, water_l, solute_g)


def stopped_window(points, start, end, clear_v, ref_v, reach_pct, allow):
    """Compare [start,start+2) to [end-2,end); never include the restart."""
    if end - start < 2 * PAIR_S:
        return None
    post = [(t, v) for t, v in points if start <= t < end]
    if not post or post[0][0]-start > 1.5 or end-post[-1][0] > 1.5:
        return None
    if any(not math.isfinite(v) for _, v in post) or any(
            not 0 < b[0]-a[0] <= 1.5 for a,b in zip(post,post[1:])):
        return None
    early = [v for t,v in post if t < start + PAIR_S]
    late = [v for t,v in post if t >= end - PAIR_S]
    if not early or not late:
        return None
    first, last = sum(early)/len(early), sum(late)/len(late)
    rate = reach_rate(last, clear_v, ref_v)
    if rate is None or not math.isfinite(rate):
        return None
    drift = abs(last-first)
    return {"passed": abs(rate-100) <= reach_pct and drift <= allow,
            "first": first, "last": last, "drift": drift, "reach_rate": rate}


def restart_features(result):
    return [result["last"] - result["first"], result["drift"], result["reach_rate"] - 100.0]


def batch_samples(db_path: str, batch_id: str, summary: Dict[str, Any], *, refs: Any = None,
                  clear_water_v: Optional[float] = None, check_s: float = CHECK_S,
                  factor: float = DRIFT_FACTOR, min_v: float = DRIFT_MIN_V,
                  reach_pct: float = REACH_PCT, dispersion_config=None) -> List[Dict[str, Any]]:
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
    for idx, (a, b, restart) in enumerate(offs):
        if powder and a <= powder_at:
            continue
        if not restart and b - a < CHECK_S:
            continue
        end = b if restart else a + CHECK_S
        result = stopped_window(turb, a, end, clear_v, ref["turb_v"], reach_pct, allow)
        if result is None:
            continue
        drift = result["drift"]
        on_start = max(powder_at, offs[idx-1][1] if idx else 0.)
        win = [(t, v) for t, v in turb if max(on_start, a - WINDOW_S) <= t < a]
        f = features(win, float(clear_v), float(ref["turb_v"]))
        if f is None:
            continue
        rate = result["reach_rate"]
        reached = result["passed"]
        if dispersion_config is not None:
            import dispersion
            if turb_ch != "turbidity_top":
                continue
            start = max(powder_at, offs[idx-1][1] if idx else 0.)
            history = [(t,v) for t,v in turb if max(start, a-65) <= t <= a]
            on_s = a - powder_at - sum(max(0., y-max(x,powder_at)) for x,y,_ in offs[:idx])
            score, eligible = dispersion.evaluate(dispersion_config, summary.get("solute_g"),
                                                  summary.get("water_l"), history, a, on_s)
            if score is None:
                continue
            reached = reached and eligible
        actions = []
        if summary.get("control_mode") == "fixed" and not summary.get("purpose"):
            if restart == "resumed":
                actions.append((restart_features(result), 1))
                # One earlier wait per cycle, with no overlap with the restart window.
                wait_end = min(a + CHECK_S, b - PAIR_S)
                wait = stopped_window(turb, a, wait_end, clear_v, ref["turb_v"], reach_pct, allow)
                if wait:
                    actions.append((restart_features(wait), 0))
            elif not restart and reached:
                actions.append((restart_features(result), 0))
        out.append({"batch_id": batch_id, "at_s": round(a, 1), "features": f, "drift": round(drift, 4),
                    "restart_s": b if restart else None, "actions": actions,
                    "allow": round(allow, 4), "reach_rate": None if rate is None else round(rate, 1),
                    "label": 1 if reached and drift <= allow else 0,
                    "mode": summary.get("control_mode"), "solute_g": _amount(summary.get("solute_g")),
                    "water_l": _amount(summary.get("water_l"))})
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
# 데이터 늘리기(증강): 실측 샘플에서만
# --------------------------------------------------------------------------- #
def augment(real: List[Dict[str, Any]], seed: int = 7, copies: int = JITTER_COPIES, scale: float = JITTER_SCALE,
            max_ratio: int = AUG_MAX_RATIO) -> List[Dict[str, Any]]:
    """실측 샘플 → 증강 샘플 목록(augmented=True, aug='jitter'|'mix'). 같은 입력·시드 → 같은 결과."""
    if len(real) < 2:
        return []
    rng = random.Random(seed)
    d = len(real[0]["features"])
    std = []
    for j in range(d):
        col = [x["features"][j] for x in real]
        m = sum(col) / len(col)
        std.append(math.sqrt(sum((v - m) ** 2 for v in col) / len(col)))

    def clip(f: List[float]) -> List[float]:
        f = list(f)
        f[0] = max(0.0, f[0])          # |100 − 도달률| ≥ 0
        if d > 1:
            f[1] = max(0.0, f[1])      # 흔들림 ≥ 0
        return f

    out = []  # type: List[Dict[str, Any]]
    for x in real:   # ① 흔들기
        for _ in range(copies):
            f = clip([v + rng.gauss(0.0, scale * s) for v, s in zip(x["features"], std)])
            out.append({"batch_id": x["batch_id"], "features": f, "label": x["label"], "augmented": True,
                        "aug": "jitter", "solute_g": x.get("solute_g"), "water_l": x.get("water_l")})
    groups = {}  # type: Dict[Tuple[Any, int], Dict[float, List[Dict[str, Any]]]]
    for x in real:   # ② 이웃 양 섞기 (같은 물 양, 같은 정답)
        if x.get("solute_g"):
            groups.setdefault((x.get("water_l"), x["label"]), {}).setdefault(float(x["solute_g"]), []).append(x)
    for (_w, label), by_amt in sorted(groups.items(), key=lambda kv: str(kv[0])):
        amts = sorted(by_amt)
        for a, b in zip(amts, amts[1:]):
            A, B = by_amt[a], by_amt[b]
            for _ in range(max(len(A), len(B))):
                xa, xb = rng.choice(A), rng.choice(B)
                k = rng.uniform(0.3, 0.7)
                f = clip([(1 - k) * u + k * v for u, v in zip(xa["features"], xb["features"])])
                out.append({"batch_id": "mix:{}+{}".format(xa["batch_id"], xb["batch_id"]), "features": f,
                            "label": label, "augmented": True, "aug": "mix",
                            "solute_g": round((1 - k) * a + k * b, 3), "water_l": xa.get("water_l")})
    limit = max_ratio * len(real)
    if len(out) > limit:
        out = rng.sample(out, limit)
    return out


# --------------------------------------------------------------------------- #
# 모델: PyTorch 신경망(있으면) / 로지스틱 회귀(대체)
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


def fit(X: List[List[float]], y: List[int], epochs: int = 400, lr: float = 0.3, l2: float = 1e-3,
        sample_weight: Optional[Sequence[float]] = None, progress: Any = None) -> Dict[str, Any]:
    """표준 라이브러리 로지스틱 회귀(양/음 균형 가중치)."""
    mean, std, Z = _standardize(X)
    n, d = len(Z), len(Z[0])
    pos = sum(y)
    neg = n - pos
    w_pos = n / (2.0 * pos) if pos else 1.0
    w_neg = n / (2.0 * neg) if neg else 1.0
    sw = list(sample_weight) if sample_weight is not None else [1.0] * n
    w = [0.0] * d
    b = 0.0
    for ep in range(epochs):
        gw = [0.0] * d
        gb = 0.0
        loss = 0.0
        for zi, yi, si in zip(Z, y, sw):
            p = _sigmoid(b + sum(wj * xj for wj, xj in zip(w, zi)))
            cw = (w_pos if yi else w_neg) * si
            loss -= cw * (math.log(max(p, 1e-9)) if yi else math.log(max(1 - p, 1e-9)))
            g = (p - yi) * cw
            gb += g
            for j in range(d):
                gw[j] += g * zi[j]
        b -= lr * gb / n
        for j in range(d):
            w[j] -= lr * (gw[j] / n + l2 * w[j])
        if progress is not None and (ep % 10 == 0 or ep == epochs - 1):
            progress(ep + 1, epochs, loss / n)
    return {"mean": mean, "std": std, "weights": w, "bias": b, "engine": "python"}


def _fit_logistic(X: List[List[float]], y: List[int], epochs: int,
                  sample_weight: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    """scikit-learn 이 있으면 그것으로, 없으면 표준 라이브러리. 저장 모양은 같습니다."""
    try:
        from sklearn.linear_model import LogisticRegression  # type: ignore
    except Exception:
        return fit(X, y, epochs=epochs, sample_weight=sample_weight)
    if len(set(y)) < 2:
        return fit(X, y, epochs=epochs, sample_weight=sample_weight)
    mean, std, Z = _standardize(X)
    clf = LogisticRegression(class_weight="balanced", C=10.0, max_iter=1000).fit(Z, y, sample_weight=sample_weight)
    return {"mean": mean, "std": std, "weights": [float(v) for v in clf.coef_[0]],
            "bias": float(clf.intercept_[0]), "engine": "scikit-learn"}


def torch_engine() -> Tuple[Any, Optional[str]]:
    """(mltorch 모듈 또는 None, 못 쓰는 이유)."""
    try:
        import mltorch  # noqa: WPS433
        return mltorch, None
    except Exception as error:   # ImportError 뿐 아니라 깨진 설치(OSError 등)도
        return None, "PyTorch 없음({}) → 기본 로지스틱 회귀로 학습".format(type(error).__name__)


def _fit_any(X: List[List[float]], y: List[int], epochs: int, sample_weight: Optional[Sequence[float]] = None,
             engine: str = "auto", torch_mod: Any = None) -> Dict[str, Any]:
    if engine != "logistic" and torch_mod is not None and len(set(y)) >= 2:
        return torch_mod.fit(X, y, epochs=epochs, sample_weight=sample_weight)
    return _fit_logistic(X, y, epochs, sample_weight)


def predict(model: Dict[str, Any], f: Sequence[float]) -> float:
    """합격 확률. 신경망이면 PyTorch 로 학습한 가중치로 같은 계산(행렬곱 → tanh → 행렬곱 → sigmoid)."""
    z = [(xj - mj) / (sj or 1.0) for xj, mj, sj in zip(f, model["mean"], model["std"])]
    if model.get("kind") == "mlp":
        h = [math.tanh(b + sum(w * x for w, x in zip(row, z))) for row, b in zip(model["w1"], model["b1"])]
        return _sigmoid(model["b2"] + sum(w * v for w, v in zip(model["w2"], h)))
    return _sigmoid(model["bias"] + sum(wj * xj for wj, xj in zip(model["weights"], z)))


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


def _train_set(real: List[Dict[str, Any]], use_aug: bool, seed: int) -> Tuple[List[List[float]], List[int],
                                                                              List[float], int]:
    aug = augment(real, seed=seed) if use_aug else []
    rows = real + aug
    return ([x["features"] for x in rows], [x["label"] for x in rows],
            [AUG_WEIGHT if x.get("augmented") else 1.0 for x in rows], len(aug))


def _engine_label(engine: Optional[str]) -> str:
    return {"pytorch": "PyTorch 신경망", "scikit-learn": "로지스틱 회귀(scikit-learn)",
            "python": "로지스틱 회귀"}.get(engine or "", engine or "—")


def train(db_path: str, model_path: str, *, threshold: float = THRESHOLD, consecutive: int = CONSECUTIVE,
          min_samples: int = MIN_SAMPLES, epochs: int = 400, engine: str = "auto", use_augment: bool = True,
          seed: int = 7, clock: Any = time.time, **kw: Any) -> Dict[str, Any]:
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
    torch_mod, fallback = (None, None) if engine == "logistic" else torch_engine()

    def fit_on(train_real: List[Dict[str, Any]]) -> Dict[str, Any]:
        X, y, sw, _k = _train_set(train_real, use_augment, seed)
        return _fit_any(X, y, epochs, sw, engine, torch_mod)

    # 정확도: 실험 1개를 통째로 빼고 나머지(+ 나머지로만 만든 증강)로 학습 → 뺀 실험의 '실측'을 맞혀 봄
    correct = total = false_stops = tested_fails = 0
    for run in runs:
        tr = [x for x in samples if x["batch_id"] != run]
        te = [x for x in samples if x["batch_id"] == run]
        if not te or len({x["label"] for x in tr}) < 2:
            continue
        m = fit_on(tr)
        for x in te:
            p = predict(m, x["features"])
            correct += int((p >= 0.5) == bool(x["label"]))
            total += 1
            if not x["label"]:
                tested_fails += 1
                false_stops += int(p >= threshold)      # 불합격인데 '멈춰도 된다'고 한 횟수
    # 처음 보는 양: 가루 양 하나를 통째로 빼고 학습 → 그 양 실측을 맞혀 봄 (양이 3가지 이상일 때)
    amounts = sorted({x["solute_g"] for x in samples if x.get("solute_g")})
    by_amount = {}  # type: Dict[str, Optional[float]]
    a_correct = a_total = 0
    if len(amounts) >= 3:
        for g in amounts:
            tr = [x for x in samples if x.get("solute_g") != g]
            te = [x for x in samples if x.get("solute_g") == g]
            if not te or len({x["label"] for x in tr}) < 2:
                by_amount["{:g}".format(g)] = None
                continue
            m = fit_on(tr)
            ok = sum(int((predict(m, x["features"]) >= 0.5) == bool(x["label"])) for x in te)
            by_amount["{:g}".format(g)] = round(100.0 * ok / len(te), 1)
            a_correct += ok
            a_total += len(te)
    X, y, sw, n_aug = _train_set(samples, use_augment, seed)
    model = _fit_any(X, y, epochs, sw, engine, torch_mod)
    actions = [action for sample in samples for action in sample.get("actions", [])]
    resumes = sum(label for _, label in actions)
    waits = len(actions) - resumes
    if resumes and waits:
        inputs, labels = zip(*actions)
        restart_model = _fit_any(list(inputs), list(labels), epochs, None, engine, torch_mod)
        restart_model.pop("state_dict", None)
        model["restart_model"] = restart_model
    used = model.get("engine")
    info = {
        "version": MLP_VERSION if model.get("kind") == "mlp" else MODEL_VERSION,
        "features": list(FEATURES), "threshold": threshold, "consecutive": consecutive,
        "samples": len(samples), "runs": len(runs), "holds": holds, "drifts": len(samples) - holds,
        "resumes": resumes, "waits": waits,
        "real_samples": len(samples), "aug_samples": n_aug, "train_samples": len(X),
        "augment": "jitter+mix" if use_augment else "none",
        "amounts": ["{:g}".format(g) for g in amounts],
        "check_s": CHECK_S, "cv": "leave_one_run_out", "cv_folds": len(runs),
        "cv_accuracy": round(100.0 * correct / total, 1) if total else None, "cv_tested": total,
        "baseline_accuracy": round(100.0 * max(holds, len(samples) - holds) / len(samples), 1),
        "false_stops": false_stops, "tested_fails": tested_fails,
        "amount_cv_accuracy": round(100.0 * a_correct / a_total, 1) if a_total else None,
        "amount_cv": by_amount or None,
        "advice": advice(len(samples), holds),
        "engine": used, "engine_label": _engine_label(used), "torch_version": model.get("torch_version"),
        "fallback": fallback if used != "pytorch" and engine != "logistic" else None,
        "trained_on": "MIC", "dispersion_config": kw.get("dispersion_config"),
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(clock())),
    }
    folder = os.path.dirname(os.path.abspath(model_path)) or "."
    os.makedirs(folder, exist_ok=True)
    state = model.pop("state_dict", None)
    if state is not None and torch_mod is not None:
        pt_path = os.path.splitext(model_path)[0] + ".pt"
        try:
            torch_mod.save_pt(dict(model, state_dict=state), pt_path, info)
            info["model_file"] = os.path.basename(pt_path)
        except Exception as error:   # .pt 저장 실패해도 JSON 가중치로 동작
            info["model_file"] = None
            info["pt_error"] = str(error)
    data = dict(model, **info)
    fd, tmp = tempfile.mkstemp(prefix=".ml-", suffix=".json", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, model_path)
    msg = "학습 완료({}{} · MIC): 샘플 {}개 (실측 {} + 증강 {}) · 실험 {}회 · 정확도 {}% (실측만, 모두 '{}'으로 찍으면 {}%) · 불합격인데 멈추라 한 횟수 {}/{}".format(
        info["engine_label"], " " + str(info["torch_version"]) if info["torch_version"] else "",
        info["train_samples"], info["real_samples"], n_aug, info["runs"],
        "—" if info["cv_accuracy"] is None else info["cv_accuracy"],
        "합격" if holds * 2 >= len(samples) else "불합격", info["baseline_accuracy"], false_stops, tested_fails)
    if info["amount_cv_accuracy"] is not None:
        msg += " · 처음 보는 양 정확도 {}%".format(info["amount_cv_accuracy"])
    if info["fallback"]:
        msg += " · " + info["fallback"]
    if info["advice"]:
        msg += " · " + info["advice"]
    msg += " · 재시작 {}건 / 대기 {}건 ({})".format(resumes, waits,
            "행동 모델 학습" if resumes and waits else "행동 모델 없음 · 10초 품질 확인")
    return dict(info, ok=True, message=msg)


def load(model_path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not model_path or not os.path.exists(model_path):
        return None
    try:
        with open(model_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if data.get("check_s", CHECK_S) != CHECK_S or data.get("features") != list(FEATURES):
        return None
    d = len(FEATURES)
    if data.get("version") == MLP_VERSION and data.get("kind") == "mlp":
        w1, b1, w2 = data.get("w1") or [], data.get("b1") or [], data.get("w2") or []
        if not w1 or any(len(r) != d for r in w1) or len(b1) != len(w1) or len(w2) != len(w1) \
                or not isinstance(data.get("b2"), (int, float)):
            return None
        return data
    if data.get("version") != MODEL_VERSION or len(data.get("weights") or []) != d:
        return None
    return data


def public_info(model: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not model:
        return None
    keys = ("samples", "runs", "holds", "drifts", "resumes", "waits", "cv", "cv_folds", "cv_accuracy", "cv_tested", "baseline_accuracy",
            "false_stops", "tested_fails", "advice", "check_s", "threshold", "consecutive", "engine", "trained_at",
            "engine_label", "torch_version", "fallback", "real_samples", "aug_samples", "train_samples", "augment",
            "amounts", "amount_cv_accuracy", "amount_cv", "model_file", "trained_on", "hidden")
    out = {k: model.get(k) for k in keys}
    out["kind"] = model.get("kind") or "logistic"
    if model.get("kind") != "mlp":
        out["weights"] = {name: round(w, 3) for name, w in zip(FEATURES, model.get("weights") or [])}
    return out


def status(db_path: str, model_path: Optional[str], min_samples: int = MIN_SAMPLES, **kw: Any) -> Dict[str, Any]:
    samples = collect(db_path, **kw)
    holds = sum(x["label"] for x in samples)
    torch_mod, why = torch_engine()
    return {"samples": len(samples), "runs": len({x["batch_id"] for x in samples}),
            "holds": holds, "min_samples": min_samples, "rec_samples": REC_SAMPLES, "rec_each": REC_EACH,
            "advice": advice(len(samples), holds),
            "torch": {"ok": torch_mod is not None, "version": getattr(getattr(torch_mod, "torch", None), "__version__", None),
                      "message": why},
            "enough": len(samples) >= min_samples, "model": public_info(load(model_path))}
