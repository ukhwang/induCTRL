"""ADAM 주소 확인용 읽기 도구 (쓰기 없음).

설정의 각 채널 주소를 input/holding 두 방식으로 읽고, float32 를
big/little 두 워드 순서로 풀어서 보여 줍니다. 센서 전압(대략 0~10 V)처럼
보이는 줄이 맞는 설정입니다.
"""
import struct
from typing import Any, Callable, Dict, List, Optional, TextIO

from .models import ANALOG_CHANNELS

PLAUSIBLE_MIN = -0.5
PLAUSIBLE_MAX = 12.0


def floats_from_registers(regs: List[int]) -> Dict[str, float]:
    hi, lo = int(regs[0]) & 0xFFFF, int(regs[1]) & 0xFFFF
    big = struct.unpack(">f", struct.pack(">HH", hi, lo))[0]
    little = struct.unpack(">f", struct.pack(">HH", lo, hi))[0]
    return {"big": big, "little": little}


def plausible(value: float) -> bool:
    if value != value or not PLAUSIBLE_MIN <= value <= PLAUSIBLE_MAX:
        return False
    # 워드 순서가 틀리면 1e-40 같은 아주 작은 수가 나옵니다(0 V 는 정확히 0.0).
    return value == 0.0 or abs(value) >= 1e-4


def probe(cfg: Dict[str, Any], client: Any, out: TextIO,
          channels: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """client 는 read_input_registers / read_holding_registers 만 쓰입니다."""
    unit = int(cfg["unit_id"])
    rows = []  # type: List[Dict[str, Any]]
    names = channels or [c for c in ANALOG_CHANNELS
                         if cfg["channels"][c].get("address_zero_based") is not None]
    for name in names:
        address = int(cfg["channels"][name]["address_zero_based"])
        for rtype in ("input", "holding"):
            reader = getattr(client, "read_{}_registers".format(rtype))  # type: Callable[..., Any]
            row = {"channel": name, "register_type": rtype, "address": address}  # type: Dict[str, Any]
            try:
                resp = reader(address, count=2, slave=unit)
                if resp is None or isinstance(resp, Exception) or resp.isError():
                    raise RuntimeError(str(resp))
                regs = list(resp.registers)[:2]
                row["registers"] = regs
                row.update(floats_from_registers(regs))
            except Exception as exc:  # 읽기 실패도 결과로 보여 줍니다.
                row["error"] = "{}: {}".format(type(exc).__name__, exc)
            rows.append(row)
            if "error" in row:
                print("{:<17} {:<7} 주소 {:<3} 읽기 실패: {}".format(name, rtype, address, row["error"]),
                      file=out)
                continue
            if not any(row["registers"]):
                print("{:<17} {:<7} 주소 {:<3} 원본 [0, 0]  (0 이거나 비어 있는 주소)".format(name, rtype, address),
                      file=out)
                continue
            marks = {k: (" <- 전압처럼 보임" if plausible(row[k]) else "") for k in ("big", "little")}
            print("{:<17} {:<7} 주소 {:<3} 원본 {}  big={:.4f}{}  little={:.4f}{}".format(
                name, rtype, address, row["registers"], row["big"], marks["big"],
                row["little"], marks["little"]), file=out)
    return rows
