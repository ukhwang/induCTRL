"""pymodbus 가 없는 MIC 에서 쓰는 아주 작은 Modbus TCP 클라이언트 (파이썬 표준 라이브러리만).

pymodbus 3.6.9 와 같은 모양으로 씁니다:
    client.connect() -> bool
    client.read_input_registers(address, count=2, slave=1) -> 응답(.registers, .isError())
    client.read_holding_registers / read_coils / read_discrete_inputs
    write_coil 메서드(address, value, slave=1) -> 응답(.address, .value, .isError())
무응답·연결 오류는 pymodbus 처럼 예외 '객체'를 돌려줍니다(재시도 없음, 요청 1건 = 프레임 1개).
"""
import socket
import struct
import threading
from typing import Any, List, Optional


class ModbusIOError(Exception):
    """pymodbus ModbusIOException 과 같은 역할(무응답/입출력 오류)."""


class Response:
    def __init__(self, function_code: int, registers: Optional[List[int]] = None,
                 bits: Optional[List[bool]] = None, address: Optional[int] = None,
                 value: Any = None, exception_code: Optional[int] = None) -> None:
        self.function_code = function_code
        self.registers = registers or []
        self.bits = bits or []
        self.address = address
        self.value = value
        self.exception_code = exception_code

    def isError(self) -> bool:  # noqa: N802 (pymodbus 이름 그대로)
        return self.exception_code is not None

    def __repr__(self) -> str:
        if self.exception_code is not None:
            return "ExceptionResponse(fc={}, code={})".format(self.function_code, self.exception_code)
        return "Response(fc={}, registers={}, bits={}, address={}, value={})".format(
            self.function_code, self.registers, self.bits[:8], self.address, self.value)


class SimpleModbusTcpClient:
    def __init__(self, host: str, port: int = 502, timeout: float = 1.0) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.socket = None  # type: Optional[socket.socket]
        self._tid = 0
        self._lock = threading.Lock()

    # --- 연결 ---
    def connect(self) -> bool:
        if self.socket is not None:
            return True
        try:
            self.socket = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.socket.settimeout(self.timeout)
            return True
        except OSError:
            self.socket = None
            return False

    @property
    def connected(self) -> bool:
        return self.socket is not None

    def is_socket_open(self) -> bool:
        return self.socket is not None

    def close(self) -> None:
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass
        self.socket = None

    # --- 내부 ---
    def _recv_exact(self, size: int) -> bytes:
        assert self.socket is not None
        data = b""
        while len(data) < size:
            chunk = self.socket.recv(size - len(data))
            if not chunk:
                raise ModbusIOError("연결이 끊겼습니다")
            data += chunk
        return data

    def _request(self, unit: int, pdu: bytes) -> Any:
        with self._lock:
            if not self.connect():
                return ModbusIOError("{}:{} 연결 실패".format(self.host, self.port))
            self._tid = (self._tid + 1) & 0xFFFF
            frame = struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, int(unit) & 0xFF) + pdu
            try:
                assert self.socket is not None
                self.socket.sendall(frame)
                while True:
                    tid, _proto, length, _unit = struct.unpack(">HHHB", self._recv_exact(7))
                    body = self._recv_exact(length - 1)
                    if tid == self._tid:
                        return body
            except (OSError, ModbusIOError, struct.error) as exc:
                self.close()  # 다음 요청은 새로 연결합니다(이번 요청은 다시 보내지 않음)
                return ModbusIOError("무응답/입출력 오류: {}".format(exc))

    @staticmethod
    def _error(body: bytes, fc: int) -> Optional[Response]:
        if body and body[0] == (fc | 0x80):
            return Response(fc, exception_code=body[1] if len(body) > 1 else -1)
        if not body or body[0] != fc:
            return Response(fc, exception_code=-1)
        return None

    def _read_registers(self, fc: int, address: int, count: int, slave: int) -> Any:
        body = self._request(slave, struct.pack(">BHH", fc, int(address), int(count)))
        if isinstance(body, Exception):
            return body
        err = self._error(body, fc)
        if err is not None:
            return err
        n = body[1]
        regs = list(struct.unpack(">" + "H" * (n // 2), body[2:2 + n]))
        return Response(fc, registers=regs)

    def _read_bits(self, fc: int, address: int, count: int, slave: int) -> Any:
        body = self._request(slave, struct.pack(">BHH", fc, int(address), int(count)))
        if isinstance(body, Exception):
            return body
        err = self._error(body, fc)
        if err is not None:
            return err
        raw = body[2:2 + body[1]]
        bits = [bool(raw[i // 8] >> (i % 8) & 1) for i in range(len(raw) * 8)]
        return Response(fc, bits=bits)

    # --- pymodbus 와 같은 이름 ---
    def read_input_registers(self, address: int, count: int = 1, slave: int = 1) -> Any:
        return self._read_registers(4, address, count, slave)

    def read_holding_registers(self, address: int, count: int = 1, slave: int = 1) -> Any:
        return self._read_registers(3, address, count, slave)

    def read_coils(self, address: int, count: int = 1, slave: int = 1) -> Any:
        return self._read_bits(1, address, count, slave)

    def read_discrete_inputs(self, address: int, count: int = 1, slave: int = 1) -> Any:
        return self._read_bits(2, address, count, slave)

    def write_coil(self, address: int, value: bool, slave: int = 1) -> Any:
        body = self._request(slave, struct.pack(">BHH", 5, int(address), 0xFF00 if value else 0x0000))
        if isinstance(body, Exception):
            return body
        err = self._error(body, 5)
        if err is not None:
            return err
        echo_addr, echo_val = struct.unpack(">HH", body[1:5])
        return Response(5, address=echo_addr, value=echo_val == 0xFF00)
