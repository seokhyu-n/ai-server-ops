import asyncio
import json
import time

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from ops_assistant.diagnose import DiagnosisFailed, diagnose, parse_diagnosis, verify_evidence
from ops_assistant.events import ZabbixEvent
from ops_assistant.store import IncidentStore, State
from ops_assistant.tests.fake_model import FakeModel, fake_model
from ops_assistant.tests.fake_zabbix import FakeZabbix
from ops_assistant.zabbix_api import ZabbixError

EV = ZabbixEvent("101", "55", True, "사이트 실패", "lighthouse", 4, 1797300000.0)
ALLOWED = ("restart:wiki-app",)
GOOD = {"summary": "사이트가 응답하지 않음", "started_at": "2026-12-15T06:00:00+00:00",
        "causes": [{"cause": "wiki-app이 멈춤", "evidence": [{"zabbix_event_id": "101"}]}],
        "action": "restart:wiki-app", "confidence": "medium"}


def block(d):
    return "설명입니다.\n```json\n" + json.dumps(d, ensure_ascii=False) + "\n```"


@tool
def get_problems(min_severity: int = 0) -> dict:
    """열린 문제"""
    return {"problems": [], "count": 0, "truncated": False}


def call_tool(n):
    return AIMessage(content="", tool_calls=[{"name": "get_problems", "args": {}, "id": f"c{n}"}])


def run(model, **kw):
    return asyncio.run(diagnose(EV, past=kw.pop("past", []), allowed=ALLOWED, model=model, tools=[get_problems], **kw))


def test_parse_reads_last_json_block():
    d = parse_diagnosis(block({**GOOD, "summary": "옛것"}) + "\n다시\n" + block(GOOD), calls=3)
    assert (d.summary, d.action, d.confidence, d.calls) == (GOOD["summary"], "restart:wiki-app", "medium", 3)
    assert d.causes == GOOD["causes"]


def test_parse_accepts_bare_json_and_number_event_id():
    d = parse_diagnosis(json.dumps({**GOOD, "causes": [{"cause": "c", "evidence": [{"zabbix_event_id": 101}]}]}), 1)
    assert d.causes[0]["evidence"] == [{"zabbix_event_id": "101"}]


@pytest.mark.parametrize("text", ["모르겠습니다", "", "```json\n{깨짐\n```", "```json\n[1]\n```"])
def test_parse_rejects_non_json(text):
    with pytest.raises(DiagnosisFailed, match="형식 오류"):
        parse_diagnosis(text, 1)


def test_parse_rejects_cause_without_evidence():
    with pytest.raises(DiagnosisFailed, match="근거"):
        parse_diagnosis(block({**GOOD, "causes": [{"cause": "그냥", "evidence": []}]}), 1)


def test_parse_rejects_more_than_three_causes():
    for causes in ([], GOOD["causes"] * 4):
        with pytest.raises(DiagnosisFailed, match="형식 오류"):
            parse_diagnosis(block({**GOOD, "causes": causes}), 1)


@pytest.mark.parametrize("bad", [{"summary": ""}, {"action": None}, {"confidence": "sure"}, {"causes": ["x"]},
                                 {"causes": [{"cause": "c", "evidence": [{"log": "x"}]}]}])
def test_parse_rejects_bad_fields(bad):
    with pytest.raises(DiagnosisFailed, match="형식 오류"):
        parse_diagnosis(block({**GOOD, **bad}), 1)


def test_diagnose_returns_diagnosis_and_traces():
    seen = []
    final = AIMessage(content=block(GOOD), usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
    d = run(fake_model([call_tool(1), final]), trace=seen.append)
    assert d.calls == 2 and d.action == "restart:wiki-app"
    assert seen[0]["llm_calls"] == 2 and seen[0]["input_tokens"] == 10 and seen[0]["output_tokens"] == 5
    assert seen[0]["event_id"] == "101" and seen[0]["tool_calls"] == ["get_problems"]


def test_diagnose_call_limit():
    made = []

    class Loop(FakeModel):
        def _generate(self, *a, **k):
            made.append(1)
            return super()._generate(*a, **k)

    with pytest.raises(DiagnosisFailed, match="호출 한도"):
        run(Loop(messages=iter([call_tool(n) for n in range(20)])))
    assert len(made) == 8


def test_diagnose_timeout():
    class Slow(FakeModel):
        async def _agenerate(self, *a, **k):
            await asyncio.sleep(5)

    started = time.monotonic()
    with pytest.raises(DiagnosisFailed, match="시간 초과"):
        run(Slow(messages=iter([])), timeout=0.05)
    assert time.monotonic() - started < 3


def test_diagnose_llm_down():
    class Down(FakeModel):
        def _generate(self, *a, **k):
            raise ConnectionError("SECRET")

    with pytest.raises(DiagnosisFailed) as e:
        run(Down(messages=iter([])))
    assert str(e.value) == "LLM 연결 실패"


def test_diagnose_other_error_is_failed_without_detail():
    class Boom(FakeModel):
        def _generate(self, *a, **k):
            raise RuntimeError("SECRET")

    with pytest.raises(DiagnosisFailed) as e:
        run(Boom(messages=iter([])))
    assert str(e.value) == "진단 오류: RuntimeError"


def test_diagnose_reads_text_blocks_only():
    blocks = [{"type": "thinking", "thinking": block({**GOOD, "summary": "속생각"}), "signature": "S"},
              {"type": "text", "text": block(GOOD)}]
    assert run(fake_model([AIMessage(content=blocks)])).summary == GOOD["summary"]


def test_diagnose_prompt_has_event_allowlist_and_past():
    store = IncidentStore(":memory:")
    inc = store.create(EV, now=1.0)
    inc = store.update(inc.id, state=State.RESOLVED, action="restart:wiki-app", diagnosis_json=json.dumps(GOOD))
    seen = []

    class Spy(FakeModel):
        def _generate(self, messages, *a, **k):
            seen.append(messages)
            return super()._generate(messages, *a, **k)

    run(Spy(messages=iter([AIMessage(content=block(GOOD))])), past=[inc])
    user = seen[0][-1].content
    for want in ("101", "사이트 실패", "lighthouse", "restart:wiki-app", "wiki-app이 멈춤"):
        assert want in user


def _d(*evidence):
    return parse_diagnosis(block({**GOOD, "causes": [{"cause": "c", "evidence": list(evidence)}]}), 1)


def test_verify_evidence_flags_unknown_event():
    api = FakeZabbix({"event.get": lambda p: [{"eventid": "101"}] if p["eventids"] == ["101"] else []})
    assert verify_evidence(_d({"zabbix_event_id": "101"}), api, "lighthouse") == []
    missing = verify_evidence(_d({"zabbix_event_id": "101"}, {"zabbix_event_id": "999"}), api, "lighthouse")
    assert len(missing) == 1 and "999" in missing[0]


def test_verify_evidence_ok_for_item_key():
    api = FakeZabbix({"host.get": [{"hostid": "1"}],
                      "item.get": lambda p: [{"itemid": "7"}] if p["filter"]["key_"] == ["web.test.fail[site]"] else []})
    assert verify_evidence(_d({"item_key": "web.test.fail[site]"}), api, "lighthouse") == []
    assert "nope" in verify_evidence(_d({"item_key": "nope"}), api, "lighthouse")[0]
    item = [p for m, p in api.calls if m == "item.get"][0]
    assert item["webitems"] is True and item["hostids"] == ["1"]


def test_verify_evidence_counts_zabbix_error_as_missing():
    def down(p):
        raise ZabbixError("Zabbix API 오류: HTTP 500")

    assert len(verify_evidence(_d({"zabbix_event_id": "101"}), FakeZabbix({"event.get": down}), "lighthouse")) == 1
    assert len(verify_evidence(_d({"item_key": "k"}), FakeZabbix({"host.get": []}), "없는호스트")) == 1


def test_trace_failure_keeps_diagnosis():
    def full(record):
        raise OSError("No space left on device")

    assert run(fake_model([AIMessage(content=block(GOOD))]), trace=full).summary == GOOD["summary"]


def test_prompt_says_what_serves_the_site_and_how_to_check_it():
    # 2026-12-16 시연: wiki-app이 멈췄는데 "어느 컨테이너인지 모름"으로 넘김 — 값은 Zabbix에 있었다
    from ops_assistant.diagnose import DIAG_PROMPT
    assert "wiki-app" in DIAG_PROMPT and "wiki-caddy-1" in DIAG_PROMPT
    for key in ('docker.container_info.state.running["/wiki-app"]', 'docker.container_info.finished["/wiki-app"]'):
        assert key in DIAG_PROMPT


def test_prompt_lists_joined_alerts():
    from ops_assistant.diagnose import _question
    from ops_assistant.store import Related
    q = _question(EV, [], ALLOWED, [Related(1, "66", "201", "컨테이너 멈춤", 4, 1)])
    assert "컨테이너 멈춤" in q and "201" in q
    assert "관련 경보" not in _question(EV, [], ALLOWED, [])
