"""주간 리포트(6단계): 월요일 09시(KST)에 지난주(월~일)를 GitHub 이슈 하나로 남긴다. AI는 쓰지 않는다.

    python -m ops_assistant.weekly     # 최근 7일로 미리보기(보내지 않음)
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from ops_assistant.github_api import GitHubError
from ops_assistant.zabbix_api import ZabbixError
from ops_assistant.zabbix_tools import _host_filter

log = logging.getLogger("ops_assistant")
KST = timezone(timedelta(hours=9))
LABEL = "ops-report"
HOUR = 9
LATE = 24 * 3600     # 이보다 늦으면 그 주는 건너뛴다(처음 켠 날 지난 일로 보내지 않게)
SITE = "web.test.fail[site]"
USAGE = {"CPU": "system.cpu.util", "메모리": "vm.memory.util", "디스크": "vfs.fs.dependent.size[/hostfs,pused]"}
STATE = {"resolved": "해결", "handed_off": "사람에게 넘김"}


def last_week(now: float) -> tuple[float, float, float]:
    """(지난주 시작, 끝, 보낼 시각). 주는 월요일 0시(KST)에 시작한다."""
    d = datetime.fromtimestamp(now, KST)
    monday = (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return (monday - timedelta(days=7)).timestamp(), monday.timestamp(), (monday + timedelta(hours=HOUR)).timestamp()


def usage(api, host_name: str, start: float, end: float) -> list[str]:
    """사이트 검사는 1분 값(history)을 하나씩 센다: 한 시간 묶음(trends)은 정수 항목의 평균에서 소수를 버려 실패가 사라진다."""
    keys = [SITE, *USAGE.values()]
    items = api.call("item.get", {"output": ["itemid", "key_", "value_type"], "filter": {"key_": keys}, "webitems": True,
                                  **_host_filter(api, host_name)}) or []
    site = [float(r["value"]) for i in items if i["key_"] == SITE for r in api.call("history.get", {
        "output": ["value"], "history": int(i["value_type"]), "itemids": [i["itemid"]],
        "time_from": int(start), "time_till": int(end) - 1}) or []]
    ids = {i["itemid"]: i["key_"] for i in items if i["key_"] != SITE}
    rows = api.call("trend.get", {"output": ["itemid", "num", "value_avg", "value_max"], "itemids": list(ids),
                                  "time_from": int(start), "time_till": int(end) - 1}) or [] if ids else []
    by: dict[str, list] = {k: [] for k in USAGE.values()}
    for r in rows:
        by[ids[r["itemid"]]].append((int(r["num"]), float(r["value_avg"]), float(r["value_max"])))

    def mean(v):
        return sum(n * a for n, a, _ in v) / sum(n for n, _, _ in v)
    if site:
        total, bad = len(site), sum(v != 0 for v in site)
        out = [f"사이트 검사: {total}번 중 {bad}번 실패 (정상 {100 * (total - bad) / total:.2f}%)"]
    else:
        out = ["사이트 검사: 값 없음"]
    for name, key in USAGE.items():
        v = by[key]
        out.append(f"{name}: 평균 {mean(v):.1f}%, 최고 {max(m for _, _, m in v):.1f}%" if v else f"{name}: 값 없음")
    return out


def report(api, w: dict, host_name: str, start: float, end: float) -> tuple[str, str]:
    def day(t: float, f: str = "%m-%d") -> str:
        return datetime.fromtimestamp(t, KST).strftime(f)
    rows = [f"| {day(i.opened_at, '%m-%d %H:%M')} | {i.name.replace('|', '/').replace('@', '(at)')} | "
            f"{STATE.get(i.state, '진행 중')} | {f'#{i.issue_number}' if i.issue_number else '없음'} |" for i in w["incidents"]]
    table = "\n".join(["| 시작 (KST) | 경보 | 지금 상태 | 이슈 |", "|---|---|---|---|", *rows]) if rows else "장애가 없었습니다."
    body = ("## 서버\n" + "\n".join(f"- {x}" for x in usage(api, host_name, start, end))
            + f"\n\n## 장애 {len(rows)}건\n{table}\n\n## 비서가 한 일\n- AI 진단 {w['diagnoses']}번\n"
              f"- 승인받은 조치 {w['actions']}번\n- 배포 확인 {w['deploys']}번\n\n"
              "Zabbix 값과 비서의 기록을 코드가 센 것입니다. 훈련으로 낸 장애도 들어 있습니다.")
    return f"[주간 리포트] {day(start)} ~ {day(end - 1)}", body


class WeeklyReport:
    def __init__(self, store, gh, zbx, host_name: str, clock: Callable[[], float] = time.time):
        self.store, self.gh, self.zbx, self.host_name, self.clock = store, gh, zbx, host_name, clock

    async def tick(self) -> None:
        now = self.clock()
        start, end, due = last_week(now)
        key = f"week:{int(end)}"
        if not due <= now <= due + LATE or self.store.deploy_sent(key):
            return
        try:
            title, body = await asyncio.to_thread(
                report, self.zbx, self.store.week(start, end), self.host_name, start, end)
            number = await asyncio.to_thread(self.gh.open_issue, title, body, [LABEL])
        except (ZabbixError, GitHubError, ValueError) as e:
            log.warning("주간 리포트: %s", e)   # 다음 분에 다시
            return
        self.store.mark_deploy_sent(key, now)
        log.info("주간 리포트 이슈 #%s", number)
        try:   # 읽을거리라 바로 닫아 둔다. 못 닫아도 괜찮다
            await asyncio.to_thread(self.gh.close, number)
        except GitHubError as e:
            log.warning("주간 리포트 닫기: %s", e)


def main() -> None:
    import os

    from ops_assistant.settings import load_ops_config, load_settings
    from ops_assistant.store import IncidentStore
    from ops_assistant.zabbix_api import ZabbixAPI
    s, cfg, now = load_settings(os.environ), load_ops_config(os.environ), time.time()
    title, body = report(ZabbixAPI(s.zabbix_url, s.api_token), IncidentStore(cfg.state_path).week(now - 7 * 86400, now), s.host_name,
                         now - 7 * 86400, now)
    print(f"{title}\n\n{body}")


if __name__ == "__main__":
    main()
