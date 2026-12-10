#!/bin/sh
# ADAM 에서 온도 읽어 보기 (읽기만). 사용: sh checktemp.sh
cd "$(dirname "$0")/inductrl_stirctl" || exit 1
python3 - <<'PY'
import json
from inductrl import modbus_io, decode
cfg = json.load(open("config.site.json", encoding="utf-8"))
t = cfg.get("temperature") or {}
a = t.get("address_zero_based")
if a is None:
    print("온도 주소가 비어 있습니다. 먼저: sh settemp.sh 숫자"); raise SystemExit(1)
c = modbus_io.create_tcp_client(cfg["host"], int(cfg["port"]), 1.0)
c.connect()
for rtype in ("holding", "input"):
    r = getattr(c, "read_{}_registers".format(rtype))(int(a), count=2, slave=int(cfg["unit_id"]))
    if r is None or isinstance(r, Exception) or r.isError():
        print(rtype, "주소", a, "→ 읽기 실패", r); continue
    regs = list(r.registers)
    print(rtype, "주소", a, "원본", regs, "big=%.2f" % decode.decode_registers(regs, "float32", "big"),
          "little=%.2f" % decode.decode_registers(regs, "float32", "little"))
c.close()
print("20~30 근처 숫자가 나온 줄이 맞는 것. EdgeLink 화면 온도(예: 20.81)와 비교하세요.")
PY
