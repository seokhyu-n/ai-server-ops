import sqlite3

import pytest

from ops_assistant.events import ZabbixEvent
from ops_assistant.store import IncidentStore, State


def ev(event_id="101", trigger_id="55"):
    return ZabbixEvent(event_id, trigger_id, True, "사이트 실패", "lighthouse", 4, 1000.0)


@pytest.fixture
def store():
    return IncidentStore(":memory:")


def test_create_and_get(store):
    inc = store.create(ev(), now=1000.0)
    assert inc.state is State.DIAGNOSING and inc.issue_number is None and inc.repeat_count == 0
    assert store.get(inc.id) == inc
    up = store.update(inc.id, state=State.AWAITING_APPROVAL, issue_number=7, action="restart:wiki-app")
    assert (up.state, up.issue_number, up.action) == (State.AWAITING_APPROVAL, 7, "restart:wiki-app")


def test_update_rejects_unknown_field(store):
    inc = store.create(ev(), now=1000.0)
    with pytest.raises(ValueError):
        store.update(inc.id, nope=1)


def test_find_for_trigger_open_any_age(store):
    inc = store.create(ev(), now=1000.0)
    assert store.find_for_trigger("55", now=1000.0 + 99999).id == inc.id
    assert store.find_for_trigger("56", now=1000.0) is None


def test_find_for_trigger_resolved_within_window(store):
    inc = store.create(ev(), now=1000.0)
    store.update(inc.id, state=State.RESOLVED)
    assert store.find_for_trigger("55", now=1000.0 + 1800).id == inc.id


def test_find_for_trigger_ignores_old_resolved(store):
    inc = store.create(ev(), now=1000.0)
    store.update(inc.id, state=State.RESOLVED)
    assert store.find_for_trigger("55", now=1000.0 + 1801) is None


def test_watched_rows(store):
    ids = [store.create(ev(trigger_id=str(n)), now=1.0).id for n in range(6)]
    store.update(ids[0], state=State.RESOLVED)
    store.update(ids[1], state=State.HANDED_OFF)
    store.update(ids[2], state=State.HANDED_OFF, ended=1)
    store.update(ids[3], state=State.RESOLVED, rediag_json="{}")
    store.update(ids[4], state=State.AWAITING_APPROVAL, gone=1)
    assert [i.id for i in store.watched()] == [ids[1], ids[3], ids[5]]


def test_past_resolved_newest_first_and_limited(store):
    ids = [store.create(ev(event_id=str(n)), now=float(n)).id for n in range(5)]
    for i in ids[:4]:
        store.update(i, state=State.RESOLVED)
    assert [i.id for i in store.past_resolved("55")] == [ids[3], ids[2], ids[1]]


def test_daily_diagnosis_count(store):
    for t in (10.0, 20.0, 30.0):
        store.record_diagnosis(t)
    assert store.diagnoses_since(20.0) == 2


def test_last_action_at(store):
    assert store.last_action_at("restart:wiki-app") is None
    store.record_action("restart:wiki-app", 5.0)
    store.record_action("restart:wiki-app", 9.0)
    assert store.last_action_at("restart:wiki-app") == 9.0 and store.last_action_at("x") is None


def test_survives_reopen(tmp_path):
    path = str(tmp_path / "sub" / "i.sqlite3")
    s = IncidentStore(path)
    inc = s.create(ev(), now=1.0)
    s.close()
    again = IncidentStore(path)
    assert again.get(inc.id).name == "사이트 실패"
    again.close()


# 2026-12-16 전 서버 파일의 모양 그대로
OLD_SCHEMA = """
CREATE TABLE incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, trigger_id TEXT NOT NULL, event_id TEXT NOT NULL, name TEXT NOT NULL,
  host TEXT NOT NULL, severity INTEGER NOT NULL, state TEXT NOT NULL, issue_number INTEGER, action TEXT,
  opened_at REAL NOT NULL, last_event_at REAL NOT NULL, acted_at REAL, repeat_count INTEGER NOT NULL DEFAULT 0,
  diagnosis_json TEXT, notes TEXT NOT NULL DEFAULT '');
CREATE TABLE diagnoses (at REAL NOT NULL);
CREATE TABLE actions (action TEXT NOT NULL, at REAL NOT NULL);
INSERT INTO incidents VALUES (1,'55','101','훈련','lighthouse',3,'handed_off',18,NULL,10.0,20.0,NULL,1,'{"a":1}','x');
INSERT INTO incidents VALUES (2,'56','102','사이트','lighthouse',4,'diagnosing',NULL,NULL,30.0,40.0,NULL,0,NULL,'');
INSERT INTO diagnoses VALUES (10.0);
INSERT INTO actions VALUES ('restart:wiki-app', 11.0);
"""


@pytest.fixture
def old_file(tmp_path):
    path = str(tmp_path / "i.sqlite3")
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.close()
    return path


def test_old_file_opens_with_rows_kept(old_file):
    for _ in range(2):  # 두 번째 시작에서도 그대로
        s = IncidentStore(old_file)
        a, b = s.get(1), s.get(2)
        assert (a.name, a.state, a.issue_number, a.diagnosis_json, a.notes, a.repeat_count) == \
            ("훈련", State.HANDED_OFF, 18, '{"a":1}', "x", 1)
        assert s.diagnoses_since(0) == 1 and s.last_action_at("restart:wiki-app") == 11.0
        assert (a.notify_round, a.notified_at, a.notify_seq, a.ended, a.gone, a.rediag_json) == (1, 20.0, 0, 1, 0, None)
        assert (b.notify_round, b.notified_at, b.ended) == (0, None, 0)  # 이슈가 아직 없으니 열리면 부른다
        assert s.related(1) == []
        s.close()


def test_migration_does_not_reset_later_values(old_file):
    s = IncidentStore(old_file)
    s.update(1, notify_round=0, notified_at=None)
    s.close()
    s = IncidentStore(old_file)
    assert s.get(1).notify_round == 0
    s.close()


def test_old_code_can_still_use_the_migrated_file(old_file):
    IncidentStore(old_file).close()
    db = sqlite3.connect(old_file)
    db.execute("INSERT INTO incidents (trigger_id, event_id, name, host, severity, state, opened_at, last_event_at)"
               " VALUES ('1','2','n','h',3,'diagnosing',1,1)")
    db.commit()
    db.close()
