"""배포 뒤 확인(5단계): 배포 전후의 Zabbix 값을 비교해 정상 / 나빠짐 / 판단 못 함을 정한다. LLM은 쓰지 않는다.

배포 기록은 서버 저장소의 reflog에서 읽는다(git_tools.recent_deploys). 결과는 ops-deploy-report.yml이 PR에 댓글로 단다.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Callable

from ops_assistant.git_tools import GitError, GitRepo, recent_deploys
from ops_assistant.github_api import GitHubError
from ops_assistant.zabbix_api import ZabbixError
from ops_assistant.zabbix_tools import _host_filter

log = logging.getLogger("ops_assistant")

WINDOW = 600          # 앞뒤로 비교하는 시간
GRACE = 180           # 배포 직후 다시 뜨는 시간은 비교에서 뺀다
SETTLE = 60           # 마지막 값이 Zabbix에 들어올 때까지
MAX_AGE = 2 * 3600    # 이보다 오래된 배포는 확인하지 않는다
MIN_POINTS = 5
HIGH = 4
CONTAINERS = ("/wiki-app", "/wiki-caddy-1")
WORKFLOW = "ops-deploy-report.yml"
FAIL, RESP = "web.test.fail[site]", "web.test.time[site,site,resp]"
VERDICT = {"ok": "정상", "bad": "나빠짐", "unknown": "판단 못 함"}


@dataclass(frozen=True)
class Deploy:
    commit: str
    at: float
    title: str

    @property
    def key(self) -> str:
        return f"{self.commit}-{int(self.at)}"

    @property
    def pr(self) -> str:
        m = re.match(r"Merge pull request #(\d+) ", self.title) or re.search(r"\(#(\d+)\)$", self.title)
        return m.group(1) if m else ""

    @property
    def end(self) -> float:
        return self.at + GRACE + WINDOW


def deploys(repo: GitRepo) -> list[Deploy]:
    """최근 배포, 새것부터."""
    return [Deploy(r["commit"], datetime.fromisoformat(r["deployed_at"]).timestamp(), r["title"])
            for r in recent_deploys(repo, 10)["deploys"]]


def _values(api, host: dict, keys: list[str], start: float, end: float) -> dict[str, list[float]]:
    """항목마다 start~end의 값(오래된 것부터)."""
    items = api.call("item.get", {"output": ["itemid", "key_", "value_type"], "filter": {"key_": keys},
                                  "webitems": True, **host}) or []
    out: dict[str, list[float]] = {k: [] for k in keys}
    for it in items:
        rows = api.call("history.get", {"output": ["clock", "value"], "history": int(it["value_type"]),
                                        "itemids": [it["itemid"]], "time_from": int(start), "time_till": int(end),
                                        "sortfield": "clock", "sortorder": "ASC"}) or []
        out[it["key_"]] = [float(r["value"]) for r in rows]
    return out


def compare(api, host_name: str, d: Deploy) -> tuple[str, list[str]]:
    """(판정, 보고 줄). 판정은 VERDICT의 키."""
    host = _host_filter(api, host_name)
    run = {c: f'docker.container_info.state.running["{c}"]' for c in CONTAINERS}
    again = {c: f'docker.container_info.restart_count["{c}"]' for c in CONTAINERS}
    before = _values(api, host, [FAIL, RESP], d.at - WINDOW, d.at)
    after = _values(api, host, [FAIL, RESP, *run.values(), *again.values()], d.at + GRACE, d.end)
    events = api.call("event.get", {"output": ["eventid", "name", "severity", "r_eventid"], "source": 0, "object": 0,
                                    "value": 1, "time_from": int(d.at), "time_till": int(d.end),
                                    "severities": [HIGH, 5], "sortfield": ["clock"], **host}) or []

    bad: list[str] = []
    unknown: list[str] = []
    fb, fa = (sum(v != 0 for v in x[FAIL]) for x in (before, after))
    lines = [f"사이트 검사 실패: 전 {fb}/{len(before[FAIL])}번 → 후 {fa}/{len(after[FAIL])}번"]
    if min(len(before[FAIL]), len(after[FAIL])) < MIN_POINTS:
        unknown.append("사이트 검사 값이 모자람")
    elif fa >= 2 and fb:
        unknown.append("배포 전부터 사이트가 실패하고 있었음")
    elif fa >= 2:
        bad.append("배포 뒤 사이트 검사가 실패함")

    tb, ta = ([v for v in x[RESP] if v > 0] for x in (before, after))  # 실패한 검사는 0으로 남는다
    if tb and ta:
        mb, ma = median(tb), median(ta)
        lines.append(f"응답 시간(중앙값): 전 {mb:.2f}초 → 후 {ma:.2f}초")
        if ma > 2 * mb and ma - mb > 1:
            bad.append("응답이 크게 느려짐")

    for c in CONTAINERS:
        name, up, n = c.strip("/"), after[run[c]], after[again[c]]
        if not up:
            lines.append(f"{name}: 값 없음")
            unknown.append(f"{name} 상태 값이 없음")
            continue
        restarts = int(max(n) - n[0]) if n else 0
        lines.append(f"{name}: {'실행 중' if up[-1] else '멈춤'}, 배포 뒤 저절로 다시 뜬 횟수 {restarts}")
        if not up[-1]:
            bad.append(f"{name}이(가) 멈춰 있음")
        elif restarts:
            bad.append(f"{name}이(가) 저절로 다시 뜸")

    still = [e for e in events if str(e.get("r_eventid") or "0") == "0"]
    lines.append(f"높음 이상 새 경보: {len(events)}개 (안 풀린 것 {len(still)}개)")
    if still:
        bad.append("높음 이상 경보가 안 풀림")

    verdict = "bad" if bad else "unknown" if unknown else "ok"
    return verdict, [*(f"이유: {r}" for r in (bad or unknown)), *lines]


class DeployWatch:
    """1분마다: 확인할 때가 된 배포를 비교하고 결과를 보낸다. 보내기에 실패하면 다음에 다시 보낸다."""

    def __init__(self, store, gh, zbx, repo: GitRepo, host_name: str, clock: Callable[[], float] = time.time):
        self.store, self.gh, self.zbx, self.repo = store, gh, zbx, repo
        self.host_name, self.clock = host_name, clock

    async def tick(self) -> None:
        try:
            found = await asyncio.to_thread(deploys, self.repo)
        except GitError as e:
            log.warning("배포 기록: %s", e)
            return
        now, newer = self.clock(), None
        for d in found:
            nxt, newer = newer, d
            if not d.end + SETTLE <= now <= d.at + MAX_AGE or self.store.deploy_sent(d.key):
                continue
            try:
                await self._check(d, nxt)
            except (ZabbixError, GitHubError, ValueError) as e:
                log.warning("배포 확인 %s: %s", d.commit, e)

    async def _check(self, d: Deploy, nxt: Deploy | None) -> None:
        if nxt and nxt.at < d.end:
            verdict, lines = "unknown", [f"이유: {int((nxt.at - d.at) / 60)}분 뒤 다음 배포({nxt.commit})가 이어짐"]
        else:
            verdict, lines = await asyncio.to_thread(compare, self.zbx, self.host_name, d)
        issues = self.store.issues_between(d.at, d.end)
        if issues:
            lines.append("같은 시간의 장애 이슈(AI 진단): " + ", ".join(f"#{n}" for n in issues))
        await asyncio.to_thread(self.gh.dispatch, WORKFLOW, "main", {
            "pr": d.pr, "key": d.key, "verdict": verdict, "report": "\n".join(f"- {x}" for x in lines)})
        self.store.mark_deploy_sent(d.key, self.clock())
        log.info("배포 확인 %s: %s", d.commit, VERDICT[verdict])
