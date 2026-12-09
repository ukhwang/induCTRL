#!/bin/sh
# ESP32 온도 포트 찾기. 사용: sh temps.sh  (TEMP 23.50 처럼 나오면 정상)
cd "$(dirname "$0")/webapp/mic" && python3 -c "
import time
from autoctl import TempReader
r = TempReader('auto', 115200).start()
for _ in range(20):
    time.sleep(1)
    v = r.latest()
    if v:
        print('찾음:', r.found_port, '→', v[2]); break
else:
    print('온도 줄이 안 들어옵니다. ESP32 USB·스케치(arduino/esp32_temp) 확인')
r.close()
"
