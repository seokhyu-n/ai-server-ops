"""zabbix-mcp: 읽기 전용 Zabbix 도구 5개를 MCP(Streamable HTTP)로 연다.

도커 내부 네트워크에서만 열리고(바깥 포트 없음), 'Authorization: Bearer <MCP_TOKEN>'이 있어야 한다.
주소: http://zabbix-mcp:8020/mcp
"""
from __future__ import annotations

import functools
import hmac
import os
import sys

from mcp.server.fastmcp import FastMCP

from ops_assistant import zabbix_tools as zt
from ops_assistant.settings import load_settings
from ops_assistant.zabbix_api import ZabbixAPI, ZabbixError

PORT = 8020


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except (ZabbixError, ValueError) as e:
            return {"error": str(e)}
    return wrapper


def build_mcp(api) -> FastMCP:
    # host를 0.0.0.0으로 두는 까닭: 127.0.0.1이면 FastMCP가 Host 헤더를 localhost로만 받아
    # 같은 도커 네트워크의 ops-agent(Host: zabbix-mcp:8020)가 막힌다. 바깥 노출은 compose가 막는다.
    mcp = FastMCP("zabbix", host="0.0.0.0", port=PORT,
                  instructions="Lighthouse 서버를 감시하는 Zabbix를 읽기 전용으로 조회한다. "
                               "결과에 없는 값은 지어내지 말 것. error가 오면 '확인 못 함'으로 다룰 것.")

    @mcp.tool()
    @_safe
    def get_problems(min_severity: int = 0) -> dict:
        """지금 열린 문제 목록(최신순, 최대 50개). min_severity: 0 미분류 ~ 5 재해."""
        return zt.get_problems(api, min_severity)

    @mcp.tool()
    @_safe
    def get_host_status() -> dict:
        """감시 중인 호스트마다 켜짐 여부, 에이전트 연결 상태, 열린 문제 수."""
        return zt.get_host_status(api)

    @mcp.tool()
    @_safe
    def get_latest(keys: list[str], host: str | None = None) -> dict:
        """항목 키(1~20개)의 마지막 값. 예: system.cpu.util, vm.memory.util, vfs.fs.dependent.size[/hostfs,pused], web.test.fail[site]."""
        return zt.get_latest(api, keys, host)

    @mcp.tool()
    @_safe
    def get_history(key: str, minutes: int = 60, host: str | None = None) -> dict:
        """항목 키 하나의 최근 minutes분(1~1440) 기록과 최소·최대·마지막 값."""
        return zt.get_history(api, key, minutes, host)

    @mcp.tool()
    @_safe
    def get_event(eventid: str) -> dict | None:
        """이벤트 ID 하나의 내용(이름, 심각도, 시각, 문제/해결, 호스트). 없으면 null."""
        return zt.get_event(api, eventid)

    return mcp


class BearerAuth:
    """모든 HTTP 요청에 'Authorization: Bearer <MCP_TOKEN>'이 있어야 통과. (mcp_server/server.py와 같은 방식, 복사본)"""

    def __init__(self, app, token: str):
        self.app, self.token = app, token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(got, b"Bearer " + self.token):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": "토큰이 없거나 틀렸습니다 (MCP_TOKEN)".encode()})
                return
        await self.app(scope, receive, send)


def main() -> None:
    s = load_settings(os.environ)
    if not s.mcp_token:
        sys.exit("MCP_TOKEN 없음 — ~/ops/.env 를 확인하세요. 서버를 시작하지 않습니다.")
    import uvicorn
    app = BearerAuth(build_mcp(ZabbixAPI(s.zabbix_url, s.api_token)).streamable_http_app(), s.mcp_token)
    print(f"zabbix-mcp 시작: 포트 {PORT} /mcp (토큰 필요 · 읽기 전용)", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
