"""표준 라이브러리 Modbus TCP 클라이언트(mbtcp) — pymodbus 없는 MIC 용."""
import socket
import struct
import threading
import unittest

from inductrl.mbtcp import SimpleModbusTcpClient


def serve_once(replies):
    """요청마다 replies 에서 PDU 를 하나씩 꺼내 같은 tid 로 돌려주는 서버."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = []

    def run():
        conn, _ = srv.accept()
        with conn:
            for pdu in replies:
                head = conn.recv(7)
                if len(head) < 7:
                    return
                tid, _p, length, unit = struct.unpack(">HHHB", head)
                seen.append(conn.recv(length - 1))
                if pdu is None:
                    continue           # 무응답
                conn.sendall(struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu)
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1], seen


class MbtcpTests(unittest.TestCase):
    def test_read_input_float_registers(self):
        port, seen = serve_once([bytes([4, 4, 0x40, 0x13, 0xD7, 0x0A])])
        client = SimpleModbusTcpClient("127.0.0.1", port, 1.0)
        resp = client.read_input_registers(0, count=2, slave=1)
        self.assertFalse(resp.isError())
        self.assertEqual(resp.registers, [0x4013, 0xD70A])
        self.assertEqual(seen[0], struct.pack(">BHH", 4, 0, 2))
        client.close()

    def test_write_coil_echo_and_exception(self):
        port, seen = serve_once([struct.pack(">BHH", 5, 16, 0xFF00), bytes([0x85, 2])])
        client = SimpleModbusTcpClient("127.0.0.1", port, 1.0)
        ok = client.write_coil(16, True, slave=1)
        self.assertEqual((ok.address, ok.value, ok.isError()), (16, True, False))
        bad = client.write_coil(16, False, slave=1)
        self.assertTrue(bad.isError())
        self.assertEqual(bad.exception_code, 2)
        client.close()

    def test_silence_returns_error_object_without_resend(self):
        port, seen = serve_once([None])
        client = SimpleModbusTcpClient("127.0.0.1", port, 0.3)
        resp = client.write_coil(16, False, slave=1)
        self.assertIsInstance(resp, Exception)
        self.assertEqual(len(seen), 1)

    def test_connect_failure(self):
        client = SimpleModbusTcpClient("127.0.0.1", 1, 0.3)
        self.assertFalse(client.connect())
        self.assertIsInstance(client.read_input_registers(0, count=2), Exception)


if __name__ == "__main__":
    unittest.main()
