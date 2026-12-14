"""양을 몰라도 '얼추 섞이면' 멈추는 AI (상부 탁도 모양만 사용).

작업자가 RUNNING 에서 PAUSE 를 누른 순간 = '이제 섞였다'고 본 순간.
그 직전 10초의 상부 탁도 '모양'을 배운다. 절대 전압이 아니라 그 실험 자신의 값에 대한 비율이라
가루 양(1 g, 6 g, 모르는 양)이 달라도 같은 기준을 쓸 수 있다.

  기울기 = |최근 3초 평균 − 10초 전 3초 평균| / 지금 값
  흔들림 = 10초 안 (최댓값 − 최솟값) / 지금 값

멈춤: 최소 교반 시간 뒤, 두 값이 배운 한계 이하로 HOLD 초 연속.
확인: 멈춘 뒤 CHECK 초 동안 탁도가 (배운 변화 비율) 이하로만 변하면 합격.
"""
import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

VERSION = "shape-v1"
WINDOW = 10.0        # 모양을 보는 구간(초)
EDGE = 3.0           # 기울기 계산용 앞·뒤 평균 구간(초)
HOLD = 5.0           # 조건이 이만큼 연속이어야 멈춤
MIN_STIR = 30.0      # 최소 교반(초)
CHECK = 30.0         # 멈춘 뒤 확인(초)
MIN_LEVEL = 0.05     # V. 이보다 낮으면 비율 계산 안 함
# 멈춘 뒤 다시 교반: 탄산칼슘은 멈추면 원래 조금씩 가라앉음 → 작은 변화로 바로 켜면 멈춤·돌기를 반복함.
RESTIR_WAIT = 5.0    # 멈춘 뒤 이 시간은 그냥 지켜봄(물살 잦아드는 시간)
RESTIR_SUSTAIN = 3.0 # 넘은 상태가 이만큼 계속될 때만
MAX_RESTARTS = 5     # 멈췄다 다시 돌기 최대 횟수(설정 shape_max_restarts 로 바꿈)
MATERIALS = ("caco3", "caco3_top")
# 학습 기록이 없을 때 쓰는 기본 한계(비율)
DEFAULTS = {"slope": 0.02, "spread": 0.04, "drift": 0.05, "restart_factor": 2.0, "restir_s": 30.0}
FLOORS = {"slope": 0.005, "spread": 0.01, "drift": 0.02}


def features(points, now):
    """points=[(t, v)] (t 오름차순). now 기준 최근 WINDOW 초 모양. 부족하면 None."""
    rows = [(t, v) for t, v in points if now - WINDOW <= t <= now and v is not None and math.isfinite(v)]
    if len(rows) < 6 or rows[0][0] - (now - WINDOW) > 2.0 or now - rows[-1][0] > 2.0:
        return None
    head = [v for t, v in rows if t < now - WINDOW + EDGE]
    tail = [v for t, v in rows if t >= now - EDGE]
    if not head or not tail:
        return None
    level = sum(tail) / len(tail)
    if level < MIN_LEVEL:
        return None
    values = [v for _, v in rows]
    return {"slope": abs(level - sum(head) / len(head)) / level,
            "spread": (max(values) - min(values)) / level, "level": level}


def _quantile(values, q):
    xs = sorted(values)
    if not xs:
        return None
    pos = (len(xs) - 1) * q
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def _mean(pts, a, b):
    xs = [v for s, v in pts if a <= s < b]
    return sum(xs) / len(xs) if xs else None


def collect(db_path):
    """학습 재료(탄산칼슘만, 양은 안 봄):
    - 기준 실험: 길게 섞은 뒤 자동 PAUSE 한 순간 = '확실히 섞임' 모양, 그 뒤 30초 = 섞인 뒤 자연스러운 가라앉음
    - RUNNING(작업자 판단): PAUSE 순간 = '섞였다' 모양, PAUSE→다시 START 사이 변화 = '다시 돌려야 할 만큼' 변화,
      다시 START→다음 PAUSE 시간 = 다시 돌리는 시간"""
    out = {"stops": [], "drifts": [], "restarts": [], "restir_s": [], "runs": 0, "ref_runs": 0}
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        for (bid,) in db.execute("SELECT batch_id FROM batches WHERE finished_at_utc IS NOT NULL ORDER BY batch_id"):
            ev = db.execute("SELECT event_type, elapsed_s, detail_json FROM events WHERE batch_id=? "
                            "AND event_type IN ('paused','resumed','run_summary') ORDER BY id", (bid,)).fetchall()
            if not ev or ev[-1][0] != "run_summary":
                continue
            try:
                meta = json.loads(ev[-1][2] or "{}")
            except ValueError:
                continue
            purpose = meta.get("purpose") or ""
            if meta.get("control_mode") != "fixed" or purpose not in ("", "reference") \
                    or meta.get("material") not in MATERIALS:
                continue
            pts = [(float(t), float(v)) for t, v in db.execute(
                "SELECT elapsed_s, value FROM readings WHERE batch_id=? AND channel='turbidity_top' "
                "AND status='OK' AND value IS NOT NULL ORDER BY elapsed_s, id", (bid,))]
            if not pts:
                continue
            end = float(ev[-1][1] or pts[-1][0])
            used = False
            for i, (kind, t, _) in enumerate(ev[:-1]):
                if kind != "paused" or t is None:
                    continue
                t = float(t)
                f = features(pts, t)
                if f is None:
                    continue
                out["stops"].append(f)
                used = True
                a = _mean(pts, t, t + 2)
                nxt_i = next((k for k in range(i + 1, len(ev) - 1) if ev[k][0] == "resumed"), None)
                nxt = float(ev[nxt_i][1]) if nxt_i is not None else end
                if a is None or a < MIN_LEVEL:
                    continue
                if nxt - t >= CHECK:
                    b = _mean(pts, t + CHECK - 2, t + CHECK)
                    if b is not None:
                        out["drifts"].append(abs(b - a) / a)
                if nxt_i is not None and not purpose and nxt - t >= 4:
                    b = _mean(pts, nxt - 2, nxt)
                    if b is not None:
                        out["restarts"].append(abs(b - a) / a)
                    pause_after = next((float(x[1]) for x in ev[nxt_i + 1:-1] if x[0] == "paused"), None)
                    if pause_after is not None:
                        out["restir_s"].append(pause_after - nxt)
            # PAUSE 없이 STOP 한 경우(또는 마지막 재시작 뒤 STOP): 모터가 돌던 채로 멈춘 그 순간도 '섞였다'
            if not purpose and (not ev[:-1] or ev[-2][0] == "resumed"):
                f = features(pts, end)
                if f is not None:
                    out["stops"].append(f)
                    used = True
            if used:
                out["ref_runs" if purpose else "runs"] += 1
    return out


def fit(data):
    lim = dict(DEFAULTS)
    stops, drifts = data.get("stops", []), data.get("drifts", [])
    if len(stops) >= 3:
        for k in ("slope", "spread"):
            lim[k] = max(FLOORS[k], _quantile([s[k] for s in stops], 0.8) * 1.5)
    if len(drifts) >= 2:
        lim["drift"] = max(FLOORS["drift"], _quantile(drifts, 0.8) * 1.5)
    # 다시 돌리는 기준: 작업자가 다시 START 한 때의 변화(중앙값). 합격 한계보다 확실히 커야 멈춤·돌기 떨림이 없음
    restarts = data.get("restarts", [])
    lim["restart"] = max(lim["drift"] * 1.3, _quantile(restarts, 0.5)) if len(restarts) >= 3 \
        else lim["drift"] * DEFAULTS["restart_factor"]
    rs = data.get("restir_s", [])
    lim["restir_s"] = min(60.0, max(15.0, _quantile(rs, 0.5))) if len(rs) >= 3 else DEFAULTS["restir_s"]
    return lim


def path_for(model_path):
    return Path(model_path).with_suffix(".shape.json")


def train(db_path, model_path):
    data = collect(db_path)
    lim = fit(data)
    lim.pop("restart_factor", None)
    model = {"version": VERSION, "trained_at": datetime.now(timezone.utc).isoformat(),
             "stops": len(data["stops"]), "drifts": len(data["drifts"]), "restarts": len(data["restarts"]),
             "runs": data["runs"], "ref_runs": data["ref_runs"], "limits": lim,
             "learned": len(data["stops"]) >= 3}
    dest = path_for(model_path)
    with tempfile.NamedTemporaryFile(dir=str(dest.parent), mode="w", encoding="utf-8", delete=False) as tmp:
        json.dump(model, tmp, ensure_ascii=False)
    os.replace(tmp.name, dest)
    msg = ("학습: 기준 실험 {}회 + RUNNING {}회 · 멈춘 순간 {}개 · 다시 START {}개 → 멈춤(10초 변화 ≤ {:.1f}%, 흔들림 ≤ {:.1f}%) · "
           "다시 돌림(변화 ≥ {:.1f}%, {:.0f}초) · 합격(멈춘 뒤 변화 ≤ {:.1f}%)").format(
        data["ref_runs"], data["runs"], len(data["stops"]), len(data["restarts"]), lim["slope"] * 100,
        lim["spread"] * 100, lim["restart"] * 100, lim["restir_s"], lim["drift"] * 100)
    if not model["learned"]:
        msg += " (멈춘 순간 3개 미만 → 기본값)"
    return {"ok": True, "message": msg, "model": model}


def load(model_path):
    try:
        with path_for(model_path).open(encoding="utf-8") as fh:
            model = json.load(fh)
        if model.get("version") == VERSION and isinstance(model.get("limits"), dict):
            return model
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def limits(model_path):
    m = load(model_path)
    lim = fit({})
    if m:
        lim.update({k: float(v) for k, v in m["limits"].items() if k in lim and isinstance(v, (int, float)) and v > 0})
        if "restart" not in m["limits"]:
            lim["restart"] = lim["drift"] * DEFAULTS["restart_factor"]
    lim.pop("restart_factor", None)
    return lim


def mixed(f, lim):
    return f is not None and f["slope"] <= lim["slope"] and f["spread"] <= lim["spread"]
