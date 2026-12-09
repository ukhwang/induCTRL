#!/bin/sh
# 리허설(연습): 진짜 ADAM·모터·ESP32 없이 전체 흐름 연습. 사용: sh demo.sh → http://localhost:8080
# 가짜 ADAM 이 켜지고, 시작을 누르면 값이 출렁이다 안정돼서 RULE 이 1분쯤에 멈춥니다.
# 기록은 ~/stir/demo.sqlite3 에 따로 남습니다(진짜 기록과 안 섞임).
cd "$(dirname "$0")" || exit 1
python3 webapp/mic/local_server.py --config inductrl_stirctl/config.site.json --demo
