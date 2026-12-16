import asyncio
import json

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

import ops_assistant.agent as agent_mod
from ops_assistant.agent import LLMUnavailable, ask, build_model
from ops_assistant.tests.fake_model import FakeModel, fake_model


@tool
def get_problems(min_severity: int = 0) -> dict:
    """열린 문제"""
    return {"problems": [], "count": 0, "truncated": False}


def _script():
    return fake_model([AIMessage(content="", tool_calls=[{"name": "get_problems", "args": {}, "id": "c1"}]),
                       AIMessage(content="지금 열린 문제 없음 (근거: get_problems count=0)")])


def test_agent_answers_with_tool():
    out = asyncio.run(ask("서버 상태 어때?", model=_script(), tools=[get_problems], env={}))
    assert "열린 문제 없음" in out


def test_llm_down_message(capsys, monkeypatch):
    async def boom(*a, **k):
        raise LLMUnavailable("ConnectError")

    monkeypatch.setattr(agent_mod, "ask", boom)
    assert agent_mod.main(["서버 상태 어때?"]) == 2
    assert "LLM 연결 실패" in capsys.readouterr().out


def test_connection_error_becomes_llm_unavailable():
    class Down(FakeModel):
        def _generate(self, *a, **k):
            raise ConnectionError("down")

    with pytest.raises(LLMUnavailable):
        asyncio.run(ask("q", model=Down(messages=iter([])), tools=[get_problems], env={}))


def test_build_model_requires_base_url():
    with pytest.raises(SystemExit):
        build_model({})


def test_trace_has_no_secrets(tmp_path):
    env = {"OPS_TRACE_DIR": str(tmp_path), "LLM_API_KEY": "sk-SECRET", "MCP_TOKEN": "mcp-SECRET"}
    asyncio.run(ask("서버 상태 어때?", model=_script(), tools=[get_problems], env=env))
    text = "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())
    assert "SECRET" not in text and "get_problems" in text
    assert json.loads(text.splitlines()[0])["tool_calls"] == ["get_problems"]


def test_prompt_uses_zabbix7_disk_key():
    from ops_assistant.agent import SYSTEM_PROMPT
    assert "vfs.fs.dependent.size[/hostfs,pused]" in SYSTEM_PROMPT and "vfs.fs.size[" not in SYSTEM_PROMPT


def test_prompt_uses_real_zabbix7_keys():
    from ops_assistant.agent import SYSTEM_PROMPT
    assert "vm.memory.util," in SYSTEM_PROMPT and "vm.memory.utilization" not in SYSTEM_PROMPT
    assert "web.test.fail[site]" in SYSTEM_PROMPT


# --- Claude API (LLM_PROVIDER=anthropic) ---
ANTH = {"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-test-not-real"}


def test_anthropic_provider_builds_chat_anthropic():
    from langchain_anthropic import ChatAnthropic
    m = build_model(ANTH)
    assert isinstance(m, ChatAnthropic)
    assert m.model == "claude-opus-5-5"
    assert m.max_tokens == 16000
    assert m.reasoning_effort == "medium"


def test_anthropic_model_from_env():
    assert build_model({**ANTH, "LLM_MODEL": "claude-sonnet-5-5"}).model == "claude-sonnet-5-5"


def test_anthropic_payload_has_no_banned_params():
    # Opus 5.5: temperature/top_p/top_k, thinking disabled, budget_tokens, 강제 tool_choice 는 400
    from langchain_core.messages import HumanMessage
    p = build_model(ANTH)._get_request_payload([HumanMessage("hi")])
    for k in ("temperature", "top_p", "top_k", "tool_choice"):
        assert k not in p
    assert p.get("thinking", {}).get("type") in (None, "adaptive")
    assert "budget_tokens" not in json.dumps(p)
    assert p["output_config"]["effort"] == "medium"


def test_anthropic_requires_key():
    with pytest.raises(SystemExit) as e:
        build_model({"LLM_PROVIDER": "anthropic"})
    assert "ANTHROPIC_API_KEY" in str(e.value)


def test_openai_path_unchanged_without_provider():
    from langchain_openai import ChatOpenAI
    m = build_model({"LLM_BASE_URL": "http://x/v1", "LLM_MODEL": "m"})
    assert isinstance(m, ChatOpenAI)


def test_auth_error_becomes_llm_unavailable():
    import anthropic, httpx2
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.AuthenticationError("invalid x-api-key", response=httpx2.Response(401, request=req), body=None)

    class Denied(FakeModel):
        def _generate(self, *a, **k):
            raise err

    with pytest.raises(LLMUnavailable) as e:
        asyncio.run(ask("q", model=Denied(messages=iter([])), tools=[get_problems], env={}))
    assert str(e.value) == "AuthenticationError"


def test_llm_down_message_names_error_kind(capsys, monkeypatch):
    async def boom(*a, **k):
        raise LLMUnavailable("AuthenticationError")

    monkeypatch.setattr(agent_mod, "ask", boom)
    assert agent_mod.main([]) == 2
    out = capsys.readouterr().out
    assert "LLM 연결 실패" in out and "AuthenticationError" in out


def test_answer_drops_thinking_blocks():
    # Claude 답은 [thinking(서명 포함), text] 블록 목록 — 글 부분만 보여야 한다
    blocks = [{"type": "thinking", "thinking": "속생각", "signature": "SIG"},
              {"type": "text", "text": "열린 문제 없음"}]
    model = fake_model([AIMessage(content=blocks)])
    out = asyncio.run(ask("q", model=model, tools=[get_problems], env={}))
    assert out == "열린 문제 없음"


def test_prompt_checks_cpu_mem_disk_on_status():
    p = agent_mod.SYSTEM_PROMPT
    assert "상태를 물으면" in p
    for key in ("system.cpu.util", "vm.memory.util", "vfs.fs.dependent.size[/hostfs,pused]"):
        assert key in p


def test_prompt_points_to_value_text_for_cert():
    assert "value_text" in agent_mod.SYSTEM_PROMPT
