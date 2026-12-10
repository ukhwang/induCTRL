#!/bin/sh
# ADAM 센서 값 확인 (읽기만). 사용: sh check.sh
cd "$(dirname "$0")/inductrl_stirctl" && python3 stirctl.py probe --config config.site.json
