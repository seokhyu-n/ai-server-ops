"""모의 시험: 꾸민 자료가 도구로 제대로 보이는지, 채점과 표가 맞는지."""
import asyncio
import json
import time

import pytest
import yaml
from langchain_core.messages import AIMessage

from ops_assistant import evaluate as e
from ops_assistant.tests.bash import ROOT
from ops_assistant.tests.fake_model import fake_model

BY = {s.key: s for s in e.SCENARIOS}


def answer(summary, cause, action):
    return AIMessage(content="```json\n" + json.dumps({
        "summary": summary, "started_at": "t", "action": action, "confidence": "high",
        "causes": [{"cause": cause, "evidence": [{"zabbix_event_id": e.EVENT}, {"item_key": "web.test.fail[site]"}]}]}) + "\n```")


def use(sc, tool_name, /, **kw):
    async def go():
        tools = {t.name: t for t in await e.build_tools(sc, e.FakeZabbix(sc, int(time.time())))}
        return await tools[tool_name].ainvoke(kw)
    return asyncio.run(go())


def test_same_tools_as_server():
    names = {t.name for t in asyncio.run(e.build_tools(BY["stopped"], e.FakeZabbix(BY["stopped"], int(time.time()))))}
    assert names == {"get_problems", "get_host_status", "get_latest", "get_history", "get_event",
                     "container_status", "container_logs", "access_summary", "ask_developer"}


def test_scenario_is_visible_through_real_tools():
    sc = BY["stopped"]
    assert "Exited (0)" in use(sc, "container_status")
    assert '"502": 3' in use(sc, "access_summary")
    assert "no such host" in use(sc, "container_logs", name="wiki-caddy-1")
    assert '"value": "0"' in use(sc, "get_latest", keys=[e.running("wiki-app")])
    assert "firewall" in use(BY["certificate"], "container_logs", name="wiki-caddy-1", minutes=60)
    assert "High memory" in use(BY["memory"], "get_problems")
    hist = json.loads(use(BY["recovered"], "get_history", key="web.test.fail[site]"))
    assert hist["max"] == 1 and hist["last"] == 0


@pytest.mark.parametrize("key", BY)
def test_every_scenario_runs_every_tool_without_error(key):
    for name, kw in [("get_problems", {}), ("get_host_status", {}), ("get_event", {"eventid": e.EVENT}),
                     ("get_latest", {"keys": list(e.NORMAL)}), ("container_status", {}), ("access_summary", {}),
                     ("container_logs", {"name": "wiki-app"}), ("container_logs", {"name": "wiki-caddy-1"})]:
        assert "error\":" not in use(BY[key], name, **kw)
    assert set(BY[key].after) <= set(e.NORMAL)


def test_right_and_wrong_answers():
    sc = BY["stopped"]
    r = asyncio.run(e.run_one(sc, fake_model([answer("사이트 502", "wiki-app 컨테이너가 멈춤", e.RESTART)])))
    assert r["ok"] and r["missing"] == [] and r["seconds"] >= 0
    r = asyncio.run(e.run_one(sc, fake_model([answer("사이트 502", "wiki-app 컨테이너가 멈춤", "none")])))
    assert r["cause_ok"] and not r["action_ok"] and not r["ok"]
    r = asyncio.run(e.run_one(BY["bad_deploy"], fake_model([answer("404", "wiki-app 고장", e.RESTART)])))
    assert not r["cause_ok"] and not r["action_ok"]
    r = asyncio.run(e.run_one(sc, fake_model([AIMessage(content="모르겠음")])))
    assert not r["ok"] and "형식 오류" in r["error"]


def test_core_word_must_be_in_first_cause():
    sc = BY["certificate"]

    def ok(summary, cause):
        return asyncio.run(e.run_one(sc, fake_model([answer(summary, cause, "none")])))["ok"]
    assert ok("인증서 갱신이 방화벽 때문에 실패", "인증서 만료")
    assert not ok("caddy가 인증서 갱신 실패(방화벽 의심)를 기록", "wiki-app이 안에서 멈춤")


def test_report_counts():
    rows = [{"model": "claude-opus-5-5", "scenario": s.key, "ok": i > 0, "cause_ok": True, "action_ok": i > 0,
             "missing": [], "seconds": 10.0, "input_tokens": 10000, "output_tokens": 1000} for i, s in enumerate(e.SCENARIOS)]
    t = e.report(rows)
    assert "| **원인과 조치 모두 맞음** | **5/6** |" in t and "$0.0600" in t and "10.0초" in t


def test_workflow_only_reads():
    wf = yaml.safe_load((ROOT / ".github/workflows/ops-eval.yml").read_text(encoding="utf-8"))
    assert wf["permissions"] == {"contents": "read"} and "SSH" not in json.dumps(wf["jobs"])
