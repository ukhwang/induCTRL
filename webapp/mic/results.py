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
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CSV_CHANNELS = ("turbidity_top", "conductivity", "temp_c", "power_w", "motor_on")
MODE_TEXT = {"fixed": "FIXED(고정 시간)", "rule": "RULE(자동 정지)", "ai": "AI(자동+감속)"}
MATERIAL_TEXT = {"saltwater": "소금물", "caco3": "탄산칼슘", "caco3_top": "탄산칼슘(상부 탁도)"}
REASON_TEXT = {
    "mix_complete": "다 섞여서 자동 정지",
    "fixed_time": "정해진 시간 끝",
    "max_run_time": "최대 시간 안전 정지",
    "sensor_stale": "센서 끊김 안전 정지",
    "manual_or_exit": "정지 버튼 / 프로그램 종료",
}

# 화면에서 바꿀 수 있는 값: (키, 설정 경로, 이름, 최소, 최대)
SETTINGS_FIELDS = (
    ("conductivity_max_range", ("decision", "saltwater", "conductivity_max_range"), "소금물: 흔들림 기준 (V)", 0.001, 5.0),
    ("turbidity_max_range", ("decision", "caco3_top", "turbidity_max_range"), "탄산칼슘: 흔들림 기준 (V)", 0.001, 5.0),
    ("window_seconds", ("decision", "window_seconds"), "흔들림을 보는 시간 (초)", 2.0, 120.0),
    ("hold_seconds", ("decision", "hold_seconds"), "조건 유지 시간 (초)", 0.0, 60.0),
    ("min_stir_seconds", ("decision", "min_stir_seconds"), "최소 교반 시간 (초)", 0.0, 600.0),
    ("fixed_seconds", ("control", "fixed_seconds"), "FIXED 모드 교반 시간 (초)", 5.0, 3600.0),
    ("max_run_seconds", ("control", "max_run_seconds"), "최대 교반 시간 (안전, 초)", 10.0, 7200.0),
    ("motor_rated_w", ("control", "motor_rated_w"), "모터 정격 전력 (W)", 0.1, 2000.0),
    ("recheck_seconds", ("control", "recheck_seconds"), "멈춘 뒤 확인 시간 (초)", 0.0, 120.0),
    ("recheck_delta", ("control", "recheck_delta"), "다시 교반 기준: 멈춘 뒤 바뀐 양 (V)", 0.01, 10.0),
    ("restir_seconds", ("control", "restir_seconds"), "다시 교반 시간 (초)", 3.0, 600.0),
    ("max_restirs", ("control", "max_restirs"), "다시 교반 최대 횟수 (0=끔)", 0.0, 5.0),
)


# --------------------------------------------------------------------------- #
# 읽기
# --------------------------------------------------------------------------- #
def _connect(db_path: str) -> Optional[sqlite3.Connection]:
    if not os.path.exists(db_path):
        return None
    con = sqlite3.connect("file:{}?mode=ro".format(Path(db_path).as_posix()), uri=True, timeout=1.5)
    con.row_factory = sqlite3.Row
    return con


def list_runs(db_path: str, limit: int = 200) -> List[Dict[str, Any]]:
    """끝난 배치 + 요약(run_summary). 최신이 먼저."""
    con = _connect(db_path)
    if con is None:
        return []
    try:
        rows = con.execute("SELECT batch_id, material, created_at_utc, finished_at_utc, final_status FROM batches "
                           "ORDER BY created_at_utc DESC, batch_id DESC LIMIT ?", (limit,)).fetchall()
        summaries = {}  # type: Dict[str, Dict[str, Any]]
        for e in con.execute("SELECT batch_id, detail_json FROM events WHERE event_type = 'run_summary' ORDER BY id"):
            try:
                summaries[e["batch_id"]] = json.loads(e["detail_json"] or "{}")
            except ValueError:
                continue
    except sqlite3.Error:
        return []
    finally:
        con.close()
    runs = []
    for r in rows:
        s = summaries.get(r["batch_id"], {})
        runs.append({
            "id": r["batch_id"],
            "material": s.get("material") or r["material"],
            "control_mode": s.get("control_mode"),
            "label": s.get("label") or "",
            "created_at": r["created_at_utc"],
            "finished": r["finished_at_utc"] is not None,
            "final_status": r["final_status"],
            "on_s": s.get("on_s"),
            "decided_at_s": s.get("decided_at_s"),
            "energy_wh": s.get("energy_wh"),
            "stop_reason": s.get("stop_reason"),
            "restirs": s.get("restirs"),
            "has_summary": bool(s),
        })
    return runs


def compare(runs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """재료마다 가장 최근 FIXED 1개와 가장 최근 RULE(없으면 AI) 1개를 비교합니다."""
    out = []
    for material in ("saltwater", "caco3_top", "caco3"):
        mine = [r for r in runs if r["material"] == material and r["has_summary"] and r["on_s"]]
        fixed = next((r for r in mine if r["control_mode"] == "fixed"), None)
        smart = next((r for r in mine if r["control_mode"] == "rule"), None) or \
            next((r for r in mine if r["control_mode"] == "ai"), None)
        item = {"material": material, "fixed": fixed, "smart": smart,
                "time_saved_pct": None, "energy_saved_pct": None}
        if fixed and smart:
            item["time_saved_pct"] = round(100.0 * (fixed["on_s"] - smart["on_s"]) / fixed["on_s"], 1)
            if fixed.get("energy_wh"):
                item["energy_saved_pct"] = round(
                    100.0 * (fixed["energy_wh"] - (smart.get("energy_wh") or 0)) / fixed["energy_wh"], 1)
        out.append(item)
    return out


def batch_csv(db_path: str, batch_id: str) -> Optional[str]:
    """배치 하나를 '한 줄 = 한 번 측정' 표로. 엑셀에서 바로 열리게 BOM 을 붙입니다."""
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
        events = con.execute("SELECT event_type, elapsed_s, detail_json FROM events WHERE batch_id = ? ORDER BY id",
                             (batch_id,)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    table = {}  # type: Dict[int, Dict[str, Any]]
    for r in rows:
        line = table.setdefault(r["seq"], {"seq": r["seq"], "elapsed_s": r["elapsed_s"], "time_utc": r["collected_at_utc"]})
        if r["status"] == "OK" and r["value"] is not None:
            line[r["channel"]] = r["value"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["# batch_id", batch_id])
    for e in events:
        if e["event_type"] in ("run_summary", "candidate", "stop_requested", "stop_confirmed", "stop_unconfirmed"):
            w.writerow(["# event", e["event_type"], e["elapsed_s"], e["detail_json"]])
    w.writerow(["seq", "elapsed_s", "time_utc"] + list(CSV_CHANNELS))
    for seq in sorted(table):
        line = table[seq]
        w.writerow([line["seq"], round(line["elapsed_s"] or 0, 2), line["time_utc"]] +
                   ["" if line.get(c) is None else line[c] for c in CSV_CHANNELS])
    return "﻿" + buf.getvalue()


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
    return {key: _get(cfg, path) for key, path, _label, _lo, _hi in SETTINGS_FIELDS}


def save_settings(config_path: str, form: Dict[str, Any],
                  validate: Optional[Callable[[Dict[str, Any]], List[str]]] = None) -> Tuple[bool, str]:
    """화면에서 보낸 값을 설정 파일에 씁니다. 다음 교반부터 적용."""
    with open(config_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    changed = []
    for key, path, label, lo, hi in SETTINGS_FIELDS:
        if key not in form or str(form[key]).strip() == "":
            continue
        try:
            value = float(str(form[key]).strip())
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


def render_page(runs: List[Dict[str, Any]], settings: Dict[str, Any], message: str = "", ok: bool = True) -> str:
    e = html.escape
    cards = []
    for item in compare(runs):
        f, s = item["fixed"], item["smart"]
        if not (f and s):
            need = []
            if not f:
                need.append("FIXED")
            if not s:
                need.append("RULE")
            body = "<p class='muted'>비교하려면 {} 를 한 번씩 돌려 주세요.</p>".format(" · ".join(need))
        else:
            body = (
                "<table><tr><th></th><th>FIXED</th><th>{smode}</th></tr>"
                "<tr><td>교반 시간</td><td>{ft} 초</td><td>{st} 초</td></tr>"
                "<tr><td>추정 에너지</td><td>{fe} Wh</td><td>{se} Wh</td></tr></table>"
                "<p class='big'>시간 {tp} · 에너지 {ep}</p>"
            ).format(smode=e(s["control_mode"].upper()), ft=_fmt(f["on_s"]), st=_fmt(s["on_s"]),
                     fe=_fmt(f["energy_wh"], 3), se=_fmt(s["energy_wh"], 3),
                     tp=_pct(item["time_saved_pct"]), ep=_pct(item["energy_saved_pct"]))
        cards.append("<section class='card'><h3>{}</h3>{}</section>".format(
            e(MATERIAL_TEXT.get(item["material"], item["material"])), body))

    rows = []
    for r in runs:
        rows.append(
            "<tr><td>{created}</td><td>{mat}</td><td>{mode}</td><td>{label}</td><td>{on}</td><td>{dec}</td><td>{rs}</td>"
            "<td>{en}</td><td>{reason}</td><td>{status}</td><td><a href='/api/csv?id={qid}'>CSV</a></td></tr>".format(
                created=e(_local_time(r["created_at"])),
                mat=e(MATERIAL_TEXT.get(r["material"], r["material"] or "")),
                mode=e(MODE_TEXT.get(r["control_mode"] or "", "—")),
                label=e(r["label"]), on=_fmt(r["on_s"]), dec=_fmt(r["decided_at_s"]),
                rs="—" if r.get("restirs") is None else "{}회".format(int(r["restirs"])),
                en=_fmt(r["energy_wh"], 3),
                reason=e(REASON_TEXT.get(r["stop_reason"] or "", r["stop_reason"] or ("진행 중" if not r["finished"] else "—"))),
                status=e(r["final_status"] or ""), qid=e(r["id"])))
    table = ("<table class='runs'><tr><th>시작</th><th>재료</th><th>모드</th><th>메모</th><th>켜진 시간(초)</th>"
             "<th>다 섞임 판정(초)</th><th>다시 교반</th><th>에너지(Wh)</th><th>멈춘 이유</th><th>상태</th><th></th></tr>{}</table>"
             ).format("".join(rows) if rows else "<tr><td colspan='11' class='muted'>아직 기록이 없습니다.</td></tr>")

    fields = []
    for key, _path, label, lo, hi in SETTINGS_FIELDS:
        val = settings.get(key)
        fields.append("<label>{l}<input name='{k}' type='number' step='any' min='{lo}' max='{hi}' value='{v}'></label>"
                      .format(l=e(label), k=key, lo=lo, hi=hi, v="" if val is None else e(str(val))))
    note = ""
    if message:
        note = "<p class='note {}' role='status'>{}</p>".format("ok" if ok else "bad", e(message))
    return PAGE.format(cards="".join(cards), table=table, fields="".join(fields), note=note)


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
.note{{padding:8px 12px;border-radius:8px}} .ok{{background:#e5f6ea}} .bad{{background:#fdeaea}}
</style></head><body><main>
<p><a href="/">← 실시간 화면</a></p>
<h1>실험 기록</h1>
<p class="muted">에너지는 전력 센서가 없어서 <b>모터 정격 전력 × 켜진 시간</b>으로 추정한 값입니다.</p>
{note}
<h2>FIXED vs RULE (재료별 가장 최근 1번씩)</h2>
<div class="cards">{cards}</div>
<h2>모든 실험</h2>
{table}
<h2>기준값 바꾸기 (다음 교반부터 적용)</h2>
<form class="settings" method="post" action="/api/settings">{fields}<div><button type="submit">저장</button></div></form>
</main></body></html>
"""
