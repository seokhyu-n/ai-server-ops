"""개발 에이전트(A2A 서버)와 운영 쪽 클라이언트. 진짜 HTTP로 띄워 주고받는다(LLM만 가짜)."""
import asyncio
import subprocess

import httpx
import pytest
from langchain_core.messages import AIMessage

from ops_assistant import git_tools as gt
from ops_assistant.a2a_client import NO_ANSWER, Developer, send_question
from ops_assistant.dev_agent import build_app, build_tools, make_answerer
from ops_assistant.tests.fake_model import fake_model


@pytest.fixture
def repo(tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                       capture_output=True)
    git("init", "-q", "-b", "main")
    (tmp_path / "docker-compose.yml").write_text("a: 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "첫 배포")
    (tmp_path / "docker-compose.yml").write_text("a: 2\n", encoding="utf-8")
    (tmp_path / "plan.md").write_text("비공개 기획\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "설정 바꿈")
    return gt.GitRepo(str(tmp_path / ".git"))


def test_git_tools(repo):
    deploys = gt.recent_deploys(repo)["deploys"]
    assert len(deploys) == 2 and deploys[0]["deployed_at"].startswith("20") and "T" in deploys[0]["deployed_at"]
    commits = gt.recent_commits(repo, 1)["commits"]
    assert [c["title"] for c in commits] == ["설정 바꿈"]
    shown = gt.show_commit(repo, commits[0]["commit"])
    assert "+a: 2" in shown["config_diff"] and "plan.md" in shown["files"]
    assert "비공개 기획" not in str(shown)


def test_git_tools_reject_bad_input(repo):
    for bad in ("--output=x", "HEAD", "abc", "main;ls"):
        with pytest.raises(ValueError):
            gt.show_commit(repo, bad)
    with pytest.raises(ValueError):
        gt.recent_commits(repo, 0)
    with pytest.raises(gt.GitError):
        gt.recent_commits(gt.GitRepo("/no/such"), 1)


def test_tool_errors_become_messages(repo):
    show = next(t for t in build_tools(repo) if t.name == "show_commit")
    assert "커밋 번호" in show.invoke({"commit": "HEAD"})["error"]


def served(answer, job, token="t0k"):
    """uvicorn으로 실제 포트에 띄우고 job(url)을 돌린다."""
    import socket

    import uvicorn

    async def run():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
        server = uvicorn.Server(uvicorn.Config(build_app(answer, url, token), host="127.0.0.1", port=port,
                                               log_level="error"))
        task = asyncio.create_task(server.serve())
        try:
            while not server.started:
                await asyncio.sleep(0.02)
            return await job(url)
        finally:
            server.should_exit = True
            await task
    return asyncio.run(run())


def test_question_and_answer_over_real_http(repo):
    call = AIMessage(content="", tool_calls=[{"name": "recent_deploys", "args": {}, "id": "1"}])
    answer = make_answerer(fake_model([call, AIMessage(content="장애 직전 배포는 없습니다.")]), build_tools(repo))
    dev = None

    async def job(url):
        nonlocal dev
        dev = Developer(lambda q, c: send_question(url, "t0k", q, c))
        return await dev.tool().ainvoke({"question": "09:16부터 502입니다. 배포와 관련 있나요?"})
    assert served(answer, job) == "장애 직전 배포는 없습니다."
    assert dev.turns == [{"q": "09:16부터 502입니다. 배포와 관련 있나요?", "a": "장애 직전 배포는 없습니다."}]


def test_card_and_rpc_need_token():
    async def answer(q):
        raise AssertionError("토큰 없이 불리면 안 됨")

    async def job(url):
        async with httpx.AsyncClient() as c:
            return [(await c.get(url + ".well-known/agent-card.json")).status_code,
                    (await c.post(url, json={})).status_code,
                    (await c.get(url + ".well-known/agent-card.json",
                                 headers={"Authorization": "Bearer t0k"})).json()["name"]]
    assert served(answer, job) == [401, 401, "개발 에이전트"]


def test_at_most_two_questions_and_failure_is_not_fatal():
    sent = []

    async def send(q, ctx):
        sent.append(ctx)
        raise ConnectionError("SECRET")

    async def run():
        dev = Developer(send)
        return [await dev.ask("하나"), await dev.ask("둘"), await dev.ask("셋")], dev
    answers, dev = asyncio.run(run())
    assert answers[:2] == [NO_ANSWER, NO_ANSWER] and "2번까지" in answers[2]
    assert len(sent) == 2 and sent[0] == sent[1] and len(dev.turns) == 2


def test_slow_developer_times_out():
    async def send(q, ctx):
        await asyncio.sleep(5)
    assert asyncio.run(Developer(send, timeout=0.05).ask("?")) == NO_ANSWER


def test_developer_model_failure_is_short():
    answer = make_answerer(fake_model([]), [])
    assert asyncio.run(answer("?")).startswith("확인 못 함")
