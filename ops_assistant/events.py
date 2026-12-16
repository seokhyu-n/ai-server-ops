"""Zabbix 웹훅이 보낸 JSON → ZabbixEvent. 모양이 다르면 ValueError.

clock은 없어도 된다: Zabbix 7.0에는 이벤트의 unix 시각 매크로가 없어 받은 시각을 쓴다.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

KEYS = ("event_id", "trigger_id", "value", "name", "host", "severity")


@dataclass(frozen=True)
class ZabbixEvent:
    event_id: str
    trigger_id: str
    problem: bool
    name: str
    host: str
    severity: int
    clock: float


def parse_event(payload: Any, now: float | None = None) -> ZabbixEvent:
    if not isinstance(payload, dict):
        raise ValueError("JSON 객체가 아님")
    v: dict[str, str] = {}
    if "clock" not in payload:
        payload = {**payload, "clock": time.time() if now is None else now}
    for k in (*KEYS, "clock"):
        raw = payload.get(k)
        if not isinstance(raw, (str, int, float)) or not str(raw).strip():
            raise ValueError(f"{k} 없음 또는 형식 오류")
        v[k] = str(raw).strip()
    if not v["event_id"].isdecimal() or not v["trigger_id"].isdecimal():
        raise ValueError("event_id, trigger_id는 숫자여야 함")
    if v["value"] not in ("0", "1"):
        raise ValueError("value는 0 또는 1이어야 함")
    if v["severity"] not in ("0", "1", "2", "3", "4", "5"):
        raise ValueError("severity는 0~5여야 함")
    clock = float(v["clock"])
    if not 0 < clock < 4102444800:  # 2100년 — nan·inf도 여기서 걸린다
        raise ValueError("clock이 unix 초가 아님")
    return ZabbixEvent(event_id=v["event_id"], trigger_id=v["trigger_id"], problem=v["value"] == "1",
                       name=v["name"], host=v["host"], severity=int(v["severity"]), clock=clock)
