"""실물 교반기 자동 제어 (MIC 에이전트 전용).

stirctl(observe 모드)이 ADAM 값을 읽고 '섞임 완료' 판정을 SQLite 에 적으면,
이 모듈이 그 기록을 보고 우노 PWM 으로 모터 속도를 바꾸거나 세웁니다.
우노 시리얼 포트는 에이전트 하나만 열기 때문에 제어도 여기서 합니다.

    rule : 웹에서 고른 세기로 돌리다가 완료 판정이 나오면 정지
    ai   : 빠르게(high_pct) 돌려 가루를 띄운 뒤 → 천천히(cruise_pct, Njs 근처) → 완료 판정에 정지
    fixed: 웹에서 고른 세기로 계속(비교 기준). 안전 시간(max_run_seconds)이 되면 정지

안전 규칙
  · 자동 정지(STOP)는 배치당 한 번만 보냅니다. 실패하면 에이전트가 배치를 끝낼 때 한 번 더 세웁니다.
  · 완료 판정이 안 나와도 max_run_seconds 가 지나면 무조건 세웁니다(센서·통신이 끊긴 경우 포함).
  · 판정 기록(decision_log)이 stale_decision_s 동안 안 늘면 통신 끊김으로 보고 세웁니다.
"""
from __future__ import annotations

import copy
import json
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_CONTROL = {
    "dispersion": None,
    "fixed_seconds": 120.0,     # fixed: 이 시간 동안 돌리고 정지(비교 기준)
    "clear_run_s": 30.0,        # 맹물 모드: 이만큼 돌리고 멈춘 뒤 맑은 물 값·흔들림을 자동 저장
    "settle_minutes": 0.0,      # 가라앉히기(W분): 실험이 끝나면 모터 끈 채 이 시간 동안 탁도를 지켜봄. 0 = 끔
    "settle_near_v": 0.05,      # 맑은 물 값과 이만큼 이내면 '준비 완료'
    "ref_auto_stir_s": 180.0,   # 기준 자동: 이만큼 돌리고(확실히 다 섞이게 길게) 자동 PAUSE
    "ref_auto_runs": 3,         # 기준 자동: 몇 번 반복
    "ref_auto_gap_s": 5.0,      # 기준 자동: 다음 실험까지 쉬는 시간
    "ref_settle_hold_s": 3.0,   # 기준 모드: PAUSE 뒤 맑은 물 값 근처가 이만큼 이어지면 자동 STOP
    "ref_settle_max_s": 180.0,  # 기준 모드: PAUSE 뒤 최대 이만큼 기다리고 STOP(기록에 남김)
    "ref_settle_min_s": 30.0,   # 기준 모드: 멈춘 뒤 30초 변화(drift)를 재야 하므로 최소 이만큼은 기다림
    "settle_plateau_s": 20.0,   # 가라앉음 = 최근 20초 탁도 변화(최대−최소)가
    "settle_plateau_v": 0.02,   #   0.02 V 아래(더 안 변함). 고운 탄산칼슘은 맹물 값까지 안 내려가서 이걸로 봄
    "timed_seconds": 600.0,     # 고정 시간(TIMED, 기본 10분) 비교 모드: [가루 넣음](없으면 START) 뒤 이 시간 돌리고 정지 → 30초 확인
    "motor_rated_w": 24.0,      # 전력 센서가 없어 에너지 = 정격 전력 × 켜진 시간 으로 추정
    "high_pct": 90,             # ai: 처음 빠르게
    "cruise_pct": 50,           # ai: Njs 근처로 감속
    "boost_seconds": 20.0,      # ai: 빠르게 도는 최대 시간
    "max_run_seconds": 600.0,   # RULE/AI 는 이 시간이 지나면 정지(RUNNING 은 작업자가 멈춤 — fixed_max_run=true 면 RUNNING 도)
    "stale_decision_s": 15.0,   # 판정 기록이 이만큼 멈추면 정지(ADAM 통신 끊김 등). RUNNING 은 '데이터 끊김' 표시만
    "running_stale_stop_s": 60.0,  # RUNNING: 데이터 끊김이 이만큼 이어지면 안전 정지
    "motor_keepalive_s": 5.0,   # 모터가 켜져 있어야 할 때 이 간격으로 '켜기'를 다시 보냄(ADAM 이 혼자 꺼도 다시 켬). 0 = 끔
    "after_stop_record_s": 5.0, # 정지 후 센서 기록을 조금 더 남기는 시간
    "stop_on_unverified": True, # 임계값 미검증 판정이어도 정지(전시용)
    # 멈춘 뒤 다시 확인(rule/ai): 멈추고 recheck_seconds 동안 판정 센서를 지켜보다가
    # 멈춘 순간 값에서 recheck_delta 넘게 바뀌면 '덜 섞임'으로 보고 restir_seconds 만큼 다시 돌림.
    "recheck_seconds": 10.0,
    "recheck_delta": 0.3,       # 판정 센서 단위(V). 탄산칼슘은 멈추면 조금씩 가라앉으니 너무 작게 하지 말 것
    "restir_seconds": 20.0,
    "max_restirs": 2,           # 다시 돌리기 최대 횟수(무한 반복 방지). 0 이면 이 기능 끔
    # 맑은 물 판단(rule/ai): '다 섞임' 이 나왔을 때 교반 내내 판정 센서가 거의 안 움직였으면
    # (최대-최소 < no_material_range) 또는 맑은 물 값(clear_water_v) 근처면 '섞을 재료 없음' 으로 멈춤.
    "no_material_range": 0.1,
    "clear_water_v": None,
    "clear_water_margin": 0.2,
    "fixed_auto_stop": False,   # MANUAL(작업자 판단) 모드는 시간으로 안 멈춤. True 면 예전 FIXED(fixed_seconds)
    "max_resumes": 5,           # RUNNING: PAUSE 뒤 다시 START 할 수 있는 최대 횟수(한 실험 안에서)
    # ── AI(지도학습, mlstop.py): '지금 멈추면 유지될 확률' 로 멈추고, 변하면 다시 교반 ──
    "ml_threshold": 0.9,        # 합격 확률 기준. 비교 실험 전에 정하고 바꾸지 않기
    "ml_consecutive": 3,        # 기준을 몇 초 연속 넘어야 정지
    # ── 기준값 판정(RULE): 같은 물·가루 양으로 '눈으로 봐도 다 섞일 때까지' 돌린 실험의 위쪽 탁도 평균 ──
    # 도달률 = (맹물 V − 지금 V) ÷ (맹물 V − 기준 V) × 100. 맹물 V = [가루 넣음] 직전 10초 평균(없으면 clear_water_v).
    # 정지 = 최소 교반(수온, 최소 30초) + 도달률 100±ref_reach_pct % + 최근 ref_steady_s 초 탁도 흔들림 ≤ 허용폭 + ref_hold_s 초 유지.
    # 전력은 정지 조건이 아님(모터 확인·절약 계산용). 기준값이 없으면 예전 판정.
    "references": [],           # [{water_l, solute_g, turb_v, drift_v, n, runs, saved_at}] — 기준값 메뉴에서 저장
    "ref_reach_pct": 5.0,       # 도달률 95~105 %
    "ref_steady_s": 10.0,
    "ref_hold_s": 5.0,
    "ref_min_stir_floor_s": 30.0,   # 아무리 따뜻해도 최소 이만큼은 돌림
    "ref_min_stir_max_s": 60.0,     # 아무리 차가워도 최소 시간은 여기까지
    "ref_noise_factor": 1.5,        # 안정 허용폭 = 기준 실험(다 섞였을 때) 10초 흔들림 × 1.5
    "ref_check_s": 30.0,        # 정지 후 확인 시간
    "ref_drift_factor": 1.5,    # 기준 실험보다 이 배 넘게 빨리 변하면 다시 교반
    "ref_drift_min_v": 0.02,    # 허용 변화의 최소값(V)
    "ai_max_restirs": None,     # 비우면 max_restirs 와 같음(RULE·AI 공평 비교)
    "ai_recheck_seconds": 5.0,  # AI: 멈춘 뒤 확인 시간(학습 정답과 같은 창). 탄산칼슘은 원래 천천히 가라앉으니 짧게        # AI 모드 다시 교반 최대 횟수(RULE 은 max_restirs)
    "ai_min_restir_seconds": 10.0,   # AI 다시 교반 최소 시간(그 뒤엔 모델이 멈출 때를 정함)
    "shape_max_restarts": 5,    # AI(모양): 멈췄다 다시 돌기 최대 횟수(전력 아끼며 반복, 무한 반복 방지)
    "ai_restir_max_seconds": 60.0,   # AI 다시 교반 최대 시간(모델이 계속 '아직' 이어도 여기서 멈추고 확인)
    # ── 센서 퓨전 게이트 (SENSOR_FUSION_SPEC.md 6.1). 센서가 없으면 각 게이트는 '통과'(기존 판정 그대로) ──
    "min_stir_seconds": 30.0,           # decision.min_stir_seconds 사본(control_settings 가 채움). 직접 넣지 말 것
    "power_window_seconds": 10.0,       # 전력 안정도: 최근 이 시간의 전력 표본
    "power_min_samples": 4,
    "power_stable_range": 0.15,         # (최대−최소)/평균 이 이 값이면 안정도 0
    "power_floor_w": 0.5,
    "power_score_min": 0.4,
    "power_settle_seconds": 6.0,        # 감속 직후 전력 게이트 유예
    "turb_baseline_seconds": 10.0,
    "turb_min_baseline_v": 0.02,
    "turb_rel_ratio": None,             # Phase 2(상대 허용폭). 비우면 꺼짐
    "turb_score_min": 0.2,
    "composite_min": 0.40,
    "temp_ref_c": 25.0,                 # 이보다 차가우면 최소 교반 시간을 늘림
    "temp_min_stir_per_c": 1.5,         # °C 당 추가 초
    "temp_min_stir_max_extra_s": 30.0,
    "temp_max_age_s": 10.0,
    "saturation_v": None,               # 탁도 포화 전압(예: 0.2, side=below). 비우면 꺼짐
    "saturation_side": "below",
    "require_power_when_saturated": True,
    "no_material_min_v": None,
    "fusion_max_hold_seconds": 120.0,   # 안전판: 후보 후 이 시간이 지나면 게이트를 건너뛰고 정지
}
NULLABLE_CONTROL = {"ai_max_restirs", "clear_water_v", "turb_rel_ratio", "saturation_v", "no_material_min_v", "ml_threshold",
                    "ml_consecutive"}
FUSION_W_TURB = 0.6                     # 통합 지수 가중치(승인값)
FUSION_W_POWER = 0.4
EV_NO_MATERIAL = "no_material"
EV_SENSOR_STALE_WARN = "sensor_stale_warn"
EV_SENSOR_BACK = "sensor_back"
EV_KEEPALIVE_FAILED = "motor_keepalive_failed"
EV_ML_STOP = "ml_stop"
EV_ML_MISSING = "ml_missing"
EV_PAUSED = "paused"
EV_RESUMED = "resumed"
EV_FUSION_HOLD = "fusion_hold"
EV_FUSION_READY = "fusion_ready"
EV_FUSION_TIMEOUT = "fusion_timeout"
EV_TURBIDITY_SATURATED = "turbidity_saturated"

EV_STOP_REQUESTED = "stop_requested"
EV_STOP_CONFIRMED = "stop_confirmed"
EV_STOP_UNCONFIRMED = "stop_unconfirmed"
EV_SPEED_CHANGE = "speed_change"
EV_RECHECK = "recheck_started"
EV_RESTIR = "restir_started"
EV_RECHECK_OK = "recheck_ok"
EV_RESTIR_LIMIT = "restir_limit"
EV_REF_USED = "reference_used"
EV_REF_MISSING = "reference_missing"
EV_POWDER = "powder_added"
POWDER_CLEAR_S = 10.0
RECHECK_CHANNEL = {"saltwater": "conductivity", "caco3": "turbidity_top", "caco3_top": "turbidity_top",
                   "caco3_bottom": "turbidity_bottom"}
EV_RUN_SUMMARY = "run_summary"
EV_SETTLED = "settled"
FS_AUTO_STOP_CONFIRMED = "AUTO_STOP_CONFIRMED"
FS_STOP_UNCONFIRMED = "STOP_UNCONFIRMED"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def control_settings(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(DEFAULT_CONTROL)
    block = (cfg or {}).get("control")
    if isinstance(block, dict):
        merged.update({k: v for k, v in block.items() if k in DEFAULT_CONTROL and
                       (v is not None or k in NULLABLE_CONTROL)})
    for key in ("high_pct", "cruise_pct"):
        merged[key] = max(10, min(100, int(merged[key])))
    if merged.get("saturation_side") not in ("below", "above"):
        merged["saturation_side"] = "below"
    dec = (cfg or {}).get("decision") or {}
    if isinstance(dec, dict) and isinstance(dec.get("min_stir_seconds"), (int, float)):
        merged["min_stir_seconds"] = float(dec["min_stir_seconds"])
    merged["_decision"] = copy.deepcopy(dec) if isinstance(dec, dict) else {}
    return merged


def _amount_key(water_l: Any, solute_g: Any) -> Optional[Tuple[float, float]]:
    try:
        return round(float(water_l), 3), round(float(solute_g), 2)   # 가루 0.01 g 단위
    except (TypeError, ValueError):
        return None


def find_reference(refs: Any, water_l: Any, solute_g: Any) -> Optional[Dict[str, Any]]:
    """같은 물·가루 양의 기준값. 없으면 양쪽 이웃 양 기준값을 직선으로 이은 값(interpolated=True). 그것도 없으면 None."""
    key = _amount_key(water_l, solute_g)
    if key is None or not key[1] or not isinstance(refs, list):
        return None
    for ref in refs:
        if isinstance(ref, dict) and _amount_key(ref.get("water_l"), ref.get("solute_g")) == key \
                and isinstance(ref.get("turb_v"), (int, float)) and ref["turb_v"] > 0:
            return ref
    import mlstop
    return mlstop.interpolate_reference(refs, water_l, solute_g)


class BatchDb:
    """stirctl 이 쓰는 SQLite 에 짧게 붙었다 떨어집니다(WAL 이라 동시 접근 가능)."""

    def __init__(self, path: str) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(Path(self.path)), timeout=3)
        con.execute("PRAGMA busy_timeout=3000")
        return con

    def progress(self, batch_id: str) -> Dict[str, Any]:
        """최근 판정 상태, 판정 줄 수, 완료 후보(있으면 verified)."""
        try:
            with closing(self._connect()) as con, con:
                row = con.execute("SELECT state, seq FROM decision_log WHERE batch_id = ? "
                                  "ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
                cand = con.execute("SELECT detail_json FROM events WHERE batch_id = ? AND event_type = 'candidate' "
                                   "ORDER BY id LIMIT 1", (batch_id,)).fetchone()
        except sqlite3.Error:
            return {"state": None, "seq": None, "candidate": None}
        candidate = None
        if cand is not None:
            try:
                candidate = json.loads(cand[0] or "{}")
            except ValueError:
                candidate = {}
        return {"state": row[0] if row else None, "seq": row[1] if row else None, "candidate": candidate}

    def channel_stats(self, batch_id: str, channel: str) -> Optional[Dict[str, float]]:
        try:
            with closing(self._connect()) as con:
                row = con.execute("SELECT MIN(value), MAX(value), AVG(value), COUNT(*) FROM readings WHERE batch_id = ? "
                                  "AND channel = ? AND status = 'OK' AND value IS NOT NULL", (batch_id, channel)).fetchone()
        except sqlite3.Error:
            return None
        if not row or not row[3]:
            return None
        return {"min": float(row[0]), "max": float(row[1]), "avg": float(row[2]), "n": int(row[3])}

    def channel_stats_until(self, batch_id: str, channel: str, until_elapsed_s: float) -> Optional[Dict[str, float]]:
        """배치 시작~until_elapsed_s 구간(초기 흔들림 기준값)의 min/max/avg/n."""
        try:
            with closing(self._connect()) as con:
                row = con.execute("SELECT MIN(value), MAX(value), AVG(value), COUNT(*) FROM readings WHERE batch_id = ? "
                                  "AND channel = ? AND status = 'OK' AND value IS NOT NULL AND elapsed_s <= ?",
                                  (batch_id, channel, float(until_elapsed_s))).fetchone()
        except sqlite3.Error:
            return None
        if not row or not row[3]:
            return None
        return {"min": float(row[0]), "max": float(row[1]), "avg": float(row[2]), "n": int(row[3])}

    def window_stats(self, batch_id: str, channel: str, seconds: float,
                     now: Optional[float] = None) -> Optional[Dict[str, float]]:
        """최근 seconds 초 창의 min/max/avg/n (지금 값 기준 퓨전 판정용)."""
        now = time.monotonic() if now is None else float(now)
        try:
            with closing(self._connect()) as con:
                row = con.execute("SELECT MIN(value), MAX(value), AVG(value), COUNT(*) FROM readings WHERE batch_id = ? "
                                  "AND channel = ? AND status = 'OK' AND value IS NOT NULL AND monotonic_s >= ?",
                                  (batch_id, channel, now - float(seconds))).fetchone()
        except sqlite3.Error:
            return None
        if not row or not row[3]:
            return None
        return {"min": float(row[0]), "max": float(row[1]), "avg": float(row[2]), "n": int(row[3])}

    def latest_temp(self, batch_id: str, max_age_s: float = 10.0, now: Optional[float] = None) -> Optional[float]:
        """readings 의 최근 temp_c 3개 평균(max_age_s 보다 오래된 값은 버림). 없으면 None."""
        now = time.monotonic() if now is None else float(now)
        try:
            with closing(self._connect()) as con:
                rows = con.execute("SELECT value FROM readings WHERE batch_id = ? AND channel = 'temp_c' "
                                   "AND status = 'OK' AND value IS NOT NULL AND monotonic_s >= ? "
                                   "ORDER BY id DESC LIMIT 3", (batch_id, now - float(max_age_s))).fetchall()
        except sqlite3.Error:
            return None
        values = [float(r[0]) for r in rows]
        return sum(values) / len(values) if values else None

    def window_values(self, batch_id: str, channel: str, seconds: float,
                      now: Optional[float] = None) -> List[Any]:
        """최근 seconds 초 [(경과 초, 값)] — AI 특징(기울기)용."""
        now = time.monotonic() if now is None else float(now)
        try:
            with closing(self._connect()) as con:
                rows = con.execute("SELECT elapsed_s, value FROM readings WHERE batch_id = ? AND channel = ? "
                                   "AND status = 'OK' AND value IS NOT NULL AND monotonic_s >= ? ORDER BY id",
                                   (batch_id, channel, now - float(seconds))).fetchall()
        except sqlite3.Error:
            return []
        return [(float(r[0] or 0), float(r[1])) for r in rows]

    def cycle_points(self, batch_id, since, now):
        with closing(self._connect()) as con:
            return con.execute(
                "SELECT monotonic_s, CASE WHEN status='OK' THEN value END FROM readings "
                "WHERE batch_id=? AND channel='turbidity_top' AND monotonic_s>=? AND monotonic_s<? "
                "ORDER BY monotonic_s, id", (batch_id, since, now)).fetchall()

    def latest_value(self, batch_id: str, channel: str, n: int = 3) -> Optional[float]:
        """채널의 최근 n개 정상 값 평균(잡음 줄이기). 없으면 None."""
        try:
            with closing(self._connect()) as con:
                rows = con.execute("SELECT value FROM readings WHERE batch_id = ? AND channel = ? AND status = 'OK' "
                                   "AND value IS NOT NULL ORDER BY id DESC LIMIT ?", (batch_id, channel, n)).fetchall()
        except sqlite3.Error:
            return None
        values = [float(r[0]) for r in rows]
        return sum(values) / len(values) if values else None

    def add_event(self, batch_id: str, event_type: str, elapsed_s: float, detail: Dict[str, Any]) -> None:
        try:
            with closing(self._connect()) as con, con:
                con.execute("INSERT INTO events (batch_id, event_type, at_utc, monotonic_s, elapsed_s, detail_json) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (batch_id, event_type, utc_now_iso(), time.monotonic(), round(elapsed_s, 3),
                             json.dumps(detail, ensure_ascii=False)))
        except sqlite3.Error:
            pass

    def add_temp(self, batch_id: str, seq: int, elapsed_s: float, value: float, raw: str) -> None:
        self.add_reading(batch_id, seq, elapsed_s, "temp_c", value, "°C", raw)

    def add_reading(self, batch_id: str, seq: int, elapsed_s: float, channel: str, value: float,
                    unit: str, raw: Any = None) -> None:
        try:
            with closing(self._connect()) as con, con:
                con.execute("INSERT INTO readings (batch_id, seq, channel, collected_at_utc, monotonic_s, elapsed_s, "
                            "raw_json, value, unit, status, error_detail) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OK', NULL)",
                            (batch_id, seq, channel, utc_now_iso(), time.monotonic(), round(elapsed_s, 3),
                             json.dumps(raw), value, unit))
        except sqlite3.Error:
            pass

    def set_final_status(self, batch_id: str, status: str) -> None:
        try:
            with closing(self._connect()) as con, con:
                con.execute("UPDATE batches SET final_status = ? WHERE batch_id = ?", (status, batch_id))
        except sqlite3.Error:
            pass


class AutoControl:
    """배치 하나의 속도 계획과 자동 정지. step() 을 에이전트 주기마다 부릅니다."""

    def __init__(self, *, pwm: Any, db: Any, settings: Dict[str, Any], temp: Any = None, power: Any = None,
                 clock: Callable[[], float] = time.monotonic, log: Callable[[str], None] = print,
                 settings_loader: Optional[Callable[[], Dict[str, Any]]] = None,
                 model_path: Optional[str] = None,
                 on_summary: Optional[Callable[[str, Dict[str, Any]], None]] = None) -> None:
        self.settings_loader = settings_loader
        self.on_summary = on_summary   # 실험 요약을 쓴 뒤 호출(맹물 값 저장 · 기준값 자동 만들기)
        self.model_path = model_path   # AI 모드 지도학습 모델(mlstop.py). 없으면 AI = RULE + 감속   # 배치마다 설정을 다시 읽음(화면에서 바꾼 값 반영)
        self.pwm = pwm
        self.db = db
        self.s = settings
        self.temp = temp
        self.power = power          # 아두이노 INA226 전력(W). 없으면 정격 W × 시간으로 추정
        self._clock = clock
        self._log = log
        self.reset()

    def reset(self) -> None:
        self.batch_id = None  # type: Optional[str]
        self.cycle = None
        self.shape = None  # type: Optional[Dict[str, Any]]   # 양 모르는 AI(모양): 한계·상태
        self.cycle_quality = None  # type: Optional[str]   # 회차 AI: 정지 후 30초 확인 결과(ok/fail)
        self.stop_pending = lambda: False
        self.purpose = ""
        self.settle_near_since = None  # type: Optional[float]
        self.settled_at = None  # type: Optional[float]
        self.settle_diff = None  # type: Optional[float]
        self.last_power_t = None  # type: Optional[float]
        self.energy_meas_wh = 0.0
        self.power_samples = 0
        self.power_sum_w = 0.0
        self.power_on_samples = 0
        self.power_max_w = 0.0
        self.mode = "rule"
        self.started = 0.0
        self.slowed = False
        self.stop_sent = False
        self.stop_ok = False
        self.stop_reason = None  # type: Optional[str]
        self.stopped_at = None  # type: Optional[float]
        self.last_seq = None  # type: Optional[int]
        self.last_seq_change = 0.0
        self.stale_warned = False
        self.last_keepalive = None  # type: Optional[float]
        self.last_temp_t = None  # type: Optional[float]
        self.material = None  # type: Optional[str]
        self.candidate_at = None  # type: Optional[float]
        self.summary_written = False
        self.payload = {}  # type: Dict[str, Any]
        self.phase = "run"             # run → verify(멈추고 확인) ⇄ restir(다시 돌림) → done
        self.restirs = 0
        self.last_on_value = None  # type: Optional[float]
        self.ref_value = None  # type: Optional[float]
        self.phase_started = 0.0
        self.first_stop_at = None  # type: Optional[float]
        self.extra_on_s = 0.0
        # RUNNING 일시정지: 같은 실험 안에서 모터만 끄고 켬
        self.model = None  # type: Optional[Dict[str, Any]]
        self.ml_prob = None  # type: Optional[float]
        self.ml_streak = 0
        self.ml_sample_at = None
        self.ml_stopped = False
        self.ml_restir_stops = 0
        self.recheck_failed = False        # 멈춘 뒤 확인에서 변했는데 다시 교반을 못 함(품질 미달)
        self.stop_reach_ok = None  # type: Optional[bool]   # 멈춘 순간 도달률 95~105 % 인가(합격 조건)
        self.stop_reach = None  # type: Optional[float]
        self.motor_stops = 0                # 모터가 멈춘 횟수(PAUSE · 자동 정지 · 다시 교반 뒤 정지)
        self.ref = None  # type: Optional[Dict[str, Any]]
        self.ref_ok_since = None  # type: Optional[float]
        self.ref_detail = None  # type: Optional[Dict[str, Any]]
        self.powder_at = None  # type: Optional[float]        # [가루 넣음] 시각(clock)
        self.powder_on_s = 0.0                                 # 그때까지 돈 시간(최소 시간은 그 뒤부터)
        self.clear_v = None  # type: Optional[float]
        self.clear_source = None  # type: Optional[str]
        self.paused = False
        self.paused_at = None  # type: Optional[float]
        self.pause_total_s = 0.0
        self.pauses = 0
        self.resumes = 0
        # 센서 퓨전 상태 (배치마다 초기화)
        self._power_win = deque()  # type: deque
        self._base_turb = None  # type: Optional[float]
        self._base_ready = False
        self._last_speed_change_t = None  # type: Optional[float]
        self.saturated = False
        self.fusion_ready_at = None  # type: Optional[float]
        self._last_fusion_event_t = None  # type: Optional[float]
        self._last_fusion_detail = None  # type: Optional[Dict[str, Any]]
        self._sat_logged = False
        self.fusion_bypassed = False

    # 시작 세기: ai 는 빠르게, 나머지는 웹에서 고른 값
    def start_pct(self, payload: Dict[str, Any]) -> Any:
        if payload.get("control_mode") == "ai" and not payload.get("cycle_ai"):
            return self.s["high_pct"]
        return payload.get("target_rpm_pct", 60)

    def begin(self, batch_id: str, payload: Dict[str, Any], cycle_plan=None) -> None:
        self.reset()
        self.batch_id = batch_id
        self.mode = payload.get("control_mode", "rule")
        self.purpose = str(payload.get("purpose") or "")      # "", "clear"(맹물), "reference"(기준)
        self.material = payload.get("material")
        self.payload = dict(payload)
        self.settle_near_since = None  # type: Optional[float]
        self.settled_at = None  # type: Optional[float]
        self.settle_diff = None  # type: Optional[float]
        if self.settings_loader is not None:
            try:
                self.s = self.settings_loader()
            except Exception as error:  # 설정 파일이 잠깐 깨져도 직전 값으로 계속
                self._log("설정 다시 읽기 실패(이전 값 사용): {}".format(error))
        self.started = self._clock()
        self.last_seq_change = self.started
        self.stale_warned = False
        self.last_keepalive = self.started
        if self.mode == "ai" and payload.get("shape_ai"):
            import shape_ai
            lim = shape_ai.limits(self.model_path)
            model = shape_ai.load(self.model_path)
            early = (model or {}).get("early_limits", {})
            recipe = shape_ai.recipe_key(payload)
            self.shape = {"early_limit": early.get(recipe, early.get("all", lim["drift"])),
                          "recipe_limit": recipe in early, "limits": lim, "learned": bool(model and model.get("learned")),
                          "clf": (model or {}).get("clf"), "clf_info": (model or {}).get("clf_info"), "p": None,
                          "runs": (model or {}).get("runs", 0), "hold_since": None, "f": None,
                          "human_stop_s": (model or {}).get("human_stop_s"),
                          "a": None, "drift": None, "quality": None,
                          "message": "섞이는 중 (최소 {:.0f}초)".format(shape_ai.MIN_STIR)}
            self.db.add_event(batch_id, "shape_started", 0.0, {"limits": lim, "learned": self.shape["learned"]})
            return
        if self.mode == "ai" and payload.get("cycle_ai"):
            import cycle_ai
            profile = cycle_plan or cycle_ai.plan(self.model_path, payload, self.s)
            self.cycle = cycle_ai.Policy(profile, self.started)
            self.db.add_event(batch_id, "cycle_started", 0.0, self.cycle.view())
            # 합격 판정(도달률 95~105% + 정지 후 30초 변화)은 RULE 과 같은 기준값으로 따로 확인
            cw = self.s.get("clear_water_v")
            if isinstance(cw, (int, float)):
                self.clear_v, self.clear_source = float(cw), "saved"
            self.ref = find_reference(self.s.get("references"), payload.get("water_l"), payload.get("solute_g"))
            if self.ref is None:
                self.db.add_event(batch_id, EV_REF_MISSING, 0.0, {"water_l": payload.get("water_l"),
                                                                  "solute_g": payload.get("solute_g")})
            return
        if self.mode == "ai":
            try:
                import mlstop
                self.model = mlstop.load(self.model_path)
            except Exception as error:   # 모델이 깨져도 교반은 RULE 방식으로 계속
                self._log("AI 모델 읽기 실패(RULE 방식으로): {}".format(error))
                self.model = None
            if self.model is None:
                self.db.add_event(batch_id, EV_ML_MISSING, 0.0, {"message": "학습된 모델 없음 → RULE 판정 + 감속"})
        cw = self.s.get("clear_water_v")
        if isinstance(cw, (int, float)):
            self.clear_v, self.clear_source = float(cw), "saved"
        if self.mode == "settle":
            self.db.add_event(batch_id, "settle_started", 0.0, {"seconds": self.settle_total_s(), "clear_v": self.clear_v})
            return
        if self.mode in ("rule", "ai", "timed", "fixed") and not self.purpose:   # RUNNING 은 화면 표시용(정지 안 함)
            self.ref = find_reference(self.s.get("references"), payload.get("water_l"), payload.get("solute_g"))
            if self.ref is not None:
                self.db.add_event(batch_id, EV_REF_USED, 0.0, {
                    "turb_v": self.ref.get("turb_v"), "drift_v": self.ref.get("drift_v"), "n": self.ref.get("n"),
                    "water_l": self.ref.get("water_l"), "solute_g": self.ref.get("solute_g"),
                    "reach_pct": float(self.s["ref_reach_pct"]), "allow_v": self._ref_allow(),
                    "steady_s": float(self.s["ref_steady_s"]), "hold_s": float(self.s["ref_hold_s"]),
                    "clear_v": self.clear_v, "interpolated": bool(self.ref.get("interpolated")),
                    "from_g": self.ref.get("from_g")})
            elif payload.get("solute_g"):
                self.db.add_event(batch_id, EV_REF_MISSING, 0.0, {"water_l": payload.get("water_l"),
                                                                  "solute_g": payload.get("solute_g")})
            if self.mode == "ai" and self.model is not None and self.ref is None:
                self.model = None                # AI 는 도달률을 보므로 기준값이 있어야 함
                self.db.add_event(batch_id, EV_ML_MISSING, 0.0, {"message": "이 양의 기준값 없음 → RULE 판정 + 감속"})

    @property
    def active(self) -> bool:
        return self.batch_id is not None

    def _elapsed(self) -> float:
        return self._clock() - self.started

    def _stop(self, reason: str, detail: Dict[str, Any]) -> None:
        if self.stop_sent:
            return
        self.stop_sent = True                      # 배치당 한 번
        self.stop_reason = reason
        self.stopped_at = self._clock()
        elapsed = self._elapsed()
        self.db.add_event(self.batch_id, EV_STOP_REQUESTED, elapsed,
                          dict(detail, reason=reason, actuator="arduino_pwm", mode=self.mode))
        self.stop_ok = self._motor_off()
        if self.stop_ok:
            self.motor_stops += 1
            self.db.add_event(self.batch_id, EV_STOP_CONFIRMED, elapsed,
                              {"method": "pwm_ack", "reason": reason})
        else:
            self.db.add_event(self.batch_id, EV_STOP_UNCONFIRMED, elapsed,
                              {"reason": "pwm_stop_failed",
                               "message": "우노가 정지 응답을 주지 않았습니다. 모터 전원을 직접 확인하세요."})
        self._log("자동 정지({}) → {}".format(reason, "확인" if self.stop_ok else "응답 없음"))
        self.first_stop_at = self.stopped_at
        if self._recheck_enabled(reason):
            self._begin_verify()

    # ------------------------------------------------------------------ #
    # 멈춘 뒤 다시 확인 → 필요하면 다시 돌리기
    # ------------------------------------------------------------------ #
    def _no_material(self) -> Optional[Dict[str, Any]]:
        """교반 내내 센서가 거의 안 움직였거나 맑은 물 값 근처면 '섞을 재료 없음' 근거를 돌려줍니다."""
        channel = self._recheck_channel()
        stats = getattr(self.db, "channel_stats", None)
        if channel is None or stats is None:
            return None
        st = stats(self.batch_id, channel)
        if not st or st["n"] < 5:
            return None
        spread = st["max"] - st["min"]
        if self._is_saturated(float(st["avg"])):
            return None                  # 진한 용액(센서 포화)을 '맑은 물'로 오판하지 않음
        min_v = self.s.get("no_material_min_v")
        if min_v is not None and float(st["avg"]) < float(min_v):
            return None                  # 맑은 물 대역 밖(더 탁함) → 재료 없음 아님
        clear = self.s.get("clear_water_v")
        if clear is not None and abs(st["avg"] - float(clear)) <= float(self.s.get("clear_water_margin") or 0.2):
            return {"reason": "no_material", "why": "clear_water", "avg": round(st["avg"], 4),
                    "clear_water_v": float(clear), "channel": channel}
        if spread < float(self.s.get("no_material_range") or 0.0):
            return {"reason": "no_material", "why": "flat", "range": round(spread, 4), "channel": channel}
        return None

    def _recheck_channel(self) -> Optional[str]:
        return RECHECK_CHANNEL.get(str(self.material or ""))

    def _recheck_enabled(self, reason: str) -> bool:
        if self.mode == "timed":                   # 고정 시간: 다시 교반 없이 30초 확인만(합격/불합격 기록)
            return reason == "fixed_time" and self.stop_ok and hasattr(self.db, "latest_value") \
                and self._recheck_channel() is not None
        return (reason == "mix_complete" and self.stop_ok and self.mode in ("rule", "ai")
                and hasattr(self.db, "latest_value")
                and (self._max_restirs() > 0 or (self.mode == "ai" and self.model is not None)) and self._recheck_channel() is not None)

    def _begin_verify(self) -> None:
        self.phase = "verify"
        self.phase_started = self._clock()
        self.ref_value = self.db.latest_value(self.batch_id, self._recheck_channel())
        self.stop_reach_ok, self.stop_reach = self._reach_ok(self.ref_value)
        self.db.add_event(self.batch_id, EV_RECHECK, self._elapsed(), {
            "channel": self._recheck_channel(), "ref": self.ref_value,
            "seconds": self._verify_s(), "delta": self._verify_delta(),
            "reach_rate": None if self.stop_reach is None else round(self.stop_reach, 1),
            "reach_ok": self.stop_reach_ok, "restirs": self.restirs})
        self._log("멈춘 뒤 확인 {}초 (기준 {} = {})".format(self._verify_s(), self._recheck_channel(),
                                                       None if self.ref_value is None else round(self.ref_value, 3)))

    def _verify_step(self, now: float) -> None:
        within_time = (now - self.started) < float(self.s["max_run_seconds"])
        restart_prob = None
        if self.mode == "ai" and self.model is not None:
            import mlstop
            age = now - self.phase_started
            early = age < mlstop.CHECK_S
            restart_model = self.model.get("restart_model")
            if early and (age < 2 * mlstop.PAIR_S or not restart_model or not within_time
                          or self.restirs >= self._max_restirs()):
                return
            start = self.phase_started - self.started
            history = self.db.window_values(self.batch_id, self._recheck_channel(),
                                            now-self.phase_started+1, now=now)
            result = mlstop.stopped_window(history, start, now - self.started, self.clear_v,
                                           self.ref.get("turb_v"), self.s["ref_reach_pct"], self._verify_delta())
            if early:
                if result is None or result["passed"]:
                    return
                restart_prob = mlstop.predict(restart_model, mlstop.restart_features(result))
                if not (mlstop.THRESHOLD <= restart_prob <= 1.0):
                    return
            if result is None:
                self.phase = "done"
                self.recheck_failed = True
                self.stop_reason = "sensor_stale"
                return
            self.ref_value, value = result["first"], result["last"]
            self.stop_reach = result["reach_rate"]
            drift = result["drift"]
            failed = not result["passed"]
        else:
            value = self.db.latest_value(self.batch_id, self._recheck_channel())
            if self.ref_value is None:
                self.ref_value = value
            drift = None if value is None or self.ref_value is None else abs(value - self.ref_value)
            if drift is not None and self.stop_reach_ok is False:
                drift = max(drift, self._verify_delta() + 1e-6)   # 멈춘 순간 도달률 95~105% 밖 → 불합격(바닥에 깔림 등)
            failed = drift is not None and drift > self._verify_delta()
        if failed and \
                self.restirs < self._max_restirs() and within_time:
            restart_at = self._elapsed()
            applied = self.pwm.set_speed(self.start_pct(self.payload))
            self.restirs += 1
            self.db.add_event(self.batch_id, EV_RESTIR, restart_at, {
                "restart_prob": restart_prob,
                "count": self.restirs, "ref": self.ref_value, "value": value, "drift": round(drift, 4),
                "reach_rate": None if self.stop_reach is None else round(self.stop_reach, 1),
                "seconds": float(self.s["restir_seconds"]), "ok": applied is not None})
            self._log("센서 값이 {:.3f} 바뀜 → 덜 섞임, 다시 교반 {}회째".format(drift, self.restirs))
            if applied is not None:
                self.phase = "restir"
                self.phase_started = now
                self.candidate_at = None
                self.ml_streak = 0
            return
        if failed and self.mode in ("rule", "ai") and within_time:
            # 다시 교반을 다 써도 변함 → '실패(재교반 최대 도달)' 로 끝(다 섞임으로 기록하지 않음)
            self.phase = "done"
            self.stop_reason = "restir_limit"
            self.db.add_event(self.batch_id, EV_RESTIR_LIMIT, self._elapsed(), {
                "value": value, "ref": self.ref_value, "drift": round(drift, 4), "restirs": self.restirs,
                "max_restirs": self._max_restirs()})
            self._log("다시 교반 {}회 다 씀 → 재교반 최대 도달로 끝".format(self.restirs))
            return
        if failed:
            self.recheck_failed = True     # RULE: 다시 교반을 다 써도 변함 → 멈춤은 그대로, 품질만 미달로 기록
        if now - self.phase_started >= self._verify_s():
            self.phase = "done"
            self.db.add_event(self.batch_id, EV_RECHECK_OK, self._elapsed(), {
                "value": value, "ref": self.ref_value, "restirs": self.restirs, "passed": not self.recheck_failed,
                "reach_rate": None if self.stop_reach is None else round(self.stop_reach, 1)})
            self._log("확인 끝: 다 섞인 상태 유지 (다시 교반 {}회)".format(self.restirs))

    def _quality(self) -> Optional[str]:
        """에너지 비교에 쓸 수 있나: ok = 다 섞임 확인됨(다시 교반 포함), fail = 품질 미달, None = 해당 없음."""
        if self.shape is not None:
            return self.shape["quality"] or "fail"
        if self.cycle is not None:
            # 회차 일치 자체는 품질이 아님 → 정지 후 30초 확인(RULE 과 같은 합격 기준)을 통과해야 ok
            if self.ref is None:
                return None
            return self.cycle_quality or "fail"
        reason = self.stop_reason or "manual_or_exit"
        if reason == "no_material" or self.purpose == "clear" or self.mode == "settle":
            return None
        if self.mode == "fixed":                  # RUNNING: 작업자가 보고 판단한 것이 기준
            return "fail" if reason == "sensor_stale" else "ok"
        if self.mode == "timed":
            return "ok" if reason == "fixed_time" and self.stop_ok and not self.recheck_failed \
                and self.phase == "done" else "fail"
        if reason != "mix_complete" or self.recheck_failed or not self.stop_ok:
            return "fail"
        return "ok"

    def _verify_s(self) -> float:
        if self.mode == "ai" and self.model is not None:
            import mlstop
            return mlstop.CHECK_S
        if self.ref is not None:
            return float(self.s["ref_check_s"])
        return self._recheck_s()

    def _verify_delta(self) -> float:
        """멈춘 뒤 허용 변화(V). 기준값이 있으면 '기준 실험 때 변한 만큼 × 1.5' (무거운 가루는 원래 가라앉음)."""
        if self.mode == "ai" and self.model is not None and self.ref:
            import mlstop
            return mlstop.drift_allow(self.ref.get("drift_v"), self.s["ref_drift_factor"], self.s["ref_drift_min_v"])
        if self.ref is not None and self.ref.get("drift_v") is not None:
            return max(float(self.ref["drift_v"]) * float(self.s["ref_drift_factor"]), float(self.s["ref_drift_min_v"]))
        return float(self.s["recheck_delta"])

    def mark_powder(self) -> Dict[str, Any]:
        """[가루 넣음]: 직전 10초 탁도 평균 = 이번 실험 맹물 값. 최소 교반 시간은 지금부터 셈."""
        if not self.active or self.stop_sent:
            return {"ok": False, "message": "교반 중일 때만 누를 수 있습니다."}
        if self.powder_at is not None:
            return {"ok": False, "message": "이미 가루 넣음을 눌렀습니다."}
        now = self._clock()
        ch = self._recheck_channel()
        reader = getattr(self.db, "window_values", None)
        vals = [v for _, v in reader(self.batch_id, ch, POWDER_CLEAR_S, now=now)] if ch and reader else []
        if len(vals) >= 3:
            self.clear_v, self.clear_source = sum(vals) / len(vals), "this_run"
        self.powder_at = now
        self.powder_on_s = self._on_s(now)
        self.ref_ok_since = None
        detail = {"clear_v": None if self.clear_v is None else round(self.clear_v, 4),
                  "clear_source": self.clear_source, "n": len(vals), "on_s": round(self.powder_on_s, 1)}
        self.db.add_event(self.batch_id, EV_POWDER, now - self.started, detail)
        self._log("가루 넣음: 맹물 {} V ({})".format(detail["clear_v"], self.clear_source))
        return dict(detail, ok=True)

    def reach_rate(self, now_v: float) -> Optional[float]:
        """도달률 %. 맹물 값이 없거나 기준과 같으면 None."""
        if self.ref is None or self.clear_v is None:
            return None
        ref_v = float(self.ref.get("turb_v") or 0.0)
        span = self.clear_v - ref_v
        if abs(span) < 1e-6:
            return None
        return (self.clear_v - now_v) / span * 100.0

    def _reach_ok(self, value: Optional[float]):
        """멈춘 순간 값이 기준값에 도달했나: (True/False/None, 도달률). 기준값 없으면 (None, None)."""
        if self.ref is None or value is None:
            return None, None
        tol = float(self.s["ref_reach_pct"])
        rate = self.reach_rate(value)
        if rate is not None:
            return abs(rate - 100.0) <= tol, rate
        ref_v = float(self.ref.get("turb_v") or 0.0)
        if ref_v <= 0:
            return None, None
        return abs(value - ref_v) / ref_v * 100.0 <= tol, None

    def _ref_allow(self) -> float:
        """안정 허용폭: 기준 실험(다 섞였을 때) 10초 흔들림 × 1.5. 없으면 설정값(turbidity_max_range)."""
        noise = None if self.ref is None else self.ref.get("noise_v")
        if isinstance(noise, (int, float)) and noise > 0:
            return max(float(noise) * float(self.s["ref_noise_factor"]), 0.005)
        return self._turb_max_range()

    def _ref_step(self, elapsed: float) -> bool:
        """기준값 판정. True 면 이번 주기에 정지."""
        ch = self._recheck_channel()
        reader = getattr(self.db, "window_values", None)
        ref_v = float(self.ref.get("turb_v") or 0.0)
        if not ch or reader is None or ref_v <= 0:
            return False
        now = self._clock()
        win = [v for _, v in reader(self.batch_id, ch, float(self.s["ref_steady_s"]), now=now)]
        if len(win) < 5:
            self.ref_ok_since = None
            return False
        mean_now = sum(win[-3:]) / len(win[-3:])
        rate = self.reach_rate(mean_now)
        tol = float(self.s["ref_reach_pct"])
        if rate is not None:
            reached = abs(rate - 100.0) <= tol
        else:                                            # 맹물 값 없음 → 기준값 ±tol %
            reached = abs(mean_now - ref_v) / ref_v * 100.0 <= tol
        spread = max(win) - min(win)
        allow = self._ref_allow()
        on_s = self._on_s(now) - self.powder_on_s       # 가루 넣은 뒤 돈 시간
        min_on = self._ref_min_stir()
        ok = on_s >= min_on and reached and spread <= allow
        self.ref_detail = {"ref_v": round(ref_v, 4), "now_v": round(mean_now, 4),
                           "reach_rate": None if rate is None else round(rate, 1), "spread_v": round(spread, 4),
                           "allow_v": round(allow, 4), "on_s": round(on_s, 1), "min_stir_s": round(min_on, 1),
                           "clear_v": None if self.clear_v is None else round(self.clear_v, 4),
                           "clear_source": self.clear_source}
        if not ok:
            self.ref_ok_since = None
            return False
        if self.ref_ok_since is None:
            self.ref_ok_since = now
        if now - self.ref_ok_since < float(self.s["ref_hold_s"]):
            return False
        self._stop("mix_complete", dict(self.ref_detail, by="reference", hold_s=round(now - self.ref_ok_since, 1)))
        return True

    def _motor_off(self) -> bool:
        """실험 중 모터 끄기(자동 정지·멈추고 확인·PAUSE): 기록(stirctl)은 살려 두고 끔. 안 되면 마지막에만 기록 연결을 비움."""
        soft = getattr(self.pwm, "stop_keep_reading", None)
        return bool(soft() if soft is not None else self.pwm.stop())

    def _running_manual(self) -> bool:
        """RUNNING(작업자 판단) 본 실험: 맹물·기준이 아닌 fixed 모드."""
        return self.mode == "fixed" and not self.purpose and not self.s.get("fixed_auto_stop")

    def _keep_motor_on(self, now: float) -> None:
        """모터가 돌아야 하는 동안 '켜기'를 주기적으로 다시 보냄(ADAM DO 가 혼자 꺼지는 것 방지)."""
        every = float(self.s.get("motor_keepalive_s") or 0.0)
        keep = getattr(self.pwm, "keepalive", None)
        if every <= 0 or keep is None or self.paused or (self.stop_sent and self.phase != "restir"):
            return
        if self.last_keepalive is not None and now - self.last_keepalive < every:
            return
        self.last_keepalive = now
        if not keep():
            self.db.add_event(self.batch_id, EV_KEEPALIVE_FAILED, now - self.started, {})

    def _recheck_s(self) -> float:
        if self.mode == "ai" and self.s.get("ai_recheck_seconds") is not None:
            return float(self.s["ai_recheck_seconds"])
        return float(self.s["recheck_seconds"])

    def _max_run_applies(self) -> bool:
        """최대 시간(max_run_seconds) 자동 정지: RULE/AI 만. RUNNING(작업자 판단)은 사람이 멈춤(비상정지는 그대로)."""
        if self.mode == "fixed":
            return bool(self.s.get("fixed_max_run"))
        return True

    def _max_restirs(self) -> int:
        """RULE·AI 같은 횟수(공평 비교). ai_max_restirs 를 따로 넣었을 때만 AI 가 다름."""
        if self.mode == "timed":
            return 0
        value = self.s.get("ai_max_restirs") if self.mode == "ai" else None
        return int(self.s.get("max_restirs") or 0) if value is None else int(value)

    def _restir_step(self, now: float) -> None:
        over = (now - self.started) >= float(self.s["max_run_seconds"])
        ran = now - self.phase_started
        by_ml = None
        if self.mode == "ai" and self.model is not None and not over:
            # AI: 최소 시간은 무조건 돌리고, 그 뒤엔 모델이 '지금 멈추면 유지' 라고 할 때 멈춤
            ready = self._ml_ready(self._on_s(now), self._elapsed())
            if ran < float(self.s.get("ai_min_restir_seconds") or 0.0):
                return
            if ready:
                by_ml = round(self.ml_prob or 0.0, 3)
            elif ran < float(self.s.get("ai_restir_max_seconds") or self.s["restir_seconds"]):
                return
        elif ran < float(self.s["restir_seconds"]) and not over:
            return
        self.extra_on_s += ran
        self.stop_ok = self._motor_off()
        self.stopped_at = now
        if self.stop_ok:
            self.motor_stops += 1
        detail = {"reason": "max_run_time" if over else "restir_done", "restirs": self.restirs, "mode": self.mode,
                  "restir_s": round(ran, 1)}
        if by_ml is not None:
            detail.update(by="ml", prob=by_ml)
            self.ml_restir_stops += 1
        self.db.add_event(self.batch_id, EV_STOP_REQUESTED if self.stop_ok else EV_STOP_UNCONFIRMED,
                          self._elapsed(), detail)
        if over or not self.stop_ok:
            self.phase = "done"
            return
        if self.s.get("dispersion") is not None and self.mode == "ai" and by_ml is None:
            self.phase = "done"
            self.stop_reason = "dispersion_unconfirmed"
            return
        self._begin_verify()

    def _record_temp(self, seq: Optional[int]) -> None:
        if self.temp is None:
            return
        latest = self.temp.latest()
        if latest is None:
            return
        value, at, raw = latest
        if self.last_temp_t is not None and at <= self.last_temp_t:
            return
        self.last_temp_t = at
        self.db.add_temp(self.batch_id, seq or 0, self._elapsed(), value, raw)

    def _record_power(self, seq: Optional[int]) -> None:
        if self.power is None:
            return
        latest = self.power.latest(max_age_s=5.0)
        if latest is None:
            return
        value, at, raw = latest
        if self.last_power_t is not None and at <= self.last_power_t:
            return
        motor_on = ((not self.stop_sent) or self.phase == "restir") and not self.paused
        if self.last_power_t is not None and motor_on:
            self.energy_meas_wh += max(0.0, value) * min(5.0, at - self.last_power_t) / 3600.0
        self.last_power_t = at
        self.power_samples += 1
        self.power_sum_w = getattr(self, "power_sum_w", 0.0) + (value if motor_on else 0.0)
        self.power_on_samples = getattr(self, "power_on_samples", 0) + (1 if motor_on else 0)
        self.power_max_w = max(getattr(self, "power_max_w", 0.0), value if motor_on else 0.0)
        self.db.add_reading(self.batch_id, seq or 0, self._elapsed(), "power_w", value, "W", raw)
        if motor_on and value is not None:       # 퓨전: 전력 안정도 창
            self._power_win.append((at, float(value)))
            horizon = at - float(self.s["power_window_seconds"])
            while self._power_win and self._power_win[0][0] < horizon:
                self._power_win.popleft()

    def _cycle_off(self, reason):
        now = self._clock()
        if self.phase == "restir":
            self.extra_on_s += now - self.phase_started
        if self.first_stop_at is None:
            self.first_stop_at = now
        self.stop_sent = True
        self.stopped_at = now
        self.last_on_value = self.cycle.recent
        self.stop_ok = self._motor_off()
        self.phase_started = self._clock()
        self.phase = "verify"
        self.motor_stops += int(self.stop_ok)
        detail = dict(self.cycle.view(), reason=reason)
        self.db.add_event(self.batch_id, EV_STOP_REQUESTED, now - self.started, detail)
        self.db.add_event(self.batch_id, EV_STOP_CONFIRMED if self.stop_ok else EV_STOP_UNCONFIRMED,
                          self._elapsed(), detail)
        if self.stop_ok:
            self.cycle.stopped(self.phase_started)

    def _shape_finish(self, reason):
        if self.stop_sent and self.phase == "restir":     # 다시 교반 중에 끝남 → 모터 끄기
            now = self._clock()
            self.extra_on_s += now - self.phase_started
            self.stopped_at = now
            self.stop_ok = self._motor_off()
            self.motor_stops += int(self.stop_ok)
        if not self.stop_sent:
            now = self._clock()
            self.stop_sent, self.stopped_at = True, now
            if self.first_stop_at is None:
                self.first_stop_at = now
            self.stop_ok = self._motor_off()
            self.motor_stops += int(self.stop_ok)
        self.stop_reason = reason if self.stop_ok else "motor_error"
        self.phase = "done"
        self.db.add_event(self.batch_id, "shape_finished", self._elapsed(), self.shape_view())
        return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": self.stop_ok}

    def shape_view(self):
        sh = self.shape or {}
        f = sh.get("f") or {}
        return {"policy": "shape_ai", "message": sh.get("message"), "limits": sh.get("limits"),
                "learned": sh.get("learned"), "runs": sh.get("runs"),
                "slope": None if f.get("slope") is None else round(f["slope"], 4),
                "spread": None if f.get("spread") is None else round(f["spread"], 4),
                "drift_10s": sh.get("drift_10s"), "drift_30s": sh.get("drift_30s"),
                "early_limit": sh.get("early_limit"), "recipe_limit": sh.get("recipe_limit"),
                "drift": sh.get("drift"), "quality": sh.get("quality"), "off": self.stop_sent and self.phase != "restir",
                "min_stir_s": sh.get("min_stir_s"), "temp_c": sh.get("temp_c"), "power_var": sh.get("power_var"),
                "restirs": self.restirs, "restir": self.phase == "restir",
                "human_stop_s": sh.get("human_stop_s"), "first_stop_s": self.candidate_at,
                "p": None if sh.get("p") is None else round(sh["p"], 3), "clf_info": sh.get("clf_info")}

    def _shape_step(self, now):
        """양 모르는 AI: 상부 탁도 '모양'(자기 값 대비 기울기·흔들림)이 작업자가 멈춘 때처럼 되면 정지.
        멈춘 뒤 30초 동안 탁도가 배운 한계보다 많이 변하면(가라앉음) 바로 다시 교반(최대 max_restirs 번)."""
        import shape_ai
        sh = self.shape
        if self.phase == "done":
            return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": self.stop_ok}
        if now - self.last_seq_change >= float(self.s["stale_decision_s"]):
            return self._shape_finish("sensor_stale")
        reader = getattr(self.db, "cycle_points", None)
        since = self.phase_started if self.phase == "restir" else self.started
        pts = [(t, v) for t, v in (reader(self.batch_id, max(since, now - shape_ai.WINDOW - 1), now + 0.001)
                                   if reader else []) if v is not None]
        stirring = not self.stop_sent or self.phase == "restir"
        if stirring:
            if now >= self.started + float(self.s["max_run_seconds"]):
                return self._shape_finish("max_run_time")
            self._keep_motor_on(now)
            if pts:
                self.last_on_value = pts[-1][1]
            f = shape_ai.features(pts, now)
            sh["f"] = f
            pscore, pinfo = self._power_stats(now)
            sh["power_var"] = pinfo.get("var")
            power_ok = True                      # 전력은 보조(기록·에너지용). 정지는 탁도 모양만으로 판단
            force = False
            if self.phase == "restir":
                age = now - self.phase_started
                # 짧게: 탁도 모양을 볼 최소 구간(10초)만 돌리고, 그 뒤 안정되면 바로 멈춤(껐다 켰다로 전력 절약)
                floor = max(float(self.s["ai_min_restir_seconds"]), shape_ai.WINDOW)
                if age < floor:
                    sh["message"] = "탁도가 움직여서 다시 교반 {}회 · {:.0f}/{:.0f}초".format(
                        self.restirs, age, floor)
                    return None
                if age >= min(float(self.s["ai_restir_max_seconds"]), shape_ai.RESTIR_MAX):
                    force = True                                              # 최대 30초 → 멈추고 다시 확인
                    sh["hold_since"] = now - shape_ai.HOLD
            else:
                # 물 온도: 차가우면 물이 끈적해 가루가 늦게 퍼짐 → 최소 교반 시간을 늘림(25 °C 기준, 최대 +30초)
                min_stir, tinfo = self._effective_min_stir()
                sh["min_stir_s"], sh["temp_c"] = max(shape_ai.MIN_STIR, min_stir), tinfo.get("temp_c")
                if now - self.started < sh["min_stir_s"]:
                    sh["message"] = "섞이는 중 (최소 {:.0f}초{})".format(
                        sh["min_stir_s"], "" if sh["temp_c"] is None else ", 물 {:.1f} °C".format(sh["temp_c"]))
                    return None
            sh["p"] = shape_ai.prob(sh["clf"], f, None)
            # 규칙 보조: 신경망이 망설여도 기준값으로 잔잔한 상태가 RULE_ASSIST 초 계속되면 섞였다고 봄
            if shape_ai.rule_mixed(f, sh["limits"]):
                sh["rule_since"] = sh.get("rule_since") or now
            else:
                sh["rule_since"] = None
            assist = sh["clf"] is not None and sh["rule_since"] is not None \
                and now - sh["rule_since"] >= shape_ai.RULE_ASSIST
            ok_now = shape_ai.mixed(f, sh["limits"], sh["clf"], None) or assist
            if self.phase == "restir" and not ok_now and sh.get("mixed_a") is not None:
                # 다시 교반: 처음 '섞였다'고 멈춘 때의 탁도로 돌아오면 바로 멈춤(모양 10초 기다리지 않음)
                last3 = [v for t, v in pts if t >= now - 3.0]
                if last3:
                    m3 = sum(last3) / len(last3)
                    if abs(m3 - sh["mixed_a"]) <= max(sh["limits"]["drift"] * sh["mixed_a"], shape_ai.ABS_V):
                        ok_now = True
            if not force and (not ok_now or not power_ok):
                sh["hold_since"] = None
                sh["message"] = "아직 탁도가 변하는 중" if power_ok else "모터 전력이 아직 출렁임"
                return None
            if assist and not shape_ai.mixed(f, sh["limits"], sh["clf"], None):
                sh["hold_since"] = now - shape_ai.HOLD                        # 이미 20초 잔잔 → 바로 멈춤
                sh["assisted"] = True
            if sh["hold_since"] is None:
                sh["hold_since"] = now
            sh["message"] = "섞인 모양 확인 중 {:.0f}/{:.0f}초".format(now - sh["hold_since"], shape_ai.HOLD)
            if now - sh["hold_since"] < shape_ai.HOLD:
                return None
            if self.phase == "restir":
                self.extra_on_s += now - self.phase_started
            else:
                self.candidate_at = now - self.started
                self.first_stop_at = now
            self.stop_sent, self.stopped_at = True, now
            self.stop_ok = self._motor_off()
            self.motor_stops += int(self.stop_ok)
            recent = [v for t, v in pts if t >= now - 2.0]
            sh["a"] = sum(recent) / len(recent) if recent else self.last_on_value
            if sh.get("mixed_a") is None:
                sh["mixed_a"] = sh["a"]               # 처음 섞였다고 본 탁도(다시 교반 뒤 돌아갈 목표)
            sh["drift_10s"] = sh["drift_30s"] = sh["early_pass"] = None
            sh["drift"], sh["hold_since"], sh["rule_since"] = None, None, None
            self.phase = "verify"
            hs = sh.get("human_stop_s")
            faster = "" if self.phase == "restir" or not hs else " · 사람 평균 {:.0f}초보다 {:.0f}초 {}".format(
                hs, abs(hs - self.candidate_at), "빠름" if self.candidate_at <= hs else "느림")
            sh["message"] = "{} → 멈추고 {:.0f}초 지켜보는 중{}".format(
                "규칙 보조로 섞였다고 판단(10초 잔잔)" if sh.pop("assisted", False) else "섞였다고 판단", shape_ai.CHECK,
                faster)
            self.db.add_event(self.batch_id, EV_STOP_REQUESTED, now - self.started, self.shape_view())
            self.db.add_event(self.batch_id, EV_STOP_CONFIRMED if self.stop_ok else EV_STOP_UNCONFIRMED,
                              self._elapsed(), self.shape_view())
            if not self.stop_ok:
                return self._shape_finish("motor_error")
            return None
        # 멈춘 뒤: 멈춘 순간(A) 대비 최근 2초 평균 변화 비율을 계속 봄
        a = sh["a"]
        recent = [v for t, v in pts if t >= now - 2.0]
        b = sum(recent) / len(recent) if recent else None
        if a is not None and b is not None and a >= shape_ai.MIN_LEVEL:
            sh["drift"] = round(abs(b - a) / a, 4)
            sh["drift_v"] = round(abs(b - a), 4)
        # restirs는 이미 재시작한 횟수. 세 번째부터 재시작 문턱만 한 번 높인다.
        factor = 1.5 if self.restirs >= 2 else 1.0
        restart_ratio = sh["limits"]["drift"] * factor
        restart_v = shape_ai.ABS_V * factor
        big = sh["drift"] is not None and sh["drift"] > restart_ratio \
            and (sh.get("drift_v") or 0.0) >= restart_v
        age = now - self.stopped_at
        if age >= shape_ai.EARLY_CHECK and sh["early_pass"] is None:
            change = shape_ai.early_change(pts, self.stopped_at, a)
            if change is not None:
                sh["drift_10s"] = change / a
                sh["early_pass"] = change < shape_ai.ABS_V or sh["drift_10s"] <= sh["early_limit"]
        if age >= shape_ai.CHECK and recent:
            sh["drift_30s"] = sh["drift"]
        if not big or age < shape_ai.RESTIR_WAIT:
            sh["over_since"] = None
        elif sh.get("over_since") is None:
            sh["over_since"] = now
        over = big and sh.get("over_since") is not None and now - sh["over_since"] >= shape_ai.RESTIR_SUSTAIN
        sh["message"] = "멈춘 뒤 지켜보는 중 {:.0f}/{:.0f}초{}".format(
            age, shape_ai.CHECK, "" if sh["drift"] is None else " · 변화 {:.1f}% (재교반 {:.1f}% 초과, {:.3f} V 이상)".format(
                sh["drift"] * 100, restart_ratio * 100, restart_v))
        cap = int(self.s.get("shape_max_restarts", shape_ai.MAX_RESTARTS))
        if big and age >= shape_ai.CHECK:
            over = True                       # 30초 확인 끝에 허용 % 초과 → 불합격 대신 다시 교반
        if over and self.restirs < cap and \
                now + shape_ai.WINDOW < self.started + float(self.s["max_run_seconds"]):
            if True:
                applied = self.pwm.set_speed(self.start_pct(self.payload))
                if applied is None or applied <= 0:
                    return self._shape_finish("motor_error")
                self.restirs += 1
                self.phase, self.phase_started, self.last_keepalive = "restir", now, now
                sh["hold_since"], sh["f"], sh["over_since"] = None, None, None
                self.db.add_event(self.batch_id, EV_RESTIR, self._elapsed(), dict(self.shape_view(), count=self.restirs))
                self._log("AI(모양): 멈춘 뒤 {:.1f}% 변함 → 다시 교반 {}회".format(sh["drift"] * 100, self.restirs))
                return None
        if age < shape_ai.CHECK:
            return None
        sh["quality"] = "ok" if sh["early_pass"] else "fail"
        if sh["early_pass"] is None:
            sh["message"] = "10초 초기 안정성 확인 실패(측정 부족)"
        else:
            sh["message"] = "10초 초기 안정성 {} · 변화 {:.1f}% (허용 {:.1f}%, 다시 교반 {}회)".format(
                "합격" if sh["early_pass"] else "불합격", sh["drift_10s"] * 100,
                sh["early_limit"] * 100, self.restirs)
        self.recheck_failed = sh["quality"] != "ok"
        self.db.add_event(self.batch_id, "shape_checked", self._elapsed(), self.shape_view())
        return self._shape_finish("shape_mixed")

    def _cycle_post_begin(self):
        """마지막 회차 일치 → 모터는 이미 꺼짐. RULE 과 같은 합격 확인(도달률 + 정지 후 30초 변화) 시작."""
        c = self.cycle
        self.phase = "cycle_post"
        c.message = "정지 후 {:.0f}초 합격 확인 중".format(float(self.s["ref_check_s"]))
        self.stop_reach_ok, self.stop_reach = self._reach_ok(self.last_on_value)
        self.ref_value = c.a
        self.db.add_event(self.batch_id, EV_RECHECK, self._elapsed(), {
            "seconds": float(self.s["ref_check_s"]), "delta": self._verify_delta(),
            "reach_rate": None if self.stop_reach is None else round(self.stop_reach, 1),
            "reach_ok": self.stop_reach_ok, "restirs": self.restirs, "policy": "cycle_ai"})

    def _cycle_post_step(self, now):
        if now - self.last_seq_change >= float(self.s["stale_decision_s"]):
            self.cycle_quality = "fail"
            return self._cycle_finish("sensor_stale")
        if now - (self.stopped_at or now) < float(self.s["ref_check_s"]):
            return None
        value = self.db.latest_value(self.batch_id, "turbidity_top")
        drift = None if value is None or self.ref_value is None else abs(value - self.ref_value)
        passed = (drift is not None and drift <= self._verify_delta() and self.stop_reach_ok is not False)
        self.recheck_failed = not passed
        self.cycle_quality = "ok" if passed else "fail"
        self.db.add_event(self.batch_id, "cycle_checked", self._elapsed(), {
            "drift": None if drift is None else round(drift, 4), "delta": self._verify_delta(),
            "value": value, "ref": self.ref_value, "restirs": self.restirs, "passed": passed,
            "reach_rate": None if self.stop_reach is None else round(self.stop_reach, 1), "policy": "cycle_ai"})
        self._log("회차 AI 확인 끝: {}".format("합격" if passed else "불합격"))
        return self._cycle_finish("cycle_matched")

    def _cycle_finish(self, reason):
        if reason == "cycle_matched" and self.phase != "cycle_post" and self.stop_ok and self.ref is not None:
            self._cycle_post_begin()
            return None
        if self.phase in ("run", "restir"):
            self._cycle_off(reason)
        self.stop_reason = reason if self.stop_ok else "cycle_motor_error"
        self.phase = "done"
        self.db.add_event(self.batch_id, "cycle_finished", self._elapsed(),
                          dict(self.cycle.view(), reason=self.stop_reason))
        return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": self.stop_ok}

    def _cycle_step(self, now):
        c = self.cycle
        if self.phase == "done":
            return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": self.stop_ok}
        if self.phase == "cycle_post":
            return self._cycle_post_step(now)
        deadline = self.started + float(self.s["max_run_seconds"])
        if now >= deadline:
            return self._cycle_finish("max_run_time")
        if now - self.last_seq_change >= float(self.s["stale_decision_s"]):
            return self._cycle_finish("sensor_stale")
        points = self.db.cycle_points(self.batch_id, max(c.since, now - 5.0), now)
        if any(v is None or self._is_saturated(v) for _, v in points):
            return self._cycle_finish("sensor_stale")
        action = c.decide(points, now, self.s)
        if self._clock() >= deadline:
            return self._cycle_finish("max_run_time")
        if action == "pause":
            self._cycle_off("cycle_pause")
            if not self.stop_ok:
                return self._cycle_finish("cycle_motor_error")
        elif action == "resume":
            if not self.stop_ok or self.restirs >= self._max_restirs() or not c.off:
                return self._cycle_finish("cycle_limit")
            if self.stop_pending() or self._clock() - c.last_valid > 1.5 or now - self.last_seq_change > 1.5:
                return self._cycle_finish("cycle_interrupted")
            if self._clock() + float(self.s["ai_min_restir_seconds"]) >= deadline:
                return self._cycle_finish("cycle_limit")
            requested = self._elapsed()
            self.stop_ok = False
            applied = self.pwm.set_speed(self.start_pct(self.payload))
            if applied is None or applied <= 0:
                self.stop_ok = self._motor_off()
                return self._cycle_finish("cycle_motor_error")
            self.restirs += 1
            self.phase_started = self.last_keepalive = self._clock()
            self.phase = "restir"
            self.db.add_event(self.batch_id, EV_RESTIR, requested, dict(c.view(), count=self.restirs))
            c.resumed(self.phase_started)
            if self.stop_pending() or self.phase_started >= deadline:
                return self._cycle_finish("cycle_interrupted")
        elif action:
            return self._cycle_finish(action)
        elif not c.off and now - c.last_valid <= 1.5 and not self.stop_pending():
            self._keep_motor_on(now)
        return None

    def step(self) -> Optional[Dict[str, Any]]:
        """배치를 끝낼 때가 되면 결과 dict 를, 아니면 None 을 돌려줍니다."""
        if not self.active:
            return None
        now = self._clock()
        info = self.db.progress(self.batch_id)
        seq = info.get("seq")
        if seq != self.last_seq:
            self.last_seq = seq
            self.last_seq_change = now
            if self.stale_warned:
                self.stale_warned = False
                self.db.add_event(self.batch_id, EV_SENSOR_BACK, now - self.started, {})
        self._record_temp(seq)
        self._record_power(seq)
        if not self.stop_sent and self.cycle is None:
            self._update_baseline(now - self.started)
        # 모터 칸(웹 센서 테스트): RPM 센서가 없어 MIC 가 보낸 켜기/끄기 상태를 기록합니다.
        add_reading = getattr(self.db, "add_reading", None)
        if add_reading is not None:
            add_reading(self.batch_id, seq or 0, now - self.started, "motor_on",
                        0.0 if ((self.stop_sent and self.phase != "restir") or self.paused
                                or self.mode == "settle") else 1.0, "")
        if self.cycle is not None:
            return self._cycle_step(now)
        if self.shape is not None:
            return self._shape_step(now)
        if self.mode == "settle":
            return self._settle_step(now)
        self._keep_motor_on(now)

        if self.paused:
            if self.purpose == "reference" and not self.stop_sent:
                self._reference_settle_step(now)  # 기준 모드: 가라앉아 맹물 값 근처면 자동 STOP
                if self.stop_sent:
                    return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": True}
            return None                           # 일시정지: 기록만 계속, 정지 판단은 하지 않음
        if not self.stop_sent and hasattr(self.db, "latest_value") and self._recheck_channel():
            value = self.db.latest_value(self.batch_id, self._recheck_channel())
            if value is not None:
                self.last_on_value = value        # 멈추기 직전 탁도(작업자 판단 기준값 힌트)
        if self.stop_sent and self.phase == "verify":
            self._verify_step(now)
            return None
        if self.stop_sent and self.phase == "restir":
            self._restir_step(now)
            return None
        if self.stop_sent:
            if now - (self.stopped_at or now) >= float(self.s["after_stop_record_s"]):
                return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": self.stop_ok}
            return None

        elapsed = now - self.started
        cand = info.get("candidate")
        if cand is not None and self.candidate_at is None:
            self.candidate_at = elapsed          # 판정 시각(FIXED 에서도 기록만)
        if self.purpose == "reference" and self.payload.get("auto") and \
                elapsed - self.pause_total_s >= float(self.s["ref_auto_stir_s"]):
            self.pause()                         # 기준 자동: 정한 시간 돌린 뒤 PAUSE → 가라앉으면 자동 STOP
        elif self.purpose == "clear" and elapsed - self.pause_total_s >= float(self.s["clear_run_s"]):
            self._stop("clear_done", {"seconds": float(self.s["clear_run_s"])})
        elif self.mode == "fixed" and self.s.get("fixed_auto_stop") and elapsed >= float(self.s["fixed_seconds"]):
            self._stop("fixed_time", {"fixed_s": self.s["fixed_seconds"]})
        elif self.mode == "timed":
            ran = self._on_s(now) - self.powder_on_s
            if ran >= float(self.s["timed_seconds"]):
                self._stop("fixed_time", {"fixed_s": float(self.s["timed_seconds"]), "on_s": round(ran, 1),
                                          "from": "powder" if self.powder_at is not None else "start"})
            elif now - self.last_seq_change >= float(self.s["stale_decision_s"]):
                self._stop("sensor_stale", {"no_decision_s": round(now - self.last_seq_change, 1)})
        elif self.mode == "ai" and self.s.get("dispersion") is not None and (
                not self.model or self.model.get("dispersion_config") != self.s["dispersion"]):
            self._stop("dispersion_model_required", {"message": "분산도 보정 설정으로 AI 재학습 필요"})
        elif self.mode == "ai" and self.model is not None and self._ml_step(elapsed):
            pass
        elif self.ref is not None and self.mode in ("rule", "ai") and not (self.mode == "ai" and self.model is not None) and \
                self._ref_step(elapsed):
            pass                                     # 기준값 판정으로 정지                                     # AI(지도학습)가 멈춤 — 안전장치(최소·최대 시간)는 아래와 같음
        elif cand is not None and self.ref is None and (self.mode == "rule" or (self.mode == "ai" and self.model is None)) and (
                cand.get("verified") or self.s["stop_on_unverified"]) and \
                not self._fusion_holds(elapsed, cand):
            empty = self._no_material()
            if empty is not None:
                self.db.add_event(self.batch_id, EV_NO_MATERIAL, elapsed, empty)
                self._log("섞을 재료 없음(맑은 물)으로 판단: {}".format(empty))
                self._stop("no_material", empty)
            else:
                self._stop("mix_complete", {"verified": bool(cand.get("verified")),
                                            "since_t0_s": cand.get("since_t0_s")})
        elif self._max_run_applies() and elapsed - self.pause_total_s >= float(self.s["max_run_seconds"]):
            self._stop("max_run_time", {"limit_s": self.s["max_run_seconds"]})
        elif self._running_manual() and now - self.last_seq_change >= float(self.s["running_stale_stop_s"]):
            self._stop("sensor_stale", {"no_decision_s": round(now - self.last_seq_change, 1)})
        elif self._running_manual() and now - self.last_seq_change >= float(self.s["stale_decision_s"]):
            if not self.stale_warned:             # RUNNING: '데이터 끊김' 표시하고 계속 돎(길어지면 위에서 정지)
                self.stale_warned = True
                gap_start = self.last_seq_change - self.started   # 기록 시각 = 끊긴 순간(그래프 구간 시작)
                self.db.add_event(self.batch_id, EV_SENSOR_STALE_WARN, gap_start,
                                  {"no_decision_s": round(now - self.last_seq_change, 1),
                                   "stop_after_s": float(self.s["running_stale_stop_s"])})
                self._log("센서 기록이 {:.0f}초째 멈춤(데이터 끊김) — {:.0f}초 넘으면 정지".format(
                    now - self.last_seq_change, float(self.s["running_stale_stop_s"])))
        elif now - self.last_seq_change >= float(self.s["stale_decision_s"]):
            self._stop("sensor_stale", {"no_decision_s": round(now - self.last_seq_change, 1)})
        elif self.mode == "ai" and not self.slowed and getattr(self.pwm, "can_vary_speed", True) and (
                elapsed >= float(self.s["boost_seconds"]) or info.get("state") == "HOLDING"):
            self.slowed = True
            self._last_speed_change_t = now
            applied = self.pwm.set_speed(self.s["cruise_pct"])
            self.db.add_event(self.batch_id, EV_SPEED_CHANGE, elapsed, {
                "from_pct": self.s["high_pct"], "to_pct": self.s["cruise_pct"],
                "ok": applied is not None, "reason": "boost_done" if elapsed >= float(self.s["boost_seconds"])
                else "nearly_mixed"})
            self._log("감속 {}% → {}%".format(self.s["high_pct"], self.s["cruise_pct"]))
        return None

    def cycle_summary(self):
        c = self.cycle
        return dict(c.view(), policy="cycle_ai", model=True, engine=c.profile["engine"],
                    trained_at=c.profile["trained_at"], runs=c.profile["runs"],
                    matched=self.stop_reason == "cycle_matched", quality=self.cycle_quality)

    def summary(self) -> Dict[str, Any]:
        first = self.first_stop_at if self.first_stop_at is not None else self.stopped_at
        end = first if first is not None else self._clock()
        if self.paused and self.paused_at is not None:
            end = self.paused_at                  # 일시정지 중 STOP → 마지막 PAUSE 가 실험 끝
        extra = self.extra_on_s + (self._clock() - self.phase_started if self.phase == "restir" else 0.0)
        on_s = max(0.0, end - self.started - self.pause_total_s) + extra
        rated = float(self.s.get("motor_rated_w") or 0.0)
        return {
            "control_mode": self.mode,
            "material": self.material,
            "on_s": round(on_s, 1),
            "decided_at_s": None if self.candidate_at is None else round(self.candidate_at, 1),
            "stop_reason": self.stop_reason or "manual_or_exit",
            "motor_rated_w": rated,
            "energy_wh": round(self.energy_meas_wh, 4) if self.power_samples >= 3
            else round(rated * on_s / 3600.0, 4),
            "energy_note": "INA226 측정 전력 적분" if self.power_samples >= 3 else "정격 전력 × 켜진 시간 추정",
            "label": self.payload.get("label") or "",
            "water_l": None if self.payload.get("amount_unknown") else self.payload.get("water_l"),
            "solute_g": None if self.payload.get("amount_unknown") else self.payload.get("solute_g"),
            "amount_unknown": bool(self.payload.get("amount_unknown")),
            "fixed_s": self.s.get("fixed_seconds") if self.mode == "fixed" else None,
            "restirs": self.restirs,
            "stops": self.motor_stops,
            "restir_extra_s": round(extra, 1),
            "pauses": self.pauses,
            "resumes": self.resumes,
            "pause_total_s": round(self.pause_total_s, 1),
            "ended_at_s": round(max(0.0, end - self.started), 1),
            "energy_measured": self.power_samples >= 3,
            "energy_j": round((self.energy_meas_wh if self.power_samples >= 3 else rated * on_s / 3600.0) * 3600.0, 1),
            "power_avg_w": round(self.power_sum_w / self.power_on_samples, 3) if self.power_on_samples else None,
            "power_max_w": round(self.power_max_w, 3) if self.power_on_samples else None,
            "stop_turbidity_v": None if getattr(self, "last_on_value", None) is None
            else round(float(self.last_on_value), 4),
            "fusion": self._fusion_summary(),
            "reference": None if self.ref is None else dict(self.ref_detail or {}, turb_v=self.ref.get("turb_v"),
                                                             drift_v=self.ref.get("drift_v"), n=self.ref.get("n")),
            "powder_on_s": None if self.powder_at is None else round(self.powder_on_s, 1),
            "clear_v": None if self.clear_v is None else round(self.clear_v, 4),
            "quality": self._quality(),
            "purpose": self.purpose or None,
            "settled_at_s": None if self.settled_at is None else round(self.settled_at, 1),
            "stop_reach": None if self.stop_reach is None else round(self.stop_reach, 1),
            "ai": self.shape_view() if self.shape is not None else self.cycle_summary() if self.cycle is not None else None if self.mode != "ai" else {
                "model": self.model is not None, "stopped_by_ml": self.ml_stopped,
                "last_prob": None if self.ml_prob is None else round(self.ml_prob, 3),
                "restir_stops_by_ml": self.ml_restir_stops, "max_restirs": self._max_restirs(),
                "samples": (self.model or {}).get("samples"), "runs": (self.model or {}).get("runs"),
                "cv_accuracy": (self.model or {}).get("cv_accuracy"),
                "threshold": (self.model or {}).get("threshold")},
        }

    # ------------------------------------------------------------------ #
    # 센서 퓨전 (SENSOR_FUSION_SPEC.md 5장): 판정 엔진의 '다 섞임' 후보가 나온 뒤
    # 전력 안정도 · 탁도 안정도(포화 방어) · 온도 보정 최소 시간을 모두 통과해야 정지.
    # 센서가 없으면 그 게이트는 통과(기존 동작 그대로).
    # ------------------------------------------------------------------ #
    def _power_stats(self, now: float):
        win = [w for (t, w) in self._power_win
               if now - float(self.s["power_window_seconds"]) <= t <= now]
        detail = {"n": len(win)}  # type: Dict[str, Any]
        if self.power is None or self.power_samples < 3 or len(win) < int(self.s["power_min_samples"]):
            detail["why"] = "power_unavailable"
            return None, detail
        avg = sum(win) / len(win)
        span = max(win) - min(win)
        var = span / max(avg, float(self.s["power_floor_w"]))
        score = max(0.0, min(1.0, 1.0 - var / max(float(self.s["power_stable_range"]), 1e-6)))
        detail.update({"avg_w": round(avg, 3), "span_w": round(span, 3), "var": round(var, 4),
                       "score": round(score, 3)})
        return score, detail

    def _latest_temp(self):
        if self.temp is not None:
            latest = self.temp.latest()
            if latest is not None:
                return float(latest[0]), "reader"
        reader = getattr(self.db, "latest_temp", None)      # 테스트용 FakeDb 에는 없을 수 있음
        if reader is not None:
            value = reader(self.batch_id, float(self.s["temp_max_age_s"]), now=self._clock())
            if value is not None:
                return float(value), "db"
        return None, None

    def _effective_min_stir(self):
        temp, source = self._latest_temp()
        base = float(self.s["min_stir_seconds"])
        if temp is None:
            return base, {"temp_c": None, "source": None, "extra_s": 0.0, "base_s": base}
        extra = max(0.0, float(self.s["temp_ref_c"]) - temp) * float(self.s["temp_min_stir_per_c"])
        extra = min(extra, float(self.s["temp_min_stir_max_extra_s"]))
        return base + extra, {"temp_c": round(temp, 2), "source": source, "extra_s": round(extra, 1),
                              "base_s": base}

    def _update_baseline(self, elapsed: float) -> None:
        """배치 초기(turb_baseline_seconds) 탁도 흔들림 = 기준값. 구간이 끝나면 고정."""
        if self._base_ready:
            return
        channel = self._recheck_channel()
        until = getattr(self.db, "channel_stats_until", None)
        st = None
        if channel and until is not None:
            st = until(self.batch_id, channel, float(self.s["turb_baseline_seconds"]))
        if st:
            self._base_turb = max(self._base_turb or 0.0, float(st["max"]) - float(st["min"]))
        if elapsed >= float(self.s["turb_baseline_seconds"]):
            self._base_ready = True

    def _decision_block(self) -> Dict[str, Any]:
        dec = self.s.get("_decision") or {}
        return dec.get(str(self.material or "")) or {}

    def _turb_max_range(self) -> float:
        value = self._decision_block().get("turbidity_max_range")
        return 0.05 if value is None else float(value)

    def _turb_allow(self) -> float:
        base = self._turb_max_range()
        rel = self.s.get("turb_rel_ratio")
        if rel is not None and self._base_turb and self._base_turb >= float(self.s["turb_min_baseline_v"]):
            return max(base, float(rel) * self._base_turb)
        return base

    def _turb_window(self, cand: Optional[Dict[str, Any]]):
        """지금 10초 창 탁도(DB) 우선, 없으면 후보가 기록한 창 값. {min,max,mean} 또는 None."""
        ch = self._recheck_channel()
        if not ch:
            return None
        live = getattr(self.db, "window_stats", None)
        if live is not None:
            seconds = float((self.s.get("_decision") or {}).get("window_seconds") or 10.0)
            st = live(self.batch_id, ch, seconds, now=self._clock())
            if st and st.get("n", 0) >= 3:
                return {"min": float(st["min"]), "max": float(st["max"]), "mean": float(st["avg"])}
        st = ((cand or {}).get("window_stats") or {}).get(ch)
        if st and st.get("min") is not None and st.get("max") is not None:
            mean = st.get("mean")
            return {"min": float(st["min"]), "max": float(st["max"]),
                    "mean": None if mean is None else float(mean)}
        return None

    def _turb_score(self, win):
        if not win:
            return None, {"why": "no_window_stats"}
        r_now = win["max"] - win["min"]
        allow = self._turb_allow()
        score = max(0.0, min(1.0, 1.0 - r_now / max(allow, 1e-6)))
        return score, {"r_now": round(r_now, 4), "allow": round(allow, 4), "score": round(score, 3)}

    def _is_saturated(self, avg_turb: Optional[float]) -> bool:
        value = self.s.get("saturation_v")
        if value is None or avg_turb is None:
            return False
        if self.s.get("saturation_side", "below") == "above":
            return avg_turb >= float(value)
        return avg_turb <= float(value)

    def _fusion_gate(self, elapsed: float, cand: Optional[Dict[str, Any]]):
        now = self._clock()
        eff, temp_detail = self._effective_min_stir()
        win = self._turb_window(cand)
        s_turb, turb_detail = self._turb_score(win)
        s_power, power_detail = self._power_stats(now)
        avg_turb = None if not win else win.get("mean")
        self.saturated = self._is_saturated(avg_turb)
        if self.saturated and not self._sat_logged:
            self._sat_logged = True
            self.db.add_event(self.batch_id, EV_TURBIDITY_SATURATED, elapsed, {
                "avg": round(avg_turb, 4), "saturation_v": self.s.get("saturation_v"),
                "side": self.s.get("saturation_side")})
        # 감속 직후 전력 계단 변화는 '불안정' 이 아님 → 유예 동안 전력은 없는 것으로 봄
        if self._last_speed_change_t is not None and \
                now - self._last_speed_change_t < float(self.s["power_settle_seconds"]):
            power_detail["settling"] = True
            s_power = None

        ci = None
        if s_turb is not None and s_power is not None:
            ci = FUSION_W_TURB * s_turb + FUSION_W_POWER * s_power
        elif s_turb is not None:
            ci = s_turb

        gates = []
        if temp_detail["temp_c"] is not None and elapsed < eff:       # 온도 모르면 기존 min_stir 그대로
            gates.append("temp_min_stir")
        if s_power is not None and s_power < float(self.s["power_score_min"]):
            gates.append("power_unstable")
        if s_turb is not None and s_turb < float(self.s["turb_score_min"]):
            gates.append("turbidity_not_settled")
        if ci is not None and ci < float(self.s["composite_min"]):
            gates.append("composite_low")
        if self.saturated and self.s.get("require_power_when_saturated", True) and \
                (s_power is None or s_power < float(self.s["power_score_min"])):
            gates.append("turbidity_saturated")

        bypassed = False
        if gates and self.candidate_at is not None:
            held = elapsed - self.candidate_at
            only_saturation = set(gates) <= {"turbidity_saturated"} and s_power is None
            if held >= float(self.s["fusion_max_hold_seconds"]) and not only_saturation:
                bypassed = True
                self.fusion_bypassed = True
                self.db.add_event(self.batch_id, EV_FUSION_TIMEOUT, elapsed,
                                  {"held_s": round(held, 1), "gates": list(gates)})
                gates = []

        detail = {"gates": gates, "ci": None if ci is None else round(ci, 3),
                  "s_turb": None if s_turb is None else round(s_turb, 3),
                  "s_power": None if s_power is None else round(s_power, 3),
                  "effective_min_stir_s": round(eff, 1), "bypassed": bypassed, "saturated": self.saturated,
                  "weights": {"turb": FUSION_W_TURB, "power": FUSION_W_POWER},
                  "temp": temp_detail, "power": power_detail, "turb": turb_detail}
        self._last_fusion_detail = detail
        active = s_turb is not None or s_power is not None or temp_detail["temp_c"] is not None or self.saturated
        detail["active"] = active
        if not gates and not bypassed and self.fusion_ready_at is None and active:   # 센서가 하나도 없으면 기록 생략
            self.fusion_ready_at = elapsed
            self.db.add_event(self.batch_id, EV_FUSION_READY, elapsed, detail)
        return (not gates), detail

    def _fusion_holds(self, elapsed: float, cand: Dict[str, Any]) -> bool:
        """True = 아직 멈추지 않음(보류). 보류 이벤트는 5초에 한 번만 남김."""
        allow, detail = self._fusion_gate(elapsed, cand)
        if allow:
            return False
        now = self._clock()
        if self._last_fusion_event_t is None or now - self._last_fusion_event_t >= 5.0:
            self._last_fusion_event_t = now
            self.db.add_event(self.batch_id, EV_FUSION_HOLD, elapsed, detail)
            self._log("퓨전 보류: {}".format(", ".join(detail["gates"])))
        return True

    # ------------------------------------------------------------------ #
    # AI(지도학습): 1초마다 '멈출 확률' → 기준을 연속으로 넘으면 정지
    # ------------------------------------------------------------------ #
    def _on_s(self, now: float) -> float:
        """모터가 켜져 있던 시간(학습 데이터의 on_s 와 같은 뜻: 멈춰 있던 구간 뺌)."""
        if self.phase == "restir" and self.first_stop_at is not None:
            return max(0.0, self.first_stop_at - self.started - self.pause_total_s) + self.extra_on_s + \
                (now - self.phase_started)
        return max(0.0, now - self.started - self.pause_total_s)

    def _ref_min_stir(self) -> float:
        """기준값 판정·AI 공통 최소 교반 시간: 온도 보정값, 바닥 ref_min_stir_floor_s(30초)."""
        min_on, _temp = self._effective_min_stir()
        min_on = max(min_on, float(self.s.get("ref_min_stir_floor_s") or 0.0))
        return min(min_on, float(self.s.get("ref_min_stir_max_s") or min_on))

    def _ml_features(self, on_s: float) -> Optional[List[float]]:
        """학습(mlstop.batch_samples)과 같은 특징 3개: |100 − 도달률| · 10초 흔들림 · 기울기."""
        import mlstop
        ch = self._recheck_channel()
        reader = getattr(self.db, "window_values", None)
        if not ch or reader is None or self.ref is None:
            return None
        now = self._clock()
        turb = reader(self.batch_id, ch, mlstop.WINDOW_S, now=now)
        if not turb:
            return None
        sample_at = turb[-1][0]
        if self.ml_sample_at is not None and sample_at <= self.ml_sample_at:
            return None
        if self.ml_sample_at is not None and sample_at - self.ml_sample_at > 2.0:
            self.ml_streak = 0
        self.ml_sample_at = sample_at
        f = mlstop.features(turb, self.clear_v, self.ref.get("turb_v"))
        if f is not None:
            tail = [v for _, v in turb][-3:]
            rate = self.reach_rate(sum(tail) / len(tail))
            self.ref_detail = {"ref_v": self.ref.get("turb_v"),
                               "reach_rate": None if rate is None else round(rate, 1),
                               "spread_v": round(f[1], 4), "on_s": round(max(0.0, on_s - self.powder_on_s), 1),
                               "min_stir_s": round(self._ref_min_stir(), 1),
                               "clear_v": None if self.clear_v is None else round(self.clear_v, 4),
                               "clear_source": self.clear_source}
        return f

    def _ml_limits(self):
        threshold = self.s.get("ml_threshold")
        threshold = float(self.model.get("threshold", 0.9) if threshold is None else threshold)
        need = self.s.get("ml_consecutive")
        need = int(self.model.get("consecutive", 2) if need is None else need)
        return threshold, max(1, need)

    def _ml_ready(self, on_s: float, elapsed: float) -> bool:
        """이번 주기 '유지 확률' 을 계산·기록하고, 기준을 연속으로 넘었는지 돌려줌."""
        import mlstop
        previous_at = self.ml_sample_at
        f = self._ml_features(on_s)
        if f is None:
            if self.ml_sample_at != previous_at or previous_at is None or elapsed - previous_at > 2.0:
                self.ml_streak = 0
                self.ml_prob = None
            return False
        self.ml_prob = mlstop.predict(self.model, f)
        add_reading = getattr(self.db, "add_reading", None)
        if add_reading is not None:
            add_reading(self.batch_id, self.last_seq or 0, elapsed, "ml_prob", round(self.ml_prob, 4), "")
        threshold, need = self._ml_limits()
        dispersion_cfg = self.s.get("dispersion")
        if dispersion_cfg is not None:
            import dispersion
            now = self._clock()
            start = max(self.started, self.powder_at or self.started)
            if self.phase == "restir":
                start = max(start, self.phase_started)
            history = self.db.window_values(self.batch_id, "turbidity_top", 65, now=now)
            score, eligible = dispersion.evaluate(
                dispersion_cfg, self.payload.get("solute_g"), self.payload.get("water_l"),
                [(t,v) for t,v in history if t >= start-self.started], elapsed, on_s-self.powder_on_s)
            self.ref_detail["dispersion_pct"] = score
            if not eligible:
                self.ml_streak = 0
                return False
        reached = f[0] <= float(self.s["ref_reach_pct"])
        self.ml_streak = self.ml_streak + 1 if reached and self.ml_prob >= threshold else 0
        return self.ml_streak >= need

    def _ml_step(self, elapsed: float) -> bool:
        """첫 교반: True 면 이번 주기에 정지했음. 온도 보정 최소 교반 시간은 안전장치로 꼭 지킴."""
        on_s = self._on_s(self._clock())
        ready = self._ml_ready(on_s, elapsed)
        min_on = self._ref_min_stir()
        if ready and on_s - self.powder_on_s >= min_on:
            threshold, need = self._ml_limits()
            detail = dict(self.ref_detail or {}, prob=round(self.ml_prob or 0.0, 3), threshold=threshold,
                          consecutive=need, on_s=round(on_s - self.powder_on_s, 1), min_stir_s=round(min_on, 1),
                          samples=self.model.get("samples"), engine=self.model.get("engine"))
            self.db.add_event(self.batch_id, EV_ML_STOP, elapsed, detail)
            self.ml_stopped = True
            self._stop("mix_complete", dict(detail, by="ml"))
            return True
        return False

    def _fusion_summary(self) -> Dict[str, Any]:
        d = self._last_fusion_detail or {}
        power = d.get("power") or {}
        temp = d.get("temp") or {}
        return {
            "ci": d.get("ci"), "s_turb": d.get("s_turb"), "s_power": d.get("s_power"),
            "power_var": power.get("var"), "power_win_n": power.get("n"),
            "temp_c": temp.get("temp_c"), "temp_source": temp.get("source"),
            "effective_min_stir_s": d.get("effective_min_stir_s"), "saturated": self.saturated,
            "gates_held_at_stop": list(d.get("gates") or []), "bypassed": self.fusion_bypassed,
            "power": power, "weights": {"turb": FUSION_W_TURB, "power": FUSION_W_POWER},
        }

    # ------------------------------------------------------------------ #
    # RUNNING(작업자 판단) 일시정지 · 다시 시작 — 하나의 실험으로 기록
    # ------------------------------------------------------------------ #
    def can_pause(self) -> bool:
        return self.active and self.mode == "fixed" and not self.stop_sent and not self.paused

    def resumes_left(self) -> int:
        return max(0, int(self.s.get("max_resumes", 5) or 0) - self.resumes)

    def pause(self) -> Dict[str, Any]:
        if not self.can_pause():
            return {"ok": False, "message": "RUNNING 모드에서 교반 중일 때만 일시정지할 수 있습니다."}
        stopped = self._motor_off()               # PAUSE 는 실험이 이어지므로 읽기(stirctl)를 살려 둠
        now = self._clock()
        self.paused = True
        self.paused_at = now
        self.pauses += 1
        if stopped:
            self.motor_stops += 1
        self.db.add_event(self.batch_id, EV_PAUSED, now - self.started,
                          {"count": self.pauses, "motor_off": stopped, "resumes_left": self.resumes_left()})
        self._log("일시정지 {}회째 (모터 {})".format(self.pauses, "꺼짐" if stopped else "응답 없음"))
        return {"ok": True, "motor_off": stopped, "resumes_left": self.resumes_left()}

    def resume(self) -> Dict[str, Any]:
        if not (self.active and self.paused):
            return {"ok": False, "message": "일시정지 상태가 아닙니다."}
        self.settle_near_since = None
        if self.resumes_left() <= 0:
            return {"ok": False, "message": "다시 시작은 최대 {}번입니다. STOP 으로 실험을 끝내 주세요.".format(
                int(self.s.get("max_resumes", 5) or 0))}
        requested_at = self._elapsed()
        applied = self.pwm.set_speed(self.start_pct(self.payload))
        if getattr(self.pwm, "enabled", False) and applied is None:
            self.pwm.stop()
            return {"ok": False, "message": "모터를 다시 켜지 못했습니다. 전원을 확인하세요."}
        now = self._clock()
        self.pause_total_s += now - (self.paused_at or now)
        self.paused = False
        self.paused_at = None
        self.resumes += 1
        self.last_seq_change = now                # 멈춘 동안의 판정 기록 공백을 '센서 끊김'으로 보지 않음
        self.db.add_event(self.batch_id, EV_RESUMED, requested_at,
                          {"count": self.resumes, "resumes_left": self.resumes_left()})
        self._log("다시 시작 {}회째".format(self.resumes))
        return {"ok": True, "resumes_left": self.resumes_left()}

    def write_summary(self) -> Optional[Dict[str, Any]]:
        """배치가 끝날 때 한 번: 모드·켜진 시간·추정 에너지·판정 시각을 events 에 남깁니다."""
        if not self.active or self.summary_written:
            return None
        self.summary_written = True
        data = self.summary()
        self.db.add_event(self.batch_id, EV_RUN_SUMMARY, self._elapsed(), data)
        if self.on_summary is not None:
            try:
                self.on_summary(self.batch_id, data)
            except Exception as error:      # 저장이 실패해도 실험 기록은 그대로
                self._log("요약 후 처리 실패: {}".format(error))
        return data

    # ------------------------------------------------------------------ #
    # 가라앉히기(W분): 모터 끈 채 탁도만 기록, 맑은 물 값 근처면 '준비 완료'
    # ------------------------------------------------------------------ #
    def settle_total_s(self) -> float:
        return float(self.payload.get("settle_s") or float(self.s.get("settle_minutes") or 0.0) * 60.0)

    def _settle_step(self, now: float) -> Optional[Dict[str, Any]]:
        if self.stop_sent:
            return {"auto_stop": True, "reason": self.stop_reason, "stop_ok": True}
        elapsed = now - self.started
        ch = self._recheck_channel()
        value = self.db.latest_value(self.batch_id, ch) if ch and hasattr(self.db, "latest_value") else None
        clear = self.s.get("clear_water_v")
        if value is not None and isinstance(clear, (int, float)):
            self.settle_diff = float(value) - float(clear)
            if abs(self.settle_diff) <= float(self.s["settle_near_v"]):
                if self.settle_near_since is None:
                    self.settle_near_since = elapsed
                if self.settled_at is None and elapsed - self.settle_near_since >= 5.0:
                    self.settled_at = self.settle_near_since
                    self.db.add_event(self.batch_id, EV_SETTLED, elapsed, {
                        "seconds": round(self.settled_at, 1), "diff_v": round(self.settle_diff, 4)})
                    self._log("가라앉음: {:.0f}초 만에 맑은 물 값 근처".format(self.settled_at))
            else:
                self.settle_near_since = None
        if self.settled_at is None:
            flat = self._plateau(now, self.started)
            if flat is not None:                  # 더 안 가라앉음 = 준비 완료(맹물 값까지 안 내려가도)
                self.settled_at = elapsed
                self.settle_near_since = self.settle_near_since if self.settle_near_since is not None else elapsed
                self.db.add_event(self.batch_id, EV_SETTLED, elapsed, {"seconds": round(elapsed, 1),
                                                                       "how": "plateau", "range_v": round(flat, 4)})
        if elapsed >= self.settle_total_s():
            self.stop_sent = True
            self.stop_ok = True
            self.stop_reason = "settle_done"
            self.stopped_at = now
            return {"auto_stop": True, "reason": "settle_done", "stop_ok": True}
        return None

    def _plateau(self, now: float, since: float) -> Optional[float]:
        """최근 settle_plateau_s 초 탁도 변화(최대−최소)가 settle_plateau_v 아래면 그 변화량, 아니면 None."""
        ch = self._recheck_channel()
        reader = getattr(self.db, "window_values", None)
        span = float(self.s["settle_plateau_s"])
        if not ch or reader is None or now - since < span:
            return None
        vals = [v for _, v in reader(self.batch_id, ch, span, now=now)]
        if len(vals) < max(5, int(span / 2)):
            return None
        rng = max(vals) - min(vals)
        return rng if rng < float(self.s["settle_plateau_v"]) else None

    def _reference_settle_step(self, now: float) -> None:
        waited = now - (self.paused_at or now)
        if waited >= float(self.s["ref_settle_min_s"]):
            flat = self._plateau(now, self.paused_at or now)
            if flat is not None:                 # 더 안 가라앉음 → STOP (맹물 값까지는 안 내려가도 됨)
                self.settled_at = waited
                self.db.add_event(self.batch_id, EV_SETTLED, now - self.started, {
                    "seconds": round(waited, 1), "how": "plateau", "range_v": round(flat, 4),
                    "diff_v": None if self.settle_diff is None else round(self.settle_diff, 4)})
                self._stop("reference_settled", {"settle_s": round(waited, 1), "how": "plateau"})
                return
        ch = self._recheck_channel()
        value = self.db.latest_value(self.batch_id, ch) if ch and hasattr(self.db, "latest_value") else None
        clear = self.s.get("clear_water_v")
        if value is not None and isinstance(clear, (int, float)):
            self.settle_diff = float(value) - float(clear)
            if abs(self.settle_diff) <= float(self.s["settle_near_v"]):
                if self.settle_near_since is None:
                    self.settle_near_since = now
                if now - self.settle_near_since >= float(self.s["ref_settle_hold_s"]) and \
                        waited >= float(self.s["ref_settle_min_s"]):
                    self.settled_at = waited
                    self.db.add_event(self.batch_id, EV_SETTLED, now - self.started, {
                        "seconds": round(waited, 1), "diff_v": round(self.settle_diff, 4)})
                    self._stop("reference_settled", {"settle_s": round(waited, 1)})
                    return
            else:
                self.settle_near_since = None
        if waited >= float(self.s["ref_settle_max_s"]):
            self._stop("reference_settle_timeout", {"waited_s": round(waited, 1),
                                                    "diff_v": None if self.settle_diff is None
                                                    else round(self.settle_diff, 4)})

    def settle_info(self) -> Optional[Dict[str, Any]]:
        if self.active and self.purpose == "reference" and self.paused and not self.stop_sent:
            waited = self._clock() - (self.paused_at or self._clock())
            return {"kind": "reference", "left_s": round(max(0.0, float(self.s["ref_settle_max_s"]) - waited), 1),
                    "waited_s": round(waited, 1),
                    "diff_v": None if self.settle_diff is None else round(self.settle_diff, 4),
                    "near": self.settle_near_since is not None, "near_v": float(self.s["settle_near_v"]),
                    "settled_at_s": None}
        if not self.active or self.mode != "settle":
            return None
        elapsed = self._clock() - self.started
        return {"left_s": round(max(0.0, self.settle_total_s() - elapsed), 1), "total_s": self.settle_total_s(),
                "diff_v": None if self.settle_diff is None else round(self.settle_diff, 4),
                "near": self.settle_near_since is not None, "near_v": float(self.s["settle_near_v"]),
                "settled_at_s": None if self.settled_at is None else round(self.settled_at, 1)}

    def final_status(self) -> Optional[str]:
        if not self.stop_sent or (self.cycle is not None and self.stop_reason == "cycle_interrupted"):
            return None
        return FS_AUTO_STOP_CONFIRMED if self.stop_ok else FS_STOP_UNCONFIRMED


# --------------------------------------------------------------------------- #
# ESP32 온도 (DS18B20) — USB 시리얼 한 줄에 숫자 하나
# --------------------------------------------------------------------------- #
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def parse_temp_line(line: str) -> Optional[float]:
    """'TEMP 23.50', 'T=23.5', '23.50' 등에서 섭씨 값을 꺼냅니다. 센서 오류값은 버립니다."""
    match = _NUMBER.search(line or "")
    if match is None:
        return None
    value = float(match.group(0))
    if value in (-127.0, 85.0) or not -55.0 <= value <= 125.0:   # DS18B20 오류/전원 리셋 값
        return None
    return value


class StdlibSerial:
    """pyserial 이 없는 리눅스(MIC)용: termios 로 포트를 열어 줄 단위로 읽습니다."""

    def __init__(self, port: str, baud: int = 115200) -> None:
        import os
        import termios
        speed = getattr(termios, "B{}".format(int(baud)), None)
        if speed is None:
            raise ValueError("지원하지 않는 속도: {}".format(baud))
        self._os = os
        self.fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0                                   # iflag
        attrs[1] = 0                                   # oflag
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[3] = 0                                   # lflag: raw
        attrs[4] = attrs[5] = speed
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        self._buf = b""

    def readline(self, timeout_s: float = 1.0) -> bytes:
        import select
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0:
                return b""
            ready, _, _ = select.select([self.fd], [], [], left)
            if ready:
                chunk = self._os.read(self.fd, 256)
                if not chunk:
                    raise OSError("포트가 닫혔습니다")
                self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line + b"\n"

    def close(self) -> None:
        try:
            self._os.close(self.fd)
        except OSError:
            pass


class TempReader:
    """별도 스레드에서 ESP32 줄을 읽어 마지막 값만 보관합니다. 실패해도 교반은 계속합니다."""

    def __init__(self, port: str, baud: int = 115200, log: Callable[[str], None] = print,
                 open_serial: Optional[Callable[[], Any]] = None) -> None:
        self.port = port
        self.baud = baud
        self._log = log
        self._open = open_serial
        self._latest = None  # type: Optional[tuple]
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None  # type: Optional[threading.Thread]
        self.found_port = None  # type: Optional[str]

    @property
    def auto(self) -> bool:
        return not self.port or str(self.port).lower() == "auto"

    @staticmethod
    def candidates() -> list:
        import glob
        found = []
        for pattern in ("/dev/ttyUSB*", "/dev/ttyACM*"):
            found.extend(sorted(glob.glob(pattern)))
        return found

    def _open_port(self, port: str) -> Any:
        if self._open is not None:
            return self._open()
        try:
            import serial  # pyserial (있으면 사용)
            return serial.Serial(port, self.baud, timeout=1.0)
        except ImportError:
            return StdlibSerial(port, self.baud)

    def _serial(self) -> Any:
        """고정 포트면 그대로, auto 면 USB 포트를 하나씩 열어 온도 줄이 나오는 포트를 고릅니다."""
        if not self.auto or self._open is not None:
            self.found_port = self.port
            return self._open_port(self.port)
        for port in self.candidates():
            try:
                handle = self._open_port(port)
            except Exception:
                continue
            deadline = time.monotonic() + 6.0          # 포트를 열면 ESP32 가 재부팅됩니다
            while time.monotonic() < deadline:
                try:
                    raw = handle.readline()
                except Exception:
                    break
                if raw and parse_temp_line(raw.decode("ascii", "replace")) is not None:
                    self.found_port = port
                    self._log("온도 센서(ESP32) 포트 자동 발견: {}".format(port))
                    self.feed(raw.decode("ascii", "replace"))
                    return handle
            try:
                handle.close()
            except Exception:
                pass
        raise FileNotFoundError("온도 줄을 보내는 USB 포트가 없습니다 (ESP32 연결·스케치 확인)")

    def feed(self, line: str) -> None:
        value = parse_temp_line(line)
        if value is not None:
            with self._lock:
                self._latest = (value, time.monotonic(), line.strip())

    def latest(self, max_age_s: float = 10.0) -> Optional[tuple]:
        with self._lock:
            item = self._latest
        if item is None or time.monotonic() - item[1] > max_age_s:
            return None
        return item

    def _loop(self) -> None:
        last_error = None
        while not self._stop.is_set():
            try:
                handle = self._serial()
                if not self.auto:
                    self._log("온도 포트 연결됨: {}".format(self.port))
                last_error = None
                while not self._stop.is_set():
                    raw = handle.readline()
                    if raw:
                        self.feed(raw.decode("ascii", "replace"))
            except Exception as error:
                text = "{}: {}".format(type(error).__name__, error)
                if text != last_error:           # 같은 오류는 한 번만 알립니다
                    self._log("온도 포트 오류(5초마다 다시 시도): " + text)
                    last_error = text
                self._stop.wait(5.0)

    def start(self) -> "TempReader":
        self._thread = threading.Thread(target=self._loop, name="temp-reader", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()


_POWER_UNIT = re.compile(r"(-?\d+(?:\.\d+)?)\s*(mW|W)(?![A-Za-z])")
_POWER_KEY = re.compile(r"(?i)\b(?:power|pwr|p)\b[^0-9\-]*(-?\d+(?:\.\d+)?)\s*(mW|W)?")
_VOLT = re.compile(r"(?i)(?:bus\s*)?volt(?:age)?[^0-9\-]*(-?\d+(?:\.\d+)?)\s*(mV|V)?")
_CURR = re.compile(r"(?i)curr(?:ent)?[^0-9\-]*(-?\d+(?:\.\d+)?)\s*(mA|A)?")


def parse_power_line(line: str) -> Optional[float]:
    """INA226 시리얼 줄에서 전력(W)을 꺼냅니다. 여러 모양을 받습니다.

    'POWER 4.20' · 'Power: 4200 mW' · 'P=4.2W' · '12.0V 0.35A 4.2W' · 'power_mW: 4200'
    """
    text = (line or "").strip().replace("_", " ")
    if not text:
        return None
    m = _POWER_KEY.search(text)
    if m is not None:
        value = float(m.group(1))
        unit = m.group(2) or ("mW" if "mw" in text.lower() else "W")
        return value / 1000.0 if unit == "mW" else value
    m = _POWER_UNIT.search(text)
    if m is not None:
        value = float(m.group(1))
        return value / 1000.0 if m.group(2) == "mW" else value
    return None


class PowerReader(TempReader):
    """아두이노(INA226) USB 줄에서 전력(W)을 읽습니다. 포트·속도는 자동으로 찾습니다."""

    BAUDS = (9600, 115200, 57600)
    SILENT_S = 10.0     # 찾은 뒤 이 시간 동안 전력 값이 한 번도 안 오면 다른 속도로 다시 찾습니다

    def __init__(self, port: str = "auto", baud: Any = "auto", log: Callable[[str], None] = print,
                 open_serial: Optional[Callable[[], Any]] = None, supply_v: Optional[float] = None,
                 offset_a: float = 0.0) -> None:
        super().__init__(port, 115200, log=log, open_serial=open_serial)
        # INA226 를 GND 쪽에 달면 Voltage 가 0 근처라 Power 가 0 으로 나옵니다.
        # supply_v 를 주면 전력 = 전원 전압 × (|전류| − 대기 전류) 로 계산합니다.
        self.supply_v = float(supply_v) if supply_v else None
        self.offset_a = float(offset_a or 0.0)
        self.bauds = self.BAUDS if str(baud).lower() == "auto" else (int(baud),)
        self._volt = None  # type: Optional[float]
        self._curr = None  # type: Optional[float]
        self._silent = set()  # type: set   # 인사 줄만 오고 전력 줄은 안 오던 (포트, 속도)

    def _parse(self, line: str) -> Optional[float]:
        if self.supply_v is not None:
            mc = _CURR.search(line or "")
            if mc is None:
                return None
            amps = float(mc.group(1))
            if mc.group(2) == "mA":
                amps /= 1000.0
            return round(self.supply_v * max(0.0, abs(amps) - self.offset_a), 4)
        value = parse_power_line(line)
        if value is not None:
            return value
        # 전압·전류만 따로 찍는 스케치: 둘 다 보이면 곱합니다.
        mv = _VOLT.search(line or "")
        if mv is not None:
            v = float(mv.group(1))
            self._volt = v / 1000.0 if mv.group(2) == "mV" else v
        mc = _CURR.search(line or "")
        if mc is not None:
            c = float(mc.group(1))
            self._curr = c / 1000.0 if (mc.group(2) == "mA" or (mc.group(2) is None and "ma" in line.lower())) else c
        if (mv or mc) and self._volt is not None and self._curr is not None:
            return self._volt * self._curr
        return None

    def feed(self, line: str) -> bool:
        value = self._parse(line)
        if value is not None and -1.0 <= value <= 5000.0:
            with self._lock:
                self._latest = (round(value, 4), time.monotonic(), line.strip())
            return True
        return False

    def _serial(self) -> Any:
        if self._open is not None:
            self.found_port = self.port
            return self._open()
        ports = self.candidates() if self.auto else [self.port]
        denied = []
        for port in ports:
            for baud in self.bauds:
                if (port, baud) in self._silent:
                    continue
                self.baud = baud
                try:
                    handle = self._open_port(port)
                except PermissionError:
                    denied.append(port)
                    break
                except Exception:
                    break
                deadline = time.monotonic() + 4.0      # 포트를 열면 아두이노가 재부팅됩니다
                banner = None
                while time.monotonic() < deadline:
                    try:
                        raw = handle.readline()
                    except Exception:
                        break
                    text = raw.decode("ascii", "replace") if raw else ""
                    if text and self._parse(text) is not None:
                        self.found_port = port
                        self._log("전력 센서(아두이노) 발견: {} {}bps".format(port, baud))
                        self.feed(text)
                        return handle
                    if banner is None and text and ("INA226" in text or "SHUNT CHECK" in text.upper()):
                        # 인사 줄만으로는 속도가 맞는지 모릅니다. 전력 줄을 조금 더 기다려 봅니다.
                        banner = text.strip()
                        deadline = max(deadline, time.monotonic() + 3.0)
                if banner is not None:
                    self.found_port = port
                    self._log("아두이노 발견({} {}bps): '{}' — 전력 줄을 기다립니다.".format(port, baud, banner))
                    return handle
                try:
                    handle.close()
                except Exception:
                    pass
        self._silent.clear()   # 다음 번에는 처음부터 다시 봅니다
        if denied:
            raise PermissionError("USB 포트 권한 없음({}). 한 번만: sudo usermod -aG dialout $USER 후 재부팅".format(
                ", ".join(denied)))
        raise FileNotFoundError("전력 줄을 보내는 USB 포트가 없습니다 (아두이노 USB·시리얼 모니터 닫기 확인)")

    def _loop(self) -> None:
        last_error = None
        while not self._stop.is_set():
            try:
                handle = self._serial()
                last_error = None
                last_ok = time.monotonic()
                sample = None
                while not self._stop.is_set():
                    raw = handle.readline()
                    if raw:
                        text = raw.decode("ascii", "replace")
                        if self.feed(text):
                            last_ok = time.monotonic()
                            continue
                        sample = sample or text.strip() or None
                    if self._open is None and time.monotonic() - last_ok > self.SILENT_S:
                        # 포트는 잡았는데 전력 값이 안 옴: 속도가 틀렸거나 줄 모양이 다름 → 다시 찾기
                        self._silent.add((self.found_port, self.baud))
                        self._log("전력 줄이 {:.0f}초 동안 안 들어옴({} {}bps, 받은 줄 예: {!r}) — 다른 속도로 다시 찾습니다."
                                  .format(self.SILENT_S, self.found_port, self.baud, (sample or "")[:60]))
                        try:
                            handle.close()
                        except Exception:
                            pass
                        break
            except Exception as error:
                text = "{}: {}".format(type(error).__name__, error)
                if text != last_error:
                    self._log("전력 포트 오류(10초마다 다시 시도): " + text)
                    last_error = text
                self._stop.wait(10.0)


# --------------------------------------------------------------------------- #
# ADAM DO_0 모터 스위치 (우노 없이 켜기/끄기만)
# --------------------------------------------------------------------------- #
class AdamDoDriver:
    """PwmDriver 와 같은 모양(set_speed / stop / close)으로 ADAM 디지털 출력을 켜고 끕니다.

    속도 조절은 없습니다: set_speed(0 초과) = 켜기, stop() = 끄기.
    쓰기 클라이언트는 stirctl 의 것(재시도 0회)을 그대로 씁니다.
    끄기는 실패하면 한 번 더 보냅니다(끄기를 두 번 보내도 결과는 같습니다).
    """

    enabled = True
    can_vary_speed = False   # 켜기/끄기만 됩니다(ai 감속 단계는 건너뜀)

    def __init__(self, *, host: str, port: int, unit: int, coil: int, on_value: bool = True,
                 timeout_s: float = 1.0, stirctl_dir: Optional[str] = None,
                 client_factory: Optional[Callable[[], Any]] = None,
                 log: Callable[[str], None] = print) -> None:
        self.host, self.port, self.unit, self.coil = host, int(port), int(unit), int(coil)
        self.on_value = bool(on_value)
        self.timeout_s = float(timeout_s)
        self.stirctl_dir = stirctl_dir
        self._factory = client_factory
        self._client = None  # type: Any
        self._log = log
        self.writes = []  # type: list
        # 끄기 전에 부를 함수(로컬 서버가 'stirctl 즉시 종료'를 넣음).
        # ADAM 은 동시 연결을 잘 못 받아서, 읽기 연결을 먼저 끊어야 끄기가 바로 들어갑니다.
        self.release_bus = None  # type: Optional[Callable[[], Any]]
        self._sleep = time.sleep

    @classmethod
    def from_config(cls, cfg: Dict[str, Any], **kwargs: Any) -> "AdamDoDriver":
        block = cfg.get("motor_do") if isinstance(cfg.get("motor_do"), dict) else {}
        if block.get("coil_address") is None:
            raise ValueError("config 의 motor_do.coil_address 가 비어 있습니다. "
                             "ADAM 설정 화면에서 DO_0 의 모드버스 주소를 확인해 적으세요.")
        return cls(host=cfg["host"], port=int(cfg.get("port", 502)), unit=int(cfg.get("unit_id", 1)),
                   coil=int(block["coil_address"]), on_value=block.get("on_value", True) is not False,
                   timeout_s=float(cfg.get("write_timeout_s", 1.0)), **kwargs)

    def _ensure(self) -> Any:
        if self._client is None:
            if self._factory is not None:
                self._client = self._factory()
            else:
                import sys
                if self.stirctl_dir and self.stirctl_dir not in sys.path:
                    sys.path.insert(0, self.stirctl_dir)
                from inductrl.actuator import create_write_client
                self._client = create_write_client(self.host, self.port, self.timeout_s)
        return self._client

    def _write(self, value: bool) -> bool:
        # ADAM 은 한동안 쓰지 않은 연결을 끊습니다. 끊긴 연결에 쓰면 한 번 실패하므로
        # 새로 연결해서 한 번 더 보냅니다(같은 값을 두 번 써도 결과는 같습니다).
        if self._write_once(value):
            return True
        return self._write_once(value)

    def _write_once(self, value: bool) -> bool:
        try:
            client = self._ensure()
            if not client.connect():
                raise ConnectionError("ADAM {}:{} 연결 실패".format(self.host, self.port))
            self.writes.append(value)
            resp = client.write_coil(self.coil, value, slave=self.unit)
            if resp is None or isinstance(resp, Exception) or resp.isError():
                raise RuntimeError("오류 응답: {}".format(resp))
            try:
                client.close()                 # 다음 쓰기는 새 연결로(오래된 연결 끊김 방지)
            except Exception:
                pass
            return True
        except Exception as error:
            self._log("ADAM DO 쓰기 실패({}): {}: {}".format("켜기" if value == self.on_value else "끄기",
                                                         type(error).__name__, error))
            try:
                if self._client is not None:
                    self._client.close()
            except Exception:
                pass
            return False

    def set_speed(self, pct: Any) -> Optional[int]:
        try:
            on = float(pct) > 0
        except (TypeError, ValueError):
            on = True
        if not on:
            return 0 if self.stop() else None
        if self._write(self.on_value):
            self._log("ADAM 코일 {} 켜기 (모터 ON)".format(self.coil))
            return 100
        return None

    def keepalive(self) -> bool:
        """켜진 상태를 다시 씀(같은 값이라 모터는 그대로). ADAM 이 혼자 DO 를 꺼도 다시 켜짐."""
        return self._write_once(self.on_value)

    def stop_keep_reading(self) -> bool:
        """PAUSE 용: 읽기 연결(stirctl)은 끊지 않고 새 연결로 여러 번 끄기. 그래도 안 되면 마지막에만 끊음."""
        for attempt in range(3):   # 최악에도 몇 초 안에 아래 강제 끄기로 넘어감
            if self._write_once(not self.on_value):
                self._log("ADAM 코일 {} 끄기 (모터 OFF, 기록 유지)".format(self.coil))
                return True
            self._sleep(0.2)
        return self.stop()                  # 모터 안전이 먼저: 이때만 기록 연결을 비우고 끔

    def stop(self) -> bool:
        # 먼저 바로 끄기를 보냅니다(센서 읽기는 계속 → 멈춘 뒤 확인 가능).
        if self._write_once(not self.on_value):
            self._log("ADAM 코일 {} 끄기 (모터 OFF)".format(self.coil))
            return True
        # 안 들어가면 읽기 연결을 비우고 새 연결로 빠르게 다시.
        if self.release_bus is not None:
            try:
                self.release_bus()
            except Exception as error:
                self._log("읽기 연결 끊기 실패(계속 끕니다): {}".format(error))
        for attempt in range(6):            # 새 연결로 빠르게 여러 번(끄기는 여러 번 보내도 결과 같음)
            if self._write_once(not self.on_value):
                self._log("ADAM 코일 {} 끄기 (모터 OFF)".format(self.coil))
                return True
            self._sleep(0.2)
        self._log("!!! 모터 끄기 실패: 비상정지 버튼이나 모터 전원을 직접 끄세요 !!!")
        return False

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
