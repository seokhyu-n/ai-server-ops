"""운영 에이전트 — "서버 상태 어때?"에 Zabbix 근거를 들어 답한다 (읽기 전용).

    python -m ops_assistant.agent "서버 상태 어때?"

도구는 zabbix-mcp(MCP_URL, MCP_TOKEN)에서 받는다.
LLM: LLM_PROVIDER=anthropic 이면 Claude API(ANTHROPIC_API_KEY, LLM_MODEL 기본 claude-opus-5-5),
그 밖에는 OpenAI 호환 주소(LLM_BASE_URL·LLM_MODEL·LLM_API_KEY).
LLM이 안 닿거나 키·모델이 거절되면 멈추고 종료 코드 2. 실행마다 OPS_TRACE_DIR에 JSONL 한 줄(질문·도구 순서·시간, 키 없음).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

DEFAULT_MCP_URL = "http://zabbix-mcp:8020/mcp"
DEFAULT_QUESTION = "서버 상태 어때?"

SYSTEM_PROMPT = """너는 Lighthouse 서버의 운영 비서다. 한국어로 짧게 답한다.
- 숫자·문제·상태는 반드시 도구로 확인한 것만 말한다. 도구 결과에 없는 것은 지어내지 않는다.
- 상태를 물으면 get_problems, get_host_status에 더해 get_latest로 CPU·메모리·디스크(아래 앞의 세 키)를
  꼭 확인하고 숫자와 시각을 말한다. 변화를 봐야 하면 get_history를 쓴다.
  자주 쓰는 키: system.cpu.util, vm.memory.util, vfs.fs.dependent.size[/hostfs,pused](서버 디스크),
  web.test.fail[site](공개 사이트 검사 실패, 0이면 정상), web.test.rspcode[site,site], cert.not_after(만료 시각, value_text를 읽을 것),
  docker.containers.running.
- 도구가 error를 돌려주면 그 부분은 "확인 못 함"이라고 말한다.
- 답 끝에 '근거:' 줄을 두고, 문제는 eventid, 값은 항목 키와 시각을 적는다."""

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"

# 연결 계열 + 공급자가 요청을 거절한 경우(키·권한·모델 없음·한도·서버 오류). openai·anthropic SDK 이름이 같다.
_CONN_ERRORS = {"ConnectionError", "APIConnectionError", "APITimeoutError", "ConnectError",
                "ReadTimeout", "ConnectTimeout", "TimeoutError",
                "AuthenticationError", "PermissionDeniedError", "NotFoundError", "RateLimitError",
                "InternalServerError", "ServiceUnavailableError", "OverloadedError"}


class LLMUnavailable(Exception):
    pass


def _is_connection_error(e: BaseException) -> bool:
    seen, x = set(), e
    while x is not None and id(x) not in seen:
        seen.add(id(x))
        if type(x).__name__ in _CONN_ERRORS:
            return True
        x = x.__cause__ or x.__context__
    return False


def build_model(env: Mapping[str, str]):
    if (env.get("LLM_PROVIDER") or "").strip().lower() == "anthropic":
        return _build_anthropic(env)
    if not env.get("LLM_BASE_URL") or not env.get("LLM_MODEL"):
        raise SystemExit("LLM 설정 없음 — ~/ops/.env 에 LLM_BASE_URL, LLM_MODEL(, LLM_API_KEY)을 넣으세요.")
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(base_url=env["LLM_BASE_URL"], model=env["LLM_MODEL"],
                      api_key=env.get("LLM_API_KEY") or "none", timeout=120, max_retries=1,
                      extra_body={"chat_template_kwargs": {"enable_thinking": False}})


def _build_anthropic(env: Mapping[str, str]):
    if not env.get("ANTHROPIC_API_KEY"):
        raise SystemExit("LLM 설정 없음 — ~/ops/.env 에 ANTHROPIC_API_KEY 를 넣으세요 (LLM_PROVIDER=anthropic).")
    from langchain_anthropic import ChatAnthropic
    # Opus 5.5: 생각은 늘 켜짐(끄기·budget_tokens 는 400), temperature 등 샘플링 값도 400 → 보내지 않는다.
    # 깊이는 effort 로만 조절. 생각 블록은 langchain-anthropic 이 다음 요청에 그대로 돌려준다.
    return ChatAnthropic(model=env.get("LLM_MODEL") or DEFAULT_ANTHROPIC_MODEL,
                         api_key=env["ANTHROPIC_API_KEY"], max_tokens=16000,
                         reasoning_effort="medium", timeout=120, max_retries=1)


def build_agent(model, tools):
    from langchain.agents import create_agent
    return create_agent(model=model, tools=tools, system_prompt=SYSTEM_PROMPT)


async def _mcp_tools(env: Mapping[str, str]):
    from langchain_mcp_adapters.client import MultiServerMCPClient

    async def load(name: str, url: str):
        return await MultiServerMCPClient({name: {
            "transport": "streamable_http", "url": url,
            "headers": {"Authorization": f"Bearer {env.get('MCP_TOKEN', '')}"}}}).get_tools()

    tools = await load("zabbix", env.get("MCP_URL") or DEFAULT_MCP_URL)
    if env.get("LOGS_MCP_URL"):
        try:
            tools += await load("logs", env["LOGS_MCP_URL"])
        except Exception as e:  # noqa: BLE001 — 로그를 못 봐도 Zabbix만으로 이어 간다
            logging.getLogger("ops_assistant").warning("logs-mcp 연결 실패: %s", type(e).__name__)
    return tools


def _trace(env: Mapping[str, str], record: dict) -> None:
    d = env.get("OPS_TRACE_DIR", "/data/trace")
    if not d or not Path(d).is_dir():
        return
    with open(Path(d) / "agent.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def answer_text(content) -> str:
    """사람에게 보일 글만. Claude 는 [thinking(서명 포함), text, …] 블록 목록을 준다."""
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") if isinstance(b, dict) else str(b)
                   for b in content if not isinstance(b, dict) or b.get("type") == "text")


async def ask(question: str, *, model=None, tools=None, env: Mapping[str, str] = os.environ) -> str:
    started = time.monotonic()
    if tools is None:
        tools = await _mcp_tools(env)
    if model is None:
        model = build_model(env)
    agent = build_agent(model, tools)
    try:
        result = await agent.ainvoke({"messages": [{"role": "user", "content": question}]})
    except Exception as e:  # noqa: BLE001 — 연결 계열만 바꾸고 나머지는 그대로 올린다
        if _is_connection_error(e):
            raise LLMUnavailable(type(e).__name__) from None
        raise
    msgs = result["messages"]
    calls = [c["name"] for m in msgs for c in (getattr(m, "tool_calls", None) or [])]
    _trace(env, {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "question": question,
                 "tool_calls": calls, "seconds": round(time.monotonic() - started, 2)})
    return answer_text(msgs[-1].content)


def main(argv: list[str]) -> int:
    question = " ".join(argv).strip() or DEFAULT_QUESTION
    try:
        print(asyncio.run(ask(question)))
    except LLMUnavailable as e:
        print(f"LLM 연결 실패 ({e}) — 진단을 멈춥니다 (LLM 주소·키·모델 확인)")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
