#!/bin/sh
# 전시 실행. 사용: sh start.sh   → 브라우저에서 http://localhost:8080
# DO 주소가 없으면 모터 없이 센서만, 있으면 모터까지 제어합니다.
cd "$(dirname "$0")" || exit 1
MOTOR=$(python3 -c "import json;c=json.load(open('inductrl_stirctl/config.site.json'));print('--no-motor' if (c.get('motor_do') or {}).get('coil_address') is None else '--motor-do')")
echo "모터 방식: $MOTOR"
python3 webapp/mic/local_server.py --config inductrl_stirctl/config.site.json $MOTOR
