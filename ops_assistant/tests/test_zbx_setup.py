import pytest

from ops_assistant.tests.fake_zabbix import FakeZabbix
from ops_assistant import zbx_setup
from ops_assistant.zbx_setup import (ACTION_NAME, DRILL_KEY, DRILL_TRIGGER, HOOK_USER, MEDIA_NAME, TEMPLATES, apply,
                                     plan_hooks, plan_logs, plan_setup)

TPL = [{"templateid": str(10 + i), "host": n} for i, n in enumerate(TEMPLATES)]
SITE_TEXT = "데모 사이트"
KW = dict(host_name="lighthouse", site_host="demo.w.example", site_text=SITE_TEXT)


def fresh():
    return FakeZabbix({"hostgroup.get": [], "host.get": [{"hostid": "10084", "host": "Zabbix server", "status": "0"}],
                       "template.get": TPL, "httptest.get": [], "trigger.get": []})


def fake_configured():
    return FakeZabbix({
        "hostgroup.get": [{"groupid": "20", "name": "Servers"}],
        "host.get": [{"hostid": "10084", "host": "Zabbix server", "status": "1"},
                     {"hostid": "10500", "host": "lighthouse", "status": "0",
                      "parentTemplates": [{"templateid": t["templateid"], "host": t["host"]} for t in TPL],
                      "macros": [{"macro": "{$CERT.WEBSITE.HOSTNAME}", "value": "demo.w.example"}]}],
        "template.get": TPL,
        "httptest.get": [{"httptestid": "1", "name": "site"}],
        "trigger.get": [{"triggerid": "2", "description": "사이트 실패"}]})


def test_fresh_zabbix_creates_everything():
    methods = [m for m, _ in plan_setup(fresh(), **KW)]
    assert methods.count("hostgroup.create") == 1 and methods.count("host.create") == 1
    assert "httptest.create" in methods and "trigger.create" in methods
    assert "host.update" in methods          # 기본 호스트 끄기


def test_host_create_values():
    calls = dict(plan_setup(fresh(), **KW))
    h = calls["host.create"]
    assert h["interfaces"][0]["dns"] == "host.docker.internal" and h["interfaces"][0]["port"] == "10050"
    assert sorted(t["templateid"] for t in h["templates"]) == ["10", "11", "12"]
    assert {"macro": "{$CERT.WEBSITE.HOSTNAME}", "value": "demo.w.example"} in h["macros"]
    step = calls["httptest.create"]["steps"][0]
    assert step["url"] == "https://demo.w.example/" and step["status_codes"] == "200"
    assert step["required"] == SITE_TEXT
    assert calls["trigger.create"]["expression"] == "last(/lighthouse/web.test.fail[site])<>0"


def test_second_run_changes_nothing():
    assert plan_setup(fake_configured(), **KW) == []


def test_missing_template_is_added():
    fz = fake_configured()
    fz.data["host.get"][1]["parentTemplates"] = fz.data["host.get"][1]["parentTemplates"][:2]
    calls = plan_setup(fz, **KW)
    assert [m for m, _ in calls] == ["host.update"]
    assert len(calls[0][1]["templates"]) == 3


def test_missing_template_fails_clearly():
    fz = FakeZabbix({"hostgroup.get": [], "host.get": [], "template.get": [], "httptest.get": [], "trigger.get": []})
    with pytest.raises(SystemExit, match="템플릿"):
        plan_setup(fz, **KW)


def test_plan_does_not_write():
    fz = fresh()
    plan_setup(fz, **KW)
    assert all(m.endswith(".get") for m, _ in fz.calls)


def test_apply_fills_new_ids():
    fz = fresh()
    calls = plan_setup(fz, **KW)
    fz.data.update({"hostgroup.create": {"groupids": ["77"]}, "host.create": {"hostids": ["88"]},
                    "httptest.create": {}, "trigger.create": {}, "host.update": {}})
    apply(fz, calls)
    sent = {m: p for m, p in fz.calls if not m.endswith(".get")}
    assert sent["host.create"]["groups"] == [{"groupid": "77"}]
    assert sent["httptest.create"]["hostid"] == "88"


def test_site_text_required():
    with pytest.raises(SystemExit, match="SITE_TEXT"):
        plan_setup(fresh(), host_name="lighthouse", site_host="demo.w.example", site_text="")


def test_old_cert_macro_is_replaced():
    fz = fake_configured()
    fz.data["host.get"][1]["macros"] = [{"macro": "{$CERT.WEBSITE.HOSTNAME}", "value": "w.example"}]
    calls = plan_setup(fz, **KW)
    assert calls == [("host.update", {"hostid": "10500",
                                      "macros": [{"macro": "{$CERT.WEBSITE.HOSTNAME}", "value": "demo.w.example"}]})]


HOOK = dict(host_name="lighthouse", hook_url="http://ops-assistant:8030/zabbix", hook_token="HOOKSECRET")
OLD_MEDIA = {"mediaid": "5", "mediatypeid": "1", "sendto": ["a@b.example"], "active": "0", "severity": "63",
             "period": "1-7,00:00-24:00", "userid": "3"}


def hooks_fresh(**over):
    return FakeZabbix({"user.get": [{"userid": "3", "username": HOOK_USER, "medias": [OLD_MEDIA]}],
                       "host.get": [{"hostid": "10500", "host": "lighthouse"}], **over})


def test_plan_hooks_creates_all_when_missing():
    fz = hooks_fresh()
    calls = plan_hooks(fz, **HOOK)
    assert [m for m, _ in calls] == ["mediatype.create", "user.update", "action.create", "item.create", "trigger.create"]
    d = dict(calls)
    params = {p["name"]: p["value"] for p in d["mediatype.create"]["parameters"]}
    assert d["mediatype.create"]["type"] == 4 and d["mediatype.create"]["name"] == MEDIA_NAME
    assert params == {"url": HOOK["hook_url"], "token": "HOOKSECRET", "event_id": "{EVENT.ID}",
                      "trigger_id": "{TRIGGER.ID}", "value": "{EVENT.VALUE}", "name": "{EVENT.NAME}",
                      "host": "{HOST.HOST}", "severity": "{EVENT.NSEVERITY}"}
    assert "TIMESTAMP" not in str(calls)  # 7.0에 없는 매크로
    old, new = d["user.update"]["medias"]
    assert old == {k: OLD_MEDIA[k] for k in ("mediatypeid", "sendto", "active", "severity", "period")}
    assert new["mediatypeid"] == "$MEDIA" and new["sendto"] == "ops"
    a = d["action.create"]
    assert a["name"] == ACTION_NAME and a["eventsource"] == 0
    assert a["filter"]["conditions"] == [{"conditiontype": 4, "operator": 5, "value": "3"}]
    for ops in (a["operations"], a["recovery_operations"]):
        assert ops[0]["opmessage"]["mediatypeid"] == "$MEDIA" and ops[0]["opmessage_usr"] == [{"userid": "3"}]
        assert ops[0]["opmessage"]["default_msg"] == 0 and ops[0]["opmessage"]["message"]
    i, t = d["item.create"], d["trigger.create"]
    assert (i["key_"], i["type"], i["value_type"], i["hostid"]) == (DRILL_KEY, 2, 3, "10500")
    assert (t["description"], t["priority"], t["expression"]) == (DRILL_TRIGGER, 3, "last(/lighthouse/ops.drill)<>0")
    assert all(m.endswith(".get") for m, _ in fz.calls)


def test_plan_hooks_idempotent():
    fz = hooks_fresh(**{
        "mediatype.get": [{"mediatypeid": "40", "name": MEDIA_NAME}], "action.get": [{"actionid": "1"}],
        "user.get": [{"userid": "3", "medias": [OLD_MEDIA, {**OLD_MEDIA, "mediatypeid": "40", "sendto": "ops"}]}],
        "item.get": [{"itemid": "1"}], "trigger.get": [{"triggerid": "1"}]})
    assert plan_hooks(fz, **HOOK) == []


def test_plan_hooks_needs_reader_user():
    with pytest.raises(SystemExit, match=HOOK_USER):
        plan_hooks(hooks_fresh(**{"user.get": []}), **HOOK)


def test_apply_fills_media_id_and_new_host():
    fz = hooks_fresh(**{"host.get": [], "host.create": {"hostids": ["88"]}, "mediatype.create": {"mediatypeids": ["41"]}})
    apply(fz, [("host.create", {}), *plan_hooks(fz, **HOOK)])
    sent = dict(c for c in fz.calls if not c[0].endswith(".get"))
    assert sent["user.update"]["medias"][1]["mediatypeid"] == "41" and sent["item.create"]["hostid"] == "88"
    assert sent["action.create"]["operations"][0]["opmessage"]["mediatypeid"] == "41"


def _main(monkeypatch, token):
    both = fake_configured()
    both.data["user.get"] = [{"userid": "3", "medias": []}]
    monkeypatch.setattr("ops_assistant.zabbix_api.ZabbixAPI", lambda url, tok: both)
    for k, v in {"ZBX_ADMIN_TOKEN": "ADMINSECRET", "SITE_HOST": "demo.w.example", "SITE_TEXT": SITE_TEXT,
                 "ZBX_HOST_NAME": "lighthouse", "OPS_HOOK_TOKEN": token}.items():
        monkeypatch.setenv(k, v)
    assert zbx_setup.main(["--dry-run"]) == 0


def test_dry_run_hides_hook_token(monkeypatch, capsys):
    _main(monkeypatch, "HOOKSECRET")
    out = capsys.readouterr().out
    assert "mediatype.create" in out and "***" in out and "HOOKSECRET" not in out and "ADMINSECRET" not in out


def test_no_hook_token_skips_hooks(monkeypatch, capsys):
    _main(monkeypatch, "")
    out = capsys.readouterr().out
    assert "mediatype" not in out and "OPS_HOOK_TOKEN 없음" in out


def test_webhook_retries_long_enough_to_survive_a_redeploy():
    m = dict(plan_hooks(hooks_fresh(), **HOOK))["mediatype.create"]
    assert (m["maxattempts"], m["attempt_interval"]) == (30, "60s")  # 기본값(3번)이면 재배포 중에 온 알림을 잃는다


def test_webhook_media_type_is_created_enabled():
    # Zabbix 7의 mediatype.create 기본값은 꺼짐(1) — 안 적으면 알림이 "Media type disabled."로 실패한다
    assert dict(plan_hooks(hooks_fresh(), **HOOK))["mediatype.create"]["status"] == 0


def test_disabled_webhook_media_type_is_turned_on():
    fz = hooks_fresh(**{"mediatype.get": [{"mediatypeid": "40", "name": MEDIA_NAME, "status": "1"}]})
    assert ("mediatype.update", {"mediatypeid": "40", "status": 0}) in plan_hooks(fz, **HOOK)


def test_log_item_is_created_once():
    host = {"host.get": [{"hostid": "10500"}]}
    (method, item), = plan_logs(FakeZabbix(host), host_name="lighthouse")
    assert method == "item.create" and item["hostid"] == "10500"
    assert (item["type"], item["value_type"]) == (7, 2) and "trends" not in item   # agent가 보내는 로그 항목
    assert plan_logs(FakeZabbix({**host, "item.get": [{"itemid": "1"}]}), host_name="lighthouse") == []
    assert plan_logs(FakeZabbix(), host_name="lighthouse")[0][1]["hostid"] == "$HOST"
