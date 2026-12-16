import asyncio
import json

import httpx

from ops_assistant.tests.fake_zabbix import FakeZabbix
from ops_assistant.zabbix_api import ZabbixError
from ops_assistant.zabbix_mcp import BearerAuth, build_mcp


def test_tools_registered():
    names = {t.name for t in asyncio.run(build_mcp(FakeZabbix({})).list_tools())}
    assert names == {"get_problems", "get_host_status", "get_latest", "get_history", "get_event"}


def test_tool_error_becomes_message():
    class Boom:
        def call(self, m, p):
            raise ZabbixError("Zabbix API 오류: 연결 실패 (ConnectError)")

    res = asyncio.run(build_mcp(Boom()).call_tool("get_problems", {}))
    assert "연결 실패" in json.dumps(res, ensure_ascii=False, default=str)


def test_value_error_becomes_message():
    res = asyncio.run(build_mcp(FakeZabbix({})).call_tool("get_history", {"key": "k", "minutes": 0}))
    assert "1~1440" in json.dumps(res, ensure_ascii=False, default=str)


def test_bearer_auth_rejects_and_accepts():
    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BearerAuth(ok_app, "t0k")),
                                     base_url="http://x") as c:
            return ((await c.get("/mcp")).status_code,
                    (await c.get("/mcp", headers={"Authorization": "Bearer wrong"})).status_code,
                    (await c.get("/mcp", headers={"Authorization": "Bearer t0k"})).status_code)

    assert asyncio.run(run()) == (401, 401, 200)
