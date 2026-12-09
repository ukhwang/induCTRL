#!/bin/sh
# 모터 계속 켜기 (끌 때: sh motoroff.sh). 사용: sh motoron.sh
cd "$(dirname "$0")/webapp/mic" || exit 1
python3 motor_switch.py on
