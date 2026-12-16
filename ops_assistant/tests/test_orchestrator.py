import asyncio

import httpx
import pytest

from ops_assistant.diagnose import Diagnosis, DiagnosisFailed
from ops_assistant.events import ZabbixEvent
from ops_assistant.github_api import GitHubError
from ops_assistant.orchestrator import Orchestrator, check_site
from ops_assistant.settings import OpsConfig
from ops_assistant.store import IncidentStore, State
from ops_assistant.tests.fake_zabbix import FakeZabbix

ACTION = "restart:wiki-app"
CFG = OpsConfig(gh_repo="me/repo", gh_owner="Me", gh_token="GHSECRET", hook_token="HOOKSECRET",
                site_host="demo.example", site_text="고정 글자")


def ev(event_id="101", trigger="55", problem=True, name="사이트 실패"):
    return ZabbixEvent(event_id, trigger, problem, name, "lighthouse", 4, 1797300000.0)


def diag(action=ACTION, evidence="101"):
    return Diagnosis("사이트가 응답하지 않음", "2026-12-15T06:00:00+00:00",
                     [{"cause": "wiki-app이 멈춤", "evidence": [{"zabbix_event_id": evidence}]}], action, "medium", 3)


class FakeGH:
    def __init__(self):
        self.calls, self.actor, self.rediag, self.closed, self.fail, self.n = [], {}, {}, set(), {}, 0

    def _do(self, name, *args):
        err = self.fail.get((name, args[0] if args else None)) or self.fail.get(name)
        if err:
            raise err
        self.calls.append((name, *args))

    def open_issue(self, title, body, labels):
        self._do("open_issue", title, body, labels)
        self.n += 1
        return self.n

    def comment(self, n, body): self._do("comment", n, body)
    def close(self, n): self._do("close", n)
    def reopen(self, n): self._do("reopen", n)
    def add_labels(self, n, labels): self._do("add_labels", n, labels)

    def remove_label(self, n, label):
        self._do("remove_label", n, label)
        {"approve": self.actor, "rediagnose": self.rediag}.get(label, {}).pop(n, None)

    def _read(self, name, n=None):  # 읽기는 calls에 남기지 않는다
        err = self.fail.get((name, n)) or self.fail.get(name)
        if err:
            raise err

    def label_actor(self, n, label):
        self._read("label_actor", n)
        return {"approve": self.actor, "rediagnose": self.rediag}[label].get(n)

    def labeled_issues(self, label):
        self._read("labeled_issues")
        return [n for n in self.rediag if n not in self.closed]

    def issue_open(self, n):
        self._read("issue_open", n)
        return n not in self.closed

    def dispatch(self, wf, ref, inputs):  # 조치는 dispatch, 주인 부르기는 notify로 나눠 적는다
        self._do("notify" if wf == "ops-notify.yml" else "dispatch", wf, ref, inputs)

    def of(self, name):
        return [c[1:] for c in self.calls if c[0] == name]


class World:
    def __init__(self, cfg=CFG, result=None):
        self.now, self.gh, self.store = 10000.0, FakeGH(), IncidentStore(":memory:")
        self.known, self.closed, self.site, self.diagnosed = {"101", "102", "103", "201"}, set(), True, []
        self.result = result or diag()
        self.gate = None
        self.zbx = FakeZabbix({"event.get": lambda p: [
            {"eventid": e, "r_eventid": "900" if e in self.closed else "0"} for e in p["eventids"] if e in self.known]})

        async def diagnoser(event, past, related=()):
            self.related = list(related)
            self.diagnosed.append((event, past))
            if self.gate:
                await self.gate.wait()
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

        async def site_ok():
            return self.site

        self.o = Orchestrator(cfg, self.store, self.gh, self.zbx, diagnoser, site_ok, clock=lambda: self.now)

    def event(self, *a, **k):
        return asyncio.run(self.o.handle_event(ev(*a, **k)))

    def tick(self):
        async def go():
            await self.o.tick()
            await asyncio.wait_for(self.o.wait_background(), 5)
        asyncio.run(go())

    def state(self, id=1):
        return self.store.get(id).state

    def comments(self):
        return [c[1] for c in self.gh.of("comment")]

    def approved(self):
        self.event()
        self.gh.actor[1] = "me"
        self.tick()


def test_problem_opens_issue_after_diagnosis_and_waits():
    w = World()
    w.event()
    (title, body, labels), = w.gh.of("open_issue")
    assert title == "[장애] 사이트 실패 (lighthouse)" and labels == ["ops-incident"]
    assert w.state() is State.AWAITING_APPROVAL and w.store.get(1).issue_number == 1
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL and not w.gh.of("dispatch")


def test_issue_body_has_sections_and_no_secrets():
    w = World()
    w.event()
    body = w.gh.of("open_issue")[0][1]
    for want in ("무엇이", "언제부터", "왜", "제안 조치", "approve", ACTION, "101", "<!-- ops-incident:1 -->"):
        assert want in body
    assert "GHSECRET" not in body and "HOOKSECRET" not in body


def test_issue_text_does_not_mention_people():
    w = World(result=Diagnosis("@someone 확인", "x", diag().causes, ACTION, "low", 1))
    w.event(name="@octocat 실패\n둘째 줄")
    title, body, _ = w.gh.of("open_issue")[0]
    assert "@someone" not in body and "@octocat" not in title + body and "\n" not in title


def test_repeat_within_30min_comments_not_new_issue():
    w = World()
    w.event()
    w.now += 600
    w.event("102")
    assert len(w.gh.of("open_issue")) == 1 and len(w.diagnosed) == 1
    assert "다시 발생" in w.comments()[0] and "102" in w.comments()[0]
    inc = w.store.get(1)
    assert (inc.repeat_count, inc.last_event_at, inc.event_id) == (1, w.now, "102")


def test_same_event_delivered_twice_is_ignored():
    w = World()
    w.event()
    w.event()
    assert len(w.diagnosed) == 1 and not w.comments() and w.store.get(1).repeat_count == 0


def test_recurrence_after_resolve_reopens_without_rediagnosis():
    w = World()
    w.event()
    w.gh.actor[1] = "me"  # 저절로 닫히기 직전에 단 승인
    w.event(problem=False)
    assert w.state() is State.RESOLVED
    w.now += 60
    w.event("102")
    assert w.state() is State.AWAITING_APPROVAL and len(w.diagnosed) == 1 and len(w.gh.of("open_issue")) == 1
    assert w.gh.of("reopen") == [(1,)] and w.gh.of("remove_label") == [(1, "approve")]
    w.tick()
    assert not w.gh.of("dispatch")  # 옛 승인으로는 조치하지 않는다


def test_recurrence_reopen_failure_is_retried():
    w = World()
    w.event()
    w.event(problem=False)
    w.gh.fail["reopen"] = GitHubError("x")
    w.event("102")
    assert w.state() is State.DIAGNOSING
    w.gh.fail.clear()
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL and len(w.gh.of("reopen")) == 1


def test_recurrence_of_handed_off_stays_handed_off():
    w = World(result=diag(evidence="999"))
    w.event()
    w.event("102")
    assert w.state() is State.HANDED_OFF and "다시 발생" in w.comments()[-1] and not w.gh.of("reopen")


def test_new_issue_after_window():
    w = World()
    w.event()
    w.event(problem=False)
    w.now += 1801
    w.event("102")
    assert len(w.gh.of("open_issue")) == 2 and [p.id for p in w.diagnosed[1][1]] == [1]


def test_repeat_during_diagnosis_does_not_rediagnose():
    w = World()

    async def go():
        w.gate = asyncio.Event()
        first = asyncio.create_task(w.o.handle_event(ev()))
        await asyncio.sleep(0.05)
        await w.o.handle_event(ev("102"))
        await w.o.tick()  # 진단 중인 행은 건드리지 않는다
        assert not w.gh.calls
        w.gate.set()
        await first

    asyncio.run(go())
    assert len(w.diagnosed) == 1 and len(w.gh.of("open_issue")) == 1
    assert "1번" in w.gh.of("open_issue")[0][1]


def test_recovery_during_diagnosis_closes_on_next_tick():
    w = World()

    async def go():
        w.gate = asyncio.Event()
        first = asyncio.create_task(w.o.handle_event(ev()))
        await asyncio.sleep(0.05)
        await w.o.handle_event(ev(problem=False))
        w.closed.add("101")
        w.gate.set()
        await first
        await w.o.tick()

    asyncio.run(go())
    assert w.state() is State.RESOLVED and w.gh.of("close") == [(1,)]


def test_daily_limit_opens_raw_issue():
    w = World(cfg=OpsConfig(**{**CFG.__dict__, "diag_daily_limit": 1}))
    w.event()
    w.now += 301
    w.event("201", trigger="66")
    assert len(w.diagnosed) == 1 and w.state(2) is State.HANDED_OFF
    _, body, labels = w.gh.of("open_issue")[1]
    assert "하루 진단 한도" in body and labels == ["ops-incident", "handed-off"]
    w.now += 86401
    w.event("103", trigger="77")
    assert len(w.diagnosed) == 2


@pytest.mark.parametrize("err,want", [(DiagnosisFailed("LLM 연결 실패"), "LLM 연결 실패"),
                                      (RuntimeError("GHSECRET"), "RuntimeError"), (SystemExit("키 없음"), "SystemExit")])
def test_diagnosis_failed_opens_raw_issue_handed_off(err, want):
    w = World(result=err)
    w.event()
    _, body, labels = w.gh.of("open_issue")[0]
    assert want in body and "사이트 실패" in body and "GHSECRET" not in body and "handed-off" in labels
    assert w.state() is State.HANDED_OFF


def test_invented_evidence_hands_off():
    w = World(result=diag(evidence="999"))
    w.event()
    _, body, labels = w.gh.of("open_issue")[0]
    assert "근거 확인 실패" in body and "999" in body and "`approve` 라벨" not in body and "handed-off" in labels
    w.gh.actor[1] = "me"
    w.tick()
    assert w.state() is State.HANDED_OFF and not w.gh.of("dispatch")


@pytest.mark.parametrize("action", ["none", "restart:wiki-caddy-1", "dispatch:dev-agent"])
def test_action_outside_allowlist_is_suggestion_only(action):
    w = World(result=diag(action=action))
    w.event()
    _, body, labels = w.gh.of("open_issue")[0]
    assert "제안만" in body and "`approve` 라벨" not in body and "handed-off" in labels
    assert w.state() is State.HANDED_OFF


def test_owner_approval_dispatches_once():
    w = World()
    w.approved()
    w.tick()
    assert w.gh.of("dispatch") == [("ops-action.yml", "main", {"action": ACTION, "issue": "1"})]
    assert w.state() is State.VERIFYING and w.store.last_action_at(ACTION) == w.now


def test_non_owner_label_ignored_once():
    w = World()
    w.event()
    w.gh.actor[1] = "stranger"
    w.tick()
    w.tick()
    assert [c for c in w.comments() if "주인만" in c] and len(w.comments()) == 1
    assert w.state() is State.AWAITING_APPROVAL and not w.gh.of("dispatch")
    w.gh.actor[1] = "Me"
    w.tick()
    assert len(w.gh.of("dispatch")) == 1


def test_cooldown_hands_off():
    w = World()
    w.store.record_action(ACTION, w.now - 3599)
    w.approved()
    assert w.state() is State.HANDED_OFF and not w.gh.of("dispatch") and "쿨다운" in w.comments()[-1]
    assert w.gh.of("add_labels") == [(1, ["handed-off"])]


def test_dispatch_rejected_is_reported_once_and_retried():
    w = World()
    w.gh.fail["dispatch"] = GitHubError("GitHub API 오류: 403", status=403)
    w.approved()
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL and len([c for c in w.comments() if "403" in c]) == 1
    assert w.store.last_action_at(ACTION) is None
    w.gh.fail.clear()
    w.tick()
    assert w.state() is State.VERIFYING


def test_dispatch_unknown_outcome_is_not_repeated():
    w = World()
    w.gh.fail["dispatch"] = GitHubError("연결 실패")
    w.approved()
    assert w.state() is State.VERIFYING
    w.gh.fail.clear()
    w.tick()
    assert not w.gh.of("dispatch")


def test_crash_while_acting_is_verified_not_repeated():
    w = World()
    w.event()
    w.store.update(1, state=State.ACTING, acted_at=w.now)
    w.gh.actor[1] = "me"
    w.tick()
    assert w.state() is State.VERIFYING and not w.gh.of("dispatch")


def test_verifying_resolves_when_closed_and_site_ok():
    w = World()
    w.approved()
    w.closed.add("101")
    w.site = False
    w.tick()
    assert w.state() is State.VERIFYING
    w.site = True
    w.tick()
    assert w.state() is State.RESOLVED and w.gh.of("close") == [(1,)] and "해결 확인" in w.comments()[-1]


def test_verifying_times_out_after_15min():
    w = World()
    w.approved()
    w.now += 900
    w.tick()
    assert w.state() is State.VERIFYING
    w.now += 1
    w.tick()
    assert w.state() is State.HANDED_OFF and "15분" in w.comments()[-1] and not w.gh.of("close")


def test_recovery_before_approval_resolves():
    w = World()
    w.event()
    w.event(problem=False)
    assert w.state() is State.RESOLVED and "저절로" in w.comments()[-1] and w.gh.of("close") == [(1,)]


def test_old_or_unknown_recovery_is_ignored():
    w = World()
    assert w.event("77", problem=False) is None
    w.event()
    w.event("102")
    w.event("101", problem=False)
    assert w.state() is State.AWAITING_APPROVAL and not w.gh.of("close")


def test_tick_resolves_when_recovery_webhook_missed():
    w = World()
    w.event()
    w.closed.add("101")
    w.tick()
    assert w.state() is State.RESOLVED and w.gh.of("close") == [(1,)]


def test_event_not_visible_is_not_treated_as_closed():
    w = World()
    w.event()
    w.known.clear()
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL


def test_issue_open_failure_is_retried_with_same_diagnosis():
    w = World()
    w.gh.fail["open_issue"] = GitHubError("x")
    w.event()
    assert w.state() is State.DIAGNOSING
    w.gh.fail.clear()
    w.tick()
    assert "wiki-app이 멈춤" in w.gh.of("open_issue")[0][1] and len(w.diagnosed) == 1
    assert w.state() is State.AWAITING_APPROVAL


def test_restart_during_diagnosis_still_opens_issue():
    w = World()
    w.store.create(ev(), now=w.now)  # 앞 프로세스가 남긴 행
    w.tick()
    assert "재시작" in w.gh.of("open_issue")[0][1] and w.state() is State.HANDED_OFF


def test_github_error_does_not_crash_tick(caplog):
    w = World()
    w.event()
    w.now += 301
    w.event("201", trigger="66")
    w.gh.actor[2] = "me"
    w.gh.fail[("label_actor", 1)] = GitHubError("GitHub API 오류: 401")
    w.tick()
    assert w.state(1) is State.AWAITING_APPROVAL and w.state(2) is State.VERIFYING
    assert "401" in caplog.text and "GHSECRET" not in caplog.text


def _site(status, text):
    async def go():
        seen = []

        def h(r):
            seen.append(str(r.url))
            if status is None:
                raise httpx.ConnectError("x")
            return httpx.Response(status, text=text)

        async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
            return await check_site("demo.example", "고정 글자", c), seen
    return asyncio.run(go())


def test_check_site_requires_text():
    assert _site(200, "<title>고정 글자</title>") == (True, ["https://demo.example/"])
    for status, text in ((200, "다른 글"), (503, "고정 글자"), (None, "")):
        assert _site(status, text)[0] is False


def test_deleted_issue_does_not_swallow_later_alerts():
    w = World()
    w.event()
    w.gh.fail[("label_actor", 1)] = GitHubError("GitHub API 오류: 410", status=410)
    w.tick()
    assert w.state() is State.HANDED_OFF
    w.now += 1801
    w.event("102")
    assert len(w.gh.of("open_issue")) == 2


def test_not_found_is_retried_because_it_can_mean_token_permission():
    w = World()
    w.event()
    w.gh.fail[("label_actor", 1)] = GitHubError("GitHub API 오류: 404", status=404)
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL


# --- 주인 부르기 ---
def calls_to_owner(w):
    return [(i["issue"], i["kind"], i["seq"]) for _, _, i in w.gh.of("notify")]


def test_owner_is_called_once_when_issue_opens():
    w = World()
    w.event()
    w.tick()
    assert w.gh.of("notify") == [("ops-notify.yml", "main", {"issue": "1", "kind": "opened", "seq": "1"})]


def test_owner_is_called_for_handed_off_issue():
    w = World(result=DiagnosisFailed("LLM 연결 실패"))
    w.event()
    assert w.state() is State.HANDED_OFF and calls_to_owner(w) == [("1", "opened", "1")]


def test_failed_call_is_retried_with_same_number_and_blocks_nothing():
    w = World()
    w.gh.fail["notify"] = GitHubError("연결 실패")
    w.event()
    w.gh.actor[1] = "me"
    w.tick()
    assert w.state() is State.VERIFYING and len(w.gh.of("dispatch")) == 1  # 알림이 안 돼도 조치는 된다
    w2 = World(result=diag(action="none"))
    w2.gh.fail["notify"] = GitHubError("GitHub API 오류: 404", status=404)
    w2.event()
    w2.tick()
    assert w2.store.get(1).notify_seq == 0
    w2.gh.fail.clear()
    w2.tick()
    w2.tick()
    assert calls_to_owner(w2) == [("1", "opened", "1")]


def test_owner_is_called_again_when_issue_reopens():
    w = World()
    w.event()
    w.event(problem=False)
    w.now += 60
    w.event("102")
    assert calls_to_owner(w) == [("1", "opened", "1"), ("1", "opened", "2")]


def test_issues_from_before_the_upgrade_do_not_call_again():
    w = World(result=diag(action="none"))
    w.gh.fail["notify"] = GitHubError("x")
    w.event()
    w.store.update(1, notify_round=1, notified_at=w.now)  # 마이그레이션이 옛 이슈에 넣는 값
    w.gh.fail.clear()
    w.tick()
    assert calls_to_owner(w) == []


# --- 관련 경보 묶기 ---
def other(w, event_id="201", trigger="66", **k):
    return w.event(event_id, trigger=trigger, name="컨테이너 멈춤", **k)


def test_other_alert_on_same_host_joins_first_issue():
    w = World()
    w.event()
    w.now += 300
    other(w)
    assert len(w.gh.of("open_issue")) == 1 and len(w.diagnosed) == 1 and len(calls_to_owner(w)) == 1
    n, text = w.gh.of("comment")[0]
    assert n == 1 and "컨테이너 멈춤" in text and "201" in text
    w.tick()
    assert len(w.comments()) == 1


def test_other_alert_later_or_on_other_host_is_a_new_issue():
    w = World()
    w.event()
    asyncio.run(w.o.handle_event(ZabbixEvent("202", "77", True, "x", "other-host", 4, 1.0)))
    w.now += 301
    other(w)
    assert len(w.gh.of("open_issue")) == 3


def test_group_window_is_measured_from_first_alert():
    w = World()
    w.event()
    for n in range(3):
        w.now += 150
        other(w, str(301 + n), str(70 + n))
    assert len(w.gh.of("open_issue")) == 2  # 450초째 경보는 새 이슈


def test_alert_during_first_diagnosis_is_not_lost():
    w = World()

    async def go():
        w.gate = asyncio.Event()
        first = asyncio.create_task(w.o.handle_event(ev()))
        await asyncio.sleep(0.05)
        await asyncio.wait_for(
            w.o.handle_event(ZabbixEvent("201", "66", True, "컨테이너 멈춤", "lighthouse", 4, 1.0)), 5)
        assert not w.gh.calls
        w.gate.set()
        await first

    asyncio.run(go())
    assert len(w.diagnosed) == 1 and len(w.gh.of("open_issue")) == 1
    assert "컨테이너 멈춤" in w.comments()[0]


def test_joined_alert_comment_is_retried():
    w = World()
    w.event()
    w.gh.fail["comment"] = GitHubError("x")
    other(w)
    w.gh.fail.clear()
    w.tick()
    w.tick()
    assert len(w.comments()) == 1 and "컨테이너 멈춤" in w.comments()[0]


def test_issue_stays_open_until_all_alerts_close():
    w = World()
    w.event()
    other(w)
    w.closed.add("101")
    w.event(problem=False)
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL and not w.gh.of("close")
    w.closed.add("201")
    other(w, problem=False)
    assert w.state() is State.RESOLVED and w.gh.of("close") == [(1,)]


def test_joined_alert_closing_first_does_not_close_issue():
    w = World()
    w.event()
    other(w)
    w.closed.add("201")
    other(w, problem=False)
    assert w.state() is State.AWAITING_APPROVAL


def test_verify_waits_for_joined_alert():
    w = World()
    w.approved()
    other(w)
    w.closed.add("101")
    w.tick()
    assert w.state() is State.VERIFYING
    w.closed.add("201")
    w.tick()
    assert w.state() is State.RESOLVED


def test_joined_alert_again_is_a_repeat_of_same_issue():
    w = World()
    w.event()
    other(w)
    w.now += 600
    other(w, "202")
    other(w, "202")  # 같은 웹훅이 다시 옴
    assert len(w.gh.of("open_issue")) == 1 and len(w.diagnosed) == 1
    assert len(w.comments()) == 2 and "202" in w.comments()[1]
    w.known.add("202")
    w.closed |= {"101", "201"}
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL  # 새 이벤트 202가 열려 있다


def test_joined_alert_again_after_resolve_reopens():
    w = World()
    w.event()
    other(w)
    w.closed |= {"101", "201"}
    w.tick()
    assert w.state() is State.RESOLVED
    w.now += 60
    other(w, "202")
    assert w.gh.of("reopen") == [(1,)] and "202" in w.comments()[-1] and w.state() is State.AWAITING_APPROVAL


def test_new_alert_after_resolve_is_not_hidden_in_closed_issue():
    w = World()
    w.event()
    w.event(problem=False)
    other(w)
    assert len(w.gh.of("open_issue")) == 2


def test_new_alert_is_not_hidden_in_issue_closed_by_person():
    w = World(result=diag(action="none"))
    w.event()
    w.gh.closed.add(1)
    other(w)
    assert len(w.gh.of("open_issue")) == 2


def test_joining_still_works_when_github_is_down():
    w = World()
    w.event()
    w.gh.fail["issue_open"] = w.gh.fail["comment"] = GitHubError("x")
    other(w)
    w.gh.fail.clear()
    w.tick()
    assert len(w.gh.of("open_issue")) == 1 and "컨테이너 멈춤" in w.comments()[0]


@pytest.mark.parametrize("again", [lambda w: w.event("102"), lambda w: other(w)], ids=["same", "other"])
def test_alert_for_deleted_issue_opens_new_one_at_once(again):
    w = World()
    w.event()
    for call in ("comment", "issue_open"):
        w.gh.fail[(call, 1)] = GitHubError("GitHub API 오류: 410", status=410)
    again(w)
    assert len(w.gh.of("open_issue")) == 2 and w.state(2) is State.AWAITING_APPROVAL


def test_group_and_dedupe_times_come_from_config():
    w = World(cfg=OpsConfig(**{**CFG.__dict__, "group_seconds": 60, "dedupe_seconds": 120}))
    w.event()
    w.now += 61
    other(w)
    assert len(w.gh.of("open_issue")) == 2
    w.event(problem=False)
    w.now += 121
    w.event("102")
    assert len(w.gh.of("open_issue")) == 3


# --- 다시 진단 ---
def handed_off(**k):
    """조치 없이 넘긴 이슈 하나. 그 뒤의 진단은 허용 조치를 낸다."""
    w = World(result=diag(action="none"), **k)
    w.event()
    assert w.state() is State.HANDED_OFF
    w.result = diag()
    return w


def test_rediagnose_moves_handed_off_issue_to_approval():
    w = handed_off()
    w.gh.rediag[1] = "me"
    w.tick()
    assert len(w.diagnosed) == 2 and w.state() is State.AWAITING_APPROVAL and w.store.get(1).action == ACTION
    assert "다시 진단" in w.comments()[-1] and "wiki-app이 멈춤" in w.comments()[-1] and "`approve` 라벨" in w.comments()[-1]
    assert (1, "rediagnose") in w.gh.of("remove_label") and (1, "handed-off") in w.gh.of("remove_label")
    w.tick()
    assert len(w.diagnosed) == 2 and not w.gh.of("dispatch")
    w.gh.actor[1] = "me"
    w.tick()
    assert len(w.gh.of("dispatch")) == 1


def test_old_approval_is_not_used_after_rediagnosis():
    w = handed_off()
    w.gh.actor[1] = w.gh.rediag[1] = "me"
    w.tick()
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL and not w.gh.of("dispatch") and (1, "approve") in w.gh.of("remove_label")


def test_approval_waits_while_rediagnosing():
    w = World()
    w.event()

    async def go():
        w.gate = asyncio.Event()
        w.gh.rediag[1] = "me"
        await w.o.tick()
        await asyncio.sleep(0.05)
        w.gh.actor[1] = "me"
        await w.o.tick()  # 진단이 도는 동안: 막히지 않고, 조치도 두 번째 진단도 없다
        assert not w.gh.of("dispatch") and len(w.diagnosed) == 2
        w.gate.set()
        await w.o.wait_background()
        await w.o.tick()

    asyncio.run(asyncio.wait_for(go(), 10))
    assert w.state() is State.AWAITING_APPROVAL and not w.gh.of("dispatch")


def test_rediagnose_by_other_person_is_refused_once():
    w = handed_off()
    w.gh.rediag[1] = "stranger"
    w.tick()
    w.tick()
    assert len(w.diagnosed) == 1 and [c for c in w.comments() if "주인만" in c] == w.comments() and len(w.comments()) == 1
    assert w.gh.of("remove_label") == [(1, "rediagnose")]


def test_rediagnose_counts_toward_daily_limit():
    w = handed_off(cfg=OpsConfig(**{**CFG.__dict__, "diag_daily_limit": 2}))
    w.gh.rediag[1] = "me"
    w.tick()
    w.gh.rediag[1] = "me"
    w.tick()
    assert len(w.diagnosed) == 2 and "하루 진단 한도" in w.comments()[-1] and 1 not in w.gh.rediag


@pytest.mark.parametrize("state", [State.ACTING, State.VERIFYING])
def test_rediagnose_waits_during_action(state):
    w = World()
    w.approved()
    w.store.update(1, state=state)
    w.gh.rediag[1] = "me"
    w.tick()
    w.tick()
    assert len(w.diagnosed) == 1 and 1 in w.gh.rediag
    assert len([c for c in w.comments() if "끝난 뒤" in c]) == 1
    w.now += 901
    w.tick()  # 시간 초과로 넘긴 뒤에 진단한다
    assert len(w.diagnosed) == 2


@pytest.mark.parametrize("new", [diag(action="none"), diag(evidence="999")], ids=["no-action", "bad-evidence"])
def test_rediagnose_without_usable_action_hands_off(new):
    w = World()
    w.event()
    w.gh.actor[1] = "stranger"
    w.gh.rediag[1] = "me"
    w.result = new
    asyncio.run(_only_rediagnose(w))
    inc = w.store.get(1)
    assert inc.state is State.HANDED_OFF and inc.action is None
    assert (1, "approve") in w.gh.of("remove_label") and (1, ["handed-off"]) in w.gh.of("add_labels")


async def _only_rediagnose(w):
    await w.o._check_rediagnose()
    await w.o.wait_background()


def test_failed_rediagnosis_keeps_current_proposal():
    w = World()
    w.event()
    w.result = DiagnosisFailed("시간 초과")
    w.gh.rediag[1] = "me"
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL and w.store.get(1).action == ACTION
    assert "시간 초과" in w.comments()[-1] and 1 not in w.gh.rediag


def test_rediagnosis_comment_failure_does_not_pay_again():
    w = handed_off()
    w.gh.rediag[1] = "me"
    w.gh.fail["comment"] = GitHubError("x")
    w.tick()
    w.tick()
    assert len(w.diagnosed) == 2 and w.state() is State.HANDED_OFF
    w.gh.fail.clear()
    w.tick()
    w.tick()
    assert len(w.diagnosed) == 2 and len(w.comments()) == 1 and w.state() is State.AWAITING_APPROVAL


def test_closed_problem_is_explained_but_not_offered_for_approval():
    w = handed_off()
    w.closed.add("101")
    w.gh.rediag[1] = "me"
    w.tick()
    assert w.state() is State.HANDED_OFF and "이미 닫" in w.comments()[-1] and "`approve` 라벨" not in w.comments()[-1]


def test_rediagnose_works_long_after_issue_was_dropped_from_tick():
    w = handed_off()
    w.store.update(1, ended=1)
    w.gh.rediag[1] = "me"
    w.tick()
    assert w.state() is State.AWAITING_APPROVAL


def test_rediagnose_tells_model_about_joined_alerts():
    w = handed_off()
    other(w)
    w.gh.rediag[1] = "me"
    w.tick()
    assert [r.name for r in w.related] == ["컨테이너 멈춤"]


def test_unknown_issue_with_label_is_ignored_and_list_failure_is_survived(caplog):
    w = handed_off()
    w.gh.rediag[99] = "me"
    w.tick()
    w.gh.fail["labeled_issues"] = GitHubError("GitHub API 오류: 500", status=500)
    w.tick()
    assert len(w.diagnosed) == 1 and "500" in caplog.text


def test_issue_tells_how_to_rediagnose():
    for w in (World(), World(result=DiagnosisFailed("x"))):
        w.event()
        assert "`rediagnose`" in w.gh.of("open_issue")[0][1]


# --- 다시 부르기 ---
def kinds(w):
    return [k for _, k, _ in calls_to_owner(w)]


@pytest.mark.parametrize("action", [ACTION, "none"], ids=["awaiting", "handed-off"])
def test_reminds_after_one_hour_then_every_four(action):
    w = World(result=diag(action=action))
    w.event()
    start = w.now
    for hours, count in ((0.99, 0), (1, 1), (4.9, 1), (5, 2), (8.9, 2), (9, 3)):
        w.now = start + hours * 3600
        w.tick()
        w.tick()
        assert kinds(w).count("reminder") == count, hours
    assert [s for _, _, s in calls_to_owner(w)] == ["1", "2", "3", "4"]


def test_no_reminder_when_problem_closed():
    w = World(result=diag(action="none"))
    w.event()
    w.closed.add("101")
    w.now += 3600
    w.tick()
    assert kinds(w) == ["opened"] and w.store.get(1).ended == 1 and w.store.watched() == []


def test_reminds_while_any_joined_alert_is_open():
    w = World(result=diag(action="none"))
    w.event()
    other(w)
    w.closed.add("101")
    w.now += 3600
    w.tick()
    assert kinds(w) == ["opened", "reminder"]


@pytest.mark.parametrize("action", [ACTION, "none"], ids=["awaiting", "handed-off"])
def test_no_reminder_when_person_closed_issue(action):
    w = World(result=diag(action=action))
    w.event()
    w.gh.closed.add(1)
    w.now += 3600
    w.tick()
    assert kinds(w) == ["opened"]


def test_no_reminder_during_action():
    w = World(cfg=OpsConfig(**{**CFG.__dict__, "remind_first_seconds": 60}))
    w.approved()
    w.now += 600
    w.tick()
    assert w.state() is State.VERIFYING and kinds(w) == ["opened"]


def test_no_reminder_when_zabbix_cannot_be_asked():
    from ops_assistant.zabbix_api import ZabbixError

    def down(p):
        raise ZabbixError("HTTP 500")

    w = World(result=diag(action="none"))
    w.event()
    ok, w.zbx.data["event.get"] = w.zbx.data["event.get"], down
    w.now += 3600
    w.tick()
    assert kinds(w) == ["opened"]
    w.zbx.data["event.get"] = ok
    w.tick()
    assert kinds(w) == ["opened", "reminder"]


def test_failed_reminder_is_retried_with_same_number():
    w = World(result=diag(action="none"))
    w.event()
    w.gh.fail["notify"] = GitHubError("연결 실패")
    w.now += 3600
    w.tick()
    w.gh.fail.clear()
    w.tick()
    assert calls_to_owner(w)[1:] == [("1", "reminder", "2")]


def test_new_alert_turns_reminders_back_on():
    w = World(result=diag(action="none"))
    w.event()
    w.now += 1700
    w.store.update(1, ended=1)
    w.event("102")
    w.now += 3600
    w.tick()
    assert kinds(w) == ["opened", "reminder"]


def test_upgrade_does_not_mention_old_handed_off_issues(tmp_path):
    import sqlite3

    from ops_assistant.tests.test_store import OLD_SCHEMA
    db = sqlite3.connect(tmp_path / "i.sqlite3")
    db.executescript(OLD_SCHEMA + "DELETE FROM incidents WHERE id = 2;")
    db.close()
    w = World()
    w.o.store = w.store = IncidentStore(str(tmp_path / "i.sqlite3"))
    for _ in range(3):
        w.now += 4 * 3600
        w.tick()
    assert calls_to_owner(w) == []
    w.store.close()


@pytest.mark.parametrize("action", [ACTION, "none"], ids=["awaiting", "handed-off"])
@pytest.mark.parametrize("again", [lambda w: w.event("102"), lambda w: other(w, "202")], ids=["same", "joined"])
def test_alert_after_person_closed_issue_reopens_and_calls(action, again):
    w = World(result=diag(action=action))
    w.event()
    other(w)
    before = w.state()
    w.gh.closed.add(1)
    w.gh.actor[1] = "me"  # 닫기 전에 달려 있던 승인
    w.now += 600
    again(w)
    assert w.gh.of("reopen") == [(1,)] and w.state() is before and len(w.diagnosed) == 1
    assert kinds(w) == ["opened", "opened"] and (1, "approve") in w.gh.of("remove_label")
