#!/usr/bin/env python3
"""인터넷 없이 MIC 한 대로 전시를 돌리는 로컬 서버 (파이썬 표준 라이브러리만).

한 프로그램이 두 가지를 합니다.
  1) 현장 에이전트: ADAM 값 수집(stirctl observe) + 모터 켜기/끄기 + 다 섞이면 자동 정지
  2) 웹 화면: 같은 웹앱(webapp/public)을 http://localhost:8080 으로 보여 줌
     공유기가 있으면 같은 와이파이의 폰에서도 http://<MIC 주소>:8080 으로 접속

Neon/Vercel 은 쓰지 않습니다(인터넷이 생기면 --with-upload 로 함께 올릴 수 있음).
FIXED / RULE / AI 비교 시뮬레이터는 브라우저 안에서 돌아갑니다(인터넷 필요 없음).

실행 (MIC)
    python3 webapp/mic/local_server.py --config inductrl_stirctl/config.site.json --motor-do
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from agent import Agent, PwmDriver, StirRunner, UploaderChild  # noqa: E402
import cycle_ai
import eta
import mlstop  # noqa: E402
import results  # noqa: E402

LOGGER = logging.getLogger("stir-local")
PUBLIC = HERE.parent / "public"
DEFAULT_SOURCE_ID = "mic-01"
MATERIALS = ("saltwater", "caco3", "caco3_top")
# 2026-12-10: 하부 탁도 삭제 → 웹의 "탄산칼슘"은 상부 탁도만 보는 caco3_top 으로 돌립니다.
MATERIAL_ALIAS = {"caco3": "caco3_top"}
CONTROL_MODES = ("fixed", "timed", "rule", "ai")
MIC_ONLINE_SECONDS = 20.0
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/chart.js": ("chart.js", "text/javascript; charset=utf-8"),
    "/sim.js": ("sim.js", "text/javascript; charset=utf-8"),
    "/live.js": ("live.js", "text/javascript; charset=utf-8"),
    "/aiviz.js": ("aiviz.js", "text/javascript; charset=utf-8"),
    "/sensors.js": ("sensors.js", "text/javascript; charset=utf-8"),
    "/engine.js": ("engine.js", "text/javascript; charset=utf-8"),
    "/ui.js": ("ui.js", "text/javascript; charset=utf-8"),
    "/runview.js": ("runview.js", "text/javascript; charset=utf-8"),
    "/metrics.js": ("metrics.js", "text/javascript; charset=utf-8"),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# 명령 큐 (Neon 대신 메모리) — agent.Agent 가 NeonQueue 처럼 씁니다.
# --------------------------------------------------------------------------- #
def _number(value: Any, low: float, high: float) -> Optional[float]:
    if isinstance(value, str) and value.strip():
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or not low <= value <= high:
        return None
    return float(value)


def start_block_reason(payload: Dict[str, Any], control: Dict[str, Any]) -> Optional[str]:
    """맹물 값·기준값이 있어야 실험을 시작할 수 있음. 맹물 모드는 언제나, 기준 모드는 맹물 값만 있으면 됨."""
    purpose = payload.get("purpose")
    if purpose == "clear" or payload.get("shape_ai"):   # 양 모르는 AI 는 맹물·기준값 없이도 시작
        return None
    if not isinstance(control.get("clear_water_v"), (int, float)):
        return "맹물 값이 없어요. 먼저 [맹물]을 돌려 주세요(30초)."
    if purpose == "reference":
        return None
    from autoctl import find_reference
    if find_reference(control.get("references"), payload.get("water_l"), payload.get("solute_g")) is None:
        return "이 물·가루 양(물 {:g} L · 가루 {:g} g)의 기준값이 없어요. 먼저 [기준]을 돌려 주세요.".format(
            float(payload.get("water_l") or 0), float(payload.get("solute_g") or 0))
    return None


def normalize_command(data: Any) -> Optional[Dict[str, Any]]:
    """webapp/commands.mjs normalizeCommand 와 같은 규칙."""
    if not isinstance(data, dict):
        return None
    action = str(data.get("action") or "").strip().upper()
    if action in ("STOP", "PAUSE", "RESUME", "POWDER"):
        return {"action": action, "payload": {}}
    if action != "START":
        return None
    material = data.get("material")
    control = data.get("control_mode", data.get("controlMode", "rule"))
    cycles = control == "ai_cycles"
    shape = control == "ai_shape"
    if cycles or shape:
        control = "ai"
    purpose = None
    if control in ("clear", "reference"):      # 맹물 · 기준 탭 = RUNNING 과 같은 조작 + 목적 표시
        purpose, control = control, "fixed"
        if purpose == "clear":
            data = dict(data, solute_g=0)
    if material not in MATERIALS or control not in CONTROL_MODES:
        return None
    material = MATERIAL_ALIAS.get(material, material)
    water = _number(data.get("water_l", data.get("waterL", 1)), 0.05, 1)
    solute = _number(data.get("solute_g", data.get("soluteG", 0.5)), 0, 200)
    if solute is not None:
        solute = round(solute, 2)              # 가루는 0.01 g 단위(0.01, 0.02, 0.05 …)
    rpm = _number(data.get("target_rpm_pct", data.get("targetRpmPct", 60)), 10, 100)
    if water is None or solute is None or rpm is None:
        return None
    label = str(data.get("label") or "").strip()[:40]
    payload = {"material": material, "water_l": water, "solute_g": solute,
               "control_mode": control, "target_rpm_pct": int(round(rpm))}
    if cycles:
        if material != "caco3_top" or solute <= 0:
            return None
        payload["cycle_ai"] = True
    if shape:
        if material != "caco3_top":
            return None
        payload["shape_ai"] = True             # 가루 양은 기록용(모르면 0 도 가능)
        if data.get("amount_unknown"):         # AI: 물·가루 입력 안 함 → 센서만 보고 판단, 기록은 '양 모름'
            payload.update(amount_unknown=True, water_l=1.0, solute_g=0.0)
    if label:
        payload["label"] = label
    if purpose:
        payload["purpose"] = purpose
    if purpose == "reference":
        payload["auto"] = True                 # 한 번 누르면 기계가 3번: 교반 → PAUSE → 가라앉으면 STOP → 다음
    return {"action": "START", "payload": payload}


class LocalQueue:
    def __init__(self, source: str = DEFAULT_SOURCE_ID, pin: str = "",
                 clock: Any = time.monotonic) -> None:
        self.source = source
        self.pin = pin
        self._clock = clock
        self.start_guard = None  # type: Optional[Any]   # payload → 막을 이유(문구) 또는 None
        self._lock = threading.Lock()
        self._seq = 0
        self.commands = []  # type: List[Dict[str, Any]]
        self.mic = None  # type: Optional[Dict[str, Any]]
        self._mic_seen = None  # type: Optional[float]

    # --- 에이전트 쪽 (NeonQueue 와 같은 이름) ---
    def stop_pending(self):
        with self._lock:
            return any(c["action"] == "STOP" and c["status"] == "PENDING" for c in self.commands)

    def claim(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            pending = [c for c in self.commands if c["status"] == "PENDING"]
            if not pending:
                return None
            pending.sort(key=lambda c: (c["action"] != "STOP", c["id"]))
            command = pending[0]
            command.update(status="RUNNING", updated_at=now_iso(), started_at=now_iso())
            return {"id": command["id"], "action": command["action"], "payload": dict(command["payload"]),
                    "created_at": command["created_at"]}

    def finish(self, command_id: int, status: str, error: Optional[str] = None,
               result: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            for command in self.commands:
                if command["id"] == command_id:
                    command.update(status=status, error_message=error, result=result or {},
                                   updated_at=now_iso(), finished_at=now_iso())

    def heartbeat(self, **fields: Any) -> None:
        with self._lock:
            self._mic_seen = self._clock()
            self.mic = {
                "id": self.source,
                "state": fields.get("state", "idle"),
                "stirctl_mode": fields.get("mode"),
                "active_batch_id": fields.get("batch_id"),
                "current_command_id": fields.get("command_id"),
                "last_seen_at": now_iso(),
                "detail": fields.get("detail") or {},
                "pause": (fields.get("detail") or {}).get("pause"),
                "cycle": (fields.get("detail") or {}).get("cycle"),
                "powder": (fields.get("detail") or {}).get("powder"),
                "settle": (fields.get("detail") or {}).get("settle"),
                "ref_auto": (fields.get("detail") or {}).get("ref_auto"),
            }

    def cancel_pending_starts(self, reason: str) -> int:
        count = 0
        with self._lock:
            for command in self.commands:
                if command["action"] == "START" and command["status"] == "PENDING":
                    command.update(status="CANCELED", error_message=reason, updated_at=now_iso())
                    count += 1
        return count

    def recover(self, max_age_s: float = 120.0) -> Dict[str, int]:
        return {"failed": 0, "stale": 0, "stops": 0}

    def close(self) -> None:
        return None

    # --- 웹 쪽 ---
    def _mic_view(self) -> Optional[Dict[str, Any]]:
        if self.mic is None or self._mic_seen is None:
            return None
        age = max(0.0, self._clock() - self._mic_seen)
        view = {k: v for k, v in self.mic.items() if k != "detail"}
        view["age_s"] = round(age, 1)
        view["online"] = age <= MIC_ONLINE_SECONDS and self.mic.get("state") != "stopped"
        return view

    @staticmethod
    def _view(command: Dict[str, Any]) -> Dict[str, Any]:
        return {k: command.get(k) for k in ("id", "action", "status", "payload", "created_at", "updated_at",
                                            "started_at", "finished_at", "error_message")}

    def status(self, batch: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            active = next((c for c in reversed(self.commands)
                           if c["action"] == "START" and c["status"] in ("PENDING", "RUNNING")), None)
            stop = next((c for c in reversed(self.commands)
                         if c["action"] == "STOP" and c["status"] in ("PENDING", "RUNNING")), None)
            recent = [{k: c.get(k) for k in ("id", "action", "status", "created_at", "updated_at", "error_message")}
                      for c in reversed(self.commands[-5:])]
            return {
                "mode": "mic_local",
                "pin_required": bool(self.pin),
                "mic_online_seconds": MIC_ONLINE_SECONDS,
                "server_time": now_iso(),
                "mic": self._mic_view(),
                "active": self._view(active) if active else None,
                "stop": {k: stop.get(k) for k in ("id", "status", "created_at", "updated_at", "error_message")}
                if stop else None,
                "recent": recent,
                "batch": batch,
                "running": active is not None,
            }

    def send(self, data: Any, pin: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        command = normalize_command(data)
        if command is None:
            return 400, {"ok": False, "error": "invalid", "message": "명령 형식이 올바르지 않습니다."}
        if self.pin and str(pin if pin is not None else (data or {}).get("pin", "")) != self.pin:
            return 401, {"ok": False, "error": "pin", "message": "운영 PIN 이 필요합니다."}
        with self._lock:
            if command["action"] == "POWDER":
                running = next((c for c in self.commands
                                if c["action"] == "START" and c["status"] == "RUNNING"), None)
                if running is None:
                    return 409, {"ok": False, "error": "no_run",
                                 "message": "진행 중인 실험이 없습니다. 먼저 START 로 맹물을 돌려 주세요."}
            if command["action"] in ("PAUSE", "RESUME"):
                running = next((c for c in self.commands
                                if c["action"] == "START" and c["status"] == "RUNNING"), None)
                if running is None:
                    return 409, {"ok": False, "error": "no_run",
                                 "message": "진행 중인 실험이 없습니다. 먼저 START 를 눌러 주세요."}
                if (running.get("payload") or {}).get("control_mode") != "fixed":
                    return 409, {"ok": False, "error": "mode",
                                 "message": "일시정지는 RUNNING 모드에서만 쓸 수 있습니다."}
            if command["action"] == "START" and self.start_guard is not None:
                why = self.start_guard(command["payload"])
                if why:
                    return 409, {"ok": False, "error": "need_reference", "message": why}
            if command["action"] == "START":
                mic = self._mic_view()
                if not (mic and mic["online"]):
                    return 503, {"ok": False, "error": "mic_offline", "mic": mic,
                                 "message": "MIC 에이전트가 응답하지 않습니다. 프로그램을 다시 켜 주세요."}
                busy = next((c for c in self.commands
                             if c["action"] == "START" and c["status"] in ("PENDING", "RUNNING")), None)
                if busy is not None:
                    return 409, {"ok": False, "error": "conflict", "active": self._view(busy),
                                 "message": "지금 교반이 진행 중입니다. 끝나거나 정지한 뒤에 시작할 수 있습니다."}
            self._seq += 1
            row = {"id": self._seq, "action": command["action"], "payload": command["payload"],
                   "status": "PENDING", "created_at": now_iso(), "updated_at": now_iso(),
                   "started_at": None, "finished_at": None, "error_message": None}
            self.commands.append(row)
            del self.commands[:-50]
        return 202, {"ok": True,
                     "command": {"id": row["id"], "action": row["action"], "status": "PENDING",
                                 "created_at": row["created_at"]},
                     "message": {"START": "시작 명령을 보냈습니다.", "PAUSE": "일시정지했습니다. START 로 다시 돌릴 수 있어요.",
                                 "RESUME": "다시 시작합니다.",
                                 "POWDER": "가루 넣음을 기록했습니다. 지금부터 판정을 시작해요."}.get(command["action"], "정지 명령을 보냈습니다.")}


# --------------------------------------------------------------------------- #
# SQLite 읽기 — webapp/store.mjs 와 같은 응답 모양
# --------------------------------------------------------------------------- #
DISPLAY_CHANNELS = ("rpm", "conductivity", "turbidity_top", "turbidity_bottom", "temp_c", "power_w")
STAT_CHANNELS = ("rpm", "conductivity", "turbidity_top", "turbidity_bottom", "temp_c", "power_w")
READING_CHANNELS = ("rpm", "conductivity", "turbidity_top", "turbidity_bottom", "rotation_counter",
                    "temp_c", "power_w", "motor_on", "ml_prob")
HIDDEN_STATUSES = ("UNMAPPED", "RPM_UNCONFIGURED")   # 쓰지 않는 채널(상부 탁도·RPM)은 화면에서 뺌
LABELS = {
    "run_started": "수집 시작", "batch_started": "교반 시작", "warning": "경고", "overrun": "수집 주기 초과",
    "COUNTER_RESET": "회전 카운터 초기화", "counter_gap": "회전 카운터 데이터 누락",
    "hold_reset": "유지시간 초기화", "candidate": "교반 완료 후보", "stop_blocked": "정지 요청 차단",
    "stop_requested": "MIC 정지 요청 기록", "modbus_response": "정지 요청 응답 기록",
    "stop_confirmed": "정지 확인", "stop_unconfirmed": "정지 미확인", "stop_observed": "정지 관측",
    "run_finished": "수집 종료", "error": "수집 오류", "speed_change": "속도 변경",
    "no_material": "섞을 재료 없음(맑은 물)", "recheck_started": "멈추고 확인 중", "restir_started": "덜 섞임 → 다시 교반", "recheck_ok": "확인 끝: 다 섞임 유지",
    "fusion_hold": "퓨전 보류", "fusion_ready": "퓨전 조건 충족", "fusion_timeout": "퓨전 우회 정지",
    "turbidity_saturated": "탁도 포화(전력으로 확인)", "paused": "일시정지", "resumed": "다시 시작",
    "sensor_stale_warn": "데이터 끊김(ADAM 응답 없음)", "sensor_back": "데이터 다시 들어옴",
    "motor_keepalive_failed": "모터 켜기 다시 보내기 실패",
    "powder_added": "가루 넣음", "settled": "맑은 물 값 근처(가라앉음)", "settle_started": "가라앉히기(모터 꺼짐)", "clear_saved": "맹물 값 저장", "reference_auto": "기준 실험 처리", "reference_used": "기준값 판정", "reference_missing": "기준값 없음(예전 판정)",
    "ml_stop": "AI 판단: 멈춰도 합격 예상", "restir_limit": "재교반 최대 도달", "ml_missing": "AI 못 씀(RULE 방식)",
}
BATCH_COLUMNS = "batch_id, material, mode, scenario, created_at_utc, finished_at_utc, final_status"


def _iso(text: Any) -> Optional[str]:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _detail_of(events: Any, code: str) -> Optional[Dict[str, Any]]:
    """그 이벤트의 마지막 detail(JSON) — 화면 계산용(기준값·가루 넣은 시각)."""
    for e in reversed(list(events)):
        if e["event_type"] == code:
            try:
                d = json.loads(e["detail_json"] or "{}")
            except ValueError:
                return None
            if isinstance(d, dict):
                d["elapsed_s"] = e["elapsed_s"]
                return d
    return None


def _event_detail(event_type: str, detail_json: Optional[str]) -> str:
    try:
        detail = json.loads(detail_json or "{}") or {}
    except ValueError:
        detail = {}
    if event_type == "candidate":
        return "검증된 판정 기준을 충족했습니다." if detail.get("verified") is True else "미검증 판정입니다."
    if event_type == "stop_confirmed":
        return "회전수로 정지를 확인했습니다." if detail.get("method") == "rpm" else "MIC에서 정지를 확인했습니다."
    if event_type in ("stop_requested", "stop_unconfirmed"):
        reason = {"mix_complete": "다 섞임 판정", "max_run_time": "최대 운전 시간", "sensor_stale": "센서 기록 끊김",
                  "pwm_stop_failed": "모터 정지 응답 없음", "no_material": "섞을 재료 없음(맑은 물)",
                  "fixed_time": "정해진 시간 끝", "restir_done": "다시 교반 끝",
                  "restir_limit": "재교반 최대 도달"}.get(detail.get("reason"), "")
        return reason
    return ""


def _summary_of(events: Any) -> Optional[Dict[str, Any]]:
    for e in reversed(list(events)):
        if e["event_type"] == "run_summary":
            try:
                return json.loads(e["detail_json"] or "{}")
            except ValueError:
                return None
    return None


class LocalStore:
    def __init__(self, path: str) -> None:
        self.path = path

    def _connect(self) -> Optional[sqlite3.Connection]:
        if not os.path.exists(self.path):
            return None
        con = sqlite3.connect("file:{}?mode=ro".format(Path(self.path).as_posix()), uri=True, timeout=1.5)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def _base(row: sqlite3.Row) -> Dict[str, Any]:
        return {"id": row["batch_id"], "material": row["material"], "mode": row["mode"],
                "scenario": row["scenario"], "created_at": row["created_at_utc"], "final_status": row["final_status"]}

    def _run(self, con: sqlite3.Connection, batch: sqlite3.Row) -> Dict[str, Any]:
        bid = batch["batch_id"]
        marks = ",".join("'{}'".format(c) for c in READING_CHANNELS)
        readings = con.execute(
            "SELECT channel, collected_at_utc, elapsed_s, value, unit, status FROM readings "
            "WHERE batch_id = ? AND channel IN ({}) ORDER BY elapsed_s, id".format(marks), (bid,)).fetchall()
        events = con.execute("SELECT event_type, at_utc, elapsed_s, detail_json FROM events WHERE batch_id = ? "
                             "ORDER BY id", (bid,)).fetchall()
        decision = con.execute("SELECT elapsed_s, state, rpm, hold_s, verified, reasons_json FROM decision_log "
                               "WHERE batch_id = ? ORDER BY seq DESC, id DESC LIMIT 1", (bid,)).fetchone()
        entries = con.execute("SELECT id, kind, position, metric, value, unit, passed, measured_at_utc, note "
                              "FROM manual_entries WHERE batch_id = ? ORDER BY id DESC LIMIT 100", (bid,)).fetchall()
        samples = []  # type: List[Dict[str, Any]]
        latest = {}  # type: Dict[str, Any]
        units = {}  # type: Dict[str, str]
        last_at = None  # type: Optional[str]
        for r in readings:
            if r["status"] in HIDDEN_STATUSES:
                continue
            value = r["value"] if r["status"] == "OK" and r["value"] is not None else None
            at = _iso(r["collected_at_utc"])
            latest[r["channel"]] = {"value": value, "status": r["status"], "collected_at_utc": at}
            units[r["channel"]] = r["unit"] or units.get(r["channel"], "")
            if r["channel"] not in DISPLAY_CHANNELS:
                continue
            samples.append({"elapsed_s": r["elapsed_s"], r["channel"]: value})
            if at and (last_at is None or at > last_at):
                last_at = at
        if "turbidity_top" not in latest and "turbidity_bottom" in latest:   # 예전(하부) 기록
            latest["turbidity_top"] = dict(latest["turbidity_bottom"], alias_of="turbidity_bottom")
            units["turbidity_top"] = units.get("turbidity_bottom", "")
        last_event = max([e["elapsed_s"] or 0 for e in events] or [0])
        elapsed = max(0.0, (decision["elapsed_s"] if decision else 0) or 0,
                      samples[-1]["elapsed_s"] if samples else 0, last_event)
        run = self._base(batch)
        run.update({
            "elapsed_s": elapsed,
            "duration_s": elapsed,
            "current_decision": dict(decision) if decision else None,
            "metrics": [k for k in STAT_CHANNELS if k in latest],
            "latest": latest,
            "units": units,
            "sim": None,
            "last_reading_at": last_at,
            "samples": samples,
            "events": [{"code": e["event_type"], "elapsed_s": e["elapsed_s"],
                        "title": LABELS.get(e["event_type"], e["event_type"]),
                        "detail": _event_detail(e["event_type"], e["detail_json"])} for e in events],
            "entries": [dict(e, source="MIC") for e in entries],
            "summary": _summary_of(events),
            "reference": _detail_of(events, "reference_used"),
            "powder": _detail_of(events, "powder_added"),
        })
        return run

    def snapshot(self) -> Dict[str, Any]:
        con = self._connect()
        if con is None:
            return {"mode": "sqlite", "received_at": None, "manual_enabled": False, "live": None, "recordings": []}
        try:
            batches = con.execute("SELECT {} FROM batches ORDER BY created_at_utc DESC, batch_id DESC LIMIT 9"
                                  .format(BATCH_COLUMNS)).fetchall()
            live = self._run(con, batches[0]) if batches else None
            return {"mode": "sqlite", "received_at": live["last_reading_at"] if live else None,
                    "manual_enabled": False, "live": live,
                    "recordings": [self._base(b) for b in batches if b["finished_at_utc"] is not None][:8]}
        except sqlite3.Error:
            return {"mode": "sqlite", "received_at": None, "manual_enabled": False, "live": None, "recordings": []}
        finally:
            con.close()

    def batch(self, batch_id: str) -> Optional[Dict[str, Any]]:
        con = self._connect()
        if con is None:
            return None
        try:
            row = con.execute("SELECT {} FROM batches WHERE batch_id = ?".format(BATCH_COLUMNS),
                              (batch_id,)).fetchone()
            return self._run(con, row) if row else None
        except sqlite3.Error:
            return None
        finally:
            con.close()

    def latest_batch(self) -> Optional[Dict[str, Any]]:
        con = self._connect()
        if con is None:
            return None
        try:
            b = con.execute("SELECT {} FROM batches ORDER BY created_at_utc DESC, batch_id DESC LIMIT 1"
                            .format(BATCH_COLUMNS)).fetchone()
            return {"id": b["batch_id"], "material": b["material"], "mode": b["mode"], "status": b["final_status"],
                    "created_at": b["created_at_utc"], "finished_at": b["finished_at_utc"]} if b else None
        except sqlite3.Error:
            return None
        finally:
            con.close()


class NoMotor:
    """모터 없이 센서만: 켜기/끄기 명령을 보내지 않습니다."""

    enabled = False
    can_vary_speed = False

    def set_speed(self, pct: Any) -> None:
        return None

    def stop(self) -> bool:
        return True

    def close(self) -> None:
        return None


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
NAV_OLD = '<a href="#compare" data-page="compare">결과 비교</a>'
NAV_NEW = '<a href="/results">실험 기록</a>'   # 잘 안 쓰던 '결과 비교' 자리를 실험 기록으로 (기준값은 실험 기록 아래)


class ResultsContext:
    """/results 화면이 쓰는 경로들."""

    def __init__(self, db_path: str, config_path: str, stirctl_dir: str, demo: bool = False,
                 model_path: Optional[str] = None) -> None:
        self.db_path = db_path
        self.config_path = config_path
        self.validator = results.stirctl_validator(stirctl_dir)
        self.demo = demo
        self.model_path = model_path or str(Path(db_path).parent / "ml_model.json")
        self._ml_lock = threading.Lock()
        self.ml_training = False
        self.ml_last = None  # type: Optional[Dict[str, Any]]
        self.cycle_last = None

    def _recheck(self) -> Dict[str, Any]:
        """AI 학습 라벨 = RULE 의 정지 후 확인과 같은 기준(기준값 drift × 배수, 30초)."""
        s = self.settings()
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                control = json.load(fh).get("control") or {}
        except (OSError, ValueError, AttributeError):
            control = {}

        def num(key: str, default: float) -> float:
            v = control.get(key, s.get(key))
            return float(v) if isinstance(v, (int, float)) else float(default)
        cw = control.get("clear_water_v", s.get("clear_water_v"))
        return {"dispersion_config": control.get("dispersion"), "refs": control.get("references") or [],
                "clear_water_v": float(cw) if isinstance(cw, (int, float)) else None,
                "check_s": mlstop.CHECK_S,
                "factor": num("ref_drift_factor", mlstop.DRIFT_FACTOR),
                "min_v": num("ref_drift_min_v", mlstop.DRIFT_MIN_V),
                "reach_pct": num("ref_reach_pct", mlstop.REACH_PCT)}

    def _ml_stop_rule(self) -> Dict[str, Any]:
        """AI 멈춤 기준(설정에 고정). 비교 실험 중에는 바꾸지 않기."""
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                control = json.load(fh).get("control") or {}
        except (OSError, ValueError, AttributeError):
            control = {}
        th, need = control.get("ml_threshold"), control.get("ml_consecutive")
        return {"threshold": float(th) if isinstance(th, (int, float)) else mlstop.THRESHOLD,
                "consecutive": int(need) if isinstance(need, (int, float)) else mlstop.CONSECUTIVE}

    def _ml_options(self) -> Dict[str, Any]:
        """학습 방식: ml_engine "auto"(PyTorch 있으면 PyTorch) | "logistic", ml_augment true/false."""
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                control = json.load(fh).get("control") or {}
        except (OSError, ValueError, AttributeError):
            control = {}
        engine = control.get("ml_engine")
        return {"engine": engine if engine in ("auto", "logistic") else "auto",
                "use_augment": control.get("ml_augment") is not False}

    def ml_status(self) -> Dict[str, Any]:
        try:
            out = mlstop.status(self.db_path, self.model_path, **self._recheck())
            out["stop_rule"] = self._ml_stop_rule()
        except Exception as error:  # 기록이 깨져도 화면은 뜨게
            out = {"samples": 0, "runs": 0, "holds": 0, "min_samples": mlstop.MIN_SAMPLES, "enough": False,
                   "model": None, "error": str(error)}
        out.update(training=self.ml_training, last=self.ml_last)
        return out

    def cycle_status(self):
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                maximum = cycle_ai.limit(json.load(fh).get("control") or {})
        except (OSError, ValueError, TypeError, AttributeError):
            maximum = None
        import shape_ai
        return {"model": cycle_ai.load(self.model_path), "shape": shape_ai.load(self.model_path),
                "training": self.ml_training, "progress": getattr(self, "train_progress", None),
                "last": self.cycle_last, "max_restirs": maximum}

    def _train_report(self, **kw):
        """학습 과정 → 화면(손실 곡선·단계). 학습 스레드에서 부름."""
        p = dict(getattr(self, "train_progress", None) or {"losses": []})
        if "loss" in kw:
            p["losses"] = (p.get("losses") or [])[-200:] + [[kw["epoch"], round(kw["loss"], 5)]]
        p.update({k: v for k, v in kw.items() if k != "loss"})
        self.train_progress = p

    def ml_train(self, cycles=False) -> bool:
        """학습을 뒤에서 시작. 이미 학습 중이면 False."""
        with self._ml_lock:
            if self.ml_training:
                return False
            self.ml_training = True

        self.train_progress = {"stage": "start", "losses": [], "started": time.time()}

        def work() -> None:
            try:
                if cycles:
                    import shape_ai
                    result = shape_ai.train(self.db_path, self.model_path, progress=self._train_report)
                    try:
                        cycle_ai.train(self.db_path, self.model_path)   # 예전 회차 기준도 같이 갱신(참고용)
                    except Exception as error:
                        LOGGER.info("회차 학습 건너뜀: %s", error)
                else:
                    result = mlstop.train(self.db_path, self.model_path, **self._ml_stop_rule(),
                                          **self._ml_options(), **self._recheck())
            except Exception as error:
                result = {"ok": False, "reason": "error", "message": "학습 실패: {}".format(error)}
            LOGGER.info("AI 학습: %s", result.get("message"))
            if cycles:
                self.cycle_last = result
            else:
                self.ml_last = result
            self.ml_training = False

        threading.Thread(target=work, name="ml-train", daemon=True).start()
        return True

    def settings(self) -> Dict[str, Any]:
        try:
            return results.current_settings(self.config_path)
        except (OSError, ValueError):
            return {}


def make_handler(queue: LocalQueue, store: LocalStore, ctx: Optional[ResultsContext] = None) -> type:
    class Handler(BaseHTTPRequestHandler):
        server_version = "InduCTRL-local"

        def log_message(self, fmt: str, *args: Any) -> None:  # 조용히
            LOGGER.debug("%s " + fmt, self.address_string(), *args)

        def _json(self, status: int, body: Any) -> None:
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _send(self, status: int, data: bytes, ctype: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _results_page(self, message: str = "", ok: bool = True) -> None:
            assert ctx is not None
            page = results.render_page(results.list_runs(ctx.db_path), ctx.settings(), message, ok)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

        def _body(self) -> Any:
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                return None
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 4096:
                return None
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except ValueError:
                return None

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            route = url.path
            if route in ("/api/snapshot", "/api/live"):
                snap = store.snapshot()
                snap.update(sim_enabled=False, sim_running=False, sim_config=None, sim_batch=None,
                            control_enabled=True, pin_required=bool(queue.pin))
                self._json(200, snap)
            elif route == "/api/batch":
                bid = (parse_qs(url.query).get("id") or [""])[0]
                batch = store.batch(bid) if bid and len(bid) <= 250 else None
                self._json(200 if batch else 404, batch)
            elif route == "/api/command/status":
                self._json(200, queue.status(store.latest_batch()))
            elif route == "/results" and ctx is not None:
                self._results_page()
            elif route == "/api/results" and ctx is not None:
                runs = results.list_runs(ctx.db_path)
                settings = ctx.settings()
                self._json(200, {"runs": runs, "compare": results.compare(runs, results.reference_run_ids(settings)),
                                 "settings": settings,
                                 "hint": results.running_hint(runs)})
            elif route == "/api/csv/summary" and ctx is not None:
                self._send(200, results.summary_csv(ctx.db_path).encode("utf-8"), "text/csv; charset=utf-8",
                           {"Content-Disposition": 'attachment; filename="experiments-summary.csv"'})
            elif route == "/api/csv" and ctx is not None:
                bid = (parse_qs(url.query).get("id") or [""])[0]
                text = results.batch_csv(ctx.db_path, bid) if bid and len(bid) <= 250 else None
                if text is None:
                    self._json(404, {"ok": False, "error": "not_found"})
                    return
                safe = "".join(ch for ch in bid if ch.isalnum() or ch in "-_")[:80] or "batch"
                self._send(200, text.encode("utf-8"), "text/csv; charset=utf-8",
                           {"Content-Disposition": 'attachment; filename="{}.csv"'.format(safe)})
            elif route == "/reference" and ctx is not None:
                q = parse_qs(url.query)
                page = results.render_reference_page(results.list_runs(ctx.db_path), ctx.settings(),
                                                     (q.get("msg") or [""])[0][:300], (q.get("ok") or ["1"])[0] == "1")
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif route == "/api/ml/cycles" and ctx is not None:
                self._json(200, ctx.cycle_status())
            elif route == "/api/ml" and ctx is not None:
                self._json(200, ctx.ml_status())
            elif route == "/api/sim/status":
                self._json(200, {"enabled": False, "running": False, "batch": None})
            elif route in STATIC:
                name, ctype = STATIC[route]
                try:
                    data = (PUBLIC / name).read_bytes()
                except OSError:
                    self.send_error(404)
                    return
                if route == "/" and ctx is not None:   # 위 메뉴에 '실험 결과' 링크
                    data = data.decode("utf-8").replace(NAV_OLD, NAV_NEW, 1).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
            else:
                self.send_error(404)

        def do_POST(self) -> None:  # noqa: N802
            route = urlparse(self.path).path
            if route == "/api/command":
                body = self._body()
                if body is None:
                    self._json(400, {"ok": False, "error": "invalid", "message": "JSON 본문이 필요합니다."})
                    return
                status, result = queue.send(body, pin=self.headers.get("x-exhibition-pin"))
                self._json(status, result)
            elif route == "/api/settings" and ctx is not None:
                ctype = (self.headers.get("Content-Type") or "").lower()
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > 4096:
                    self._json(400, {"ok": False, "message": "본문이 비었거나 너무 깁니다."})
                    return
                raw = self.rfile.read(length).decode("utf-8", "replace")
                is_json = ctype.startswith("application/json")
                try:
                    form = json.loads(raw) if is_json else {k: v[0] for k, v in parse_qs(raw).items()}
                except ValueError:
                    form = None
                if not isinstance(form, dict):
                    self._json(400, {"ok": False, "message": "형식이 잘못됐습니다."})
                    return
                try:
                    ok, message = results.save_settings(ctx.config_path, form, ctx.validator)
                except (OSError, ValueError) as error:
                    ok, message = False, "저장 실패: {}".format(error)
                LOGGER.info("설정 변경: %s", message)
                if is_json:
                    self._json(200 if ok else 400, {"ok": ok, "message": message, "settings": ctx.settings()})
                else:
                    self._results_page(message, ok)
            elif route in ("/api/reference/preview", "/api/reference/save") and ctx is not None:
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if 0 < length <= 65536 else None
                except ValueError:
                    body = None
                ids = body.get("ids") if isinstance(body, dict) else None
                if not isinstance(ids, list):
                    self._json(400, {"ok": False, "message": "실험 목록이 필요합니다."})
                    return
                ok, message, ref = results.reference_from_runs(ctx.db_path, [str(i) for i in ids])
                if route.endswith("save") and ok:
                    if ref["n"] < 3:
                        ok, message = False, "기준값은 실험 3개 이상으로 만들어 주세요."
                    else:
                        try:
                            results.save_reference(ctx.config_path, ref)
                            message = "저장했습니다: " + message
                            LOGGER.info("기준값 저장: %s", message)
                        except (OSError, ValueError) as error:
                            ok, message = False, "저장 실패: {}".format(error)
                self._json(200 if ok else 400, {"ok": ok, "message": message, "ref": ref})
            elif route == "/api/reference/delete" and ctx is not None:
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(min(length, 4096)).decode("utf-8", "replace")).items()}
                try:
                    ok, message = results.delete_reference(ctx.config_path, form.get("water_l"), form.get("solute_g"))
                except (OSError, ValueError) as error:
                    ok, message = False, "지우기 실패: {}".format(error)
                self._results_page(message, ok)
            elif route == "/api/batch/delete-selected" and ctx is not None:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > 262144:
                    self._results_page("선택한 기록이 없거나 너무 많습니다.", False)
                    return
                ids = parse_qs(self.rfile.read(length).decode("utf-8", "replace")).get("id") or []
                ok, message = results.delete_many(ctx.db_path, ids)
                LOGGER.info("기록 선택 삭제: %s", message)
                self._results_page(message, ok)
            elif route == "/api/batch/delete-all" and ctx is not None:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 4096:
                    self._results_page("요청이 너무 깁니다.", False)
                    return
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode("utf-8", "replace")).items()}
                if form.get("all") != "1":
                    self._results_page("전체 삭제 확인값이 없습니다.", False)
                    return
                ok, message = results.delete_all(ctx.db_path)
                LOGGER.info("기록 전체 삭제: %s", message)
                self._results_page(message, ok)
            elif route in ("/api/batch/rename", "/api/batch/delete") and ctx is not None:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > 4096:
                    self._results_page("요청이 비었거나 너무 깁니다.", False)
                    return
                raw = self.rfile.read(length).decode("utf-8", "replace")
                form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
                bid = str(form.get("id") or "")[:250]
                if route.endswith("rename"):
                    ok, message = results.rename_batch(ctx.db_path, bid, form.get("label", ""))
                else:
                    ok, message = results.delete_batch(ctx.db_path, bid)
                LOGGER.info("기록 %s: %s %s", "이름" if route.endswith("rename") else "삭제", bid, message)
                self._results_page(message, ok)
            elif route == "/api/eta/train" and ctx is not None:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= 1024:
                    self.send_error(400)
                    return
                form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
                if queue.pin and form.get("pin", [""])[0] != queue.pin:
                    self._results_page("PIN을 확인하세요.", False)
                    return
                try:
                    ok, message = eta.train(ctx.db_path, ctx._recheck(), Path(ctx.model_path).with_name("eta.json"))
                except Exception as error:
                    ok, message = False, "잔여 시간 학습 실패: {}".format(error)
                self._results_page(message, ok)
            elif route in ("/api/ml/train", "/api/ml/cycles/train") and ctx is not None:
                if queue.pin and self.headers.get("x-exhibition-pin") != queue.pin:
                    self._json(403, {"ok": False, "message": "PIN 이 필요합니다."})
                    return
                started = ctx.ml_train(cycles=True) if route == "/api/ml/cycles/train" else ctx.ml_train()
                self._json(202 if started else 409, {"ok": started, "message": "학습을 시작했습니다." if started
                                                     else "이미 학습 중입니다."})
            elif route in ("/api/sim/start", "/api/sim/stop"):
                # 비교 시뮬레이터는 브라우저 엔진(engine.js)으로 돌립니다.
                self._json(503, {"ok": False, "error": "sim_disabled"})
            else:
                self.send_error(405)

    return Handler


# --------------------------------------------------------------------------- #
# 실행
# --------------------------------------------------------------------------- #
def lan_addresses() -> List[str]:
    import socket
    found = []  # type: List[str]
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return found


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True, help="inductrl_stirctl/config.site.json")
    p.add_argument("--db", default=str(Path.home() / "stir" / "data.sqlite3"), help="기록 SQLite 경로")
    p.add_argument("--port", type=int, default=8080, help="웹 포트 (기본 8080)")
    p.add_argument("--motor-do", action="store_true", help="ADAM 디지털 출력(motor_do.coil_address)으로 모터 켜기/끄기")
    p.add_argument("--no-motor", action="store_true", help="모터 없이 센서만(ADAM 값·온도 확인용)")
    p.add_argument("--pwm-port", default=None, help="우노 PWM 포트(속도 조절, --motor-do 대신)")
    p.add_argument("--temp-port", default=None, help="ESP32 온도 포트 (기본: config temperature.port)")
    p.add_argument("--pin", default=os.environ.get("EXHIBITION_PIN", ""), help="웹 시작/정지 PIN (선택)")
    p.add_argument("--source", default=os.environ.get("MIC_SOURCE_ID") or DEFAULT_SOURCE_ID)
    p.add_argument("--with-upload", action="store_true", help="인터넷이 있을 때 Neon 업로드도 함께(NEON_UPLOAD_URL 필요)")
    p.add_argument("--upload-state", default=str(Path.home() / "stir" / "upload-checkpoint.json"))
    p.add_argument("--demo", action="store_true", help="리허설: 가짜 ADAM·가짜 온도로 전체 흐름 연습(하드웨어 필요 없음)")
    p.add_argument("--demo-port", type=int, default=5020, help="가짜 ADAM 포트 (기본 5020)")
    p.add_argument("--verbose", action="store_true")
    return p


def prepare_demo(config: str, folder: Path, port: int) -> str:
    """진짜 설정을 복사해 ADAM 주소만 가짜(127.0.0.1)로 바꾼 demo 설정을 만듭니다(있으면 그대로 씀)."""
    path = folder / "demo-config.json"
    if path.exists():
        try:   # 예전(하부 탁도) 복사본이면 새 설정으로 다시 만듭니다.
            with open(str(path), encoding="utf-8") as fh:
                old = json.load(fh)
            if "caco3_top" not in (old.get("decision") or {}):
                path.unlink()
        except (OSError, ValueError):
            path.unlink()
    if not path.exists():
        with open(config, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["host"] = "127.0.0.1"
        cfg["port"] = port
        cfg.setdefault("motor_do", {})
        if cfg["motor_do"].get("coil_address") is None:
            cfg["motor_do"]["coil_address"] = 0
        cfg.setdefault("temperature", {})["port"] = "demo"
        cfg["_demo_note"] = "리허설용 복사본. 진짜 설정은 inductrl_stirctl/config.site.json"
        with open(str(path), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
    else:
        with open(str(path), encoding="utf-8") as fh:
            cfg = json.load(fh)
        if cfg.get("port") != port:
            cfg["port"] = port
            with open(str(path), "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=2)
    return str(path)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    stirctl_dir = HERE.parent.parent / "inductrl_stirctl"
    config = str(Path(args.config).resolve())
    if args.demo and args.db == str(Path.home() / "stir" / "data.sqlite3"):
        args.db = str(Path.home() / "stir" / "demo.sqlite3")      # 연습 기록은 따로
    Path(args.db).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    db = str(Path(args.db).expanduser().resolve())
    demo_server = None
    if args.demo:
        import fake_adam
        try:
            _plant, demo_server = fake_adam.start_background("127.0.0.1", args.demo_port)
        except OSError as error:
            LOGGER.error("가짜 ADAM 을 %d 포트에 못 띄웠습니다(이미 켜져 있나요?): %s", args.demo_port, error)
            return 2
        config = prepare_demo(config, Path(db).parent, args.demo_port)
        args.motor_do, args.no_motor, args.pwm_port = True, False, None
        LOGGER.info("리허설 모드: 가짜 ADAM 127.0.0.1:%d, 기록 %s", args.demo_port, db)

    from autoctl import AdamDoDriver, AutoControl, BatchDb, TempReader, control_settings
    pwm = PwmDriver(stirctl_dir=str(stirctl_dir), config=config, port=args.pwm_port)  # type: Any
    cfg = pwm._config()
    if not cfg:
        LOGGER.error("설정 파일을 읽지 못했습니다: %s", config)
        return 2
    if args.no_motor:
        pwm = NoMotor()
        LOGGER.info("모터 없이 센서만 기록합니다(--no-motor). 시작 버튼 = 기록 시작.")
    elif args.motor_do:
        try:
            pwm = AdamDoDriver.from_config(cfg, stirctl_dir=str(stirctl_dir), log=LOGGER.info)
        except (ValueError, KeyError) as error:
            LOGGER.error("ADAM 모터 설정 오류: %s", error)
            return 2
    elif not args.pwm_port:
        LOGGER.error("모터 연결 방식을 골라 주세요: --motor-do (ADAM DO), --pwm-port /dev/ttyACM0 (우노), "
                     "또는 센서만 볼 때 --no-motor")
        return 2

    temp_block = cfg.get("temperature") if isinstance(cfg.get("temperature"), dict) else {}
    temp_port = args.temp_port or temp_block.get("port") or "auto"
    temp = None  # type: Any
    if args.demo:
        import fake_adam
        temp = fake_adam.FakeTemp()
    elif str(temp_block.get("source") or "").lower() == "adam":
        LOGGER.info("온도는 ADAM 에서 읽습니다(temperature.source=adam, 주소 %s).", temp_block.get("address_zero_based"))
    elif str(temp_port).lower() not in ("off", "none", "no"):
        temp = TempReader(temp_port, int(temp_block.get("baud") or 115200), log=LOGGER.info).start()

    queue = LocalQueue(source=args.source, pin=args.pin)

    def guard(payload: Dict[str, Any]) -> Optional[str]:
        if payload.get("cycle_ai"):
            if ctx.ml_training or (ctx.cycle_last is not None and not ctx.cycle_last.get("ok")):
                return "회차 학습을 완료한 뒤 교반을 시작해 주세요."
            try:
                cycle_ai.plan(model_path, payload, load_settings())
            except Exception as exc:
                return "회차 학습 확인 필요 · {}".format(exc)
            return None
        if (payload.get("control_mode") == "fixed" and not payload.get("purpose")
                and payload.get("material") == "caco3_top" and payload.get("solute_g")):
            return None  # RUNNING 교사 데이터를 기준 실험 없이도 수집할 수 있다.
        try:
            with open(config, encoding="utf-8") as fh:
                control = json.load(fh).get("control") or {}
        except (OSError, ValueError, AttributeError):
            return None
        return start_block_reason(payload, control)
    queue.start_guard = guard
    store = LocalStore(db)
    runner = StirRunner(python=sys.executable, cwd=str(stirctl_dir), db=db, mode="observe", config=config)
    if hasattr(pwm, "release_bus"):
        pwm.release_bus = runner.halt        # 끄기 전에 읽기 연결부터 비웁니다(빠른 정지)
    def load_settings() -> Dict[str, Any]:
        with open(config, encoding="utf-8") as fh:
            return control_settings(json.load(fh))

    power_block = cfg.get("power") if isinstance(cfg.get("power"), dict) else {}
    power = None  # type: Any
    if not args.demo and str(power_block.get("port", "off")).lower() not in ("off", "none", "no"):
        from autoctl import PowerReader
        supply = power_block.get("supply_voltage") if power_block.get("mode") == "supply_x_current" else None
        power = PowerReader(power_block.get("port") or "auto", power_block.get("baud") or "auto",
                            log=LOGGER.info, supply_v=supply,
                            offset_a=float(power_block.get("current_offset_a") or 0.0)).start()
        if supply:
            LOGGER.info("전력 = 전원 %sV × 측정 전류(대기 %sA 뺌)", supply, power_block.get("current_offset_a"))
    model_path = str(Path(db).parent / ("demo_ml_model.json" if args.demo else "ml_model.json"))
    def on_summary(batch_id: str, summary: Dict[str, Any]) -> None:
        """맹물 모드 → 맑은 물 값 자동 저장, 기준 모드 → 대기 시간·기준값 자동."""
        purpose = summary.get("purpose")
        if purpose == "clear":
            out = results.save_clear_from_run(db, config, batch_id, summary.get("ended_at_s"))
            LOGGER.info("맹물 값 저장: %s", out)
            if out:
                BatchDb(db).add_event(batch_id, "clear_saved", summary.get("ended_at_s") or 0.0, out)
        elif purpose == "reference":
            out = results.after_reference_run(db, config, batch_id, summary)
            LOGGER.info("기준 실험 처리: %s", out)
            BatchDb(db).add_event(batch_id, "reference_auto", summary.get("ended_at_s") or 0.0, out)

    control = AutoControl(pwm=pwm, db=BatchDb(db), settings=control_settings(cfg), temp=temp, power=power,
                          log=LOGGER.info, model_path=model_path,
                          settings_loader=load_settings, on_summary=on_summary)
    agent = Agent(queue=queue, runner=runner, pwm=pwm, source=args.source, mode="observe", db_path=db,
                  control=control)
    uploader = None
    if args.with_upload:
        Path(args.upload_state).parent.mkdir(parents=True, exist_ok=True)
        uploader = UploaderChild(python=sys.executable, script=HERE / "upload.py", db=db,
                                 state=Path(args.upload_state))
    ctx = ResultsContext(db, config, str(stirctl_dir), demo=args.demo, model_path=model_path)
    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(queue, store, ctx))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    LOGGER.info("웹 화면: http://localhost:%d   (실험 결과: http://localhost:%d/results)", args.port, args.port)
    for ip in lan_addresses():
        LOGGER.info("같은 와이파이의 폰: http://%s:%d", ip, args.port)

    def on_term(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    import signal
    signal.signal(signal.SIGTERM, on_term)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, on_term)   # 터미널 창을 닫아도 모터를 끄고 종료
    try:
        agent.start()
        while not agent.stopping:
            if uploader is not None:
                uploader.ensure()
            try:
                agent.tick()
            except Exception as error:
                agent.last_error = "{}: {}".format(type(error).__name__, error)
                LOGGER.warning("주기 오류: %s", agent.last_error)
            time.sleep(1.0)
    except KeyboardInterrupt:
        LOGGER.info("종료 신호(Ctrl+C 또는 창 닫힘) — 모터를 끄고 종료합니다.")
    finally:
        agent.shutdown()
        if uploader is not None:
            uploader.close()
        if temp is not None:
            temp.close()
        if power is not None:
            power.close()
        server.shutdown()
        if demo_server is not None:
            demo_server.shutdown()
        LOGGER.info("종료 (모터 꺼짐)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
