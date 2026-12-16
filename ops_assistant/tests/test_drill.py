import json
import struct

import pytest

from ops_assistant.drill import main, send


def frame(d):
    b = json.dumps(d).encode()
    return b"ZBXD\x01" + struct.pack("<Q", len(b)) + b


class FakeSock:
    def __init__(self, reply):
        self.sent, self.reply = b"", reply

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def sendall(self, b): self.sent += b

    def recv(self, n):
        out, self.reply = self.reply[:min(n, 7)], self.reply[min(n, 7):]  # 조각나서 와도 읽어야 한다
        return out


def _send(reply):
    s, where = FakeSock(reply), []

    def factory(addr, timeout):
        where.append(addr)
        return s
    return send("lighthouse", "ops.drill", 1, sock_factory=factory), s, where


def test_drill_frames_and_parses():
    res, s, where = _send(frame({"response": "success", "info": "processed: 1; failed: 0; total: 1; seconds spent: 0.0"}))
    assert res["response"] == "success" and where == [("zabbix-server", 10051)]
    assert s.sent[:5] == b"ZBXD\x01" and struct.unpack("<Q", s.sent[5:13])[0] == len(s.sent) - 13
    assert json.loads(s.sent[13:]) == {"request": "sender data",
                                       "data": [{"host": "lighthouse", "key": "ops.drill", "value": "1"}]}


@pytest.mark.parametrize("reply", [frame({"response": "success", "info": "processed: 0; failed: 1; total: 1"}),
                                   frame({"response": "failed"}), b"", b"garbage-garbage-garbage"])
def test_drill_rejects_unprocessed(reply):
    with pytest.raises(RuntimeError):
        _send(reply)


@pytest.mark.parametrize("argv", [[], ["2"], ["1", "0"]])
def test_drill_usage(argv):
    with pytest.raises(SystemExit):
        main(argv)
