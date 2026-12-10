#!/bin/sh
# ADAM 온도 주소 넣기. 사용: sh settemp.sh 10   (EdgeLink Modbus 주소 40011 이면 10)
cd "$(dirname "$0")" || exit 1
if [ -z "$1" ]; then echo "숫자를 같이 쳐 주세요. 예: sh settemp.sh 10"; exit 1; fi
python3 - "$1" "$2" <<'PY'
import json, sys
p = "inductrl_stirctl/config.site.json"
cfg = json.load(open(p, encoding="utf-8"))
t = cfg.setdefault("temperature", {})
t["source"] = "adam"
t["address_zero_based"] = int(sys.argv[1])
if len(sys.argv) > 2 and sys.argv[2] in ("input", "holding"):
    t["register_type"] = sys.argv[2]
json.dump(cfg, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("온도 주소 =", t["address_zero_based"], "(", t.get("register_type", "holding"), ") 저장했습니다.")
PY
