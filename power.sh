#!/bin/sh
# 아두이노 전력(W) 읽어 보기. 사용: sh power.sh   (20초 동안 찾음)
cd "$(dirname "$0")/webapp/mic" && python3 -c "
import time, json
from autoctl import PowerReader
pw = json.load(open('../../inductrl_stirctl/config.site.json', encoding='utf-8')).get('power') or {}
sv = pw.get('supply_voltage') if pw.get('mode') == 'supply_x_current' else None
print('전력 계산:', '전원 {}V × 측정 전류'.format(sv) if sv else '아두이노 Power 값 그대로')
r = PowerReader('auto', 'auto', log=print, supply_v=sv, offset_a=float(pw.get('current_offset_a') or 0)).start()
for _ in range(25):
    time.sleep(1)
    v = r.latest()
    if v:
        print('찾음:', r.found_port, r.baud, 'bps →', v[0], 'W   (원본:', v[2], ')'); break
else:
  if r.found_port:
    print('아두이노는 찾았지만(', r.found_port, ') Power: ... W 줄이 안 옵니다. 스케치의 SHUNT 가 0 인지 확인하세요.')
  else:
    print('전력 줄이 안 들어옵니다. 아두이노 USB 를 MIC 에 꽂았는지, 아두이노 IDE 시리얼 모니터를 닫았는지 확인')
r.close()
"
