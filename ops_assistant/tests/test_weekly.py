import asyncio
from datetime import datetime

import pytest

from ops_assistant import weekly as w
from ops_assistant.github_api import GitHubError
from ops_assistant.store import IncidentStore
from ops_assistant.tests.fake_zabbix import FakeZabbix
from ops_assistant.tests.test_diagnose import EV


def kst(*a):
    return datetime(*a, tzinfo=w.KST).timestamp()


MON = kst(2026, 12, 21, 9, 1)


def zbx():
    def trends(p):
        assert p["time_till"] - p["time_from"] == 7 * 86400 - 1
        assert p["itemids"] == ["c"]   # 정수 항목(사이트 검사)은 trends로 세지 않는다
        return [{"itemid": "c", "num": "30", "value_avg": "10", "value_max": "20"},
                {"itemid": "c", "num": "90", "value_avg": "2", "value_max": "55.5"}]
    return FakeZabbix({"host.get": [{"hostid": "1"}], "trend.get": trends,
                       "history.get": [{"value": v} for v in ["0"] * 98 + ["1"] * 2],
                       "item.get": [{"itemid": "s", "key_": w.SITE, "value_type": "3"}, {"itemid": "c", "key_": "system.cpu.util", "value_type": "0"}]})


class GH:
    def __init__(self, fail=0):
        self.fail, self.opened, self.closed = fail, [], []

    def open_issue(self, title, body, labels):
        if self.fail:
            self.fail -= 1
            raise GitHubError("x")
        self.opened.append((title, body, labels))
        return 5

    def close(self, n):
        self.closed.append(n)


def setup(tmp_path, now, gh):
    store = IncidentStore(str(tmp_path / "s.sqlite3"))
    inc = store.create(EV, kst(2026, 12, 16, 9, 48))
    store.update(inc.id, issue_number=22)
    store.create(EV, kst(2026, 12, 21, 0, 0))     # 이번 주 것은 안 센다
    store.record_diagnosis(kst(2026, 12, 16, 9, 49))
    store.mark_deploy_sent("abc-1", kst(2026, 12, 16, 10))
    store.mark_deploy_sent("week:1", kst(2026, 12, 16, 10))
    return w.WeeklyReport(store, gh, zbx(), "lighthouse", clock=lambda: now)


def test_week_is_monday_to_sunday_in_korea():
    assert w.last_week(MON) == (kst(2026, 12, 14), kst(2026, 12, 21), kst(2026, 12, 21, 9))
    assert w.last_week(kst(2026, 12, 20, 23, 59))[1] == kst(2026, 12, 14)


def test_report_is_sent_once(tmp_path):
    gh = GH()
    r = setup(tmp_path, MON, gh)
    asyncio.run(r.tick())
    asyncio.run(r.tick())
    (title, body, labels), = gh.opened
    assert title == "[주간 리포트] 12-14 ~ 12-20" and labels == ["ops-report"] and gh.closed == [5]
    assert "100번 중 2번 실패 (정상 98.00%)" in body and "CPU: 평균 4.0%, 최고 55.5%" in body and "메모리: 값 없음" in body
    assert "장애 1건" in body and "#22" in body and "AI 진단 1번" in body and "배포 확인 1번" in body


@pytest.mark.parametrize("now", [kst(2026, 12, 21, 8, 59), kst(2026, 12, 22, 9, 1), kst(2026, 12, 16, 12)])
def test_nothing_outside_the_time(tmp_path, now):
    gh = GH()
    asyncio.run(setup(tmp_path, now, gh).tick())
    assert gh.opened == []


def test_failed_send_is_tried_again(tmp_path):
    gh = GH(fail=1)
    r = setup(tmp_path, MON, gh)
    asyncio.run(r.tick())
    assert gh.opened == []
    asyncio.run(r.tick())
    assert len(gh.opened) == 1
