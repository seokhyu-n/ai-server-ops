"""읽기 전용 Zabbix 도구. *.get 메서드만 쓴다. 결과는 JSON으로 보낼 수 있는 dict, 목록은 MAX_ROWS까지."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

MAX_ROWS = 50
MAX_KEYS = 20
SEVERITY = ["미분류", "정보", "경고", "보통", "높음", "재해"]
AVAILABLE = {"1": "ok", "2": "down"}


def _iso(clock: Any) -> str:
    return datetime.fromtimestamp(int(clock), tz=timezone.utc).isoformat()


def _date_text(value: Any, units: str | None) -> str | None:
    """unixtime 항목(인증서 만료 등)의 값을 날짜 글자로. 값이 없거나 0이면 None."""
    if units != "unixtime":
        return None
    try:
        v = int(float(value))
        return _iso(v) if v > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _sev(s: Any) -> str:
    i = int(s)
    return SEVERITY[i] if 0 <= i < len(SEVERITY) else str(s)


def _host_filter(api, host: str | None) -> dict:
    if not host:
        return {}
    hosts = api.call("host.get", {"output": ["hostid"], "filter": {"host": [host]}}) or []
    if not hosts:
        raise ValueError(f"없는 호스트: {host}")
    return {"hostids": [h["hostid"] for h in hosts]}


def get_problems(api, min_severity: int = 0) -> dict:
    rows = api.call("problem.get", {"output": ["eventid", "objectid", "name", "severity", "clock", "acknowledged"],
                                    "severities": list(range(int(min_severity), 6)),
                                    "sortfield": "eventid", "sortorder": "DESC"}) or []
    shown = rows[:MAX_ROWS]
    hosts: dict[str, str] = {}
    if shown:
        trig = api.call("trigger.get", {"output": ["triggerid"], "selectHosts": ["host"],
                                        "triggerids": sorted({p["objectid"] for p in shown})}) or []
        hosts = {t["triggerid"]: ", ".join(h["host"] for h in t.get("hosts", [])) for t in trig}
    return {"problems": [{"eventid": p["eventid"], "name": p["name"], "severity": _sev(p["severity"]),
                          "since": _iso(p["clock"]), "host": hosts.get(p["objectid"], "?"),
                          "acknowledged": str(p.get("acknowledged", "0")) == "1"} for p in shown],
            "count": len(rows), "truncated": len(rows) > MAX_ROWS}


def get_host_status(api) -> dict:
    hosts = api.call("host.get", {"output": ["hostid", "host", "status"],
                                  "selectInterfaces": ["available"]}) or []
    out = []
    for h in hosts[:MAX_ROWS]:
        av = {str(i.get("available")) for i in h.get("interfaces", [])}
        state = "down" if "2" in av else "ok" if "1" in av else "unknown"
        n = api.call("problem.get", {"countOutput": True, "hostids": [h["hostid"]]})
        out.append({"host": h["host"], "enabled": str(h.get("status")) == "0", "agent_available": state,
                    "open_problems": int(n or 0)})
    return {"hosts": out}


def get_latest(api, keys: list[str], host: str | None = None) -> dict:
    if not keys or len(keys) > MAX_KEYS:
        raise ValueError(f"키는 1~{MAX_KEYS}개여야 합니다 (받은 수 {len(keys or [])})")
    items = api.call("item.get", {"output": ["key_", "name", "lastvalue", "units", "lastclock"],
                                  "filter": {"key_": list(keys)}, "webitems": True,
                                  **_host_filter(api, host)}) or []
    found = {i["key_"] for i in items}
    out = []
    for i in items[:MAX_ROWS]:
        row = {"key": i["key_"], "name": i["name"], "value": i.get("lastvalue"), "units": i.get("units", ""),
               "clock": _iso(i["lastclock"]) if int(i.get("lastclock") or 0) else None}
        text = _date_text(i.get("lastvalue"), i.get("units"))
        if text:
            row["value_text"] = text
        out.append(row)
    return {"items": out, "missing": [k for k in keys if k not in found]}


def get_history(api, key: str, minutes: int = 60, host: str | None = None) -> dict:
    if not 1 <= int(minutes) <= 1440:
        raise ValueError(f"minutes는 1~1440이어야 합니다 (받은 값 {minutes})")
    items = api.call("item.get", {"output": ["itemid", "key_", "value_type", "units"], "filter": {"key_": [key]},
                                  "webitems": True, **_host_filter(api, host)}) or []
    if not items:
        raise ValueError(f"없는 항목 키: {key}")
    it = items[0]
    rows = api.call("history.get", {"output": "extend", "history": int(it["value_type"]), "itemids": [it["itemid"]],
                                    "time_from": int(time.time()) - int(minutes) * 60,
                                    "sortfield": "clock", "sortorder": "ASC"}) or []
    nums = []
    for r in rows:
        try:
            nums.append(float(r["value"]))
        except (TypeError, ValueError):
            pass
    shown = rows[-MAX_ROWS:]
    out = {"key": key, "points": [{"clock": _iso(r["clock"]), "value": r["value"][:600]} for r in shown],
            "min": min(nums) if nums else None, "max": max(nums) if nums else None,
            "last": nums[-1] if nums else None, "truncated": len(rows) > MAX_ROWS}
    text = _date_text(out["last"], it.get("units"))
    if text:
        out["last_text"] = text
    return out


def get_event(api, eventid: str) -> dict | None:
    rows = api.call("event.get", {"output": ["eventid", "name", "severity", "clock", "value"],
                                  "eventids": [str(eventid)], "selectHosts": ["host"]}) or []
    if not rows:
        return None
    e = rows[0]
    return {"eventid": e["eventid"], "name": e["name"], "severity": _sev(e["severity"]), "clock": _iso(e["clock"]),
            "value": "문제" if str(e.get("value")) == "1" else "해결",
            "host": ", ".join(h["host"] for h in e.get("hosts", []))}
