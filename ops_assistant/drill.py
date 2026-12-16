"""훈련 경보 켜기/끄기: Zabbix sender 프로토콜로 trapper 항목 ops.drill에 값을 보낸다.

    python -m ops_assistant.drill 1   # 켜기 (문제 발생)
    python -m ops_assistant.drill 0   # 끄기 (문제 풀림)
"""
from __future__ import annotations

import json
import os
import re
import socket
import struct
import sys

from ops_assistant.zbx_setup import DRILL_KEY

HEADER = b"ZBXD\x01"


def _read(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise RuntimeError("Zabbix 서버 응답이 끊김")
        buf += part
    return buf


def send(host: str, key: str, value: int, server: str = "zabbix-server", port: int = 10051,
         sock_factory=socket.create_connection) -> dict:
    data = json.dumps({"request": "sender data", "data": [{"host": host, "key": key, "value": str(value)}]}).encode()
    with sock_factory((server, port), timeout=10) as s:
        s.sendall(HEADER + struct.pack("<Q", len(data)) + data)
        head = _read(s, 13)
        size = struct.unpack("<Q", head[5:])[0]
        if head[:5] != HEADER or size > 1_000_000:
            raise RuntimeError("Zabbix 서버 응답 형식이 다름")
        res = json.loads(_read(s, size))
    if not re.search(r"processed: 1\b", str(res.get("info", ""))):
        raise RuntimeError(f"Zabbix가 값을 받지 않음: {res.get('info', '')} (호스트 {host}, 키 {key})")
    return res


def main(argv: list[str]) -> int:
    if argv not in (["1"], ["0"]):
        raise SystemExit("사용법: python -m ops_assistant.drill 1|0")
    host = os.environ.get("ZBX_HOST_NAME", "").strip() or "lighthouse"
    send(host, DRILL_KEY, int(argv[0]))
    print(f"훈련 경보 {'켬' if argv[0] == '1' else '끔'} ({host})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
