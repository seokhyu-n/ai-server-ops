"""ops-assistant: Zabbix 웹훅을 받고 1분마다 총괄(Orchestrator)을 돌린다. 도커 내부 네트워크에만 열린다.

    python -m ops_assistant.assistant

서버에서는 읽기 전용이다. 조치는 GitHub Actions(ops-action.yml)로만 부탁한다.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from dataclasses import replace

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from ops_assistant.events import parse_event

PORT = 8030
log = logging.getLogger("ops_assistant")


def build_app(orch, hook_token: str, tick_seconds: float = 60.0, deploys=None, weekly=None) -> Starlette:
    running: set[asyncio.Task] = set()

    async def safely(name: str, job) -> None:
        try:
            await job
        except Exception as e:  # noqa: BLE001 — 오류 글에 비밀값이 있을 수 있어 종류만 남긴다
            log.error("%s 실패: %s", name, type(e).__name__)

    async def ticking() -> None:
        while True:
            await safely("tick", orch.tick())
            if deploys:
                await safely("배포 확인", deploys.tick())
            if weekly:
                await safely("주간 리포트", weekly.tick())
            await asyncio.sleep(tick_seconds)

    async def zabbix(request: Request) -> PlainTextResponse:
        got = request.headers.get("x-ops-token", "").encode("latin-1", "replace")
        if not hmac.compare_digest(got, hook_token.encode()):
            return PlainTextResponse("토큰이 없거나 틀렸습니다", status_code=401)
        try:
            ev = parse_event(json.loads(await request.body()))
        except ValueError as e:  # JSON 오류·글자 오류도 ValueError
            log.warning("웹훅 본문 오류: %s", e if type(e) is ValueError else type(e).__name__)
            return PlainTextResponse("본문 형식 오류", status_code=400)
        task = asyncio.create_task(safely("웹훅 처리", orch.handle_event(ev)))
        running.add(task)
        task.add_done_callback(running.discard)
        return PlainTextResponse("받음", status_code=202)

    async def healthz(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    @contextlib.asynccontextmanager
    async def lifespan(app):
        loop = asyncio.create_task(ticking())
        try:
            yield
        finally:
            jobs = [loop, *running]
            for t in jobs:
                t.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    return Starlette(routes=[Route("/zabbix", zabbix, methods=["POST"]), Route("/healthz", healthz)],
                     lifespan=lifespan)


def build_orchestrator(env):
    from ops_assistant.a2a_client import Developer, send_question
    from ops_assistant.agent import _mcp_tools, _trace, build_model
    from ops_assistant.deploy_check import DeployWatch
    from ops_assistant.diagnose import diagnose
    from ops_assistant.git_tools import GitRepo
    from ops_assistant.github_api import GitHub
    from ops_assistant.orchestrator import Orchestrator, check_site
    from ops_assistant.settings import load_ops_config, load_settings
    from ops_assistant.store import IncidentStore
    from ops_assistant.weekly import WeeklyReport
    from ops_assistant.zabbix_api import ZabbixAPI
    s, cfg = load_settings(env), load_ops_config(env)

    async def diagnoser(ev, past, related=()):
        tools, dev = await _mcp_tools(env), None
        if env.get("DEV_AGENT_URL"):
            dev = Developer(lambda q, ctx: send_question(env["DEV_AGENT_URL"], s.mcp_token, q, ctx))
            tools = [*tools, dev.tool()]
        d = await diagnose(ev, past=past, related=related, allowed=cfg.allowed_actions, model=build_model(env),
                           tools=tools, trace=lambda r: _trace(env, r))
        return replace(d, dialog=dev.turns) if dev else d

    async def site_ok():
        return await check_site(cfg.site_host, cfg.site_text)

    store, gh, zbx = IncidentStore(cfg.state_path), GitHub(cfg.gh_repo, cfg.gh_token), ZabbixAPI(s.zabbix_url, s.api_token)
    git_dir = (env.get("REPO_GIT_DIR") or "").strip()
    deploys = DeployWatch(store, gh, zbx, GitRepo(git_dir), s.host_name) if git_dir else None
    return cfg, Orchestrator(cfg, store, gh, zbx, diagnoser, site_ok), deploys, WeeklyReport(store, gh, zbx, s.host_name)


def main() -> None:
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "mcp", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg, orch, deploys, weekly = build_orchestrator(os.environ)
    log.info("ops-assistant 시작: 포트 %s, 허용 조치 %s", PORT, ", ".join(cfg.allowed_actions))
    uvicorn.run(build_app(orch, cfg.hook_token, deploys=deploys, weekly=weekly), host="0.0.0.0", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
