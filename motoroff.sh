#!/bin/sh
# 모터 끄기. 사용: sh motoroff.sh
cd "$(dirname "$0")/webapp/mic" || exit 1
python3 motor_switch.py off
