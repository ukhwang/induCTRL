"""ADAM DO 모터 스위치를 손으로 켜고 끄기 (EdgeLink 의 0/1 바꾸기와 같은 동작).

    python3 motor_switch.py on    # 켠 채로 둠
    python3 motor_switch.py off
    python3 motor_switch.py read  # 지금 코일 값 읽기
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STIRCTL = HERE.parent.parent / "inductrl_stirctl"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(STIRCTL))

from autoctl import AdamDoDriver  # noqa: E402


def main() -> int:
    action = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
    cfg = json.loads((STIRCTL / "config.site.json").read_text(encoding="utf-8"))
    drv = AdamDoDriver.from_config(cfg, stirctl_dir=str(STIRCTL))
    print("ADAM {}:{} 코일 주소 {} (켜짐 값 {})".format(drv.host, drv.port, drv.coil, drv.on_value))
    try:
        if action == "on":
            print("켜기 성공" if drv.set_speed(100) is not None else "켜기 실패")
        elif action == "off":
            print("끄기 성공" if drv.stop() else "끄기 실패")
        client = drv._ensure()
        if client.connect():
            resp = client.read_coils(drv.coil, count=1, slave=drv.unit)
            bits = getattr(resp, "bits", None)
            print("지금 코일 값:", int(bool(bits[0])) if bits else resp)
    finally:
        drv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
