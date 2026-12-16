"""총괄(코드, LLM 없음): 장애 하나의 상태를 옮긴다.

진단 중 → 승인 대기 → 조치 중 → 확인 중 → 해결, 어디서든 → 사람에게 넘김.

- 바깥(GitHub·Zabbix·진단·사이트·시계)은 생성자로 받는다.
- 상태는 GitHub 호출이 끝난 뒤 바꾼다. 중간에 실패하면 다음 tick이 같은 상태에서 다시 한다.
- 예외: 조치 요청은 보내기 전에 ACTING으로 바꾼다(죽었다 살아나도 같은 조치를 두 번 부르지 않게).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict
from typing import Awaitable, Callable

import httpx

from ops_assistant import issue_text
from ops_assistant.diagnose import Diagnosis, DiagnosisFailed, verify_evidence
from ops_assistant.events import ZabbixEvent
from ops_assistant.github_api import GitHubError
from ops_assistant.settings import OpsConfig
from ops_assistant.store import Incident, IncidentStore, Related, State
from ops_assistant.zabbix_api import ZabbixError

log = logging.getLogger("ops_assistant")

COOLDOWN_SECONDS = 3600
VERIFY_SECONDS = 900
DAY = 86400
MAX_PARALLEL_DIAGNOSES = 2
WORKFLOW = "ops-action.yml"
NOTIFY_WORKFLOW = "ops-notify.yml"
REDIAGNOSE = "rediagnose"
SETTLED = (State.AWAITING_APPROVAL, State.HANDED_OFF, State.RESOLVED)  # 진단·조치가 돌고 있지 않은 상태


async def check_site(host: str, text: str, client: httpx.AsyncClient | None = None) -> bool:
    """https://host/ 가 200이고 고정 글자가 있으면 True."""
    own = client or httpx.AsyncClient(timeout=15.0)
    try:
        r = await own.get(f"https://{host}/")
        return r.status_code == 200 and text in r.text
    except httpx.HTTPError:
        return False
    finally:
        if client is None:
            await own.aclose()


class Orchestrator:
    def __init__(self, cfg: OpsConfig, store: IncidentStore, gh, zbx,
                 diagnoser: Callable[[ZabbixEvent, list[Incident]], Awaitable[Diagnosis]],
                 site_ok: Callable[[], Awaitable[bool]], clock: Callable[[], float] = time.time):
        self.cfg, self.store, self.gh, self.zbx = cfg, store, gh, zbx
        self.diagnoser, self.site_ok, self.clock = diagnoser, site_ok, clock
        self._lock = asyncio.Lock()  # 상태를 바꾸는 일은 한 번에 하나. 진단은 잠그지 않는다.
        self._slots = asyncio.Semaphore(MAX_PARALLEL_DIAGNOSES)
        self._inflight: set[int] = set()  # 진단이 도는 장애. 그동안 tick은 손대지 않는다
        self._tasks: set[asyncio.Task] = set()

    # --- 웹훅 ---
    async def handle_event(self, ev: ZabbixEvent) -> Incident | None:
        async with self._lock:
            if not ev.problem:
                return await self._recovered(ev)
            now = self.clock()
            inc = self.store.find_event(ev.event_id)  # Zabbix가 같은 웹훅을 다시 보냄
            if inc:
                return inc
            inc = await self._attach(ev, now)
            if inc and not inc.gone:  # 붙이다가 이슈가 지워진 것을 알게 되면 새 장애로 연다
                return inc
            inc = self.store.create(ev, now)
            allowed = self.store.diagnoses_since(now - DAY) < self.cfg.diag_daily_limit
            if allowed:
                self.store.record_diagnosis(now)
            self._inflight.add(inc.id)
        try:
            result = await self._diagnose(ev) if allowed else {"failed": "하루 진단 한도"}
            self.store.update(inc.id, diagnosis_json=json.dumps(result, ensure_ascii=False))
        finally:
            self._inflight.discard(inc.id)
        async with self._lock:
            inc = self.store.get(inc.id)
            if inc.state is State.DIAGNOSING:  # 그새 tick이 먼저 열었을 수 있다
                await self._guard(inc, self._publish)
            await self._follow_up(inc.id)
            return self.store.get(inc.id)

    async def _diagnose(self, ev: ZabbixEvent, related: list[Related] = ()) -> dict:
        try:
            async with self._slots:
                d = await self.diagnoser(ev, self.store.past_resolved(ev.trigger_id), related)
            missing = await asyncio.to_thread(verify_evidence, d, self.zbx, ev.host)
            return {**asdict(d), "missing": missing}
        except DiagnosisFailed as e:
            return {"failed": str(e)}
        except (Exception, SystemExit) as e:  # noqa: BLE001 — 진단이 어떻게 죽어도 알림은 나가야 한다
            return {"failed": f"진단 오류: {type(e).__name__}"}

    async def _recovered(self, ev: ZabbixEvent) -> Incident | None:
        inc = self.store.find_event(ev.event_id)
        # 진단 중이면 이슈가 열린 뒤 tick이, 확인 중이면 tick이 처리한다
        if not inc or inc.state is not State.AWAITING_APPROVAL or inc.id in self._inflight:
            return None

        async def close_if_all_recovered(inc: Incident) -> None:
            if await self._all_closed(inc, known_closed=ev.event_id):
                await self._closed_by_itself(inc)
        await self._guard(inc, close_if_all_recovered)
        return self.store.get(inc.id)

    async def _attach(self, ev: ZabbixEvent, now: float) -> Incident | None:
        """이미 있는 장애에 붙인다: 같은 트리거의 되풀이, 또는 같은 호스트에서 이어진 경보. 붙일 곳이 없으면 None."""
        inc = self.store.find_for_trigger(ev.trigger_id, now, self.cfg.dedupe_seconds)
        if inc:  # 해결됐거나 사람이 닫은 이슈면 다시 연다(닫힌 이슈의 댓글은 아무도 못 본다)
            reopen = inc.state is State.RESOLVED or (
                inc.state in (State.AWAITING_APPROVAL, State.HANDED_OFF) and not await self._issue_open(inc))
        else:
            reopen = False
            inc = self.store.find_to_join(ev.host, now, self.cfg.group_seconds)
            if not inc or not await self._issue_open(inc):
                return None
        if ev.trigger_id == inc.trigger_id:
            inc = self.store.update(inc.id, event_id=ev.event_id, last_event_at=now, ended=0,
                                    repeat_count=inc.repeat_count + 1)
        else:
            self.store.add_related(inc.id, ev)  # 댓글은 _follow_up이 단다(이슈가 아직 없으면 열린 뒤에)
            inc = self.store.update(inc.id, last_event_at=now, ended=0)
        if reopen:
            inc = self.store.update(inc.id, state=State.DIAGNOSING, acted_at=None, notes="", opened_at=now,
                                    notify_round=0)
            await self._guard(inc, self._publish)
        elif inc.issue_number and ev.trigger_id == inc.trigger_id:
            await self._guard(inc, self._comment_repeat)
        await self._follow_up(inc.id)
        return self.store.get(inc.id)

    async def _issue_open(self, inc: Incident) -> bool:
        """사람이 닫았거나 지운 이슈면 False. GitHub에 물을 수 없으면 열린 것으로 본다."""
        if not inc.issue_number:
            return True
        try:
            return await self._gh("issue_open", inc.issue_number)
        except GitHubError as e:
            return e.status != 410

    # --- 1분마다 ---
    async def tick(self) -> None:
        steps = {State.DIAGNOSING: self._publish, State.AWAITING_APPROVAL: self._await_approval,
                 State.ACTING: self._verify, State.VERIFYING: self._verify}
        for row in self.store.watched():
            async with self._lock:
                inc = self.store.get(row.id)
                if inc.id in self._inflight:
                    continue
                if inc.rediag_json and inc.state in SETTLED:
                    await self._guard(inc, self._publish_rediagnosis)
                    if self.store.get(inc.id).rediag_json:
                        continue  # 새 결과를 올리기 전에는 옛 제안으로 조치하지 않는다
                    inc = self.store.get(inc.id)
                if inc.state in steps:
                    await self._guard(inc, steps[inc.state])
                await self._follow_up(inc.id)
        await self._check_rediagnose()

    async def wait_background(self) -> None:
        """도는 중인 다시 진단이 끝날 때까지 기다린다(테스트용)."""
        while self._tasks:
            await asyncio.gather(*self._tasks)

    # --- 다시 진단 (rediagnose 라벨) ---
    async def _check_rediagnose(self) -> None:
        try:
            numbers = await self._gh("labeled_issues", REDIAGNOSE)
        except GitHubError as e:
            log.warning("다시 진단 목록: %s", e)
            return
        for number in numbers:
            async with self._lock:
                inc = self.store.by_issue(number)
                if inc and inc.id not in self._inflight and not inc.rediag_json:
                    await self._guard(inc, self._start_rediagnosis)

    async def _start_rediagnosis(self, inc: Incident) -> None:
        actor = await self._gh("label_actor", inc.issue_number, REDIAGNOSE)
        if actor is None or inc.state is State.DIAGNOSING:
            return
        refuse = None
        if actor.lower() != self.cfg.gh_owner.lower():
            refuse = "저장소 주인만 다시 진단시킬 수 있습니다. 진단하지 않았습니다."
        elif inc.state not in SETTLED:
            return await self._comment_once(inc, "rediagnose-later", "조치를 확인하는 중입니다. 끝난 뒤 다시 진단합니다.")
        now = self.clock()
        if not refuse and self.store.diagnoses_since(now - DAY) >= self.cfg.diag_daily_limit:
            refuse = "하루 진단 한도에 닿아 다시 진단하지 않았습니다. 나중에 라벨을 다시 달아 주세요."
        if refuse:
            await self._gh("remove_label", inc.issue_number, REDIAGNOSE)
            return await self._gh("comment", inc.issue_number, refuse)
        self.store.record_diagnosis(now)
        self._inflight.add(inc.id)
        task = asyncio.create_task(self._rediagnose(inc))  # 최대 5분 걸리므로 tick을 막지 않는다
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _rediagnose(self, inc: Incident) -> None:
        async def run(inc: Incident) -> None:
            ev = ZabbixEvent(inc.event_id, inc.trigger_id, True, inc.name, inc.host, inc.severity, inc.last_event_at)
            result = await self._diagnose(ev, self.store.related(inc.id))
            # 먼저 저장한다: 이슈에 올리다 실패해도 다시 진단(비용)하지 않고 글만 다시 올린다
            self.store.update(inc.id, rediag_json=json.dumps(result, ensure_ascii=False))
        try:
            await self._guard(inc, run)
        finally:
            self._inflight.discard(inc.id)
        async with self._lock:
            inc = self.store.get(inc.id)
            if inc.rediag_json and inc.state in SETTLED:
                await self._guard(inc, self._publish_rediagnosis)

    async def _publish_rediagnosis(self, inc: Incident) -> None:
        d, n = json.loads(inc.rediag_json), inc.issue_number
        closed = await self._all_closed(inc)
        usable = not closed and self._usable(d)
        changes: dict = {}
        if "failed" not in d and not closed:  # 새 제안이 옛 제안을 대신한다 → 옛 승인은 쓰지 않는다
            await self._gh("remove_label", n, "approve")
            changes = {"diagnosis_json": inc.rediag_json, "acted_at": None, "notes": "", "ended": 0}
            if usable:
                await self._gh("remove_label", n, "handed-off")
                changes |= {"state": State.AWAITING_APPROVAL, "action": d["action"]}
            else:
                await self._gh("add_labels", n, ["handed-off"])
                changes |= {"state": State.HANDED_OFF, "action": None}
        await self._gh("remove_label", n, REDIAGNOSE)
        await self._gh("comment", n, issue_text.rediagnosed_comment(d, approvable=usable, closed=closed))
        self.store.update(inc.id, rediag_json=None, **changes)

    def _usable(self, d: dict) -> bool:
        """승인을 받을 수 있는 제안인가: 진단 성공, 근거 모두 확인, 허용 목록 안."""
        return "failed" not in d and not d["missing"] and d["action"] in self.cfg.allowed_actions

    async def _follow_up(self, id: int) -> None:
        """이슈에 덧붙이는 일. 따로 실패하고 따로 다시 한다 — 장애 처리를 막지 않는다."""
        await self._guard(self.store.get(id), self._comment_related)
        await self._guard(self.store.get(id), self._call_owner)

    async def _comment_related(self, inc: Incident) -> None:
        if not inc.issue_number or inc.gone or inc.state is State.DIAGNOSING:
            return
        for r in self.store.related(inc.id, uncommented=True):
            await self._gh("comment", inc.issue_number, issue_text.related_comment(r))
            self.store.mark_commented(r)

    async def _guard(self, inc: Incident, step: Callable[[Incident], Awaitable[None]]) -> None:
        """한 장애의 실패가 다른 장애를 막지 않게. 상태가 그대로라 다음 tick이 다시 한다."""
        try:
            await step(inc)
        except (GitHubError, ZabbixError) as e:
            log.warning("장애 %s (%s): %s", inc.id, inc.state.value, e)
            if getattr(e, "status", None) == 410:  # 이슈가 지워짐. 끝내야 다음 알림이 새 이슈로 나간다(404는 토큰 권한일 수도 있어 다시 시도)
                self.store.update(inc.id, state=State.HANDED_OFF, gone=1)
        except Exception as e:  # noqa: BLE001
            log.error("장애 %s (%s): 예상 밖 오류 %s", inc.id, inc.state.value, type(e).__name__)

    # --- 한 걸음씩 ---
    async def _publish(self, inc: Incident) -> None:
        if inc.issue_number:  # 해결됐다가 30분 안에 다시 발생 — 같은 이슈를 다시 연다
            await self._gh("remove_label", inc.issue_number, "approve")  # 옛 승인으로 조치하지 않게
            await self._gh("reopen", inc.issue_number)
            if not self.store.related(inc.id, uncommented=True):  # 묶인 경보가 다시 온 것이면 그 댓글로 충분하다
                await self._comment_repeat(inc)
            self.store.update(inc.id, state=State.AWAITING_APPROVAL if inc.action else State.HANDED_OFF)
            return
        d = json.loads(inc.diagnosis_json) if inc.diagnosis_json else {"failed": "진단 중에 서비스가 재시작됨"}
        action = None
        if "failed" in d:
            body = issue_text.body_raw(inc, d["failed"])
        else:
            if self._usable(d):
                action = d["action"]
            body = issue_text.body_diagnosed(inc, d, approvable=action is not None)
        labels = ["ops-incident"] if action else ["ops-incident", "handed-off"]
        number = await self._gh("open_issue", issue_text.title(inc), body, labels)
        self.store.update(inc.id, issue_number=number, action=action,
                          state=State.AWAITING_APPROVAL if action else State.HANDED_OFF)

    async def _await_approval(self, inc: Incident) -> None:
        if await self._all_closed(inc):
            return await self._closed_by_itself(inc)
        actor = await self._gh("label_actor", inc.issue_number, "approve")
        if actor is None:
            return
        if actor.lower() != self.cfg.gh_owner.lower():
            return await self._comment_once(inc, "not-owner", "저장소 주인만 승인할 수 있습니다. 조치하지 않았습니다.")
        if inc.action not in self.cfg.allowed_actions:
            return await self._hand_off(inc, f"`{inc.action}`은 이제 허용 목록에 없습니다. 사람이 직접 처리해 주세요.")
        now = self.clock()
        last = self.store.last_action_at(inc.action)
        if last is not None and now - last < COOLDOWN_SECONDS:
            return await self._hand_off(inc, f"쿨다운: `{inc.action}`을 1시간 안에 이미 했습니다. 사람이 직접 봐 주세요.")
        self.store.update(inc.id, state=State.ACTING, acted_at=now)
        try:
            await self._gh("dispatch", WORKFLOW, "main", {"action": inc.action, "issue": str(inc.issue_number)})
        except GitHubError as e:
            if e.status is not None and 400 <= e.status < 500:  # 분명히 거절됨 → 다시 해도 된다
                self.store.update(inc.id, state=State.AWAITING_APPROVAL, acted_at=None)
                log.warning("장애 %s: 조치 요청 거절 %s", inc.id, e)
                return await self._comment_once(
                    inc, "rejected", f"조치 실행 요청이 거절됐습니다({e.status}). 토큰 권한을 확인해 주세요. 계속 다시 시도합니다.")
            log.warning("장애 %s: 조치 요청 결과 모름 %s", inc.id, e)  # 실행됐을 수도 있으니 다시 부르지 않는다
        self.store.record_action(inc.action, now)
        self.store.update(inc.id, state=State.VERIFYING)
        await self._gh("comment", inc.issue_number, f"조치 실행 요청: `{inc.action}` (승인 확인됨). 15분 안에 풀리는지 봅니다.")

    async def _verify(self, inc: Incident) -> None:
        if inc.state is State.ACTING:  # 요청하던 중에 죽었다 살아남
            self.store.record_action(inc.action, inc.acted_at)
            inc = self.store.update(inc.id, state=State.VERIFYING)
        if await self._all_closed(inc) and await self.site_ok():
            await self._gh("close", inc.issue_number)
            await self._gh("comment", inc.issue_number, "해결 확인: Zabbix 문제가 닫혔고 사이트가 200입니다.")
            self.store.update(inc.id, state=State.RESOLVED)
        elif self.clock() - inc.acted_at > VERIFY_SECONDS:
            await self._hand_off(inc, "조치 뒤 15분 안에 풀리지 않았습니다. 사람이 확인해 주세요.")

    async def _call_owner(self, inc: Incident) -> None:
        """주인을 부른다. 성공했을 때만 번호를 올리므로, 응답이 끊겨 다시 보내도 워크플로가 같은 번호를 한 번만 단다."""
        if not inc.issue_number or inc.gone or inc.state not in (State.AWAITING_APPROVAL, State.HANDED_OFF):
            return
        if inc.notify_round == 0:
            return await self._dispatch_notify(inc, "opened")
        wait = self.cfg.remind_first_seconds if inc.notify_round == 1 else self.cfg.remind_every_seconds
        if self.clock() - inc.notified_at < wait:
            return
        # 부르기 직전에 확인한다. 풀렸거나 사람이 닫았으면 부르지 않는다(물을 수 없으면 예외 → 다음 tick)
        if await self._all_closed(inc) or not await self._gh("issue_open", inc.issue_number):
            self.store.update(inc.id, ended=1)
            return
        await self._dispatch_notify(inc, "reminder")

    async def _dispatch_notify(self, inc: Incident, kind: str) -> None:
        seq = inc.notify_seq + 1
        await self._gh("dispatch", NOTIFY_WORKFLOW, "main",
                       {"issue": str(inc.issue_number), "kind": kind, "seq": str(seq)})
        self.store.update(inc.id, notify_seq=seq, notify_round=inc.notify_round + 1, notified_at=self.clock())

    async def _closed_by_itself(self, inc: Incident) -> None:
        await self._gh("close", inc.issue_number)
        await self._gh("comment", inc.issue_number, "Zabbix 문제가 저절로 닫혔습니다. 조치 없이 이슈를 닫습니다.")
        self.store.update(inc.id, state=State.RESOLVED)

    async def _hand_off(self, inc: Incident, why: str) -> None:
        await self._gh("add_labels", inc.issue_number, ["handed-off"])
        await self._gh("comment", inc.issue_number, why)
        self.store.update(inc.id, state=State.HANDED_OFF)

    async def _comment_repeat(self, inc: Incident) -> None:
        await self._gh("comment", inc.issue_number, f"다시 발생 (Zabbix 이벤트 {inc.event_id}). 새로 진단하지 않았습니다.")

    async def _comment_once(self, inc: Incident, note: str, text: str) -> None:
        notes = [n for n in inc.notes.split(",") if n]
        if note not in notes:
            await self._gh("comment", inc.issue_number, text)
            self.store.update(inc.id, notes=",".join([*notes, note]))

    async def _all_closed(self, inc: Incident, known_closed: str | None = None) -> bool:
        """첫 문제와 묶인 문제가 모두 닫혔나. 복구 이벤트가 있어야 닫힌 것 — 안 보이는 이벤트(권한 빠짐 등)는 열린 것으로 본다."""
        ids = {inc.event_id, *(r.event_id for r in self.store.related(inc.id))} - {known_closed}
        if not ids:
            return True
        rows = await asyncio.to_thread(self.zbx.call, "event.get", {
            "output": ["eventid", "r_eventid"], "eventids": sorted(ids)}) or []
        return ids <= {str(r["eventid"]) for r in rows if str(r.get("r_eventid") or "0") != "0"}

    async def _gh(self, method: str, *args):
        return await asyncio.to_thread(getattr(self.gh, method), *args)
