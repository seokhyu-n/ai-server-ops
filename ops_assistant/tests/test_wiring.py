"""로그 MCP와 개발 에이전트가 진단에 붙는 자리."""
import asyncio
import sys
import types

import yaml

from ops_assistant.agent import _mcp_tools
from ops_assistant.issue_text import body_diagnosed, rediagnosed_comment
from ops_assistant.store import IncidentStore
from ops_assistant.tests.bash import ROOT
from ops_assistant.tests.test_diagnose import EV


def fake_mcp(monkeypatch, logs_down):
    class Client:
        def __init__(self, servers):
            (self.name, self.conf), = servers.items()

        async def get_tools(self):
            if self.name == "logs" and logs_down:
                raise ConnectionError
            return [self.name]
    mod = types.ModuleType("langchain_mcp_adapters.client")
    mod.MultiServerMCPClient = Client
    monkeypatch.setitem(sys.modules, "langchain_mcp_adapters.client", mod)


def test_logs_tools_are_added_and_optional(monkeypatch):
    env = {"MCP_TOKEN": "t", "LOGS_MCP_URL": "http://logs"}
    fake_mcp(monkeypatch, logs_down=False)
    assert asyncio.run(_mcp_tools(env)) == ["zabbix", "logs"]
    assert asyncio.run(_mcp_tools({"MCP_TOKEN": "t"})) == ["zabbix"]
    fake_mcp(monkeypatch, logs_down=True)
    assert asyncio.run(_mcp_tools(env)) == ["zabbix"]


def test_issue_shows_dialog(tmp_path):
    inc = IncidentStore(str(tmp_path / "s.sqlite3")).create(EV, 0)
    d = {"summary": "s", "started_at": "t", "causes": [{"cause": "c", "evidence": [{"item_key": "k"}]}],
         "action": "none", "confidence": "low", "missing": []}
    assert "A2A" not in body_diagnosed(inc, d, approvable=False)
    text = body_diagnosed(inc, {**d, "dialog": [{"q": "배포?", "a": "없음\n@someone"}]}, approvable=False)
    again = rediagnosed_comment({**d, "dialog": [{"q": "배포?", "a": "없음"}]}, approvable=False, closed=False)
    assert "> **개발:** 없음" in again
    assert "> **운영:** 배포?" in text and "> **개발:** 없음\n> @" in text and "@someone" not in text


def test_compose_keeps_docker_api_and_secrets_apart():
    s = yaml.safe_load((ROOT / "deploy/ops/compose.yml").read_text(encoding="utf-8"))
    svc = s["services"]
    assert [n for n, v in svc.items() if "docker-api" in (v.get("networks") or [])] == ["docker-proxy", "logs-mcp"]
    assert s["networks"]["docker-api"]["internal"] is True
    assert svc["docker-proxy"]["networks"] == ["docker-api"] and svc["docker-proxy"]["environment"]["POST"] == "0"
    for n in ("docker-proxy", "logs-mcp", "dev-agent"):
        assert "ports" not in svc[n] and not {"GH_TOKEN", "ZBX_API_TOKEN"} & set(svc[n]["environment"])
    assert svc["dev-agent"]["volumes"] == ["../../.git:/repo.git:ro"]
