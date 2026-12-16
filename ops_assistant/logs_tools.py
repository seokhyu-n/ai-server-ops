"""읽기 전용 컨테이너 로그. 도커 API는 docker-proxy(조회만 통과)로 부른다.

허용한 컨테이너만 본다. IP·헤더·주소의 ? 뒤는 지우고, 감시하는 사이트가 아닌 호스트의 요청 줄은 버린다.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter

import httpx

ALLOWED = ("wiki-app", "wiki-caddy-1")
MAX_LINES = 100
MAX_MINUTES = 1440
MAX_REQUESTS = 5000
LINE_CHARS = 300

_IP4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_IP6 = re.compile(r"\[[0-9a-fA-F:.]*:[0-9a-fA-F:.]*\]|\b(?:[0-9a-fA-F]{1,4}:){3,}[0-9a-fA-F:]*")


class LogsError(Exception):
    pass


class DockerAPI:
    def __init__(self, url: str, transport=None):
        self._http = httpx.Client(base_url=url, timeout=10, transport=transport)

    def get(self, path: str, params: dict) -> httpx.Response:
        try:
            r = self._http.get(path, params=params)
        except httpx.HTTPError as e:
            raise LogsError(f"도커 조회 실패 ({type(e).__name__})") from None
        if r.status_code != 200:
            raise LogsError(f"도커 조회 실패 (HTTP {r.status_code})")
        return r


def demux(raw: bytes) -> str:
    """도커 로그는 줄 묶음마다 8바이트 머리(종류 1, 0 3개, 길이 4)가 붙는다. TTY 컨테이너에는 없다."""
    out, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1:i + 4] == b"\0\0\0":
        n = int.from_bytes(raw[i + 4:i + 8], "big")
        out.append(raw[i + 8:i + 8 + n])
        i += 8 + n
    return (b"".join(out) if out else raw).decode("utf-8", "replace")


def _mask(s: str) -> str:
    return _IP6.sub("<ip>", _IP4.sub("<ip>", s))


def clean_line(line: str, site_host: str) -> str | None:
    """한 줄을 안전한 모양으로. 버릴 줄이면 None."""
    stamp, _, text = line.strip().partition(" ")
    if not text:
        return None
    try:
        d = json.loads(text)
    except ValueError:
        d = None
    if not isinstance(d, dict):
        return _mask(f"{stamp} {text}")[:LINE_CHARS]
    req = d.get("request") if isinstance(d.get("request"), dict) else None
    if req is not None and (not site_host or req.get("host") != site_host):
        return None
    parts = [stamp, str(d.get("level", "")), str(d.get("msg", ""))]
    if d.get("status"):
        parts.append(f"상태 {d['status']}")
    if req is not None:
        parts.append(f"{req.get('method', '')} {str(req.get('uri', '')).split('?')[0]}")
    elif d.get("error"):
        parts.append(str(d["error"]))
    return _mask(" ".join(p for p in parts if p))[:LINE_CHARS]


def container_status(api: DockerAPI) -> dict:
    rows = {n.lstrip("/"): c for c in api.get("/containers/json", {"all": "1"}).json() for n in c.get("Names", [])}
    return {"containers": [{"name": n, "state": rows[n].get("State"), "status": rows[n].get("Status")}
                           if n in rows else {"name": n, "state": "없음"} for n in ALLOWED]}


def container_logs(api: DockerAPI, name: str, minutes: int = 15, lines: int = 50, *, site_host: str = "",
                   now=time.time) -> dict:
    if name not in ALLOWED:
        raise ValueError(f"볼 수 있는 컨테이너: {', '.join(ALLOWED)}")
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"minutes는 1~{MAX_MINUTES}")
    if not 1 <= lines <= MAX_LINES:
        raise ValueError(f"lines는 1~{MAX_LINES}")
    r = api.get(f"/containers/{name}/logs", {"stdout": "1", "stderr": "1", "timestamps": "1",
                                             "since": str(int(now() - minutes * 60)), "tail": "1000"})
    kept = [c for c in (clean_line(x, site_host) for x in demux(r.content).splitlines()) if c]
    return {"name": name, "minutes": minutes, "total": len(kept), "lines": kept[-lines:]}


def _requests(api: DockerAPI, name: str, since: int, site_host: str) -> list[tuple[int, str]]:
    """이 사이트로 온 요청의 (응답 코드, 주소). 주소의 ? 뒤는 지운다."""
    r = api.get(f"/containers/{name}/logs", {"stdout": "1", "stderr": "1", "timestamps": "1", "since": str(since),
                                             "tail": str(MAX_REQUESTS)})
    out = []
    for line in demux(r.content).splitlines():
        try:
            d = json.loads(line.partition(" ")[2])
            req = d["request"]
            if site_host and req["host"] == site_host:
                out.append((int(d["status"]), _mask(str(req["uri"]).split("?")[0])[:100]))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def access_summary(api: DockerAPI, minutes: int = 15, *, site_host: str = "", now=time.time) -> dict:
    """사이트 컨테이너가 답한 요청 수(응답 코드별)와 앞단 Caddy가 낸 5xx 수."""
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"minutes는 1~{MAX_MINUTES}")
    since = int(now() - minutes * 60)
    app = _requests(api, "wiki-app", since, site_host)
    front = [x for x in _requests(api, "wiki-caddy-1", since, site_host) if x[0] >= 500]

    def count(rows) -> dict:
        return {str(k): n for k, n in sorted(Counter(c for c, _ in rows).items())}
    failed = Counter(f"{c} {uri}" for c, uri in [*app, *front] if c >= 400)
    return {"minutes": minutes, "answered_by_app": len(app), "app_status": count(app), "front_5xx": count(front),
            "failed": [{"request": k, "count": n} for k, n in failed.most_common(5)]}
