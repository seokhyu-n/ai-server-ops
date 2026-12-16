import pytest

from ops_assistant.events import parse_event
from ops_assistant.settings import load_ops_config

RAW = {"event_id": "101", "trigger_id": "55", "value": "1", "name": "사이트 실패", "host": "lighthouse",
       "severity": "4", "clock": "1797300000"}
ENV = {"GH_TOKEN": "ghsecret", "GH_REPO": "me/repo", "GH_OWNER": "me", "OPS_HOOK_TOKEN": "hooksecret",
       "SITE_HOST": "demo.w.example", "SITE_TEXT": "고정 글자"}


def test_parse_problem_event():
    ev = parse_event(RAW)
    assert (ev.event_id, ev.trigger_id, ev.problem, ev.severity, ev.clock) == ("101", "55", True, 4, 1797300000.0)
    assert (ev.name, ev.host) == ("사이트 실패", "lighthouse")


def test_parse_recovery_event():
    assert parse_event({**RAW, "value": "0"}).problem is False


@pytest.mark.parametrize("key", [k for k in RAW if k != "clock"])
def test_parse_rejects_missing_key(key):
    with pytest.raises(ValueError, match=key):
        parse_event({k: v for k, v in RAW.items() if k != key})


@pytest.mark.parametrize("bad", [{"value": "2"}, {"severity": "높음"}, {"severity": "9"}, {"clock": "{EVENT.TIMESTAMP}"},
                                 {"clock": "nan"}, {"clock": "1e30"}, {"clock": "-5"}, {"event_id": "abc"}, {"trigger_id": ""}, {"name": ["x"]}])
def test_parse_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        parse_event({**RAW, **bad})


def test_parse_rejects_non_object():
    for bad in ([], "x", None):
        with pytest.raises(ValueError):
            parse_event(bad)


def test_ops_config_defaults_and_overrides():
    cfg = load_ops_config(ENV)
    assert cfg.allowed_actions == ("restart:wiki-app",) and cfg.diag_daily_limit == 20
    assert cfg.state_path == "/data/state/incidents.sqlite3"
    cfg = load_ops_config({**ENV, "ALLOWED_ACTIONS": "restart:a, restart:b", "DIAG_DAILY_LIMIT": "3"})
    assert cfg.allowed_actions == ("restart:a", "restart:b") and cfg.diag_daily_limit == 3


@pytest.mark.parametrize("key", list(ENV))
def test_ops_config_requires_token_without_echo(key):
    with pytest.raises(SystemExit) as e:
        load_ops_config({**ENV, key: " "})
    assert key in str(e.value)
    assert "ghsecret" not in str(e.value) and "hooksecret" not in str(e.value)


def test_ops_config_repr_hides_tokens():
    r = repr(load_ops_config(ENV))
    assert "ghsecret" not in r and "hooksecret" not in r


@pytest.mark.parametrize("bad", [{"ALLOWED_ACTIONS": "restart:wiki-app,restart:wiki-Caddy-1"}, {"GH_REPO": "repo"},
                                 {"DIAG_DAILY_LIMIT": "많이"}, {"DIAG_DAILY_LIMIT": "-1"}])
def test_ops_config_refuses_bad_values(bad):
    with pytest.raises(SystemExit):
        load_ops_config({**ENV, **bad})


def test_allowed_actions_refuse_caddy():
    with pytest.raises(SystemExit, match="Caddy"):
        load_ops_config({**ENV, "ALLOWED_ACTIONS": "restart:wiki-app,restart:wiki-caddy-1"})


def test_parse_without_clock_uses_receive_time():
    """Zabbix 7.0에는 {EVENT.TIMESTAMP}가 없어 웹훅이 clock을 보내지 않는다."""
    raw = {"event_id": "1", "trigger_id": "2", "value": "1", "name": "n", "host": "h", "severity": "3"}
    assert parse_event(raw, now=123.0).clock == 123.0
    assert parse_event(raw).clock > 1_700_000_000


TIMES = {"DEDUPE_MINUTES": ("dedupe_seconds", 1800), "GROUP_MINUTES": ("group_seconds", 300),
         "REMIND_FIRST_MINUTES": ("remind_first_seconds", 3600), "REMIND_EVERY_MINUTES": ("remind_every_seconds", 14400)}


@pytest.mark.parametrize("key", list(TIMES))
def test_times_have_defaults_and_can_change(key):
    field, default = TIMES[key]
    assert getattr(load_ops_config(ENV), field) == default
    assert getattr(load_ops_config({**ENV, key: " "}), field) == default
    assert getattr(load_ops_config({**ENV, key: "7"}), field) == 420


@pytest.mark.parametrize("key", list(TIMES))
@pytest.mark.parametrize("bad", ["0", "-5", "1.5", "30분", "10081", "５"])
def test_times_refuse_bad_values(key, bad):
    with pytest.raises(SystemExit, match=key):
        load_ops_config({**ENV, key: bad})
