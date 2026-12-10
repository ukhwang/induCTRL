#!/bin/sh
# DO_0 주소 넣기. 사용: sh setdo.sh 16   (EdgeLink 주소 00017 이면 16)
cd "$(dirname "$0")" || exit 1
if [ -z "$1" ]; then echo "숫자를 같이 쳐 주세요. 예: sh setdo.sh 16"; exit 1; fi
python3 - "$1" <<'PY'
import json, sys
p = "inductrl_stirctl/config.site.json"
cfg = json.load(open(p, encoding="utf-8"))
cfg.setdefault("motor_do", {})["coil_address"] = int(sys.argv[1])
json.dump(cfg, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("DO 주소 =", cfg["motor_do"]["coil_address"], "저장했습니다.")
PY
