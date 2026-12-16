"""Zabbix 설정을 API로 맞춘다 (멱등). 지금 상태를 *.get으로 읽고, 바꿔야 할 쓰기만 한다.

    python -m ops_assistant.zbx_setup --dry-run   # 무엇을 바꿀지 보기만
    python -m ops_assistant.zbx_setup             # 실제로 바꾸기 (ZBX_ADMIN_TOKEN 필요, 끝나면 그 토큰은 지울 것)

새로 만든 그룹·호스트의 ID는 미리 모르므로 계획에는 자리표시("$GROUP", "$HOST", "$MEDIA")를 넣고 apply가 채운다.
"""
from __future__ import annotations

import json
import os
import sys

TEMPLATES = ["Linux by Zabbix agent", "Docker by Zabbix agent 2", "Website certificate by Zabbix agent 2"]
GROUP = "Servers"
DEFAULT_HOST = "Zabbix server"
CERT_MACRO = "{$CERT.WEBSITE.HOSTNAME}"
WEB_NAME = "site"
TRIGGER = "사이트 실패"
# 3단계: ops-assistant 웹훅, 알림 액션, 훈련 경보
MEDIA_NAME = "ops-assistant"
ACTION_NAME = "ops-assistant 알림"
HOOK_USER = "ops-reader"
HOOK_URL = "http://ops-assistant:8030/zabbix"
DRILL_KEY = "ops.drill"
DRILL_TRIGGER = "훈련 경보 (wiki-app 재시작으로 풀림)"
# 4단계: 사이트 접속 기록을 Zabbix agent가 파일에서 모은다(agent가 서버로 보내는 방식 = type 7, 값 종류 로그 = 2)
LOG_KEY = "log[/hostfs/var/log/wiki-app/access.log,,UTF-8,20,skip]"
HOOK_SCRIPT = """var p = JSON.parse(value), req = new HttpRequest();
req.addHeader('Content-Type: application/json');
req.addHeader('X-Ops-Token: ' + p.token);
var body = {event_id: p.event_id, trigger_id: p.trigger_id, value: p.value, name: p.name,
            host: p.host, severity: p.severity};
req.post(p.url, JSON.stringify(body));
if (req.getStatus() !== 202) { throw 'ops-assistant ' + req.getStatus(); }
return 'ok';
"""


def plan_setup(api, *, host_name: str, site_host: str, site_text: str) -> list[tuple[str, dict]]:
    """site_host: 감시할 공개 사이트 주소(https://site_host/ 가 200 + site_text 글자). 인증서도 이 주소."""
    if not site_text:
        raise SystemExit("SITE_TEXT 없음 — 사이트에만 있는 고정 글자를 정해 주세요(다른 페이지와 구별용).")
    calls: list[tuple[str, dict]] = []
    tpl = api.call("template.get", {"output": ["templateid", "host"], "filter": {"host": TEMPLATES}}) or []
    tpl_ids = {t["host"]: t["templateid"] for t in tpl}
    missing = [n for n in TEMPLATES if n not in tpl_ids]
    if missing:
        raise SystemExit(f"Zabbix에 없는 템플릿: {', '.join(missing)}")
    want_tpl = [{"templateid": tpl_ids[n]} for n in TEMPLATES]

    groups = api.call("hostgroup.get", {"output": ["groupid", "name"], "filter": {"name": [GROUP]}}) or []
    if groups:
        group_id = groups[0]["groupid"]
    else:
        calls.append(("hostgroup.create", {"name": GROUP}))
        group_id = "$GROUP"

    hosts = api.call("host.get", {"output": ["hostid", "host", "status"], "filter": {"host": [host_name, DEFAULT_HOST]},
                                  "selectParentTemplates": ["templateid", "host"],
                                  "selectMacros": ["macro", "value"]}) or []
    by_name = {h["host"]: h for h in hosts}
    host = by_name.get(host_name)
    macro = {"macro": CERT_MACRO, "value": site_host}
    if host is None:
        calls.append(("host.create", {
            "host": host_name, "groups": [{"groupid": group_id}],
            "interfaces": [{"type": 1, "main": 1, "useip": 0, "ip": "", "dns": "host.docker.internal",
                            "port": "10050"}],
            "templates": want_tpl, "macros": [macro]}))
        host_id = "$HOST"
        have_web = have_trigger = False
    else:
        host_id = host["hostid"]
        upd: dict = {}
        have = {t["templateid"] for t in host.get("parentTemplates", [])}
        if not {t["templateid"] for t in want_tpl} <= have:
            upd["templates"] = [{"templateid": i} for i in sorted(have | {t["templateid"] for t in want_tpl})]
        macros = [{"macro": m["macro"], "value": m.get("value", "")} for m in host.get("macros", [])]
        if macro not in macros:
            upd["macros"] = [m for m in macros if m["macro"] != CERT_MACRO] + [macro]
        if upd:
            calls.append(("host.update", {"hostid": host_id, **upd}))
        have_web = bool(api.call("httptest.get", {"output": ["httptestid", "name"], "hostids": [host_id],
                                                  "filter": {"name": [WEB_NAME]}}))
        have_trigger = bool(api.call("trigger.get", {"output": ["triggerid", "description"], "hostids": [host_id],
                                                     "filter": {"description": [TRIGGER]}}))
    if not have_web:
        calls.append(("httptest.create", {
            "name": WEB_NAME, "hostid": host_id, "delay": "1m", "retries": 2,
            "steps": [{"name": WEB_NAME, "no": 1, "url": f"https://{site_host}/", "status_codes": "200",
                       "required": site_text, "timeout": "15s"}]}))
    if not have_trigger:
        calls.append(("trigger.create", {"description": TRIGGER, "priority": 4,
                                         "expression": f"last(/{host_name}/web.test.fail[{WEB_NAME}])<>0"}))
    default = by_name.get(DEFAULT_HOST)
    if default and str(default.get("status")) == "0":
        calls.append(("host.update", {"hostid": default["hostid"], "status": 1}))
    return calls


def plan_logs(api, *, host_name: str) -> list[tuple[str, dict]]:
    """사이트 접속 로그 수집 항목. 있으면 그대로 둔다."""
    hosts = api.call("host.get", {"output": ["hostid"], "filter": {"host": [host_name]}}) or []
    if hosts and api.call("item.get", {"output": ["itemid"], "hostids": [hosts[0]["hostid"]],
                                       "filter": {"key_": [LOG_KEY]}}):
        return []
    return [("item.create", {"name": "사이트 접속 로그", "key_": LOG_KEY, "type": 7, "value_type": 2, "delay": "30s",
                             "history": "7d", "hostid": hosts[0]["hostid"] if hosts else "$HOST"})]


def plan_hooks(api, *, host_name: str, hook_url: str, hook_token: str) -> list[tuple[str, dict]]:
    """Zabbix 문제(보통 이상)와 복구를 ops-assistant 웹훅으로 보내는 설정 + 훈련 경보. 있는 것은 그대로 둔다."""
    calls: list[tuple[str, dict]] = []
    users = api.call("user.get", {"output": ["userid"], "filter": {"username": [HOOK_USER]},
                                  "selectMedias": "extend"}) or []
    if not users:
        raise SystemExit(f"Zabbix 사용자 {HOOK_USER} 없음 — 읽기 전용 사용자를 먼저 만들어 주세요.")
    user = users[0]

    media = api.call("mediatype.get", {"output": ["mediatypeid", "status"], "filter": {"name": [MEDIA_NAME]}}) or []
    media_id = media[0]["mediatypeid"] if media else "$MEDIA"
    if not media:
        params = {"url": hook_url, "token": hook_token, "event_id": "{EVENT.ID}", "trigger_id": "{TRIGGER.ID}",
                  "value": "{EVENT.VALUE}", "name": "{EVENT.NAME}", "host": "{HOST.HOST}",
                  "severity": "{EVENT.NSEVERITY}"}
        calls.append(("mediatype.create", {
            "name": MEDIA_NAME, "type": 4, "status": 0, "script": HOOK_SCRIPT, "timeout": "15s",
            "maxattempts": 30, "attempt_interval": "60s",  # 재배포·재시작 중에 온 알림을 30분까지 다시 보낸다
            "parameters": [{"name": k, "value": v} for k, v in params.items()]}))
    elif str(media[0].get("status", "0")) != "0":
        calls.append(("mediatype.update", {"mediatypeid": media_id, "status": 0}))

    medias = user.get("medias") or []
    if not any(m["mediatypeid"] == media_id for m in medias):
        keep = ("mediatypeid", "sendto", "active", "severity", "period")  # user.update는 미디어를 통째로 바꾼다
        calls.append(("user.update", {"userid": user["userid"], "medias": [
            *({k: m[k] for k in keep if k in m} for m in medias),
            {"mediatypeid": media_id, "sendto": "ops", "active": 0, "severity": 63, "period": "1-7,00:00-24:00"}]}))

    if not api.call("action.get", {"output": ["actionid"], "filter": {"name": [ACTION_NAME]}}):
        def send(subject: str) -> list[dict]:
            return [{"operationtype": 0, "opmessage_usr": [{"userid": user["userid"]}],
                     "opmessage": {"default_msg": 0, "mediatypeid": media_id, "subject": subject,
                                   "message": "{EVENT.NAME}"}}]
        calls.append(("action.create", {
            "name": ACTION_NAME, "eventsource": 0, "esc_period": "1h",
            "filter": {"evaltype": 0, "conditions": [{"conditiontype": 4, "operator": 5, "value": "3"}]},
            "operations": send("문제"), "recovery_operations": send("복구")}))

    hosts = api.call("host.get", {"output": ["hostid"], "filter": {"host": [host_name]}}) or []
    host_id = hosts[0]["hostid"] if hosts else "$HOST"
    if not hosts or not api.call("item.get", {"output": ["itemid"], "hostids": [host_id],
                                              "filter": {"key_": [DRILL_KEY]}}):
        calls.append(("item.create", {"name": "훈련 스위치", "key_": DRILL_KEY, "hostid": host_id, "type": 2,
                                      "value_type": 3}))
    if not hosts or not api.call("trigger.get", {"output": ["triggerid"], "hostids": [host_id],
                                                 "filter": {"description": [DRILL_TRIGGER]}}):
        calls.append(("trigger.create", {"description": DRILL_TRIGGER, "priority": 3,
                                         "expression": f"last(/{host_name}/{DRILL_KEY})<>0"}))
    return calls


def _fill(obj, ids: dict):
    if isinstance(obj, str):
        return ids.get(obj, obj)
    if isinstance(obj, list):
        return [_fill(x, ids) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, ids) for k, v in obj.items()}
    return obj


def apply(api, calls: list[tuple[str, dict]]) -> None:
    ids: dict[str, str] = {}
    for method, params in calls:
        res = api.call(method, _fill(params, ids)) or {}
        if method == "hostgroup.create":
            ids["$GROUP"] = res["groupids"][0]
        elif method == "host.create":
            ids["$HOST"] = res["hostids"][0]
        elif method == "mediatype.create":
            ids["$MEDIA"] = res["mediatypeids"][0]


def main(argv: list[str]) -> int:
    from ops_assistant.zabbix_api import ZabbixAPI
    from ops_assistant.settings import DEFAULT_ZBX_URL
    token = os.environ.get("ZBX_ADMIN_TOKEN", "").strip()
    site_host = os.environ.get("SITE_HOST", "").strip()
    if not token or not site_host:
        raise SystemExit("ZBX_ADMIN_TOKEN 과 SITE_HOST 가 필요합니다 (~/ops/.env, compose).")
    api = ZabbixAPI(os.environ.get("ZBX_URL", "").strip() or DEFAULT_ZBX_URL, token)
    host_name = os.environ.get("ZBX_HOST_NAME", "").strip() or "lighthouse"
    calls = plan_setup(api, host_name=host_name, site_host=site_host, site_text=os.environ.get("SITE_TEXT", "").strip())
    calls += plan_logs(api, host_name=host_name)
    hook_token = os.environ.get("OPS_HOOK_TOKEN", "").strip()
    if hook_token:
        calls += plan_hooks(api, host_name=host_name, hook_url=os.environ.get("OPS_HOOK_URL", "").strip() or HOOK_URL,
                            hook_token=hook_token)
    else:
        print("OPS_HOOK_TOKEN 없음 — ops-assistant 웹훅 설정은 건너뜀")
    if "--dry-run" in argv:
        for m, p in calls:
            line = json.dumps(p, ensure_ascii=False)
            print(m, line.replace(hook_token, "***") if hook_token else line)
        print(f"바꿀 것 {len(calls)}개 (미리보기, 바꾸지 않음)")
        return 0
    apply(api, calls)
    print(f"바꾼 것 {len(calls)}개")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
