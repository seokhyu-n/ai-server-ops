"""GitHub 이슈 글. 비밀값은 받지도 않는다. 바깥에서 온 글(@이름)이 사람을 부르지 않게 한다."""
from __future__ import annotations

from datetime import datetime, timezone

from ops_assistant.store import Incident, Related
from ops_assistant.zabbix_tools import SEVERITY


def _safe(s: str) -> str:
    return str(s).replace("@", "@​").replace("<!--", "<! --")


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="seconds")


def title(inc: Incident) -> str:
    return f"[장애] {' '.join(_safe(inc.name).split())[:180]} ({_safe(inc.host)})"


def _alert(inc: Incident) -> str:
    more = f"\n- 이슈를 열기 전에 {inc.repeat_count}번 더 발생" if inc.repeat_count else ""
    return (f"- 문제: {_safe(inc.name)}\n- 호스트: {_safe(inc.host)}\n- 심각도: {SEVERITY[inc.severity]}\n"
            f"- Zabbix 이벤트: {inc.event_id}{more}")


def _mark(inc: Incident) -> str:
    return f"\n\n<!-- ops-incident:{inc.id} -->"


def _evidence(e: dict) -> str:
    return f"Zabbix 이벤트 {e['zabbix_event_id']}" if "zabbix_event_id" in e else f"항목 `{_safe(e['item_key'])}`"


def _dialog(turns: list[dict]) -> str:
    if not turns:
        return ""
    quote = lambda s: _safe(s).replace("\n", "\n> ")  # noqa: E731
    talk = "\n\n".join(f"> **운영:** {quote(t['q'])}\n>\n> **개발:** {quote(t['a'])}" for t in turns)
    return f"### 에이전트 대화 (A2A)\n{talk}\n\n"


REDIAGNOSE = "\n\n다시 진단하려면 `rediagnose` 라벨을, 코드를 고친 PR이 필요하면 `fix-code` 라벨을 달아 주세요(저장소 주인만)."


def _causes(d: dict) -> str:
    return "\n".join(f"{n}. {_safe(c['cause'])}\n   - 근거: {', '.join(_evidence(e) for e in c['evidence'])}"
                     for n, c in enumerate(d["causes"], 1))


def _todo(d: dict, *, approvable: bool) -> str:
    action = _safe(d["action"])
    if approvable:
        return (f"`{action}`\n\n### 승인 방법\n이 이슈에 `approve` 라벨을 달면 `{action}`을 실행합니다(저장소 주인만). "
                "1분마다 확인합니다.")
    if d["missing"]:
        return (f"없음. **근거 확인 실패**: {_safe(', '.join(d['missing']))} — Zabbix에서 찾지 못했습니다. "
                "위 원인을 믿지 말고 사람이 확인해 주세요.")
    return f"제안만(자동 조치 없음): `{action}` — 사람이 판단해 주세요."


def body_diagnosed(inc: Incident, d: dict, *, approvable: bool) -> str:
    """d: Diagnosis를 dict로 바꾼 것 + missing(확인 못 한 근거). approvable이면 승인 방법을 적는다."""
    return (f"### 무엇이\n{_safe(d['summary'])}\n\n{_alert(inc)}\n\n"
            f"### 언제부터\n{_safe(d['started_at'])} (알림 받은 시각 {_iso(inc.opened_at)})\n\n"
            f"### 왜 (AI가 찾은 원인 후보, 확신 {d['confidence']})\n{_causes(d)}\n\n"
            f"{_dialog(d.get('dialog') or [])}### 제안 조치\n{_todo(d, approvable=approvable)}{REDIAGNOSE}{_mark(inc)}")


def rediagnosed_comment(d: dict, *, approvable: bool, closed: bool) -> str:
    if "failed" in d:
        return f"## 다시 진단\n진단 못 함: {_safe(d['failed'])}. 앞의 내용은 그대로 둡니다."
    todo = "없음. Zabbix 문제가 이미 닫혀 있어 조치하지 않습니다." if closed else _todo(d, approvable=approvable)
    return (f"## 다시 진단\n{_safe(d['summary'])}\n\n### 왜 (AI가 찾은 원인 후보, 확신 {d['confidence']})\n"
            f"{_causes(d)}\n\n{_dialog(d.get('dialog') or [])}### 제안 조치\n{todo}")


def related_comment(r: Related) -> str:
    return (f"관련 경보: {' '.join(_safe(r.name).split())}\n- 심각도: {SEVERITY[r.severity]}\n"
            f"- Zabbix 이벤트: {r.event_id}\n\n같은 호스트에서 이어진 경보라 이 이슈에 묶었습니다. "
            "묶인 문제가 모두 풀려야 이 이슈를 닫습니다.")


def body_raw(inc: Incident, reason: str) -> str:
    return (f"### 무엇이\n{_alert(inc)}\n\n### 언제부터\n알림 받은 시각 {_iso(inc.opened_at)}\n\n"
            f"### 왜\n진단 못 함: {_safe(reason)}\n\n### 제안 조치\n없음. Zabbix 원래 알림만 전합니다. "
            f"사람이 확인해 주세요.{REDIAGNOSE}{_mark(inc)}")
