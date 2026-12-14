"""실험 결과: 배치 목록, CSV, FIXED vs RULE 비교, 설정 바꾸기 (표준 라이브러리만).

local_server.py 가 /results, /api/results, /api/csv, /api/settings 로 씁니다.
에너지는 전력 센서가 없어서 '모터 정격 W × 켜진 시간' 으로 추정합니다.
"""
from __future__ import annotations

import csv
import html
import io
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CSV_CHANNELS = ("turbidity_top", "conductivity", "temp_c", "power_w", "motor_on")
PURPOSE_TEXT = {"clear": "맹물", "reference": "기준 실험"}
MODE_TEXT = {"fixed": "RUNNING(작업자 판단)", "timed": "고정 시간(비교용)", "rule": "RULE(자동 정지)", "ai": "AI(지도학습)"}
MATERIAL_TEXT = {"saltwater": "소금물", "caco3": "탄산칼슘", "caco3_top": "탄산칼슘(상부 탁도)",
                 "caco3_bottom": "탄산칼슘(하부 탁도)"}
REASON_TEXT = {
    "shape_mixed": "AI: 섞인 모양 → 멈추고 30초 확인",
    "cycle_matched": "마지막 회차 탁도 일치 → 30초 확인",
    "cycle_unconfirmed": "정지 후 탁도 범위 이탈",
    "cycle_limit": "회차 제한 도달 (목표 미확인)",
    "cycle_interrupted": "회차 중단 (목표 미확인)",
    "cycle_motor_error": "모터 제어 응답 오류",
    "cycle_pause": "회차 정지",
    "dispersion_model_required": "분산도 보정 설정으로 재학습 필요",
    "dispersion_unconfirmed": "재교반 분산도 미확인",
    "mix_complete": "다 섞여서 자동 정지",
    "fixed_time": "정해진 시간 끝",
    "max_run_time": "최대 시간 안전 정지",
    "sensor_stale": "센서 끊김 안전 정지",
    "manual_or_exit": "정지 버튼 (작업자)",
    "no_material": "섞을 재료 없음(맑은 물)",
    "restir_limit": "다시 교반 횟수 다 씀",
    "reference_settled": "가라앉음 → 자동 STOP(기준)",
    "reference_settle_timeout": "가라앉기 시간 초과 → STOP",
    "clear_done": "맹물 30초 끝",
}

# 화면에서 바꿀 수 있는 값: (키, 설정 경로, 이름, 최소, 최대)
SETTINGS_FIELDS = (
    ("conductivity_max_range", ("decision", "saltwater", "conductivity_max_range"), "소금물: 편차 허용폭 (V, 최대−최소)", 0.001, 5.0),
    ("turbidity_top_min", ("decision", "caco3_top", "turbidity_top_min"), "RULE 목표: 상부 탁도 최소 (V, 비우면 안 씀)", -12.0, 12.0),
    ("turbidity_top_max", ("decision", "caco3_top", "turbidity_top_max"), "RULE 목표: 상부 탁도 최대 (V, 비우면 안 씀)", -12.0, 12.0),
    ("turbidity_max_range", ("decision", "caco3_top", "turbidity_max_range"), "탄산칼슘: 편차 허용폭 (V, 최대−최소)", 0.001, 5.0),
    ("window_seconds", ("decision", "window_seconds"), "편차를 보는 시간 (초)", 2.0, 120.0),
    ("hold_seconds", ("decision", "hold_seconds"), "조건 유지 시간 (초)", 0.0, 60.0),
    ("min_stir_seconds", ("decision", "min_stir_seconds"), "최소 교반 시간 (초)", 0.0, 600.0),
    ("max_run_seconds", ("control", "max_run_seconds"), "최대 교반 시간 (안전, 초)", 10.0, 7200.0),
    ("motor_rated_w", ("control", "motor_rated_w"), "모터 정격 전력 (W)", 0.1, 2000.0),
    ("recheck_seconds", ("control", "recheck_seconds"), "멈춘 뒤 확인 시간 (초)", 0.0, 120.0),
    ("recheck_delta", ("control", "recheck_delta"), "다시 교반 기준: 멈춘 뒤 바뀐 양 (V)", 0.01, 10.0),
    ("restir_seconds", ("control", "restir_seconds"), "다시 교반 시간 (초)", 3.0, 600.0),
    ("max_restirs", ("control", "max_restirs"), "다시 교반 최대 횟수 (0=끔)", 0.0, 5.0),
    ("no_material_range", ("control", "no_material_range"), "맑은 물 판단: 교반 내내 탁도 변화가 이보다 작으면 (V)", 0.0, 5.0),
    ("clear_water_v", ("control", "clear_water_v"), "맑은 물 탁도 값 (V, 비우면 안 씀)", 0.0, 12.0),
    ("supply_voltage", ("power", "supply_voltage"), "모터 전원 전압 (V, 전력 = 전압 × 측정 전류) ※ start.sh 다시 켜야 적용", 1.0, 60.0),
    # 센서 퓨전 (SENSOR_FUSION_SPEC 6.1)
    ("power_stable_range", ("control", "power_stable_range"), "퓨전: 전력 변동 허용 (비율, 0.15=15%)", 0.01, 2.0),
    ("power_score_min", ("control", "power_score_min"), "퓨전: 전력 안정도 최소 (0~1)", 0.0, 1.0),
    ("turb_score_min", ("control", "turb_score_min"), "퓨전: 탁도 안정도 최소 (0~1)", 0.0, 1.0),
    ("composite_min", ("control", "composite_min"), "퓨전: 안정 지수 최소 (0~1)", 0.0, 1.0),
    ("turb_min_baseline_v", ("control", "turb_min_baseline_v"), "퓨전: 초기 탁도 흔들림 최소 (V)", 0.0, 5.0),
    ("turb_rel_ratio", ("control", "turb_rel_ratio"), "퓨전: 상대 허용폭 비율 (비우면 안 씀)", 0.01, 1.0),
    ("saturation_v", ("control", "saturation_v"), "퓨전: 탁도 포화 전압 (V, 비우면 안 씀, 예 0.2)", 0.0, 12.0),
    ("no_material_min_v", ("control", "no_material_min_v"), "퓨전: 맑은 물 판단 하한 (V, 비우면 안 씀)", 0.0, 12.0),
    ("temp_min_stir_per_c", ("control", "temp_min_stir_per_c"), "퓨전: 25°C 아래 1°C당 추가 교반 (초)", 0.0, 20.0),
    ("temp_min_stir_max_extra_s", ("control", "temp_min_stir_max_extra_s"), "퓨전: 온도 추가 교반 최대 (초)", 0.0, 300.0),
    ("fusion_max_hold_seconds", ("control", "fusion_max_hold_seconds"), "퓨전: 판정 뒤 최대 보류 (안전판, 초)", 5.0, 600.0),
    # 기준값 판정 (기준값이 저장된 물·가루 양일 때 RULE 이 씀)
    ("ref_reach_pct", ("control", "ref_reach_pct"), "기준값: 도달 허용 (±%)", 0.5, 50.0),
    ("ref_steady_s", ("control", "ref_steady_s"), "기준값: 안정을 보는 시간 (초)", 5.0, 120.0),
    ("ref_hold_s", ("control", "ref_hold_s"), "기준값: 조건 유지 시간 (초)", 0.0, 120.0),
    ("ref_check_s", ("control", "ref_check_s"), "기준값: 정지 후 확인 시간 (초)", 5.0, 120.0),
    ("ref_drift_factor", ("control", "ref_drift_factor"), "기준값: 기준 실험보다 몇 배 빨리 변하면 다시 교반", 1.0, 10.0),
    ("timed_seconds", ("control", "timed_seconds"), "고정 시간 모드: 돌리는 시간 (초)", 10.0, 1200.0),
    ("ref_auto_stir_s", ("control", "ref_auto_stir_s"), "기준 자동: 교반 시간 (초, 확실히 다 섞이게 길게)", 30.0, 1200.0),
    ("settle_minutes", ("control", "settle_minutes"), "대기 시간 (분, 실험 뒤 가라앉히기 · 0 = 끔)", 0.0, 120.0),
    ("ml_threshold", ("control", "ml_threshold"), "AI 멈춤: 합격 확률 기준 (0~1, 비교 실험 전에 정하기)", 0.5, 0.99),
    ("ml_consecutive", ("control", "ml_consecutive"), "AI 멈춤: 몇 초 연속", 1.0, 30.0),
)

# 비우면 '안 씀'(null)으로 저장되는 칸
NULLABLE = {"turbidity_top_min", "turbidity_top_max", "clear_water_v", "turb_rel_ratio", "saturation_v",
            "no_material_min_v"}


def wh_per_100g(energy_wh: Any, solute_g: Any) -> Optional[float]:
    """에너지 효율: 가루 100 g 당 사용 전력량(Wh). 양을 모르거나 0 g(맑은 물)이면 None."""
    try:
        wh, grams = float(energy_wh), float(solute_g)
    except (TypeError, ValueError):
        return None
    if grams <= 0 or wh != wh or grams != grams:
        return None
    return round(wh * 100.0 / grams, 4)


# --------------------------------------------------------------------------- #
# 읽기
# --------------------------------------------------------------------------- #
def _connect(db_path: str) -> Optional[sqlite3.Connection]:
    if not os.path.exists(db_path):
        return None
    con = sqlite3.connect("file:{}?mode=ro".format(Path(db_path).as_posix()), uri=True, timeout=1.5)
    con.row_factory = sqlite3.Row
    return con


NOISE_WINDOW_S = 10.0
NOISE_SKIP_S = 6.0          # 켠 직후(모터 자리 잡기)는 뺌
NOISE_FACTOR = 3.0          # 허용폭 = 맹물 흔들림 × 3
NOISE_MIN_ALLOW_V = 0.01
NOISE_MAX_ALLOW_V = 0.5     # 맹물인데 이보다 크면 센서·빛·기포 문제로 보고 버튼을 안 줌


def turbidity_noise(points: List[Tuple[float, float]], end_s: Optional[float] = None) -> Optional[float]:
    """맹물 교반 중 10초 창 탁도 흔들림(최대−최소)의 중앙값. 창이 2개 미만이면 None."""
    end = float(end_s) if end_s else (points[-1][0] if points else 0.0)
    ranges = []
    t = NOISE_SKIP_S
    while t + NOISE_WINDOW_S <= end + 1e-9:
        win = [v for (x, v) in points if t < x <= t + NOISE_WINDOW_S]
        if len(win) >= 5:
            ranges.append(max(win) - min(win))
        t += NOISE_WINDOW_S / 2
    if len(ranges) < 2:
        return None
    ranges.sort()
    return round(ranges[len(ranges) // 2], 4)


def allow_from_noise(noise_v: Optional[float]) -> Optional[float]:
    return None if noise_v is None else round(max(NOISE_MIN_ALLOW_V, NOISE_FACTOR * noise_v), 3)


def list_runs(db_path: str, limit: int = 200) -> List[Dict[str, Any]]:
    """끝난 배치 + 요약(run_summary). 최신이 먼저."""
    con = _connect(db_path)
    if con is None:
        return []
    try:
        rows = con.execute("SELECT batch_id, material, created_at_utc, finished_at_utc, final_status FROM batches "
                           "ORDER BY created_at_utc DESC, batch_id DESC LIMIT ?", (limit,)).fetchall()
        try:
            labels = {r[0]: r[1] for r in con.execute("SELECT batch_id, label FROM ui_labels")}
        except sqlite3.Error:
            labels = {}
        avg_turb = {r[0]: r[1] for r in con.execute(
            "SELECT batch_id, AVG(value) FROM readings WHERE channel = 'turbidity_top' AND status = 'OK' "
            "GROUP BY batch_id")}
        summaries = {}  # type: Dict[str, Dict[str, Any]]
        for e in con.execute("SELECT batch_id, detail_json FROM events WHERE event_type = 'run_summary' ORDER BY id"):
            try:
                summaries[e["batch_id"]] = json.loads(e["detail_json"] or "{}")
            except ValueError:
                continue
        noise = {}  # type: Dict[str, Optional[float]]
        for r in rows:                                # 맹물(가루 0 g) 실험만: 교반 중 탁도 흔들림
            s0 = summaries.get(r["batch_id"]) or {}
            if s0.get("solute_g") == 0:
                pts = [(float(x[0] or 0), float(x[1])) for x in con.execute(
                    "SELECT elapsed_s, value FROM readings WHERE batch_id = ? AND channel = 'turbidity_top' "
                    "AND status = 'OK' AND value IS NOT NULL ORDER BY elapsed_s", (r["batch_id"],))]
                on_s = s0.get("ended_at_s") or s0.get("on_s")
                noise[r["batch_id"]] = turbidity_noise(pts, on_s)
    except sqlite3.Error:
        return []
    finally:
        con.close()
    runs = []
    for r in rows:
        s = summaries.get(r["batch_id"], {})
        if s.get("control_mode") == "settle":
            continue                                   # 가라앉히기 기록은 목록에서 뺌
        runs.append({
            "id": r["batch_id"],
            "material": s.get("material") or r["material"],
            "control_mode": s.get("control_mode"),
            "purpose": s.get("purpose"),
            "label": labels.get(r["batch_id"]) or s.get("label") or "",
            "energy_note": s.get("energy_note"),
            "created_at": r["created_at_utc"],
            "finished": r["finished_at_utc"] is not None,
            "final_status": r["final_status"],
            "on_s": s.get("on_s"),
            "decided_at_s": s.get("decided_at_s"),
            "energy_wh": s.get("energy_wh"),
            "stop_reason": s.get("stop_reason"),
            "restirs": s.get("restirs"),
            "stops": s.get("stops"),
            "quality": s.get("quality"),
            "resumes": s.get("resumes"),
            "ai": s.get("ai") if isinstance(s.get("ai"), dict) else None,
            "energy_j": s.get("energy_j"),
            "power_avg_w": s.get("power_avg_w"),
            "power_max_w": s.get("power_max_w"),
            "energy_measured": s.get("energy_measured"),
            "stop_turbidity_v": s.get("stop_turbidity_v"),
            "water_l": s.get("water_l"),
            "solute_g": s.get("solute_g"),
            "wh_per_100g": wh_per_100g(s.get("energy_wh"), s.get("solute_g")),
            "fusion": s.get("fusion") if isinstance(s.get("fusion"), dict) else {},
            "noise_v": noise.get(r["batch_id"]),
            "avg_turbidity_v": None if avg_turb.get(r["batch_id"]) is None else round(avg_turb[r["batch_id"]], 4),
            "has_summary": bool(s),
        })
    _auto_names(runs)
    return runs


SHORT_MODE = {"fixed": "RUNNING", "timed": "고정", "rule": "RULE", "ai": "AI"}


def _num_text(v: Any) -> str:
    try:
        return "{:g}".format(float(v))
    except (TypeError, ValueError):
        return "—"


def _auto_names(runs: List[Dict[str, Any]]) -> None:
    """이름이 없으면 쌓인 순서대로 '{모드} {물}L {가루}g_{n}' (예: 맹물 1L 0g_1, 기준 1L 0.5g_2)."""
    counts = {}  # type: Dict[Tuple[str, str, str], int]
    for r in reversed(runs):                     # 오래된 것부터 번호
        mode = PURPOSE_TEXT.get(r.get("purpose") or "", "").replace(" 실험", "") or \
            SHORT_MODE.get(r.get("control_mode") or "", "")
        if not mode or not r.get("has_summary"):
            continue
        if r.get("water_l") is None and r.get("solute_g") is None:      # AI: 양 모름
            key = (mode, "양 모름", "")
            counts[key] = counts.get(key, 0) + 1
            r["auto_name"] = "{} 양 모름_{}".format(mode, counts[key])
        else:
            key = (mode, _num_text(r.get("water_l")), _num_text(r.get("solute_g")))
            counts[key] = counts.get(key, 0) + 1
            r["auto_name"] = "{} {}L {}g_{}".format(key[0], key[1], key[2], counts[key])
        if not r.get("label"):
            r["label"] = r["auto_name"]


def running_hint(runs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """가장 최근 RUNNING(작업자 판단) 실험에서 작업자가 멈춘 순간의 탁도 → RULE 목표 힌트."""
    for r in runs:
        if r["control_mode"] == "fixed" and r.get("stop_turbidity_v") is not None:
            return {"id": r["id"], "label": r["label"], "created_at": r["created_at"], "on_s": r["on_s"],
                    "stop_turbidity_v": r["stop_turbidity_v"]}
    return None


def _amount(r: Optional[Dict[str, Any]]) -> Optional[Tuple[float, float]]:
    if not r or r.get("water_l") is None or r.get("solute_g") is None:
        return None
    try:
        return round(float(r["water_l"]), 3), round(float(r["solute_g"]), 2)   # 가루 0.01 g 단위
    except (TypeError, ValueError):
        return None


def reference_run_ids(settings: Optional[Dict[str, Any]]) -> set:
    """기준값을 만드는 데 쓴 실험 id (비교에서 뺌)."""
    out = set()
    for ref in (settings or {}).get("references") or []:
        if isinstance(ref, dict):
            out.update(str(i) for i in ref.get("runs") or [])
    return out


def _fair(mine: List[Dict[str, Any]], want: Any) -> Optional[Dict[str, Any]]:
    """공평 비교: 같은 양에서 모드마다 '전체 전력량(실패·다시 교반 포함) ÷ 합격 횟수'. 기준 = 고정 시간(TIMED)."""
    timed = [r for r in mine if r["control_mode"] == "timed"]
    amount = _amount(timed[0]) if timed else want
    if amount is None:
        return None
    modes = {}
    for m in ("timed", "rule", "ai"):
        rs = [r for r in mine if r["control_mode"] == m and _amount(r) == amount and r.get("quality") in ("ok", "fail")]
        passes = sum(1 for r in rs if r["quality"] == "ok")
        total = sum(float(r.get("energy_wh") or 0.0) for r in rs)
        modes[m] = {"runs": len(rs), "passes": passes, "total_wh": round(total, 4),
                    "wh_per_pass": round(total / passes, 4) if passes else None}
    if not any(v["runs"] for v in modes.values()):
        return None
    base = modes["timed"]["wh_per_pass"]
    saved = {}
    for m in ("rule", "ai"):
        v = modes[m]["wh_per_pass"]
        saved[m] = round(100.0 * (base - v) / base, 1) if base and v is not None else None
    return {"water_l": amount[0], "solute_g": amount[1], "modes": modes, "saved_pct": saved}


def compare(runs: List[Dict[str, Any]], exclude: Any = ()) -> List[Dict[str, Any]]:
    """재료마다 RUNNING(작업자 판단) · RULE · AI 1개씩. RUNNING 을 기준으로 시간·에너지 차이(%).

    RULE/AI 는 기준(RUNNING)과 물·가루 양이 같은 실험 중 최신을 먼저 고르고,
    없으면 최신 1건을 고르되 amount_mismatch 로 '참고용 비교'임을 표시합니다.
    """
    out = []
    for material in ("saltwater", "caco3_top", "caco3", "caco3_bottom"):
        mine = [r for r in runs if r["material"] == material and r["has_summary"] and r["on_s"]
                and r.get("stop_reason") != "no_material" and r.get("solute_g") != 0   # 맑은 물 실험은 비교에서 뺌
                and r["id"] not in exclude and not r.get("purpose")]                  # 기준값·맹물 실험도 뺌
        if not mine:
            continue
        base = next((r for r in mine if r["control_mode"] == "fixed"), None)
        want = _amount(base)
        pick = {"fixed": base}  # type: Dict[str, Optional[Dict[str, Any]]]
        match = {}  # type: Dict[str, Optional[bool]]
        for m in ("rule", "ai"):
            same = [r for r in mine if r["control_mode"] == m]
            good = [r for r in same if r.get("quality") != "fail"]     # 다 섞임이 확인된 실험 먼저
            chosen = next((r for r in good if want is not None and _amount(r) == want), None)
            if chosen is None:
                chosen = next((r for r in same if want is not None and _amount(r) == want), None)
            if chosen is None:
                chosen = same[0] if same else None
            pick[m] = chosen
            if chosen is None or base is None:
                match[m] = None
            elif want is None or _amount(chosen) is None:
                match[m] = None                      # 양 미입력 → 같은지 모름
            else:
                match[m] = _amount(chosen) == want
        item = {"material": material, "fixed": base, "rule": pick["rule"], "ai": pick["ai"],
                "smart": pick["rule"] or pick["ai"], "time_saved_pct": None, "energy_saved_pct": None, "vs": {},
                "amount": {"water_l": None if base is None else base.get("water_l"),
                           "solute_g": None if base is None else base.get("solute_g")},
                "amount_match": match,
                "amount_mismatch": any(v is False for v in match.values()),
                "amount_unknown": any(v is None and pick[m] is not None and base is not None
                                      for m, v in match.items()),
                "wh_per_100g": {m: (pick[m] or {}).get("wh_per_100g") for m in ("fixed", "rule", "ai")},
                "pass": {}}
        item["fair"] = _fair(mine, want)
        for m in ("fixed", "timed", "rule", "ai"):  # 실패도 빼지 않고 'N회 중 M회 합격'
            same = [r for r in mine if r["control_mode"] == m and r.get("quality") in ("ok", "fail")
                    and (want is None or _amount(r) == want)]
            item["pass"][m] = {"ok": sum(1 for r in same if r["quality"] == "ok"), "total": len(same)}
        for m in ("rule", "ai"):
            r = pick[m]
            if base and r and (r.get("ai") or {}).get("policy") == "cycle_ai" and r.get("quality") is None:
                item["vs"][m] = {"time_saved_pct": None, "energy_saved_pct": None, "quality_unknown": True}
            elif base and r and r.get("quality") == "fail":
                item["vs"][m] = {"time_saved_pct": None, "energy_saved_pct": None, "quality_fail": True}
            elif base and r:
                t = round(100.0 * (base["on_s"] - r["on_s"]) / base["on_s"], 1)
                en = None
                if base.get("energy_wh"):
                    en = round(100.0 * (base["energy_wh"] - (r.get("energy_wh") or 0)) / base["energy_wh"], 1)
                item["vs"][m] = {"time_saved_pct": t, "energy_saved_pct": en}
        ok_vs = {m: v for m, v in item["vs"].items() if not v.get("quality_fail") and not v.get("quality_unknown")}
        first = ok_vs.get("rule") or ok_vs.get("ai")
        if first:
            item["time_saved_pct"], item["energy_saved_pct"] = first["time_saved_pct"], first["energy_saved_pct"]
        out.append(item)
    return out


CSV_HEADERS = {"turbidity_top": "상부 탁도 (V)", "conductivity": "전도도 (V)", "temp_c": "온도 (°C)",
               "power_w": "모터 전력 (W = 전원 전압×측정 전류)", "motor_on": "모터 (1=켜짐 0=꺼짐)"}
STATE_TEXT = {"WAITING_START": "시작 대기", "BLOCKED": "판정 불가(설정 확인)", "MIN_STIR": "최소 교반 시간 중",
              "NOT_MET": "아직 덜 섞임", "HOLDING": "거의 다 섞임(유지 확인)", "CANDIDATE": "다 섞임 판정",
              "MET_AFTER_CANDIDATE": "다 섞임 유지"}
EVENT_TEXT = {"batch_started": "교반 시작", "candidate": "다 섞임 판정", "stop_requested": "모터 끔",
              "stop_confirmed": "모터 꺼짐 확인", "stop_unconfirmed": "모터 꺼짐 확인 안 됨!",
              "recheck_started": "멈추고 확인 시작", "restir_started": "다시 교반",
              "shape_started": "AI(모양) 시작", "shape_checked": "멈춘 뒤 30초 확인", "shape_finished": "AI(모양) 끝",
              "cycle_started": "회차 제어 시작", "cycle_finished": "회차 제어 종료",
              "cycle_checked": "정지 후 30초 합격 확인",
              "recheck_ok": "확인 끝: 다 섞임 유지", "no_material": "섞을 재료 없음(맑은 물)",
              "run_finished": "기록 끝", "fusion_hold": "퓨전 보류", "fusion_ready": "퓨전 조건 충족",
              "fusion_timeout": "퓨전 우회 정지", "turbidity_saturated": "탁도 포화(전력으로 확인)",
              "paused": "일시정지", "resumed": "다시 시작",
              "sensor_stale_warn": "데이터 끊김 시작(ADAM 응답 없음)", "sensor_back": "데이터 다시 들어옴",
              "ml_stop": "AI 판단: 멈춰도 합격 예상", "restir_limit": "재교반 최대 도달", "ml_missing": "AI 못 씀(RULE 방식)"}


def _kst(text: Any) -> str:
    from datetime import datetime, timedelta, timezone
    if not text:
        return ""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return str(text)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")


def batch_csv(db_path: str, batch_id: str) -> Optional[str]:
    """배치 하나를 '한 줄 = 1초 측정' 표로. 머리줄은 한글+단위, 엑셀에서 한글이 안 깨지게 BOM."""
    con = _connect(db_path)
    if con is None:
        return None
    try:
        if con.execute("SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)).fetchone() is None:
            return None
        marks = ",".join("?" for _ in CSV_CHANNELS)
        rows = con.execute("SELECT seq, elapsed_s, collected_at_utc, channel, value, status FROM readings "
                           "WHERE batch_id = ? AND channel IN ({}) ORDER BY seq, id".format(marks),
                           (batch_id,) + CSV_CHANNELS).fetchall()
        states = {r["seq"]: r["state"] for r in con.execute(
            "SELECT seq, state FROM decision_log WHERE batch_id = ? ORDER BY id", (batch_id,))}
        events = con.execute("SELECT event_type, elapsed_s FROM events WHERE batch_id = ? ORDER BY id",
                             (batch_id,)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    table = {}  # type: Dict[int, Dict[str, Any]]
    for r in rows:
        line = table.setdefault(r["seq"], {"elapsed_s": r["elapsed_s"], "time": r["collected_at_utc"]})
        if r["channel"] in ("turbidity_top", "conductivity") or line.get("elapsed_s") is None:
            line["elapsed_s"], line["time"] = r["elapsed_s"], r["collected_at_utc"]   # ADAM 측정 시각 기준
        if r["status"] == "OK" and r["value"] is not None:
            line[r["channel"]] = r["value"]
    seqs = sorted(table)
    times = [(table[q]["elapsed_s"] or 0.0) for q in seqs]
    notes = {}  # type: Dict[int, List[str]]
    for e in events:
        text = EVENT_TEXT.get(e["event_type"])
        if not text or not seqs or e["elapsed_s"] is None:
            continue
        idx = min(range(len(seqs)), key=lambda i: abs(times[i] - float(e["elapsed_s"])))
        notes.setdefault(seqs[idx], []).append(text)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["경과 시간 (초)", "시각 (한국)"] + [CSV_HEADERS[c] for c in CSV_CHANNELS] + ["판정 상태", "일어난 일"])
    for q in seqs:
        line = table[q]
        values = []
        for c in CSV_CHANNELS:
            v = line.get(c)
            values.append("" if v is None else (int(v) if c == "motor_on" else round(float(v), 4)))
        w.writerow([round(line["elapsed_s"] or 0, 1), _kst(line["time"])] + values +
                   [STATE_TEXT.get(states.get(q) or "", states.get(q) or ""), " / ".join(notes.get(q, []))])
    return "\ufeff" + buf.getvalue()


def summary_csv(db_path: str) -> str:
    """모든 실험 한 줄씩 (실험 기록 표와 같은 내용)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["시작 (한국)", "이름", "재료", "물 (L)", "용질 (g)", "모드", "평균 상부 탁도 (V)", "멈춘 순간 탁도 (V)", "켜진 시간 (초)", "다 섞임 판정 (초)", "다시 교반 (회)",
                "총 사용 전력량 (Wh)", "전력 총합 (J = W×초)", "평균 전력 (W)", "최대 전력 (W)", "에너지 방식", "멈춘 이유", "상태", "기록 ID",
                "에너지 효율 (Wh/100g)", "수온 (°C · 판정용)", "최소 교반 (초 · 온도 보정)", "전력 변동률", "안정 지수(CI)"])
    blank = lambda v: "" if v is None else v   # noqa: E731
    for r in list_runs(db_path):
        fu = r.get("fusion") or {}
        w.writerow([_kst(r["created_at"]), r["label"], MATERIAL_TEXT.get(r["material"], r["material"] or ""),
                    "" if r.get("water_l") is None else r["water_l"], "" if r.get("solute_g") is None else r["solute_g"],
                    MODE_TEXT.get(r["control_mode"] or "", ""),
                    "" if r.get("avg_turbidity_v") is None else r["avg_turbidity_v"],
                    "" if r.get("stop_turbidity_v") is None else r["stop_turbidity_v"], "" if r["on_s"] is None else r["on_s"],
                    "" if r["decided_at_s"] is None else r["decided_at_s"],
                    "" if r.get("restirs") is None else r["restirs"],
                    "" if r["energy_wh"] is None else r["energy_wh"],
                    "" if r.get("energy_j") is None else r["energy_j"],
                    "" if r.get("power_avg_w") is None else r["power_avg_w"],
                    "" if r.get("power_max_w") is None else r["power_max_w"], r.get("energy_note") or "",
                    REASON_TEXT.get(r["stop_reason"] or "", r["stop_reason"] or ""), r["final_status"] or "", r["id"],
                    blank(r.get("wh_per_100g")), blank(fu.get("temp_c")), blank(fu.get("effective_min_stir_s")),
                    blank(fu.get("power_var")), blank(fu.get("ci"))])
    return "\ufeff" + buf.getvalue()


# --------------------------------------------------------------------------- #
# 이름 바꾸기 · 지우기
# --------------------------------------------------------------------------- #
def _write_connect(db_path: str) -> Optional[sqlite3.Connection]:
    if not os.path.exists(db_path):
        return None
    con = sqlite3.connect(db_path, timeout=3)
    con.execute("PRAGMA busy_timeout=3000")
    con.execute("CREATE TABLE IF NOT EXISTS ui_labels (batch_id TEXT PRIMARY KEY, label TEXT NOT NULL)")
    return con


def rename_batch(db_path: str, batch_id: str, label: str) -> Tuple[bool, str]:
    label = " ".join(str(label or "").split())[:40]
    con = _write_connect(db_path)
    if con is None:
        return False, "기록 파일이 없습니다."
    try:
        with con:
            if con.execute("SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)).fetchone() is None:
                return False, "그 기록을 찾지 못했습니다."
            if label:
                con.execute("INSERT INTO ui_labels (batch_id, label) VALUES (?, ?) "
                            "ON CONFLICT(batch_id) DO UPDATE SET label = excluded.label", (batch_id, label))
            else:
                con.execute("DELETE FROM ui_labels WHERE batch_id = ?", (batch_id,))
        return True, "이름을 바꿨습니다: {}".format(label or "(이름 없음)")
    except sqlite3.Error as error:
        return False, "이름 바꾸기 실패: {}".format(error)
    finally:
        con.close()


def delete_batch(db_path: str, batch_id: str) -> Tuple[bool, str]:
    con = _write_connect(db_path)
    if con is None:
        return False, "기록 파일이 없습니다."
    try:
        row = con.execute("SELECT final_status, finished_at_utc FROM batches WHERE batch_id = ?",
                          (batch_id,)).fetchone()
        if row is None:
            return False, "그 기록을 찾지 못했습니다."
        if row[0] == "RUNNING" and row[1] is None:
            return False, "지금 교반 중인 기록은 지울 수 없습니다. 끝난 뒤에 지우세요."
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        with con:
            for name in tables:
                cols = [c[1] for c in con.execute('PRAGMA table_info("{}")'.format(name.replace('"', '')))]
                if "batch_id" in cols and name != "batches":
                    con.execute('DELETE FROM "{}" WHERE batch_id = ?'.format(name.replace('"', '')), (batch_id,))
            con.execute("DELETE FROM batches WHERE batch_id = ?", (batch_id,))
        return True, "기록을 지웠습니다."
    except sqlite3.Error as error:
        return False, "지우기 실패: {}".format(error)
    finally:
        con.close()


def delete_many(db_path: str, ids: List[str]) -> Tuple[bool, str]:
    """선택한 기록들 지우기. 교반 중인 기록은 건너뜀."""
    ids = [str(i)[:250] for i in ids if i][:1000]
    if not ids:
        return False, "선택한 기록이 없습니다."
    gone = sum(1 for bid in dict.fromkeys(ids) if delete_batch(db_path, bid)[0])
    skipped = len(set(ids)) - gone
    return gone > 0, "기록 {}개를 지웠습니다.{}".format(gone, "" if not skipped else " ({}개는 못 지움: 교반 중이거나 없음)".format(skipped))


# --------------------------------------------------------------------------- #
# 기준값: '눈으로 봐도 다 섞일 때까지' 돌린 실험들 → 위쪽 탁도 기준값 (물·가루 양마다)
# 실험 방법: RUNNING 으로 충분히 돌리고 PAUSE → 30초 기다린 뒤 STOP (멈춘 뒤 변화도 같이 잼)
# --------------------------------------------------------------------------- #
REF_TAIL_S = 20.0           # 멈추기 직전 이 시간 평균 = 그 실험의 기준값
REF_POST_S = 30.0           # 멈춘 뒤 이 시간 동안 변한 양


def _run_reference(con: sqlite3.Connection, bid: str, summary: Dict[str, Any]) -> Optional[Dict[str, float]]:
    pts = [(float(x[0] or 0), float(x[1])) for x in con.execute(
        "SELECT elapsed_s, value FROM readings WHERE batch_id = ? AND channel = 'turbidity_top' AND status = 'OK' "
        "AND value IS NOT NULL ORDER BY elapsed_s", (bid,))]
    if not pts:
        return None
    end = summary.get("ended_at_s")
    end = float(end) if isinstance(end, (int, float)) and end > 0 else pts[-1][0]
    tail = [v for t, v in pts if end - REF_TAIL_S < t <= end]
    if len(tail) < 5:
        return None
    at_stop = [v for t, v in pts if end - 3.0 < t <= end] or tail[-3:]
    ref_stop = sum(at_stop) / len(at_stop)
    post = [v for t, v in pts if end < t <= end + REF_POST_S]
    ranges = []                                   # 다 섞였을 때 10초 흔들림(2초씩 밀며) → 중앙값
    t0 = end - REF_TAIL_S
    while t0 + 10.0 <= end + 1e-9:
        win = [v for t, v in pts if t0 < t <= t0 + 10.0]
        if len(win) >= 5:
            ranges.append(max(win) - min(win))
        t0 += 2.0
    ranges.sort()
    return {"turb_v": sum(tail) / len(tail),
            "noise_v": ranges[len(ranges) // 2] if ranges else None,
            "drift_v": max(abs(v - ref_stop) for v in post) if len(post) >= 5 else None,
            "post_s": (max(t for t, _ in pts) - end) if post else 0.0}


def reference_from_runs(db_path: str, ids: List[str]) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """선택한 실험들(같은 물·가루 양)의 기준값. 3회 이상을 권장."""
    ids = list(dict.fromkeys(str(i)[:250] for i in ids if i))
    if not ids:
        return False, "기준값으로 쓸 실험을 골라 주세요.", None
    con = _connect(db_path)
    if con is None:
        return False, "기록 파일이 없습니다.", None
    try:
        found = []
        amounts = set()
        for bid in ids:
            row = con.execute("SELECT detail_json FROM events WHERE batch_id = ? AND event_type = 'run_summary' "
                              "ORDER BY id DESC LIMIT 1", (bid,)).fetchone()
            try:
                s = json.loads(row[0] or "{}") if row else {}
            except ValueError:
                s = {}
            amt = _amount(s)
            if amt is None or not amt[1]:
                return False, "물·가루 양이 없거나 가루 0 g 인 실험은 기준값으로 못 씁니다.", None
            amounts.add(amt)
            one = _run_reference(con, bid, s)
            if one is None:
                return False, "탁도 기록이 너무 짧은 실험이 있습니다(멈추기 전 20초 필요).", None
            found.append(one)
    except sqlite3.Error as error:
        return False, "기록 읽기 실패: {}".format(error), None
    finally:
        con.close()
    if len(amounts) != 1:
        return False, "물·가루 양이 같은 실험끼리만 골라 주세요.", None
    water, solute = amounts.pop()
    drifts = [f["drift_v"] for f in found if f["drift_v"] is not None]
    noises = [f["noise_v"] for f in found if f.get("noise_v") is not None]
    vals = [f["turb_v"] for f in found]
    mean = sum(vals) / len(vals)
    ref = {"water_l": water, "solute_g": solute, "turb_v": round(mean, 4),
           "spread_pct": round((max(vals) - min(vals)) / mean * 100.0, 2) if mean else None,
           "drift_v": round(sum(drifts) / len(drifts), 4) if drifts else None,
           "noise_v": round(sum(noises) / len(noises), 4) if noises else None,
           "n": len(found), "runs": ids, "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    note = "" if len(found) >= 3 else " (3회 이상 권장)"
    if not drifts:
        note += " · 멈춘 뒤 기록이 없어 정지 후 확인은 기본값(0.3 V) 사용. PAUSE 후 30초 기다린 뒤 STOP 해 주세요"
    return True, "기준값 {:.3f} V (물 {} L · 가루 {} g, {}회){}".format(mean, water, solute, len(found), note), ref


def _load_cfg(config_path: str) -> Dict[str, Any]:
    with open(config_path, encoding="utf-8") as fh:
        return json.load(fh)


def _write_cfg(config_path: str, cfg: Dict[str, Any]) -> None:
    tmp = config_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, config_path)


def save_reference(config_path: str, ref: Dict[str, Any]) -> None:
    cfg = _load_cfg(config_path)
    control = cfg.setdefault("control", {})
    refs = [r for r in (control.get("references") or []) if isinstance(r, dict)
            and _amount(r) != _amount(ref)]
    refs.append(ref)
    control["references"] = refs
    _write_cfg(config_path, cfg)


def _turb_points(db_path: str, batch_id: str) -> List[Tuple[float, float]]:
    con = _connect(db_path)
    if con is None:
        return []
    try:
        return [(float(t or 0), float(v)) for t, v in con.execute(
            "SELECT elapsed_s, value FROM readings WHERE batch_id = ? AND channel = 'turbidity_top' "
            "AND status = 'OK' AND value IS NOT NULL ORDER BY elapsed_s", (batch_id,))]
    finally:
        con.close()


def save_clear_from_run(db_path: str, config_path: str, batch_id: str,
                        end_s: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """맹물 모드가 끝나면: 평균 탁도 = clear_water_v, 흔들림 × 3 = turbidity_max_range(기준값 흔들림이 없을 때 씀)."""
    pts = [(t, v) for t, v in _turb_points(db_path, batch_id)
           if t >= NOISE_SKIP_S and (end_s is None or t <= end_s)]
    if len(pts) < 5:
        return None
    avg = sum(v for _, v in pts) / len(pts)
    noise = turbidity_noise(pts, pts[-1][0])
    allow = allow_from_noise(noise)
    cfg = _load_cfg(config_path)
    cfg.setdefault("control", {})["clear_water_v"] = round(avg, 4)
    if allow is not None and allow <= NOISE_MAX_ALLOW_V:
        cfg.setdefault("decision", {})["turbidity_max_range"] = allow
    _write_cfg(config_path, cfg)
    return {"clear_v": round(avg, 4), "noise_v": noise, "allow_v": allow}


def settle_seconds(points: List[Tuple[float, float]], stop_s: float, clear_v: float, near_v: float = 0.05,
                   hold_s: float = 5.0) -> Optional[float]:
    """멈춘 뒤 탁도가 맑은 물 값 ±near_v 안에 hold_s 초 머무른 첫 시각까지 걸린 시간."""
    since = None
    for t, v in points:
        if t <= stop_s:
            continue
        if abs(v - clear_v) <= near_v:
            since = t if since is None else since
            if t - since >= hold_s:
                return round(since - stop_s, 1)
        else:
            since = None
    return None


def after_reference_run(db_path: str, config_path: str, batch_id: str, summary: Dict[str, Any]) -> Dict[str, Any]:
    """기준 모드가 끝나면: ① 처음 잰 가라앉는 시간으로 대기 시간 자동 입력 ② 같은 양 기준 실험 3회 이상이면 기준값 자동 저장."""
    out = {}  # type: Dict[str, Any]
    cfg = _load_cfg(config_path)
    control = cfg.setdefault("control", {})
    clear = control.get("clear_water_v")
    end = summary.get("ended_at_s")
    sec = summary.get("settled_at_s") if isinstance(summary.get("settled_at_s"), (int, float)) else None
    if sec is None and isinstance(clear, (int, float)) and isinstance(end, (int, float)):
        near = float(control.get("settle_near_v") or 0.05)
        sec = settle_seconds(_turb_points(db_path, batch_id), float(end), float(clear), near)
    if sec is not None:                          # 기준 실험에서 잰 가라앉는 시간 = 대기 시간(20 % 여유, 매번 최신으로)
        out["settle_s"] = sec
        control["settle_minutes"] = round(max(0.5, sec / 60.0 * 1.2), 1)
        out["settle_minutes"] = control["settle_minutes"]
        _write_cfg(config_path, cfg)
    want = _amount(summary)
    if want is None or not want[1]:
        return out
    con = _connect(db_path)
    if con is None:
        return out
    try:
        ids = []
        for bid, detail in con.execute(
                "SELECT e.batch_id, e.detail_json FROM events e JOIN batches b ON b.batch_id = e.batch_id "
                "WHERE e.event_type = 'run_summary' ORDER BY b.created_at_utc DESC, e.id DESC"):
            try:
                d = json.loads(detail or "{}")
            except ValueError:
                continue
            if d.get("purpose") == "reference" and _amount(d) == want and bid not in ids:
                ids.append(bid)
    finally:
        con.close()
    if len(ids) >= 3:
        ok, msg, ref = reference_from_runs(db_path, ids[:3])     # 최근 기준 실험 3번
        if ok and ref:
            save_reference(config_path, ref)
            out["reference"] = msg
    else:
        out["reference_need"] = 3 - len(ids)
    return out


def delete_reference(config_path: str, water_l: Any, solute_g: Any) -> Tuple[bool, str]:
    cfg = _load_cfg(config_path)
    control = cfg.setdefault("control", {})
    want = _amount({"water_l": water_l, "solute_g": solute_g})
    before = control.get("references") or []
    control["references"] = [r for r in before if not (isinstance(r, dict) and _amount(r) == want)]
    if len(control["references"]) == len(before):
        return False, "그 기준값이 없습니다."
    _write_cfg(config_path, cfg)
    return True, "기준값을 지웠습니다."


def delete_all(db_path: str) -> Tuple[bool, str]:
    """끝난 기록을 모두 지웁니다(지금 교반 중인 기록은 남김)."""
    con = _write_connect(db_path)
    if con is None:
        return False, "기록 파일이 없습니다."
    try:
        ids = [r[0] for r in con.execute("SELECT batch_id FROM batches WHERE NOT "
                                         "(final_status = 'RUNNING' AND finished_at_utc IS NULL)")]
    finally:
        con.close()
    gone = sum(1 for bid in ids if delete_batch(db_path, bid)[0])
    return True, "기록 {}개를 지웠습니다.".format(gone)


# --------------------------------------------------------------------------- #
# 설정
# --------------------------------------------------------------------------- #
def _get(cfg: Dict[str, Any], path: Tuple[str, ...]) -> Any:
    node = cfg  # type: Any
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def current_settings(config_path: str) -> Dict[str, Any]:
    with open(config_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    out = {key: _get(cfg, path) for key, path, _label, _lo, _hi in SETTINGS_FIELDS}
    refs = (cfg.get("control") or {}).get("references")
    out["references"] = refs if isinstance(refs, list) else []
    return out


def save_settings(config_path: str, form: Dict[str, Any],
                  validate: Optional[Callable[[Dict[str, Any]], List[str]]] = None) -> Tuple[bool, str]:
    """화면에서 보낸 값을 설정 파일에 씁니다. 다음 교반부터 적용."""
    with open(config_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    changed = []
    for key, path, label, lo, hi in SETTINGS_FIELDS:
        if key not in form:
            continue
        text = "" if form[key] is None else str(form[key]).strip()
        if text == "":
            if key not in NULLABLE:
                continue
            value = None  # type: Optional[float]
        else:
            try:
                value = float(text)
            except ValueError:
                return False, "{} 값이 숫자가 아닙니다.".format(label)
            if value != value or not lo <= value <= hi:
                return False, "{} 은(는) {} ~ {} 사이여야 합니다.".format(label, lo, hi)
        node = cfg
        for part in path[:-1]:
            node = node.setdefault(part, {})
        if node.get(path[-1]) != value:
            node[path[-1]] = value
            changed.append(label)
    if not changed:
        return True, "바뀐 값이 없습니다."
    if validate is not None:
        errors = validate(cfg)
        if errors:
            return False, "설정 확인 실패: " + "; ".join(errors[:3])
    folder = os.path.dirname(os.path.abspath(config_path))
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, config_path)   # 반쯤 쓴 파일이 남지 않게
    return True, "저장했습니다. 다음 교반부터 적용: " + ", ".join(changed)


def stirctl_validator(stirctl_dir: str) -> Optional[Callable[[Dict[str, Any]], List[str]]]:
    if stirctl_dir not in sys.path:
        sys.path.insert(0, stirctl_dir)
    try:
        from inductrl.config import validate_config  # type: ignore
    except Exception:
        return None
    return validate_config


# --------------------------------------------------------------------------- #
# 화면 (/results)
# --------------------------------------------------------------------------- #
def _fmt(value: Any, digits: int = 1, unit: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return "{:.{d}f}{}".format(value, unit, d=digits)
    return html.escape(str(value))


def _local_time(text: Any) -> str:
    """UTC 문자열을 MIC 시계 기준 시각으로."""
    from datetime import datetime
    if not text:
        return ""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return at.astimezone().strftime("%m-%d %H:%M:%S")
    except ValueError:
        return str(text)[:19].replace("T", " ")


def _pct(value: Optional[float]) -> str:
    if value is None:
        return "—"
    word = "절약" if value >= 0 else "더 씀"
    return "{:.1f}% {}".format(abs(value), word)


def _turb_cell(r: Dict[str, Any]) -> str:
    """평균 탁도 + '맑은 물 기준으로' 버튼(맑은 물로 돌린 실험에서 누르면 그 평균이 기준값이 됨)."""
    avg = r.get("avg_turbidity_v")
    text = "{} / {} V".format(_fmt(avg, 2), _fmt(r.get("stop_turbidity_v"), 2))
    if avg is None:
        return text
    allow = allow_from_noise(r.get("noise_v"))
    if allow is not None and allow > NOISE_MAX_ALLOW_V:
        return text + " · 흔들림 {:.3f} V (맹물인데 너무 큼: 센서 위치·빛·기포 확인)".format(r["noise_v"])
    if allow is not None:                     # 맹물 실험: 기준값 + 흔들림 허용폭을 한 번에
        return text + (" · 흔들림 {:.3f} V<form class='inline' method='post' action='/api/settings'>"
                       "<input type='hidden' name='clear_water_v' value='{:.4f}'>"
                       "<input type='hidden' name='turbidity_max_range' value='{:.3f}'>"
                       "<button class='small' type='submit' title='맑은 물 값 = 이 실험 평균, 허용폭 = 흔들림 × 3'>"
                       "맹물 기준으로 (허용폭 {:.3f} V)</button></form>").format(r["noise_v"], float(avg), allow, allow)
    return text + ("<form class='inline' method='post' action='/api/settings'>"
                   "<input type='hidden' name='clear_water_v' value='{:.4f}'>"
                   "<button class='small' type='submit' title='이 실험 평균 탁도를 맑은 물 기준값으로 저장'>맑은 물 기준으로</button>"
                   "</form>").format(float(avg))


def _stop_by_text(r):
    """AI(모양) 실험: 멈춤을 누가 결정했는지 — 신경망 확률 / 10초 잔잔 규칙 / 시간."""
    sb = (r.get("ai") or {}).get("stop_by")
    if not isinstance(sb, dict) or not any(sb.values()):
        return ""
    parts = [("AI 신경망", sb.get("ai")), ("규칙", sb.get("rule")), ("시간", sb.get("time"))]
    text = " (" + " · ".join("{} {}회".format(k, v) for k, v in parts if v) + ")"
    ai = r.get("ai") or {}
    hs, fs = ai.get("human_stop_s"), ai.get("first_stop_s")
    if hs and fs is not None:
        text += " · 사람 평균 {:.0f}초 대비 {:+.0f}초".format(hs, fs - hs)
    return text


def _stops_text(r: Dict[str, Any]) -> str:
    """모터가 멈춘 횟수 · 다시 교반(또는 RUNNING 다시 시작) 횟수."""
    stops = r.get("stops")
    again = r.get("restirs")
    if r.get("control_mode") == "fixed" and r.get("resumes") is not None:
        again = r.get("resumes")
    if stops is None and again is None:
        return "—"
    return "멈춤 {} · 다시 {}".format("—" if stops is None else int(stops), "—" if again is None else int(again))


def _ref_rows(references: Any) -> List[str]:
    e = html.escape
    out = []
    for r in references or []:
        if not isinstance(r, dict):
            continue
        out.append(
            "<tr><td>물 {w} L · 가루 {g} g</td><td><b>{v} V</b></td><td>{d}</td><td>{n}회{sp}</td><td>{at}</td>"
            "<td><form class='inline' method='post' action='/api/reference/delete' "
            "onsubmit=\"return confirm('이 기준값을 지울까요?')\"><input type='hidden' name='water_l' value='{w}'>"
            "<input type='hidden' name='solute_g' value='{g}'><button class='small danger' type='submit'>지우기</button>"
            "</form></td></tr>".format(
                w=e(str(r.get("water_l"))), g=e(str(r.get("solute_g"))), v=_fmt(r.get("turb_v"), 3),
                d="—" if r.get("drift_v") is None else "{} V".format(_fmt(r["drift_v"], 3)),
                n=e(str(r.get("n") or "—")),
                sp="" if r.get("spread_pct") is None else " (차이 {}%)".format(_fmt(r["spread_pct"], 1)),
                at=e(str(r.get("saved_at") or ""))))
    return out


REF_PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>기준값 · InduCTRL</title>
<style>
body{font-family:system-ui,-apple-system,'Noto Sans KR',sans-serif;margin:0;background:#f6f7f5;color:#1d2a23}
main{max-width:1200px;margin:0 auto;padding:20px}
h1{margin:6px 0 4px} h2{margin:22px 0 8px;font-size:18px} .muted{color:#5d6b63}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px} @media (max-width:820px){.grid{grid-template-columns:1fr}}
.box{background:#fff;border:1px solid #dfe5df;border-radius:12px;padding:12px}
.item{display:flex;align-items:center;gap:8px;padding:8px;border:1px solid #e6ebe6;border-radius:8px;margin:6px 0;background:#fbfcfb;cursor:grab}
.item .meta{flex:1;font-size:13px} .item b{font-size:14px}
#drop{min-height:180px;border:2px dashed #9db5a6;border-radius:12px;padding:10px;background:#f2f7f3}
#drop.over{background:#e2efe6;border-color:#2c5544}
#drop .empty{color:#6b7d72;text-align:center;padding:40px 8px}
button{font:inherit;border:0;border-radius:8px;padding:6px 12px;background:#2c5544;color:#fff;cursor:pointer}
button.ghost{background:#e9efe9;color:#2c5544} button.danger{background:#b3261e} button:disabled{opacity:.45;cursor:not-allowed}
.result{margin-top:10px;padding:10px;border-radius:8px;background:#eef5f0} .result.bad{background:#fdeaea}
.big{font-size:28px;font-weight:800;color:#2c5544}
table{border-collapse:collapse;width:100%;background:#fff} th,td{border-bottom:1px solid #e6ebe6;padding:6px 8px;text-align:left;font-size:13px}
.note{padding:8px 12px;border-radius:8px} .ok{background:#e5f6ea} .bad{background:#fdeaea}
form.inline{display:inline}
</style></head><body><main>
<p><a href="/">← 실시간 화면</a> · <a href="/results">실험 기록</a></p>
<h1>기준값 만들기</h1>
<p class="muted"><b>기준값 = 그 물·가루 양에서 '다 섞였을 때' 위쪽 탁도 값</b>입니다. RULE 은 탁도가 이 값에 도달해 안정되면 멈춥니다.
만드는 법: 같은 물·가루 양으로 <b>눈으로 봐도 다 섞일 때까지</b> <b>[기준]</b> 모드로 돌리고 PAUSE → 가라앉는 걸 보다가(30초 이상) STOP. 같은 양 3번이면 <b>자동으로 저장</b>돼요. 아래에서 끌어다 놓아 직접 고칠 수도 있어요.</p>
@@NOTE@@
<div class="grid">
  <section class="box"><h2>실험 기록 <small class="muted">(끌어서 오른쪽에 놓거나 [추가])</small></h2><div id="runs">@@RUNS@@</div></section>
  <section class="box"><h2>기준 실험 <small class="muted">(같은 양 3개 이상)</small></h2>
    <div id="drop"><div class="empty">여기에 실험을 끌어다 놓으세요</div></div>
    <div id="result" class="result" hidden></div>
    <p><button id="save" type="button" disabled>기준값 저장</button> <button id="clear" type="button" class="ghost">비우기</button></p>
  </section>
</div>
<h2>저장된 기준값</h2>
@@REFS@@
<p class="muted">판정: START 뒤 최소 교반 시간(수온, 30초 이상) + 도달률 100±@@REACH@@% + 최근 @@STEADY_S@@초 흔들림이 허용폭 이내 + @@HOLD@@초 유지 → 정지. AI 는 같은 값을 보고 배워서 판단합니다.
멈춘 뒤 @@CHECK@@초 동안 기준 실험보다 @@FACTOR@@배 넘게 빨리 변하면 다시 교반. 전력은 정지 조건이 아니라 모터 확인과 절약 계산에 씁니다. 숫자는 실험 기록 아래 설정에서 바꿀 수 있어요.</p>
<script>
(function () {
  var picked = [];
  var drop = document.getElementById('drop'), result = document.getElementById('result'), save = document.getElementById('save');
  var runs = {}; document.querySelectorAll('#runs .item').forEach(function (el) { runs[el.dataset.id] = el; });
  function render() {
    drop.innerHTML = picked.length ? '' : '<div class="empty">여기에 실험을 끌어다 놓으세요</div>';
    picked.forEach(function (id) {
      var src = runs[id]; if (!src) return;
      var el = document.createElement('div'); el.className = 'item';
      el.innerHTML = '<span class="meta">' + src.querySelector('.meta').innerHTML + '</span>';
      var b = document.createElement('button'); b.type = 'button'; b.className = 'ghost'; b.textContent = '빼기';
      b.onclick = function () { picked = picked.filter(function (x) { return x !== id; }); render(); };
      el.appendChild(b); drop.appendChild(el);
    });
    Object.keys(runs).forEach(function (id) { runs[id].style.opacity = picked.indexOf(id) >= 0 ? .4 : 1; });
    preview();
  }
  function add(id) { if (id && picked.indexOf(id) < 0) { picked.push(id); render(); } }
  function post(url) {
    return fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ ids: picked }) })
      .then(function (r) { return r.json(); });
  }
  function preview() {
    save.disabled = true;
    if (!picked.length) { result.hidden = true; return; }
    post('/api/reference/preview').then(function (d) {
      result.hidden = false; result.className = 'result' + (d.ok ? '' : ' bad');
      if (!d.ok) { result.textContent = d.message; return; }
      var r = d.ref;
      result.innerHTML = '<div>물 ' + r.water_l + ' L · 가루 ' + r.solute_g + ' g · ' + r.n + '회</div>' +
        '<div class="big">' + r.turb_v.toFixed(3) + ' V</div>' +
        '<div>실험끼리 차이 ' + (r.spread_pct == null ? '—' : r.spread_pct + '%') +
        ' · 멈춘 뒤 30초 변화 ' + (r.drift_v == null ? '— (기록 없음)' : r.drift_v.toFixed(3) + ' V') + '</div>' +
        (r.n < 3 ? '<div>3회 이상 넣어야 저장할 수 있어요.</div>' : '');
      save.disabled = r.n < 3;
    }).catch(function () { result.hidden = false; result.className = 'result bad'; result.textContent = '계산 실패'; });
  }
  document.querySelectorAll('#runs .item').forEach(function (el) {
    el.addEventListener('dragstart', function (ev) { ev.dataTransfer.setData('text/plain', el.dataset.id); });
    el.querySelector('button').addEventListener('click', function () { add(el.dataset.id); });
  });
  drop.addEventListener('dragover', function (ev) { ev.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', function () { drop.classList.remove('over'); });
  drop.addEventListener('drop', function (ev) { ev.preventDefault(); drop.classList.remove('over'); add(ev.dataTransfer.getData('text/plain')); });
  document.getElementById('clear').onclick = function () { picked = []; render(); };
  save.onclick = function () {
    save.disabled = true;
    post('/api/reference/save').then(function (d) { location.href = '/reference?msg=' + encodeURIComponent(d.message) + '&ok=' + (d.ok ? 1 : 0); });
  };
})();
</script>
</main></body></html>
"""


def render_reference_page(runs: List[Dict[str, Any]], settings: Dict[str, Any], message: str = "", ok: bool = True) -> str:
    e = html.escape
    items = []
    for r in runs:
        if not r.get("has_summary") or not r.get("solute_g"):
            continue                                   # 가루 0 g(맹물)·진행 중 기록은 기준값 후보 아님
        items.append("<div class='item' draggable='true' data-id='{id}'><span class='meta'><b>{mode}</b> · 물 {w} L · 가루 {g} g · "
                     "{on}초 · 멈춘 순간 {v} V<br><small>{t} {label}</small></span>"
                     "<button type='button' class='ghost'>추가</button></div>".format(
                         id=e(r["id"]), mode=e(PURPOSE_TEXT.get(r.get("purpose") or "") or MODE_TEXT.get(r.get("control_mode") or "", "—")),
                         w=_fmt(r.get("water_l"), 2), g=_num_text(r.get("solute_g")), on=_fmt(r.get("on_s")),
                         v=_fmt(r.get("stop_turbidity_v"), 3), t=e(_local_time(r.get("created_at"))),
                         label=e(r.get("label") or "")))
    rows = _ref_rows(settings.get("references"))
    refs = ("<table><tr><th>양</th><th>기준 탁도</th><th>멈춘 뒤 30초 변화</th><th>실험 수</th><th>저장</th><th></th></tr>{}</table>"
            .format("".join(rows)) if rows else "<p class='muted'>아직 저장된 기준값이 없습니다. (기준값이 없으면 예전 판정을 씁니다)</p>")
    note = "<p class='note {}' role='status'>{}</p>".format("ok" if ok else "bad", e(message)) if message else ""
    val = lambda k, d: _fmt(settings.get(k) if settings.get(k) is not None else d, 0)   # noqa: E731
    return (REF_PAGE.replace("@@NOTE@@", note)
            .replace("@@RUNS@@", "".join(items) or "<p class='muted'>가루를 넣고 끝난 실험이 아직 없습니다.</p>")
            .replace("@@REFS@@", refs).replace("@@REACH@@", val("ref_reach_pct", 5))
            .replace("@@STEADY_S@@", val("ref_steady_s", 10))
            .replace("@@HOLD@@", val("ref_hold_s", 5)).replace("@@CHECK@@", val("ref_check_s", 30))
            .replace("@@FACTOR@@", _fmt(settings.get("ref_drift_factor") or 1.5, 1)))


def _fair_html(fair: Optional[Dict[str, Any]]) -> str:
    """공평 비교 표: 전체 전력량(실패 포함) ÷ 합격 횟수, 고정 시간 대비."""
    if not fair:
        return ("<p class='muted'>공평 비교: 고정 시간 · RULE · AI 를 같은 양으로 번갈아 돌리면 "
                "'전체 전력량 ÷ 합격 횟수'로 비교합니다. (기준값 만든 실험은 빼요)</p>")
    names = (("timed", "고정 시간"), ("rule", "RULE"), ("ai", "AI"))
    md = fair["modes"]
    row = lambda f: "".join("<td>{}</td>".format(f(md[m], m)) for m, _ in names)   # noqa: E731
    saved = fair.get("saved_pct") or {}
    return ("<h4>공평 비교 (물 {} L · 가루 {} g · 기준값 실험 제외)</h4><table><tr><th></th>{}</tr>"
            "<tr><td>실험 · 합격</td>{}</tr><tr><td>전체 전력량 (실패·다시 교반 포함)</td>{}</tr>"
            "<tr><td><b>합격 1회당 전력량</b></td>{}</tr><tr><td>고정 시간 대비</td>{}</tr></table>").format(
        _fmt(fair.get("water_l"), 2), _num_text(fair.get("solute_g")),
        "".join("<th>{}</th>".format(n) for _, n in names),
        row(lambda v, m: "{}회 중 {}회".format(v["runs"], v["passes"]) if v["runs"] else "—"),
        row(lambda v, m: _fmt(v["total_wh"], 3) + " Wh" if v["runs"] else "—"),
        row(lambda v, m: "<b>{} Wh</b>".format(_fmt(v["wh_per_pass"], 3)) if v["wh_per_pass"] is not None
            else ("합격 0회" if v["runs"] else "—")),
        row(lambda v, m: "기준" if m == "timed" and v["runs"] else _pct(saved.get(m)) if saved.get(m) is not None else "—"))


def render_page(runs: List[Dict[str, Any]], settings: Dict[str, Any], message: str = "", ok: bool = True) -> str:
    e = html.escape
    cards = []
    for item in compare(runs, reference_run_ids(settings)):
        heads, trow, erow, grow, srow, crow, prow = [], [], [], [], [], [], []
        for m, name in (("fixed", "RUNNING"), ("rule", "RULE"), ("ai", "AI")):
            r = item[m]
            heads.append("<th>{}</th>".format(name))
            trow.append("<td>{}</td>".format("—" if not r else _fmt(r["on_s"]) + " 초"))
            erow.append("<td>{}</td>".format("—" if not r else _fmt(r["energy_wh"], 3) + " Wh"))
            crow.append("<td>{}</td>".format("—" if not r else _stops_text(r)))
            ps = (item.get("pass") or {}).get(m) or {}
            prow.append("<td>{}</td>".format("{}회 중 {}회".format(ps["total"], ps["ok"]) if ps.get("total") else "—"))
            grow.append("<td>{}</td>".format("—" if not r or r.get("wh_per_100g") is None
                                            else _fmt(r["wh_per_100g"], 3) + " Wh"))
            vs = item["vs"].get(m)
            srow.append("<td>{}</td>".format("기준" if m == "fixed" and r else
                                            ("—" if not vs else "회차 제어 · 기준값 없어 품질 미확인" if vs.get("quality_unknown")
                                             else "품질 미달(다 섞임 확인 실패) — 절약으로 안 셈"
                                             if vs.get("quality_fail") else "시간 {} · 에너지 {}".format(
                                                _pct(vs["time_saved_pct"]), _pct(vs["energy_saved_pct"])))))
        body = ("<table><tr><th></th>{}</tr><tr><td>교반 시간</td>{}</tr><tr><td>에너지</td>{}</tr>"
                "<tr><td>가루 100g당</td>{}</tr><tr><td>멈춤 · 다시 교반</td>{}</tr><tr><td>합격 (같은 양)</td>{}</tr>"
                "<tr><td>RUNNING 대비</td>{}</tr></table>").format("".join(heads), "".join(trow), "".join(erow),
                                                                 "".join(grow), "".join(crow), "".join(prow), "".join(srow))
        amount = item.get("amount") or {}
        sub = ""
        if amount.get("water_l") is not None or amount.get("solute_g") is not None:
            sub = "<p class='muted amt'>기준 양: 물 {} L · 가루 {} g</p>".format(
                _fmt(amount.get("water_l"), 2), _num_text(amount.get("solute_g")))
        if item.get("amount_mismatch"):
            parts = []
            for m, name in (("rule", "RULE"), ("ai", "AI")):
                r = item[m]
                if r and (item.get("amount_match") or {}).get(m) is False:
                    parts.append("{} {} L · {} g".format(name, _fmt(r.get("water_l"), 2), _fmt(r.get("solute_g"), 2)))
            sub += "<p class='warn'>넣은 양이 다름 — {} (참고용 비교)</p>".format(e(" · ".join(parts)))
        body = sub + _fair_html(item.get("fair")) + body
        if not item["fixed"]:
            body += "<p class='muted'>비교 기준이 되려면 RUNNING(작업자 판단)을 한 번 돌려 주세요.</p>"
        cards.append("<section class='card'><h3>{}</h3>{}</section>".format(
            e(MATERIAL_TEXT.get(item["material"], item["material"])), body))
    if not cards:
        cards.append("<p class='muted'>끝난 실험이 생기면 RUNNING · RULE · AI 비교가 여기에 나옵니다.</p>")

    rows = []
    for r in runs:
        rows.append(
            "<tr><td>{created}</td><td>{mat}</td><td>{amount}</td><td>{mode}</td>"
            "<td><form class='inline' method='post' action='/api/batch/rename'><input type='hidden' name='id' value='{qid}'>"
            "<input name='label' value='{label}' maxlength='40' placeholder='이름 넣기' aria-label='이름'>"
            "<button class='small' type='submit'>바꾸기</button></form></td><td>{on}</td><td>{dec}</td><td>{rs}</td>"
            "<td>{en}</td><td>{turb}</td><td>{reason}</td><td>{status}</td><td><a href='/api/csv?id={qid}'>CSV</a></td></tr>".format(
                created=e(_local_time(r["created_at"])),
                mat=e(MATERIAL_TEXT.get(r["material"], r["material"] or "")),
                mode=e(PURPOSE_TEXT.get(r.get("purpose") or "") or MODE_TEXT.get(r["control_mode"] or "", "—")),
                amount="{} L · {} g".format(_fmt(r.get("water_l"), 2), _fmt(r.get("solute_g"), 2)),
                turb=_turb_cell(r),
                label=e(r["label"]), on=_fmt(r["on_s"]), dec=_fmt(r["decided_at_s"]),
                rs=_stops_text(r),
                en="{} Wh · {} J · 평균 {} W{}{}".format(_fmt(r["energy_wh"], 3), _fmt(r.get("energy_j"), 0),
                                                         _fmt(r.get("power_avg_w"), 2),
                                                         "" if r.get("energy_measured") else " (추정)",
                                                         "" if r.get("wh_per_100g") is None
                                                         else " · 100g당 {} Wh".format(_fmt(r["wh_per_100g"], 3))),
                reason=e(REASON_TEXT.get(r["stop_reason"] or "", r["stop_reason"] or ("진행 중" if not r["finished"] else "—"))
                         + _stop_by_text(r)),
                status=e(r["final_status"] or ""), qid=e(r["id"])))
        rows[-1] = rows[-1].replace("<tr>", (    # 맨 왼쪽: 선택 칸(쇼핑몰 장바구니처럼)
            "<tr><td><input type='checkbox' class='pick' name='id' value='{}' form='pick-form' "
            "aria-label='이 기록 선택'></td>").format(e(r["id"])), 1)
    table = ("<table class='runs'><tr><th><input type='checkbox' id='pick-all' aria-label='전체 선택' title='전체 선택'></th><th>시작</th><th>재료</th><th>넣은 양</th><th>모드</th><th>이름</th><th>켜진 시간(초)</th>"
             "<th>다 섞임 판정(초)</th><th>멈춤 · 다시</th><th>모터 전력 사용 (총량 · 총합 · 평균)</th><th>상부 탁도 (평균 / 멈춘 순간)</th><th>멈춘 이유</th><th>상태</th><th>CSV</th></tr>{}</table>"
             ).format("".join(rows) if rows else "<tr><td colspan='14' class='muted'>아직 기록이 없습니다.</td></tr>")

    fields = []
    for key, _path, label, lo, hi in SETTINGS_FIELDS:
        val = settings.get(key)
        fields.append("<label>{l}<input name='{k}' type='number' step='any' min='{lo}' max='{hi}' value='{v}'></label>"
                      .format(l=e(label), k=key, lo=lo, hi=hi, v="" if val is None else e(str(val))))
    note = ""
    if message:
        note = "<p class='note {}' role='status'>{}</p>".format("ok" if ok else "bad", e(message))
    ref_rows = _ref_rows(settings.get("references"))
    reftable = ("<table><tr><th>양</th><th>기준 탁도</th><th>멈춘 뒤 30초 변화</th><th>실험 수</th><th>저장</th><th></th></tr>"
                "{}</table>".format("".join(ref_rows)) if ref_rows
                else "<p class='muted'>아직 저장된 기준값이 없어요. 기준값이 없으면 RUNNING·고정·RULE·AI 를 시작할 수 없어요.</p>")
    return PAGE.format(cards="".join(cards), table=table, fields="".join(fields), note=note, reftable=reftable)


PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>InduCTRL 실험 결과</title>
<style>
body{{font-family:system-ui,-apple-system,"Noto Sans KR",sans-serif;margin:0;background:#f5f7f9;color:#12202b}}
main{{max-width:1080px;margin:0 auto;padding:20px}}
a{{color:#0b6bcb}} h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 10px}}
.muted{{color:#667}} .cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}}
.card{{background:#fff;border:1px solid #dde3e8;border-radius:10px;padding:14px}} .card h3{{margin:0 0 8px;font-size:16px}}
.big{{font-size:18px;font-weight:700;margin:10px 0 0}}
table{{border-collapse:collapse;width:100%;background:#fff}} td:first-child,td:nth-child(3){{white-space:nowrap}} th,td{{border-bottom:1px solid #e6ebef;padding:6px 8px;text-align:left;font-size:14px}}
.runs{{display:block;overflow-x:auto;border:1px solid #dde3e8;border-radius:10px}}
form.settings{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;background:#fff;border:1px solid #dde3e8;border-radius:10px;padding:14px}}
form.settings label{{display:flex;flex-direction:column;font-size:14px;gap:4px}}
form.settings input{{font-size:16px;padding:6px;border:1px solid #c8d0d7;border-radius:6px}}
button{{font-size:16px;padding:8px 16px;border-radius:8px;border:0;background:#12202b;color:#fff;cursor:pointer}}
.note{{padding:8px 12px;border-radius:8px}}
form.inline{{display:flex;gap:4px;margin:0}} form.inline input{{font-size:14px;padding:4px 6px;border:1px solid #c8d0d7;border-radius:6px;min-width:110px}}
.warn{{background:#fff4e5;border-radius:8px;padding:6px 10px;font-size:13px}} .amt{{margin:0 0 6px;font-size:13px}}
button.small{{font-size:13px;padding:4px 10px;white-space:nowrap}} .runs th,.runs td{{white-space:nowrap}} button.danger{{background:#b3261e}} button.danger:disabled{{opacity:.45;cursor:not-allowed}} .pick-bar{{display:flex;gap:8px;margin:6px 0}} input.pick,#pick-all{{width:18px;height:18px}} .ok{{background:#e5f6ea}} .bad{{background:#fdeaea}}
</style></head><body><main>
<p><a href="/">← 실시간 화면</a></p>
<h1>실험 기록</h1>
<p class="muted">에너지: 전력 센서(INA226) 값이 있으면 <b>측정값</b>, 없으면 <b>모터 정격 전력 × 켜진 시간</b> 추정입니다.</p>
{note}
<h2>RUNNING(작업자 판단) vs RULE vs AI (재료별 가장 최근 1번씩)</h2>
<div class="cards">{cards}</div>
<h2>목표 탁도까지 남은 시간 학습</h2>
<p>최근 200회 기록에서 같은 배합의 완료 실험을 읽습니다. 도달률 95~105%가 5초 유지될 때까지의 남은 초를 예측합니다. 학습 후 회차별 검증 오차를 표시합니다.</p>
<form method="post" action="/api/eta/train"><input name="pin" type="password" placeholder="PIN (설정한 경우)"><button>PyTorch 잔여 시간 학습</button></form>
<h2>모든 실험</h2>
<p class="muted">이름 칸에 쓰고 <b>바꾸기</b>. CSV = 그 실험의 1초마다 센서 값(상부 탁도·전도도·온도·전력·모터·판정). <a href="/api/csv/summary">모든 실험 요약 CSV</a></p>
<div class="pick-bar"><form id="pick-form" class="inline" method="post" action="/api/batch/delete-selected" onsubmit="return pickConfirm(event)"><button class="small danger" type="submit" id="pick-btn" disabled>선택 삭제 (0)</button></form>
<form class="inline" method="post" action="/api/batch/delete-all" onsubmit="return confirm('기록을 전부 지울까요? 되돌릴 수 없습니다.')"><input type="hidden" name="all" value="1"><button class="small danger" type="submit">기록 전체 삭제</button></form></div>
<script>
document.addEventListener('DOMContentLoaded', function () {{
  var all = document.getElementById('pick-all'), btn = document.getElementById('pick-btn');
  var boxes = function () {{ return Array.prototype.slice.call(document.querySelectorAll('input.pick')); }};
  function paint() {{
    var b = boxes(), n = b.filter(function (x) {{ return x.checked; }}).length;
    btn.textContent = '선택 삭제 (' + n + ')'; btn.disabled = n === 0;
    if (all) {{ all.checked = b.length > 0 && n === b.length; all.indeterminate = n > 0 && n < b.length; }}
  }}
  window.pickConfirm = function (ev) {{
    var n = boxes().filter(function (x) {{ return x.checked; }}).length;
    return n > 0 && confirm('선택한 기록 ' + n + '개를 지울까요? 되돌릴 수 없습니다.');
  }};
  if (all) all.addEventListener('change', function () {{ boxes().forEach(function (x) {{ x.checked = all.checked; }}); paint(); }});
  document.addEventListener('change', function (ev) {{ if (ev.target.classList && ev.target.classList.contains('pick')) paint(); }});
  paint();
}});
</script>
{table}
<h2>저장된 기준값</h2>
<p class="muted">[기준] 모드를 한 번 누르면 3번 돌려서 자동으로 저장돼요. 잘못 잰 값은 여기서 지우세요.</p>
{reftable}
<h2>설정 바꾸기 (다음 교반부터 적용)</h2>
<form class="settings" method="post" action="/api/settings">{fields}<div><button type="submit">저장</button></div></form>
</main></body></html>
"""
