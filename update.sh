#!/bin/sh
# GitHub 에서 최신 코드 받기 (인터넷 연결된 상태에서). 사용: sh update.sh
# 내가 넣은 값(온도 주소, 실험 기록 화면에서 바꾼 기준값)은 지켜 줍니다.
cd "$(dirname "$0")" || exit 1
mkdir -p ~/stir
cp inductrl_stirctl/config.site.json ~/stir/config.site.mine.json 2>/dev/null
git fetch origin || { echo "인터넷 연결을 확인하세요 (Could not resolve host = 인터넷 안 됨)"; exit 1; }
git reset --hard origin/main || exit 1
python3 - <<'PY'
import json, os
mine_p = os.path.expanduser("~/stir/config.site.mine.json")
new_p = "inductrl_stirctl/config.site.json"
if os.path.exists(mine_p):
    mine = json.load(open(mine_p, encoding="utf-8"))
    new = json.load(open(new_p, encoding="utf-8"))
    t_old, t_new = mine.get("temperature") or {}, new.setdefault("temperature", {})
    for k in ("address_zero_based", "register_type", "word_order"):
        if t_old.get(k) is not None:
            t_new[k] = t_old[k]
    for k in ("supply_voltage", "current_offset_a", "mode"):
        if k == "supply_voltage" and (mine.get("power") or {}).get(k) == 12.0:
            continue   # 12.0 은 예전 기본값(내가 바꾼 값 아님) → 새 기본값(24V) 사용
        if (mine.get("power") or {}).get(k) is not None:
            new.setdefault("power", {})[k] = mine["power"][k]
    for k, v in (mine.get("control") or {}).items():
        if k == "motor_rated_w" and v == 24:
            continue   # 24 는 예전 임시값 → 새 값(35W) 사용
        if k == "timed_seconds" and v == 90:
            continue   # 90 은 예전 기본값 → 새 기본값(600초 = 10분)
        if k == "ai_max_restirs":
            continue   # 이제 RULE·AI 같은 다시 교반 횟수(max_restirs) 사용
        if not k.startswith("_") and v is not None:
            new.setdefault("control", {})[k] = v
    for k in ("conductivity_max_range", "window_seconds", "hold_seconds", "min_stir_seconds"):
        if (mine.get("decision") or {}).get(k) is not None:
            new["decision"][k] = mine["decision"][k]
    for ch, old in (mine.get("channels") or {}).items():   # 센서 배율·주소(예: 탁도 scale 0.1)
        if ch in new.get("channels", {}) and isinstance(old, dict):
            for k in ("scale", "offset", "address_zero_based", "register_type", "word_order"):
                if old.get(k) is None or (k == "scale" and old[k] == 1.0) or (k == "offset" and old[k] == 0.0):
                    continue   # 기본값(1배·0)은 새 기본값(예: 탁도 0.1배)을 씀
                new["channels"][ch][k] = old[k]
    for mat in ("saltwater", "caco3", "caco3_top"):
        for k, v in ((mine.get("decision") or {}).get(mat) or {}).items():
            if v is not None and mat in new["decision"]:
                new["decision"][mat][k] = v
    json.dump(new, open(new_p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("내 설정(온도 주소·센서 배율·기준값) 다시 넣음")
PY
python3 -c "import torch" 2>/dev/null && echo "PyTorch 있음 (AI 학습 = PyTorch)" \
  || echo "PyTorch 없음 (AI 학습 = 기본 로지스틱). 설치하려면 인터넷 연결된 지금: sh torch.sh"
git log -1 --format="지금 버전: %h  %s"
