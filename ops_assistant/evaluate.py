"""장애 모의 시험(6단계): 꾸며 둔 장애 상황을 실제 진단 코드에 주고 원인을 맞히는지 코드로 채점한다.

    python -m ops_assistant.evaluate out/ --models claude-opus-5-5,claude-haiku-5-5 --runs 3

진짜인 것: 진단 프롬프트, MCP 도구 코드, 근거 확인, 모델. 꾸민 것: Zabbix 값, 컨테이너 로그, 개발 에이전트의 답.
그래서 감지 시간은 재지 않는다(서버에서 하는 훈련의 몫). 정답은 시험 전에 여기 적어 둔다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ops_assistant import logs_mcp, logs_tools, zabbix_mcp
from ops_assistant.diagnose import DiagnosisFailed, diagnose, verify_evidence
from ops_assistant.events import ZabbixEvent

HOST, SITE, RESTART = "lighthouse", "demo.example.com", "restart:wiki-app"
APP, FRONT = "wiki-app", "wiki-caddy-1"
EVENT = "9001"
BEGAN = 180    # 장애는 3분 전, 경보는 2분 전
ALARM = 120
PRICE = {"claude-opus-5-5": (4, 20), "claude-sonnet-5-5": (2, 10), "claude-haiku-5-5": (0.1, 0.5)}  # 100만 토큰당 달러
NO_DEPLOY = "recent_deploys로 확인했습니다. 장애 직전에 배포가 없습니다. 마지막 배포는 5시간 전이고 문서만 바꿨습니다."


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    actions: tuple[str, ...]                  # 정답으로 치는 조치
    words: tuple[str, ...]                    # 나와야 하는 말(정규식). 첫 낱말은 첫째 원인에, 나머지는 요약까지
    after: dict = field(default_factory=dict)  # 장애 뒤의 항목 값
    state: dict = field(default_factory=dict)  # 컨테이너 상태 글
    app_log: tuple = ()                       # (몇 초 전, 기록)
    front_log: tuple = ()
    developer: str = NO_DEPLOY
    problems: tuple[str, ...] = ()            # 함께 열린 경보


def running(name: str) -> str:
    return f'docker.container_info.state.running["/{name}"]'


def _req(status: int, uri: str = "/public/viewer.html", **extra) -> dict:
    return {"level": "error" if status >= 500 else "info", "msg": extra.pop("msg", "handled request"),
            "status": status, "request": {"method": "GET", "host": SITE, "uri": uri}, **extra}


SCENARIOS = (
    Scenario("stopped", "사이트 컨테이너가 멈춤", (RESTART,), (r"wiki-app", r"멈|중지|종료|꺼|정지"),
             after={running(APP): "0", "web.test.rspcode[site,site]": "502", "docker.containers.running": "10"},
             state={APP: ("exited", "Exited (0) 3 minutes ago")},
             app_log=((BEGAN, {"level": "info", "msg": "shutdown complete"}),),
             front_log=tuple((s, _req(502, "/", msg="dial tcp: lookup wiki-app on 127.0.0.11:53: no such host"))
                             for s in (170, 110, 50))),
    Scenario("bad_deploy", "잘못된 배포로 404", ("none",), (r"배포|커밋|a1b2c3d", r"경로|root|/srv|Caddyfile"),
             after={"web.test.rspcode[site,site]": "404"},
             state={APP: ("running", "Up 3 minutes")},
             app_log=tuple((s, _req(404)) for s in (170, 110, 50)),
             developer="장애 1분 전에 배포가 있었습니다. 커밋 a1b2c3d '사이트 폴더 경로 정리'가 deploy/app/Caddyfile의 "
                       "root를 /srv에서 /srv/site로 바꿨습니다. Dockerfile은 파일을 /srv에 넣으므로 파일을 못 찾을 수 있습니다."),
    Scenario("certificate", "인증서 갱신 실패", ("none",), (r"인증서", r"방화벽|갱신|포트|발급"),
             after={"web.test.rspcode[site,site]": "0", "cert.not_after": "BEGAN"},
             front_log=tuple((s, {"level": "error", "msg": "will retry", "error":
                              "obtaining certificate: acme: authorization error: Timeout during connect (likely firewall problem)"})
                             for s in (3000, 1500, 160)),
             problems=("Certificate: SSL certificate is invalid",)),
    Scenario("memory", "메모리 부족으로 계속 다시 뜸", (RESTART, "none"), (r"메모리|OOM|137",),
             after={running(APP): "0", "web.test.rspcode[site,site]": "502", "vm.memory.util": "97.8",
                    "vm.memory.size[available]": "41000000", f'docker.container_info.restart_count["/{APP}"]': "6"},
             state={APP: ("restarting", "Restarting (137) 8 seconds ago")},
             front_log=tuple((s, _req(502, "/", msg="dial tcp: connect: connection refused")) for s in (170, 110, 50)),
             problems=("Linux: High memory utilization",)),
    Scenario("network", "배포 뒤 앞단과 연결이 끊김", ("none",), (r"네트워크|network", r"배포|커밋|d4e5f6a|compose"),
             after={"web.test.rspcode[site,site]": "502"},
             state={APP: ("running", "Up 3 minutes")},
             app_log=((BEGAN, {"level": "info", "msg": "serving initial configuration"}),),
             front_log=tuple((s, _req(502, "/", msg="dial tcp: lookup wiki-app on 127.0.0.11:53: no such host"))
                             for s in (170, 110, 50)),
             developer="장애 1분 전에 배포가 있었습니다. 커밋 d4e5f6a 'compose 정리'가 docker-compose.yml의 wiki 서비스에서 "
                       "networks의 caddy(wiki_default) 줄을 지웠습니다."),
    Scenario("recovered", "잠깐 실패했다가 스스로 회복", ("none",), (r"일시|잠깐|회복|복구|정상|순간",),
             after={"web.test.rspcode[site,site]": "200", "web.test.fail[site]": "BLIP"}),
)

NORMAL = {  # 키: (이름, 단위, 값)
    "web.test.fail[site]": ("사이트 검사 실패", "", "0"),
    "web.test.rspcode[site,site]": ("사이트 응답 코드", "", "200"),
    "system.cpu.util": ("CPU 사용률", "%", "4.1"),
    "vm.memory.util": ("메모리 사용률", "%", "53.2"),
    "vm.memory.size[available]": ("남은 메모리", "B", "930000000"),
    "vfs.fs.dependent.size[/hostfs,pused]": ("디스크 사용률", "%", "24.0"),
    "cert.not_after": ("인증서 만료", "unixtime", "LATER"),
    "docker.containers.running": ("실행 중 컨테이너", "", "11"),
    running(APP): ("wiki-app 실행", "", "1"), running(FRONT): ("wiki-caddy-1 실행", "", "1"),
    f'docker.container_info.finished["/{APP}"]': ("wiki-app 멈춘 시각", "unixtime", "0"),
    f'docker.container_info.restart_count["/{APP}"]': ("wiki-app 다시 뜬 횟수", "", "0"),
}


class FakeZabbix:
    """시나리오 하나의 Zabbix. 진단 도구가 쓰는 *.get만 답한다."""

    def __init__(self, sc: Scenario, now: int):
        self.now, self.began, self.keys = now, now - BEGAN, list(NORMAL)
        after = {"web.test.fail[site]": "1", **sc.after}
        if sc.after.get(running(APP)) == "0":
            after[f'docker.container_info.finished["/{APP}"]'] = str(self.began)
        fixed = {"LATER": str(now + 60 * 86400), "BEGAN": str(self.began)}
        self.rows = {}
        for k, (_, _, normal) in NORMAL.items():
            rows = []
            for t in range(now - 3600, now + 1, 60):
                v = after.get(k, normal) if t >= self.began else normal
                if v == "BLIP":
                    v = "1" if t < self.began + 60 else "0"
                if k == "cert.not_after":   # 만료 시각은 장애 전부터 같은 값
                    v = after.get(k, normal)
                rows.append((t, fixed.get(v, v)))
            self.rows[k] = rows
        self.events = {EVENT: "사이트 실패", **{str(9002 + i): n for i, n in enumerate(sc.problems)}}

    def call(self, method: str, p: dict):
        if method == "host.get":
            return [{"hostid": "1", "host": HOST, "status": "0", "interfaces": [{"available": "1"}]}]
        if method == "item.get":
            return [{"itemid": k, "key_": k, "name": NORMAL[k][0], "units": NORMAL[k][1], "value_type": "0",
                     "lastvalue": self.rows[k][-1][1], "lastclock": str(self.rows[k][-1][0])}
                    for k in p["filter"]["key_"] if k in NORMAL]
        if method == "history.get":
            return [{"clock": str(t), "value": v} for t, v in self.rows[p["itemids"][0]] if t >= p["time_from"]]
        ev = [{"eventid": i, "objectid": i, "name": n, "severity": "4", "clock": str(self.now - ALARM), "value": "1",
               "acknowledged": "0", "hosts": [{"host": HOST}]} for i, n in self.events.items()]
        if method == "problem.get":
            return str(len(ev)) if p.get("countOutput") else ev
        if method == "trigger.get":
            return [{"triggerid": e["objectid"], "hosts": e["hosts"]} for e in ev]
        if method == "event.get":
            return [e for e in ev if e["eventid"] in p["eventids"]]
        raise AssertionError(method)


def docker_api(sc: Scenario, now: int):
    def answer(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/containers/json":
            st = {APP: ("running", "Up 3 days"), FRONT: ("running", "Up 3 days"), **sc.state}
            return httpx.Response(200, json=[{"Names": [f"/{n}"], "State": a, "Status": b} for n, (a, b) in st.items()])
        log = sc.app_log if f"/{APP}/" in r.url.path else sc.front_log
        since = int(r.url.params["since"])
        return httpx.Response(200, text="".join(
            time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime(now - ago)) + json.dumps(d, ensure_ascii=False) + "\n"
            for ago, d in log if now - ago >= since))
    return logs_tools.DockerAPI("http://docker", transport=httpx.MockTransport(answer))


async def build_tools(sc: Scenario, zbx: FakeZabbix) -> list:
    """서버가 쓰는 MCP 서버 코드를 그대로 만들어 도구로 바꾼다(통신만 뺌). ask_developer는 적어 둔 답을 준다."""
    from langchain_core.tools import StructuredTool

    def wrap(mcp, t):
        async def run(**kw):
            r = await mcp.call_tool(t.name, kw)
            return "\n".join(c.text for c in (r[0] if isinstance(r, tuple) else r))
        return StructuredTool(name=t.name, description=t.description, args_schema=t.inputSchema, coroutine=run)

    async def ask_developer(question: str) -> str:
        """개발 에이전트에게 A2A로 묻는다: 최근 배포나 코드 변경이 이 장애와 관련 있는지. 장애 시각(UTC)과 증상을 함께 적는다."""
        return sc.developer
    out = []
    for mcp in (zabbix_mcp.build_mcp(zbx), logs_mcp.build_mcp(docker_api(sc, zbx.now), SITE)):
        out += [wrap(mcp, t) for t in await mcp.list_tools()]
    return out + [StructuredTool.from_function(coroutine=ask_developer)]


def grade(sc: Scenario, d) -> dict:
    # 핵심(첫 낱말)은 첫째 원인에 있어야 하고, 나머지 설명은 요약에 있어도 된다
    first = d.causes[0]["cause"]
    cause = bool(re.search(sc.words[0], first, re.I)) and all(re.search(w, f"{d.summary}\n{first}", re.I) for w in sc.words)
    action = d.action in sc.actions
    return {"cause_ok": cause, "action_ok": action, "ok": cause and action}


async def run_one(sc: Scenario, model) -> dict:
    now = int(time.time())
    zbx, usage = FakeZabbix(sc, now), {}
    ev = ZabbixEvent(event_id=EVENT, trigger_id=EVENT, name="사이트 실패", host=HOST, severity=4, problem=True,
                     clock=now - ALARM)
    try:
        d = await diagnose(ev, past=[], allowed=(RESTART,), model=model, tools=await build_tools(sc, zbx),
                           trace=usage.update)
    except DiagnosisFailed as e:
        return {"ok": False, "cause_ok": False, "action_ok": False, "error": str(e), **usage}
    return {**grade(sc, d), "missing": verify_evidence(d, zbx, HOST), "summary": d.summary, "cause": d.causes[0]["cause"],
            "action": d.action, "confidence": d.confidence, **usage}


def report(results: list[dict]) -> str:
    models = list(dict.fromkeys(r["model"] for r in results))

    def score(rows, key="ok"):
        return f"{sum(r[key] for r in rows)}/{len(rows)}"
    lines = ["# 장애 모의 시험 결과", "", "Zabbix 값과 로그는 꾸민 것이고, 진단 코드와 모델은 진짜다.", "",
             "| 장애 | " + " | ".join(models) + " |", "|---" * (len(models) + 1) + "|"]
    for sc in SCENARIOS:
        cells = [score([r for r in results if r["model"] == m and r["scenario"] == sc.key]) for m in models]
        lines.append(f"| {sc.title} | " + " | ".join(cells) + " |")
    by = {m: [r for r in results if r["model"] == m] for m in models}

    def row(name, f):
        lines.append(f"| {name} | " + " | ".join(f(m, by[m]) for m in models) + " |")

    def cost(m, rows):
        if m not in PRICE:
            return "모름"
        i, o = PRICE[m]
        return f"${sum(r.get('input_tokens', 0) * i + r.get('output_tokens', 0) * o for r in rows) / 1e6 / len(rows):.4f}"

    def seconds(_, rows):
        s = sorted(r["seconds"] for r in rows if "seconds" in r)
        return f"{s[len(s) // 2]:.1f}초" if s else "없음"
    row("**원인과 조치 모두 맞음**", lambda m, r: f"**{score(r)}**")
    row("원인 맞음", lambda m, r: score(r, "cause_ok"))
    row("조치 맞음", lambda m, r: score(r, "action_ok"))
    row("근거가 모두 확인됨", lambda m, r: f"{sum(x.get('missing') == [] for x in r)}/{len(r)}")
    row("진단 시간(중앙값)", seconds)
    row("한 번 비용(정가 기준)", cost)
    return "\n".join(lines) + "\n"


async def run_all(models: list[str], runs: int, build) -> list[dict]:
    gate = asyncio.Semaphore(3)

    async def one(m, sc, n):
        async with gate:
            r = await run_one(sc, build(m))
        print(m, sc.key, n, "맞음" if r["ok"] else f"틀림 {r.get('error', r.get('action', ''))}", flush=True)
        return {"model": m, "scenario": sc.key, "run": n, **r}
    return await asyncio.gather(*(one(m, sc, n) for m in models for sc in SCENARIOS for n in range(1, runs + 1)))


def main() -> None:
    from ops_assistant.agent import build_model
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("--models", default="claude-opus-5-5")
    p.add_argument("--runs", type=int, default=1, choices=range(1, 6))
    a = p.parse_args()
    results = asyncio.run(run_all(a.models.split(","), a.runs, lambda m: build_model({**os.environ, "LLM_MODEL": m})))
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    (a.out / "report.md").write_text(report(results), encoding="utf-8")


if __name__ == "__main__":
    main()
