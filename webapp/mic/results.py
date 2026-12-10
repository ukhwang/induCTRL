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
    ("supply_voltage", ("power", "supply_voltage"), "모터 전원 전압 (V, 전력 = 전압 × 측정 전류) ※ start.sh 다시 켜야 적용", 1.0, 60.0),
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
        try:
            labels = {r[0]: r[1] for r in con.execute("SELECT batch_id, label FROM ui_labels")}
        except sqlite3.Error:
            labels = {}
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


CSV_HEADERS = {"turbidity_top": "상부 탁도 (V)", "conductivity": "전도도 (V)", "temp_c": "온도 (°C)",
               "power_w": "모터 전력 (W = 전원 전압×측정 전류)", "motor_on": "모터 (1=켜짐 0=꺼짐)"}
STATE_TEXT = {"WAITING_START": "시작 대기", "BLOCKED": "판정 불가(설정 확인)", "MIN_STIR": "최소 교반 시간 중",
              "NOT_MET": "아직 덜 섞임", "HOLDING": "거의 다 섞임(유지 확인)", "CANDIDATE": "다 섞임 판정",
              "MET_AFTER_CANDIDATE": "다 섞임 유지"}
EVENT_TEXT = {"batch_started": "교반 시작", "candidate": "다 섞임 판정", "stop_requested": "모터 끔",
              "stop_confirmed": "모터 꺼짐 확인", "stop_unconfirmed": "모터 꺼짐 확인 안 됨!",
              "recheck_started": "멈추고 확인 시작", "restir_started": "덜 섞임 → 다시 교반",
              "recheck_ok": "확인 끝: 다 섞임 유지", "run_finished": "기록 끝"}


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
    w.writerow(["시작 (한국)", "이름", "재료", "모드", "켜진 시간 (초)", "다 섞임 판정 (초)", "다시 교반 (회)",
                "에너지 (Wh)", "에너지 방식", "멈춘 이유", "상태", "기록 ID"])
    for r in list_runs(db_path):
        w.writerow([_kst(r["created_at"]), r["label"], MATERIAL_TEXT.get(r["material"], r["material"] or ""),
                    MODE_TEXT.get(r["control_mode"] or "", ""), "" if r["on_s"] is None else r["on_s"],
                    "" if r["decided_at_s"] is None else r["decided_at_s"],
                    "" if r.get("restirs") is None else r["restirs"],
                    "" if r["energy_wh"] is None else r["energy_wh"], r.get("energy_note") or "",
                    REASON_TEXT.get(r["stop_reason"] or "", r["stop_reason"] or ""), r["final_status"] or "", r["id"]])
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
            "<tr><td>{created}</td><td>{mat}</td><td>{mode}</td>"
            "<td><form class='inline' method='post' action='/api/batch/rename'><input type='hidden' name='id' value='{qid}'>"
            "<input name='label' value='{label}' maxlength='40' placeholder='이름 넣기' aria-label='이름'>"
            "<button class='small' type='submit'>바꾸기</button></form></td><td>{on}</td><td>{dec}</td><td>{rs}</td>"
            "<td>{en}</td><td>{reason}</td><td>{status}</td><td><a href='/api/csv?id={qid}'>CSV</a></td></tr>".format(
                created=e(_local_time(r["created_at"])),
                mat=e(MATERIAL_TEXT.get(r["material"], r["material"] or "")),
                mode=e(MODE_TEXT.get(r["control_mode"] or "", "—")),
                label=e(r["label"]), on=_fmt(r["on_s"]), dec=_fmt(r["decided_at_s"]),
                rs="—" if r.get("restirs") is None else "{}회".format(int(r["restirs"])),
                en=_fmt(r["energy_wh"], 3),
                reason=e(REASON_TEXT.get(r["stop_reason"] or "", r["stop_reason"] or ("진행 중" if not r["finished"] else "—"))),
                status=e(r["final_status"] or ""), qid=e(r["id"])))
        rows[-1] = rows[-1].replace("</tr>", (
            "<td><form class='inline' method='post' action='/api/batch/delete' "
            "onsubmit=\"return confirm('이 기록을 지울까요? 되돌릴 수 없습니다.')\">"
            "<input type='hidden' name='id' value='{}'><button class='small danger' type='submit'>지우기</button>"
            "</form></td></tr>").format(e(r["id"])))
    table = ("<table class='runs'><tr><th>시작</th><th>재료</th><th>모드</th><th>이름</th><th>켜진 시간(초)</th>"
             "<th>다 섞임 판정(초)</th><th>다시 교반</th><th>에너지(Wh)</th><th>멈춘 이유</th><th>상태</th><th>CSV</th><th></th></tr>{}</table>"
             ).format("".join(rows) if rows else "<tr><td colspan='12' class='muted'>아직 기록이 없습니다.</td></tr>")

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
.note{{padding:8px 12px;border-radius:8px}}
form.inline{{display:flex;gap:4px;margin:0}} form.inline input{{font-size:14px;padding:4px 6px;border:1px solid #c8d0d7;border-radius:6px;min-width:110px}}
button.small{{font-size:13px;padding:4px 10px;white-space:nowrap}} .runs th,.runs td{{white-space:nowrap}} button.danger{{background:#b3261e}} .ok{{background:#e5f6ea}} .bad{{background:#fdeaea}}
</style></head><body><main>
<p><a href="/">← 실시간 화면</a></p>
<h1>실험 기록</h1>
<p class="muted">에너지: 전력 센서(INA226) 값이 있으면 <b>측정값</b>, 없으면 <b>모터 정격 전력 × 켜진 시간</b> 추정입니다.</p>
{note}
<h2>FIXED vs RULE (재료별 가장 최근 1번씩)</h2>
<div class="cards">{cards}</div>
<h2>모든 실험</h2>
<p class="muted">이름 칸에 쓰고 <b>바꾸기</b>. CSV = 그 실험의 1초마다 센서 값(상부 탁도·전도도·온도·전력·모터·판정). <a href="/api/csv/summary">모든 실험 요약 CSV</a></p>
{table}
<h2>기준값 바꾸기 (다음 교반부터 적용)</h2>
<form class="settings" method="post" action="/api/settings">{fields}<div><button type="submit">저장</button></div></form>
</main></body></html>
"""
