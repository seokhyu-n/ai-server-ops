"""운영 에이전트 쪽 A2A: 개발 에이전트의 Agent Card를 읽고 질문을 보낸다. 장애 하나에 최대 2번."""
from __future__ import annotations

import asyncio
import logging
import uuid

import httpx

log = logging.getLogger("ops_assistant")

MAX_QUESTIONS = 2
ASK_TIMEOUT = 90.0
MAX_TEXT = 2000
NO_ANSWER = "확인 못 함: 개발 에이전트가 답하지 않습니다. Zabbix와 로그로 확인한 것만으로 진단하세요."


async def send_question(url: str, token: str, text: str, context_id: str, http: httpx.AsyncClient | None = None) -> str:
    from a2a.client import A2ACardResolver, ClientConfig, create_client
    from a2a.helpers import get_stream_response_text, new_text_message
    from a2a.types import Role, SendMessageRequest
    own = http is None
    http = http or httpx.AsyncClient(timeout=ASK_TIMEOUT)
    http.headers["Authorization"] = f"Bearer {token}"
    try:
        card = await A2ACardResolver(http, url).get_agent_card()
        client = await create_client(card, client_config=ClientConfig(streaming=False, httpx_client=http))
        msg = new_text_message(text, context_id=context_id, role=Role.ROLE_USER)
        return "".join([get_stream_response_text(r) async for r in
                        client.send_message(SendMessageRequest(message=msg))])
    finally:
        if own:
            await http.aclose()


class Developer:
    """진단 한 번에 하나씩 만든다. turns에 묻고 답한 글이 남아 이슈에 실린다."""

    def __init__(self, send, *, max_questions: int = MAX_QUESTIONS, timeout: float = ASK_TIMEOUT):
        self._send, self._max, self._timeout = send, max_questions, timeout
        self._context = str(uuid.uuid4())
        self._asked = 0
        self.turns: list[dict] = []

    async def ask(self, question: str) -> str:
        if self._asked >= self._max:
            return f"질문은 {self._max}번까지입니다. 지금까지 확인한 것으로 진단하세요."
        self._asked += 1
        q = question.strip()[:MAX_TEXT]
        try:
            a = (await asyncio.wait_for(self._send(q, self._context), self._timeout)).strip()[:MAX_TEXT] or NO_ANSWER
        except Exception as e:  # noqa: BLE001 — 개발 에이전트가 없어도 진단은 이어 간다
            log.warning("개발 에이전트 질문 실패: %s", type(e).__name__)
            a = NO_ANSWER
        self.turns.append({"q": q, "a": a})
        return a

    def tool(self):
        from langchain.tools import tool

        @tool
        async def ask_developer(question: str) -> str:
            """개발 에이전트에게 A2A로 묻는다: 최근 배포나 코드 변경이 이 장애와 관련 있는지. 장애 시각(UTC)과 증상을 함께 적는다."""
            return await self.ask(question)
        return ask_developer
