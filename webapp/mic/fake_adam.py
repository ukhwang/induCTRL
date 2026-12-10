#!/usr/bin/env python3
"""연습용 가짜 ADAM (Modbus TCP, 표준 라이브러리만).

진짜 ADAM 이 없을 때 리허설용입니다.
  - 입력 레지스터 0~1 = AI_0 탁도(V), 2~3 = AI_2 전도도(V), float32 big-endian
  - 코일 = DO (모터). 코일을 켜면 값이 출렁이다가 점점 안정됩니다 → '다 섞임' 판정이 납니다.
  - 지원: FC1, FC2, FC3, FC4, FC5, FC6, FC15, FC16

단독 실행:  python3 webapp/mic/fake_adam.py --port 5020
"""
from __future__ import annotations

import argparse
import math
import random
import socketserver
import struct
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple


class FakePlant:
    """모터가 켜진 뒤 시간이 지날수록 값이 목표로 수렴하고 흔들림이 줄어듭니다."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, seed: Optional[int] = None,
                 tau_s: float = 20.0) -> None:
        self._clock = clock
        self._rand = random.Random(seed)
        self.tau_s = tau_s
        self.lock = threading.Lock()
        self.coils = [False] * 16
        self.holding = [0] * 32
        self.on_since = None  # type: Optional[float]
        self.mixed = 0.0      # 0 = 처음, 1 = 다 섞임 (모터를 꺼도 유지)
        self._mixed_at_on = 0.0

    def set_coil(self, index: int, value: bool) -> None:
        with self.lock:
            if 0 <= index < len(self.coils):
                was = any(self.coils)
                self.coils[index] = bool(value)
                now_on = any(self.coils)
                if now_on and not was:
                    self.on_since = self._clock()
                    self._mixed_at_on = 0.0      # 새 배치 = 새 재료라고 보고 처음부터
                    self.mixed = 0.0
                elif was and not now_on:
                    self.mixed = self._progress()
                    self.on_since = None

    def _progress(self) -> float:
        if self.on_since is None:
            return self.mixed
        t = self._clock() - self.on_since
        return 1.0 - (1.0 - self._mixed_at_on) * math.exp(-t / self.tau_s)

    def values(self) -> Tuple[float, float]:
        """(탁도 V, 전도도 V)"""
        with self.lock:
            on = self.on_since is not None
            p = self._progress()
            t = 0.0 if self.on_since is None else self._clock() - self.on_since
        shake = (0.25 * math.exp(-t / 15.0) if on else 0.0) + 0.003
        turb = 0.4 + 2.6 * p + self._rand.uniform(-shake, shake)
        cond = 1.0 + 1.5 * p + self._rand.uniform(-shake, shake)
        return turb, cond

    def input_registers(self) -> List[int]:
        turb, cond = self.values()
        regs = [0] * 16
        for addr, value in ((0, turb), (2, cond)):
            hi, lo = struct.unpack(">HH", struct.pack(">f", value))
            regs[addr], regs[addr + 1] = hi, lo
        return regs


def _bits(values: List[bool]) -> bytes:
    out = bytearray((len(values) + 7) // 8)
    for i, v in enumerate(values):
        if v:
            out[i // 8] |= 1 << (i % 8)
    return bytes(out)


def handle_pdu(plant: FakePlant, pdu: bytes) -> bytes:
    fc = pdu[0]

    def error(code: int) -> bytes:
        return bytes([fc | 0x80, code])

    try:
        if fc in (1, 2):
            addr, count = struct.unpack(">HH", pdu[1:5])
            with plant.lock:
                coils = list(plant.coils)
            if addr + count > len(coils) or count < 1:
                return error(2)
            data = _bits(coils[addr:addr + count])
            return bytes([fc, len(data)]) + data
        if fc in (3, 4):
            addr, count = struct.unpack(">HH", pdu[1:5])
            if fc == 4:
                regs = plant.input_registers()
            else:
                with plant.lock:
                    regs = list(plant.holding)
                    hi, lo = struct.unpack(">HH", struct.pack(">f", 23.4))   # 온도 태그(주소 10)
                    regs[10], regs[11] = hi, lo
            if addr + count > len(regs) or count < 1:
                return error(2)
            return bytes([fc, count * 2]) + struct.pack(">" + "H" * count, *regs[addr:addr + count])
        if fc == 5:
            addr, value = struct.unpack(">HH", pdu[1:5])
            if value not in (0xFF00, 0x0000) or addr >= len(plant.coils):
                return error(3 if value not in (0xFF00, 0x0000) else 2)
            plant.set_coil(addr, value == 0xFF00)
            return pdu[:5]
        if fc == 6:
            addr, value = struct.unpack(">HH", pdu[1:5])
            with plant.lock:
                if addr >= len(plant.holding):
                    return error(2)
                plant.holding[addr] = value
            return pdu[:5]
        if fc == 15:
            addr, count, nbytes = struct.unpack(">HHB", pdu[1:6])
            raw = pdu[6:6 + nbytes]
            for i in range(count):
                plant.set_coil(addr + i, bool(raw[i // 8] >> (i % 8) & 1))
            return pdu[:5]
        if fc == 16:
            addr, count, _n = struct.unpack(">HHB", pdu[1:6])
            vals = struct.unpack(">" + "H" * count, pdu[6:6 + count * 2])
            with plant.lock:
                for i, v in enumerate(vals):
                    if addr + i < len(plant.holding):
                        plant.holding[addr + i] = v
            return pdu[:5]
    except (struct.error, IndexError):
        return error(3)
    return error(1)


def make_server(plant: FakePlant, host: str = "127.0.0.1", port: int = 5020) -> socketserver.ThreadingTCPServer:
    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            sock = self.request
            sock.settimeout(60)
            buf = b""
            while True:
                try:
                    chunk = sock.recv(1024)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while len(buf) >= 7:
                    tid, pid, length = struct.unpack(">HHH", buf[:6])
                    if len(buf) < 6 + length:
                        break
                    unit, pdu = buf[6], buf[7:6 + length]
                    buf = buf[6 + length:]
                    reply = handle_pdu(plant, pdu)
                    sock.sendall(struct.pack(">HHHB", tid, pid, len(reply) + 1, unit) + reply)

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    server = socketserver.ThreadingTCPServer((host, port), Handler)
    server.daemon_threads = True
    return server


class FakeTemp:
    """ESP32 대신: 23℃ 근처에서 천천히 오르내리는 온도."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._t0 = clock()
        self.found_port = "demo"

    def latest(self, max_age_s: float = 10.0) -> Optional[tuple]:
        now = self._clock()
        whole = int(now)   # 1초에 한 번만 새 값
        value = round(23.0 + 0.4 * math.sin((whole - self._t0) / 60.0), 2)
        return value, float(whole), "TEMP {:.2f} (demo)".format(value)

    def start(self) -> "FakeTemp":
        return self

    def close(self) -> None:
        return None


def start_background(host: str = "127.0.0.1", port: int = 5020) -> Tuple[FakePlant, socketserver.ThreadingTCPServer]:
    plant = FakePlant()
    server = make_server(plant, host, port)
    threading.Thread(target=server.serve_forever, name="fake-adam", daemon=True).start()
    return plant, server


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5020)
    args = ap.parse_args()
    plant = FakePlant()
    server = make_server(plant, args.host, args.port)
    print("가짜 ADAM: {}:{} (Ctrl+C 로 끝)".format(args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
