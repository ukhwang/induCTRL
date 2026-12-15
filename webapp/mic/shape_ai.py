"""양을 몰라도 '얼추 섞이면' 멈추는 AI (상부 탁도 모양만 사용).

작업자가 RUNNING 에서 PAUSE 를 누른 순간 = '이제 섞였다'고 본 순간.
그 직전 10초의 상부 탁도 '모양'을 배운다. 절대 전압이 아니라 그 실험 자신의 값에 대한 비율이라
가루 양(1 g, 6 g, 모르는 양)이 달라도 같은 기준을 쓸 수 있다.

  기울기 = |최근 3초 평균 − 10초 전 3초 평균| / 지금 값
  흔들림 = 10초 안 (최댓값 − 최솟값) / 지금 값

멈춤: 최소 교반 시간 뒤, 두 값이 배운 한계 이하로 HOLD 초 연속.
마지막 정지 10초 후 초기 안정성을 평가하고 30초 변화는 별도로 기록한다.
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
HOLD = 3.0           # 조건이 이만큼 연속이어야 멈춤(사람보다 빨리)
MIN_STIR = 30.0      # 최소 교반(초)
EARLY_CHECK = 10.0
CHECK = 30.0         # 멈춘 뒤 확인(초)
MIN_LEVEL = 0.05     # V. 이보다 낮으면 비율 계산 안 함
# 멈춘 뒤 다시 교반: 탄산칼슘은 멈추면 원래 조금씩 가라앉음 → 작은 변화로 바로 켜면 멈춤·돌기를 반복함.
RESTIR_WAIT = 5.0    # 멈춘 뒤 이 시간은 그냥 지켜봄(물살 잦아드는 시간)
RESTIR_SUSTAIN = 5.0 # 넘은 상태가 이만큼 계속될 때만(잠깐 튀는 건 무시)
THRESHOLD = 0.6      # 신경망 '섞임 확률' 이 이 이상이 HOLD 초 계속되면 멈춤
RULE_ASSIST = 10.0   # 신경망이 망설여도 기준값(10초 변화·흔들림)이 이만큼 계속 '섞임'이면 멈춤
ABS_V = 0.03         # V. 이보다 작은 변화는 센서 잡음으로 봄(탁도가 낮을 때 % 가 부풀려지는 것 방지)
RESTIR_MAX = 30.0    # 다시 교반 최대(초) — 짧게 돌리고 다시 확인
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


def power_var(power, now):
    """최근 10초 모터 전력 (최대−최소)/평균. 전력 기록이 없으면 None."""
    win = [v for t, v in power if now - WINDOW <= t <= now]
    if len(win) < 3:
        return None
    return (max(win) - min(win)) / max(sum(win) / len(win), 0.5)


def to_x(f, pvar):
    """기존 4입력 모델과 호환되도록 전력 두 자리는 항상 0으로 둔다."""
    return [math.log(f["slope"] + 1e-4), math.log(f["spread"] + 1e-4), 0.0, 0.0]


def sample_x(pts, power, t):
    f = features(pts, t)
    return None if f is None else to_x(f, None)      # 전력은 보조: 학습에도 탁도 모양만 씀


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


def recipe_key(meta):
    if meta.get("amount_unknown"):
        return None
    try:
        water, grams = float(meta.get("water_l")), float(meta.get("solute_g"))
    except (ValueError, TypeError):
        return None
    if 0.05 <= water <= 1 and 0 < grams <= 200:
        return "{:.3f}|{:.2f}".format(water, grams)
    return None


def early_change(pts, stopped, baseline):
    """교반이 끝나기 직전의 평균 전압 대비 정지 후 8~10초의 변화."""
    end = stopped + EARLY_CHECK
    rows = [(t, v) for t, v in pts if end - 2 <= t < end and math.isfinite(v) and v > 0]
    if not baseline or baseline < MIN_LEVEL or len(rows) < 2 or rows[-1][0] <= rows[0][0]:
        return None
    return abs(sum(v for _, v in rows) / len(rows) - baseline)


def collect(db_path):
    """학습 재료(탄산칼슘만, 양은 안 봄):
    - 기준 실험: 길게 섞은 뒤 자동 PAUSE 한 순간 = '확실히 섞임' 모양, 그 뒤 30초 = 섞인 뒤 자연스러운 가라앉음
    - RUNNING(작업자 판단): PAUSE 순간 = '섞였다' 모양, PAUSE→다시 START 사이 변화 = '다시 돌려야 할 만큼' 변화,
      다시 START→다음 PAUSE 시간 = 다시 돌리는 시간"""
    out = {"stops": [], "drifts": [], "restarts": [], "restir_s": [], "runs": 0, "ref_runs": 0, "samples": [],
           "human_stop": [], "early": {}}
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
            # 지도학습 샘플: 교반 구간마다 끝(작업자가 멈춘 순간) = 섞임(1), 앞쪽 60% = 아직(0)
            seg_start = 0.0
            marks = [(k, float(t)) for k, t, _ in ev[:-1] if t is not None]
            ends = []
            for k, t in marks:
                if k == "paused":
                    ends.append((seg_start, t))
                elif k == "resumed":
                    seg_start = t
            if not purpose and (not marks or marks[-1][0] == "resumed"):
                ends.append((seg_start, end))
            for a0, b0 in ends:
                for t_pos in (b0, b0 - 2.0):
                    x = sample_x(pts, None, t_pos)
                    if x is not None:
                        out["samples"].append((bid, x, 1))
                t = a0 + 12.0
                while t <= a0 + 0.6 * (b0 - a0) and t <= b0 - 12.0:
                    x = sample_x(pts, None, t)
                    if x is not None:
                        out["samples"].append((bid, x, 0))
                    t += 4.0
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
                # 배치당 마지막 정지 한 건만 사용해 반복 PAUSE의 가중을 막는다.
                if nxt_i is None and nxt - t >= EARLY_CHECK:
                    baseline = _mean(pts, t - 2, t)
                    change = early_change(pts, t, baseline)
                    if change is not None:
                        ratio = change / baseline
                        out["early"].setdefault("all", {})[bid] = ratio
                        key = recipe_key(meta)
                        if key:
                            out["early"].setdefault(key, {})[bid] = ratio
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
            if used and not purpose and ends:
                out["human_stop"].append(ends[0][1])          # 사람이 처음 멈춘 시각(START 부터)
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
    # 크게 움직일 때만 다시 돌림(전력 아낌): 합격 한계의 2배 이상
    lim["restart"] = max(lim["drift"] * 2.0, _quantile(restarts, 0.5)) if len(restarts) >= 3 \
        else lim["drift"] * DEFAULTS["restart_factor"]
    rs = data.get("restir_s", [])
    lim["restir_s"] = min(60.0, max(15.0, _quantile(rs, 0.5))) if len(rs) >= 3 else DEFAULTS["restir_s"]
    return lim


def path_for(model_path):
    return Path(model_path).with_suffix(".shape.json")


def train_classifier(samples, progress=None):
    """PyTorch 신경망(4→8→1)으로 '지금 멈춰도 될까(섞임 확률)' 학습. torch 가 없으면 로지스틱 회귀.
    정확도 = 실험 1개를 통째로 빼고 학습 → 그 실험으로 시험(반복)."""
    import mlstop
    ys = [y for _, _, y in samples]
    if sum(ys) < 3 or len(ys) - sum(ys) < 3:
        return None
    torch_mod, why = mlstop.torch_engine()
    engine = "pytorch" if torch_mod is not None else "python"
    def fit_one(rows, cb=None):
        X, Y = [x for _, x, _ in rows], [y for _, _, y in rows]
        if torch_mod is not None:
            return torch_mod.fit(X, Y, epochs=300, progress=cb)
        return mlstop.fit(X, Y, epochs=300, progress=cb)
    report = progress or (lambda **kw: None)
    report(stage="train", engine=engine, samples=len(ys), pos=sum(ys))
    model = fit_one(samples, lambda ep, n, loss: report(stage="train", epoch=ep, epochs=n, loss=loss))
    pt = model.pop("state_dict", None)
    correct = tested = 0
    runs = sorted({b for b, _, _ in samples})
    if len(runs) >= 3:
        for i, r in enumerate(runs):
            report(stage="test", fold=i + 1, folds=len(runs))
            train_rows = [s for s in samples if s[0] != r]
            test_rows = [s for s in samples if s[0] == r]
            if len({y for _, _, y in train_rows}) < 2:
                continue
            m = fit_one(train_rows)
            m.pop("state_dict", None)
            for _, x, y in test_rows:
                correct += int((mlstop.predict(m, x) >= THRESHOLD) == bool(y))
                tested += 1
    return {"model": model, "pt": pt, "engine": model.get("engine", "python"),
            "torch_note": why, "samples": len(ys), "pos": sum(ys),
            "accuracy": None if not tested else round(100.0 * correct / tested, 1)}


def train(db_path, model_path, progress=None):
    report = progress or (lambda **kw: None)
    report(stage="collect")
    data = collect(db_path)
    report(stage="collected", runs=data["runs"], ref_runs=data["ref_runs"], samples=len(data["samples"]),
           pos=sum(y for _, _, y in data["samples"]))
    lim = fit(data)
    lim.pop("restart_factor", None)
    # '아직' 샘플은 실제로 탁도가 변하던 순간만 씀. 오래 꼼꼼히 돌린 실험은 앞 60% 도 이미 잔잔해서
    # 그대로 쓰면 신경망이 '잔잔함 = 섞임' 을 못 배우고 확률이 안 올라감.
    data["samples"] = [r for r in data["samples"] if r[2] == 1 or not rule_mixed_x(r[1], lim)]
    clf = train_classifier(data["samples"], progress)
    # 기존 변화율과 같은 산식, 10초 전용. 표본이 적으면 공통 기준으로 복귀.
    early_limits = {key: max(FLOORS["drift"], _quantile(list(rows.values()), 0.8) * 1.5)
                    for key, rows in data["early"].items() if len(rows) >= 3}
    model = {"early_limits": early_limits, "version": VERSION, "trained_at": datetime.now(timezone.utc).isoformat(),
             "stops": len(data["stops"]), "drifts": len(data["drifts"]), "restarts": len(data["restarts"]),
             "runs": data["runs"], "ref_runs": data["ref_runs"], "limits": lim,
             "human_stop_s": round(_quantile(data["human_stop"], 0.5), 1) if data["human_stop"] else None,
             "learned": len(data["stops"]) >= 3,
             "clf": None if clf is None else clf["model"],
             "clf_info": None if clf is None else {k: clf[k] for k in ("engine", "samples", "pos", "accuracy", "torch_note")}}
    dest = path_for(model_path)
    with tempfile.NamedTemporaryFile(dir=str(dest.parent), mode="w", encoding="utf-8", delete=False) as tmp:
        json.dump(model, tmp, ensure_ascii=False)
    os.replace(tmp.name, dest)
    if clf is not None and clf.get("pt") is not None:
        try:
            import torch
            torch.save({"state_dict": clf["pt"], "features": ["log_slope", "log_spread", "power_var", "has_power"],
                        "mean": clf["model"]["mean"], "std": clf["model"]["std"]}, str(dest.with_suffix(".pt")))
        except Exception:
            pass
    msg = ("학습: 기준 실험 {}회 + RUNNING {}회 · 멈춘 순간 {}개 · 다시 START {}개 → 멈춤(10초 변화 ≤ {:.1f}%, 흔들림 ≤ {:.1f}%) · "
           "멈춘 뒤 변화 > {:.1f}% 면 짧게 다시 돌림(안정되면 바로 멈춤, 최대 5번)").format(
        data["ref_runs"], data["runs"], len(data["stops"]), len(data["restarts"]), lim["slope"] * 100,
        lim["spread"] * 100, lim["drift"] * 100)
    if clf is not None:
        msg += " · {} 학습: 샘플 {}개(섞임 {}) · 처음 보는 실험 정확도 {}".format(
            "PyTorch 신경망" if clf["engine"] == "pytorch" else "로지스틱 회귀(PyTorch 없음)", clf["samples"], clf["pos"],
            "—" if clf["accuracy"] is None else "{}%".format(clf["accuracy"]))
    else:
        msg += " · 신경망: 샘플 부족(섞임·아직 각 3개 이상 필요) → 기준값으로 판단"
    if model["human_stop_s"]:
        msg += " · 사람이 처음 멈춘 시간(중앙값) {:.0f}초".format(model["human_stop_s"])
    if not model["learned"]:
        msg += " (멈춘 순간 3개 미만 → 기본값)"
    report(stage="done", accuracy=None if clf is None else clf["accuracy"], message=msg)
    return {"ok": True, "message": msg, "model": model}


def load(model_path):
    try:
        with path_for(model_path).open(encoding="utf-8") as fh:
            model = json.load(fh)
        if model.get("version") == VERSION and isinstance(model.get("limits"), dict):
            # PR 10 이전에도 버전명이 같았다. 전력과 수신 여부는 음수가
            # 아니므로 두 입력 평균이 0인 모델만 탁도 전용으로 볼 수 있다.
            clf = model.get("clf")
            if clf is not None and clf.get("mean", [])[2:] != [0.0, 0.0]:
                model["clf"] = None
                model["clf_info"] = None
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


def classifier(model_path):
    m = load(model_path)
    return None if not m else m.get("clf")


def prob(clf, f, pvar):
    import mlstop
    return None if clf is None or f is None else mlstop.predict(clf, to_x(f, pvar))


def rule_mixed_x(x, lim):
    slope, spread = math.exp(x[0]) - 1e-4, math.exp(x[1]) - 1e-4
    return slope <= lim["slope"] and spread <= lim["spread"]


def rule_mixed(f, lim):
    return f is not None and f["slope"] <= lim["slope"] and f["spread"] <= lim["spread"]


def mixed(f, lim, clf=None, pvar=None):
    """신경망이 있으면 '섞임 확률 ≥ THRESHOLD', 없으면 배운 기준값(10초 변화·흔들림)."""
    if f is None:
        return False
    if clf is not None:
        return prob(clf, f, pvar) >= THRESHOLD
    return f["slope"] <= lim["slope"] and f["spread"] <= lim["spread"]
