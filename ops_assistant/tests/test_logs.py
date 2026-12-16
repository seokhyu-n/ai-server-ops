import asyncio
import json

import httpx
import pytest

from ops_assistant import logs_tools as lt
from ops_assistant.logs_mcp import build_mcp

SITE = "demo.example.com"


def frame(s: str, kind: int = 1) -> bytes:
    b = s.encode()
    return bytes([kind, 0, 0, 0]) + len(b).to_bytes(4, "big") + b


def api(handler):
    return lt.DockerAPI("http://docker", transport=httpx.MockTransport(handler))


def jline(**d):
    return "2026-12-16T00:17:00Z " + json.dumps(d) + "\n"


def req(host, uri="/a?key=SECRET"):
    return {"remote_ip": "203.0.113.9", "client_ip": "203.0.113.9", "method": "GET", "host": host, "uri": uri,
            "headers": {"Cookie": ["SECRET"]}}


def test_demux_joins_stdout_and_stderr_and_keeps_tty_text():
    assert lt.demux(frame("가\n") + frame("b\n", 2)) == "가\nb\n"
    assert lt.demux(b"2026 plain\n") == "2026 plain\n"


def test_logs_mask_private_parts_and_drop_other_hosts():
    raw = frame(jline(level="error", msg="dial tcp: lookup wiki-app on 127.0.0.11:53: server misbehaving",
                      status=502, request=req(SITE))) + \
        frame(jline(level="error", msg="비공개", request=req("dev.example.com"))) + \
        frame("2026-12-16T00:17:01Z plain from 198.51.100.7 and [2001:db8::1]:443\n")
    out = lt.container_logs(api(lambda r: httpx.Response(200, content=raw)), "wiki-caddy-1", site_host=SITE)
    text = json.dumps(out, ensure_ascii=False)
    assert out["total"] == 2 and "상태 502 GET /a" in out["lines"][0] and "server misbehaving" in out["lines"][0]
    for hidden in ("SECRET", "203.0.113.9", "127.0.0.11", "198.51.100.7", "2001:db8", "비공개", "dev.example.com"):
        assert hidden not in text


def test_request_lines_are_dropped_when_site_is_unknown():
    raw = frame(jline(level="error", msg="x", request=req(SITE)))
    assert lt.container_logs(api(lambda r: httpx.Response(200, content=raw)), "wiki-app")["total"] == 0


def test_only_allowed_container_and_ranges_reach_docker():
    def never(r):
        raise AssertionError("도커를 부르면 안 됨")
    for kw in ({"name": "ops-ops-assistant-1"}, {"name": "../wiki-app"}, {"name": "wiki-app", "minutes": 0},
               {"name": "wiki-app", "lines": 101}):
        with pytest.raises(ValueError):
            lt.container_logs(api(never), **kw)


def test_status_shows_only_allowed_and_marks_missing():
    rows = [{"Names": ["/wiki-app"], "State": "exited", "Status": "Exited (0) 2 minutes ago"},
            {"Names": ["/ops-postgres-1"], "State": "running", "Status": "Up"}]
    out = lt.container_status(api(lambda r: httpx.Response(200, json=rows)))
    assert out == {"containers": [{"name": "wiki-app", "state": "exited", "status": "Exited (0) 2 minutes ago"},
                                  {"name": "wiki-caddy-1", "state": "없음"}]}


def test_mcp_tools_and_docker_failure_message():
    def down(r):
        raise httpx.ConnectError("SECRET")
    mcp = build_mcp(api(down), SITE)
    assert {t.name for t in asyncio.run(mcp.list_tools())} == {"container_status", "container_logs", "access_summary"}
    res = json.dumps(asyncio.run(mcp.call_tool("container_status", {})), ensure_ascii=False, default=str)
    assert "도커 조회 실패" in res and "SECRET" not in res


def test_access_summary_counts_only_this_site():
    ok = jline(level="info", msg="handled request", status=200, request=req(SITE, "/public/viewer.html"))
    bad = jline(level="info", msg="handled request", status=404, request=req(SITE, "/x?key=SECRET"))
    other = jline(level="info", msg="handled request", status=500, request=req("dev.example.com", "/secret-page"))
    front = jline(level="error", msg="dial tcp", status=502, request=req(SITE, "/"))
    logs = {"wiki-app": ok * 3 + bad * 2 + other + "2026 글자 줄\n", "wiki-caddy-1": front + ok}
    out = lt.access_summary(api(lambda r: httpx.Response(200, content=frame(logs[r.url.path.split("/")[2]]))),
                            site_host=SITE)
    assert out == {"minutes": 15, "answered_by_app": 5, "app_status": {"200": 3, "404": 2}, "front_5xx": {"502": 1},
                   "failed": [{"request": "404 /x", "count": 2}, {"request": "502 /", "count": 1}]}
    with pytest.raises(ValueError):
        lt.access_summary(api(lambda r: 1 / 0), 0)
