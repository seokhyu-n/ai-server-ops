import pytest

from ops_assistant.tests.fake_zabbix import FakeZabbix
from ops_assistant.zabbix_tools import get_event, get_history, get_host_status, get_latest, get_problems


def test_no_problems_empty():
    out = get_problems(FakeZabbix({"problem.get": [], "host.get": []}))
    assert out == {"problems": [], "count": 0, "truncated": False}


def test_problem_has_host_and_severity_text():
    fz = FakeZabbix({"problem.get": [{"eventid": "9", "objectid": "100", "name": "High CPU", "severity": "4",
                                      "clock": "1765780000", "acknowledged": "0"}],
                     "trigger.get": [{"triggerid": "100", "hosts": [{"host": "lighthouse"}]}],
                     "host.get": [{"hostid": "1", "host": "lighthouse"}]})
    p = get_problems(fz)["problems"][0]
    assert (p["host"], p["severity"], p["acknowledged"]) == ("lighthouse", "높음", False)
    assert p["since"].startswith("2025-12-15T")


def test_rows_truncated():
    many = [{"eventid": str(i), "objectid": "1", "name": "x", "severity": "2", "clock": "1765780000",
             "acknowledged": "0"} for i in range(300)]
    out = get_problems(FakeZabbix({"problem.get": many, "trigger.get": [], "host.get": []}))
    assert out["count"] == 300 and len(out["problems"]) == 50 and out["truncated"] is True


def test_history_minutes_bounds():
    for bad in (0, 1441, 99999):
        with pytest.raises(ValueError):
            get_history(FakeZabbix({}), "system.cpu.util", minutes=bad)


def test_latest_key_limit():
    with pytest.raises(ValueError):
        get_latest(FakeZabbix({}), [f"k{i}" for i in range(21)])
    with pytest.raises(ValueError):
        get_latest(FakeZabbix({}), [])


def test_latest_reports_missing_keys():
    fz = FakeZabbix({"item.get": [{"key_": "system.cpu.util", "name": "CPU", "lastvalue": "12.5", "units": "%",
                                   "lastclock": "1765780000"}]})
    out = get_latest(fz, ["system.cpu.util", "vm.memory.utilization"])
    assert out["missing"] == ["vm.memory.utilization"] and out["items"][0]["value"] == "12.5"


def test_history_summary():
    fz = FakeZabbix({"item.get": [{"itemid": "7", "key_": "system.cpu.util", "value_type": "0"}],
                     "history.get": [{"clock": "1765780000", "value": "10"}, {"clock": "1765780060", "value": "30"}]})
    out = get_history(fz, "system.cpu.util", minutes=60)
    assert (out["min"], out["max"], out["last"], out["truncated"]) == (10.0, 30.0, 30.0, False)
    hist = [p for m, p in fz.calls if m == "history.get"][0]
    assert hist["history"] == 0 and hist["itemids"] == ["7"]


def test_history_unknown_key():
    with pytest.raises(ValueError, match="없는 항목"):
        get_history(FakeZabbix({"item.get": []}), "nope", minutes=5)


def test_host_status():
    fz = FakeZabbix({"host.get": [{"hostid": "1", "host": "lighthouse", "status": "0",
                                   "interfaces": [{"available": "1"}]}],
                     "problem.get": "2"})
    assert get_host_status(fz)["hosts"] == [{"host": "lighthouse", "enabled": True, "agent_available": "ok",
                                             "open_problems": 2}]


def test_event_missing_is_none():
    assert get_event(FakeZabbix({"event.get": []}), "1") is None


def test_only_get_methods_used():
    fz = FakeZabbix({m: [] for m in ("problem.get", "trigger.get", "host.get", "item.get", "history.get", "event.get")})
    get_problems(fz); get_host_status(fz); get_latest(fz, ["a"]); get_event(fz, "1")
    assert fz.calls and all(m.endswith(".get") for m, _ in fz.calls)


def test_open_problems_exclude_recently_resolved():
    # recent=true면 막 해결된 문제도 섞여 "열린 문제"로 보인다 → 쓰지 않는다
    fz = FakeZabbix({"problem.get": [], "host.get": [{"hostid": "1", "host": "h", "status": "0", "interfaces": []}]})
    get_problems(fz)
    get_host_status(fz)
    assert all("recent" not in p for m, p in fz.calls if m == "problem.get")


def test_item_lookups_include_web_scenario_items():
    # item.get은 webitems=true가 없으면 웹 시나리오 항목(web.test.*)을 빼고 돌려준다
    fz = FakeZabbix({"item.get": [{"itemid": "7", "key_": "web.test.fail[site]", "value_type": "3",
                                   "name": "x", "lastvalue": "0", "units": "", "lastclock": "1765780000"}]})
    get_latest(fz, ["web.test.fail[site]"])
    get_history(fz, "web.test.fail[site]", minutes=5)
    assert all(p.get("webitems") is True for m, p in fz.calls if m == "item.get")


def _cert(value):
    return FakeZabbix({"host.get": [{"hostid": "1"}],
                       "item.get": [{"itemid": "7", "key_": "cert.not_after", "name": "Expires on", "lastvalue": value,
                                     "units": "unixtime", "value_type": "3", "lastclock": "1797300000"}],
                       "history.get": [{"clock": "1797300000", "value": value}]})


def test_latest_unixtime_gets_date_text():
    it = get_latest(_cert("1805074242"), ["cert.not_after"], host="lighthouse")["items"][0]
    assert it["value"] == "1805074242" and it["value_text"].startswith("2027-03-15T01:30:42")


def test_latest_zero_or_empty_unixtime_has_no_text():
    for v in ("0", "", None):
        assert "value_text" not in get_latest(_cert(v), ["cert.not_after"])["items"][0]


def test_history_unixtime_gets_last_text():
    assert get_history(_cert("1805074242"), "cert.not_after")["last_text"].startswith("2027-03-15T01:30:42")
