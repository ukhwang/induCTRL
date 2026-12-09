#!/bin/sh
# 모터 3초 켰다 끄기. 사용: sh motortest.sh
cd "$(dirname "$0")/webapp/mic" && python3 agent.py --db /tmp/t.sqlite3 --config ../../inductrl_stirctl/config.site.json --motor-do --motor-test 3
