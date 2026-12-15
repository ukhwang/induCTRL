"""MIC 회차별 제어. 실제 RUNNING 기록에서 매번 다시 맞추는 중앙값 회귀.

한 행은 한 배치의 한 회차. 정지 직후 A와 실제 재개 직전 B는 서로
겹치지 않는다. 마지막 PAUSE에는 B도, 재개 정답도 만들지 않는다.
"""
import json
import math
import os
import sqlite3
import statistics
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

VERSION = "pause-pairs-v1"
WINDOW = 2.0
CAP = 0.08
MIN_NOISE = 0.001  # V. 관측한 두 구간의 흔들림으로 더 넓힐 수 있다.
MATERIALS = ("caco3", "caco3_top")


def recipe(payload):
    if payload.get("material") not in MATERIALS or payload.get("purpose"):
        raise ValueError("탄산칼슘 상부 탁도 실험만 지원합니다.")
    w, g = float(payload.get("water_l") or 0), float(payload.get("solute_g") or 0)
    if not (0.05 <= w <= 1 and 0.01 <= g <= 200):
        raise ValueError("물과 가루의 양을 확인해 주세요.")
    return round(w, 3), round(g, 2)


def window(points, start):
    """[start,start+2) 안의 실제 측정만 사용. 같은 시각 중복 및 결측은 보간하지 않는다."""
    rows = [(t, v) for t, v in points if start <= t < start + WINDOW]
    if len(rows) < 2 or any(v is None or not math.isfinite(v) or v <= 0 for _, v in rows):
        return None
    if (rows[0][0] - start > 1.25 or start + WINDOW - rows[-1][0] > 1.25
            or any(not 0 < t - prev <= 1.3 for (prev, _), (t, _) in zip(rows, rows[1:]))):
        return None
    values = [v for _, v in rows]
    return sum(values) / len(values), max(values) - min(values)


def extract(points, marks, end):
    """실제 이벤트 순서 검증. 손상된 창은 해당 순번만 비워 둔다."""
    if len(marks) < 3 or len(marks) % 2 == 0 or not math.isfinite(end):
        return None
    previous = -math.inf
    for i, (kind, t, detail) in enumerate(marks):
        if (kind != ("resumed" if i % 2 else "paused") or not previous < t <= end
                or detail.get("count", i // 2 + 1) != i // 2 + 1
                or (kind == "paused" and detail.get("motor_off") is not True)):
            return None
        previous = t
    runs = []
    for j in range(0, len(marks), 2):
        pause = marks[j][1]
        final = j == len(marks) - 1
        resume = end if final else marks[j + 1][1]
        a = window(points, pause)
        b = None if final else window(points, resume - WINDOW)
        if not a or resume - pause < WINDOW or (not final and (not b or resume - pause < 2 * WINDOW)):
            runs.append(None)
        else:
            runs.append((a, b))
    return runs


def collect(db_path):
    """한 읽기 트랜잭션에서 과거 전체를 다시 집계. 모델 파일을 입력으로 읽지 않는다."""
    groups = defaultdict(list)
    counts = Counter()
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("BEGIN")
        batches = db.execute(
            "SELECT batch_id, material, final_status FROM batches "
            "WHERE finished_at_utc IS NOT NULL AND mode IN ('observe','live') ORDER BY batch_id")
        for bid, material, status in batches:
            counts["scanned"] += 1
            if material not in MATERIALS or status == "STOP_UNCONFIRMED":
                continue
            try:
                events = db.execute(
                    "SELECT event_type, elapsed_s, monotonic_s, detail_json FROM events WHERE batch_id=? "
                    "AND event_type IN ('paused','resumed','stop_unconfirmed','stop_requested','run_summary') "
                    "ORDER BY id", (bid,)).fetchall()
                if not events or events[-1][0] != "run_summary":
                    continue
                meta = json.loads(events[-1][3])
                if (meta.get("control_mode") != "fixed" or meta.get("purpose")
                        or meta.get("stop_reason") != "manual_or_exit"):
                    continue
                counts["manual"] += 1
                key = recipe(meta)
                if any(e[0] not in ("paused", "resumed") for e in events[:-1]):
                    continue
                # 부모가 기록한 PAUSE 직후의 동작 시계 기준으로 통일한다.
                # RESUME의 elapsed_s는 모터를 켜기 전 요청 시각, monotonic_s는 응답 후다.
                anchor = next((m - t for kind, t, m, _ in events if kind == "paused" and m is not None), None)
                axis = "monotonic_s" if anchor is not None else "elapsed_s"
                marks = [(k, float(t) + (anchor or 0), json.loads(raw or "{}"))
                         for k, t, _, raw in events[:-1]]
                if meta.get("pauses", len(marks[::2])) != len(marks[::2]) or \
                        meta.get("resumes", len(marks[1::2])) != len(marks[1::2]):
                    continue
                points = db.execute(
                    "SELECT {0}, CASE WHEN status='OK' THEN value END FROM readings "
                    "WHERE batch_id=? AND channel='turbidity_top' ORDER BY {0}, id".format(axis), (bid,)).fetchall()
                run = extract(points, marks, float(events[-1][1]) + (anchor or 0))
                if run and any(run):
                    groups[key].append(run)
            except (TypeError, ValueError, AttributeError, OverflowError):
                counts["invalid"] += 1
    return groups, counts


def estimator():
    """각 열에 대한 L1 손실 최소점. CPU만 사용하며 NumPy 변환이 필요 없다."""
    try:
        import torch
        def center(values):
            x = torch.tensor(list(values), dtype=torch.float64, device="cpu").sort().values
            return float(((x[(len(x)-1)//2] + x[len(x)//2]) * 0.5).item())
        center([0.0, 1.0])
        return "PyTorch", center
    except (ImportError, OSError, RuntimeError, AttributeError):
        return "Python", statistics.median


def fit(groups, center=statistics.median):
    profiles = []
    for (w, g), all_runs in sorted(groups.items()):
        # 짧은 실험의 1회차도 포함한다. 재개된 구간의 순번은 유지하고 마지막만 따로 정렬한다.
        size = max(len(run) for run in all_runs)
        runs = [run[:-1] + [None] * (size - len(run)) + run[-1:] for run in all_runs]
        stages = []
        for k in range(size):
            rows = [r[k] for r in runs if r[k]]
            if not rows:
                break
            noise = max(MIN_NOISE, center([win[1] for row in rows for win in row if win]))
            def band(values, floor, maximum):
                mid = center(values)
                mad = center([abs(v - mid) for v in values])
                return [mid, min(maximum, max(floor, 2 * mad))]
            def volts(idx):
                values = [r[idx][0] for r in rows]
                return band(values, 2 * noise, CAP * center(values))
            stage = {"index": k + 1, "n": len(rows), "a": volts(0), "noise": noise}
            if k < size - 1:
                stage["b"] = volts(1)
                # 변화율의 중심이 0에 가까울 수 있어 허용폭은 절대 비율로 계산한다.
                stage["delta"] = band([b[0] / a[0] - 1 for a, b in rows],
                                      noise / stage["a"][0], CAP)
                # A/B가 겹쳐도 변화 없는 센서 신호로 재가동하지 않는다.
                stage["movement_v"] = max(MIN_NOISE, center([abs(b[0] - a[0]) for a, b in rows]) / 2)
            # 같은 실험 안의 B → 다음 A 이동률. 배치마다 다른 시작 전압의 영향을 줄인다.
            # 재교반 횟수가 제한되면 마지막 A까지 실제로 관측한 이동률을 쓴다.
            stage["from_b"] = {}
            for prev in range(0 if k == size - 1 else max(0, k - 1), k):
                ratios = [r[k][0][0] / r[prev][1][0] - 1 for r in runs if r[k] and r[prev]]
                if ratios:
                    mid = center(ratios)
                    mad = center([abs(x - mid) for x in ratios])
                    stage["from_b"][str(prev + 1)] = [mid, min(CAP, max(2 * noise / stage["a"][0], mad))]
            stages.append(stage)
        if len(stages) == size and size >= 2:
            profiles.append({"water_l": w, "solute_g": g, "runs": len(runs), "stages": stages,
                             "pairs": sum(s["n"] for s in stages[:-1])})
    return profiles


def path_for(model_path):
    return Path(model_path).with_suffix(".cycles.json")


def train(db_path, model_path):
    groups, counts = collect(db_path)
    backend, center = estimator()
    profiles = fit(groups, center)
    runs = sum(p["runs"] for p in profiles)
    pairs = sum(p["pairs"] for p in profiles)
    model = {"version": VERSION, "engine": backend, "trained_at": datetime.now(timezone.utc).isoformat(),
             "scanned": counts["scanned"], "manual": counts["manual"], "runs": runs,
             "pairs": pairs, "cap": CAP, "profiles": profiles}
    # 빈 결과도 저장해야 삭제된 기록의 옛 기준으로 자동 재시작하지 않는다.
    dest = path_for(model_path)
    with tempfile.NamedTemporaryFile(dir=str(dest.parent), mode="w", encoding="utf-8", delete=False) as tmp:
        try:
            json.dump(model, tmp, ensure_ascii=False, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        except Exception:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp.name, dest)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"ok": bool(profiles), "message": (
        "전체 RUNNING {}회 재검토 · {}회에서 정지·재시작 {}쌍 반영".format(counts["manual"], runs, pairs)
        if profiles else "사용 가능한 배합이 없습니다. PAUSE → START → 마지막 PAUSE → STOP 기록을 확인하세요.")}


def load(model_path):
    try:
        with path_for(model_path).open(encoding="utf-8") as fh:
            model = json.load(fh)
        if model.get("version") == VERSION and isinstance(model["profiles"], list):
            return model
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass
    return None


def limit(settings):
    cap = settings.get("ai_max_restirs")
    return min(5, max(0, int(settings.get("max_restirs", 2) if cap is None else cap)))


def plan(model_path, payload, settings):
    key = recipe(payload)
    model = load(model_path)
    if model is None:
        raise ValueError("AI 탭에서 먼저 회차 학습을 눌러 주세요.")
    for profile in model["profiles"]:
        if (profile["water_l"], profile["solute_g"]) != key:
            continue
        stages = profile["stages"]
        if len(stages) < 2:
            break
        for i, stage in enumerate(stages):
            if stage["index"] != i + 1 or not stage["n"] > 0 or not 0 < stage["noise"] < math.inf:
                raise ValueError("저장된 회차 오류. 다시 학습해 주세요.")
            last = i == len(stages) - 1
            if not last and not MIN_NOISE <= stage["movement_v"] < math.inf:
                raise ValueError("저장된 변화량 오류. 다시 학습해 주세요.")
            for field in (("a",) if last else ("a", "b", "delta")):
                mid, tol = stage[field]
                maximum = CAP if field == "delta" else CAP * mid
                if not math.isfinite(mid) or not 0 < tol <= maximum:
                    raise ValueError("저장된 범위 오류. 다시 학습해 주세요.")
        # 설정된 재교반 상한 안에서 처음부터 순서대로, 끝은 항상 실제 마지막 정지.
        selected = stages[:min(limit(settings), len(stages)-1)] + [stages[-1]]
        for prev, stage in zip(selected, selected[1:]):
            jump = stage["from_b"].get(str(prev["index"]))
            if not jump or not math.isfinite(jump[0]) or not 0 < jump[1] <= CAP:
                raise ValueError("회차 사이의 유효한 탁도 기록이 부족합니다.")
        return dict(profile, engine=model["engine"], trained_at=model["trained_at"], stages=selected)
    raise ValueError("이 배합의 회차 기록이 부족합니다. 같은 물·가루 양으로 RUNNING 후 회차 학습을 눌러 주세요.")


def matches(value, band):
    return abs(value - band[0]) <= band[1]


class Policy:
    """명령만 제안한다. 모터 응답 확인 후에만 다음 상태로 전이한다."""

    def __init__(self, profile, started):
        self.profile = profile
        self.stages = profile["stages"]
        self.i = 0
        self.since = started
        self.off = False
        self.a = self.previous_b = self.recent = self.delta = None
        self.first_hit = None
        self.last_valid = started
        self.message = "첫 정지 범위 확인 중"

    @property
    def stage(self):
        return self.stages[self.i]

    def view(self):
        return {"index": self.stage["index"], "step": self.i + 1, "total": len(self.stages),
                "off": self.off, "message": self.message, "a": self.a, "recent": self.recent,
                "delta": self.delta, "target": self.stage["a"], "restart": self.stage.get("b")}

    def stopped(self, now):
        self.off, self.since, self.first_hit = True, now, None
        self.message = "정지 직후 2초 측정 중"

    def resumed(self, now):
        self.previous_b = self.recent
        self.i += 1
        self.off, self.since, self.first_hit = False, now, None
        self.a = self.recent = self.delta = None
        self.message = "재교반 중"

    def at_target(self, value):
        if not matches(value, self.stage["a"]):
            return False
        if self.previous_b is None:
            return True
        band = self.stage["from_b"][str(self.stages[self.i - 1]["index"])]
        return matches(value / self.previous_b - 1, band)

    def decide(self, points, now, settings):
        age = now - self.since
        if points:
            t, v = points[-1]
            if v is None or not math.isfinite(v) or v <= 0:
                return "sensor_stale"
            self.last_valid = max(self.last_valid, t)
        if now - self.last_valid >= min(float(settings["stale_decision_s"]), 3.0):
            return "sensor_stale"
        if self.off and (not points or now - self.last_valid > 1.5) and age >= 1.5:
            return "sensor_stale"
        if self.i and not self.off and age >= float(settings["ai_restir_max_seconds"]):
            return "cycle_limit"
        if age < WINDOW:
            return None
        if self.off and self.a is None:
            start = window(points, self.since)
            if not start:
                return "sensor_stale"
            self.a = start[0]
            if not self.at_target(self.a):
                return "cycle_unconfirmed"
        if self.off and age < 2 * WINDOW:
            self.message = "정지 후 비교 구간 수집 중"
            return None
        recent = window(points, now - WINDOW)
        if not recent:
            self.first_hit = None
            if self.off:
                return "sensor_stale"
            return None
        self.recent, spread = recent
        s = self.stage
        steady = spread <= 3 * s["noise"]
        if not self.off:
            if self.i and age < float(settings["ai_min_restir_seconds"]):
                return None
            hit = steady and self.at_target(self.recent)
            self.message = "최근 2초와 정지 기준 비교 중"
            action = "pause"
        elif "b" in s:
            self.delta = self.recent / self.a - 1
            movement = s["movement_v"]
            center, tolerance = s["delta"]
            # 소량 배합의 중간 재시작만 보정. 저장된 원본에 매번 한 번만 적용한다.
            if 0 < self.profile.get("solute_g", math.inf) <= 1.0:
                movement = max(MIN_NOISE, movement * 0.90)
                tolerance = min(CAP, tolerance * 1.10)
            hit = (steady and matches(self.recent, s["b"])
                   and abs(self.delta - center) <= tolerance
                   and abs(self.recent - self.a) >= movement)
            self.message = "재시작 직전 탁도와 변화율 확인 중"
            action = "resume"
        else:
            self.delta = self.recent / self.a - 1
            hit = steady and self.at_target(self.recent) and abs(self.recent - self.a) <= 2 * s["noise"]
            self.message = "마지막 정지 범위 유지 확인 중"
            action = "cycle_matched"
        # 같은 두 점을 반복해서 읽은 것만으로는 전환하지 않는다.
        if not hit:
            self.first_hit = None
        elif self.first_hit is None:
            self.first_hit = now
        elif now - self.first_hit >= WINDOW:
            return action
        return None
