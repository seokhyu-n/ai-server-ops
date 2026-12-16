"""배포 뒤 확인: 비교 규칙, 한 번만 보내기, 워크플로 셸(가짜 gh)."""
import asyncio
import os
import re
import subprocess

import pytest
import yaml

from ops_assistant import deploy_check as dc
from ops_assistant.events import ZabbixEvent
from ops_assistant.github_api import GitHubError
from ops_assistant.store import IncidentStore
from ops_assistant.tests.bash import BASH, ROOT
from ops_assistant.tests.fake_zabbix import FakeZabbix

AT = 1797300000.0
D = dc.Deploy("abc1234", AT, "Merge pull request #23 from a/b")


def zabbix(before=(0,) * 10, after=(0,) * 10, rb=0.1, ra=0.1, running=1, restarts=(0, 0), events=()):
    def history(p):
        assert p["time_till"] - p["time_from"] == dc.WINDOW
        old, key = p["time_till"] <= AT, p["itemids"][0]
        if key == dc.FAIL:
            vals = before if old else after
        elif key == dc.RESP:
            vals = [rb if old else ra] * 10
        elif "running" in key:
            vals = [] if running is None else [1, running]
        else:
            vals = restarts
        return [{"clock": "1", "value": str(v)} for v in vals]
    return FakeZabbix({"host.get": [{"hostid": "1"}], "event.get": list(events), "history.get": history,
                       "item.get": lambda p: [{"itemid": k, "key_": k, "value_type": "0"} for k in p["filter"]["key_"]]})


@pytest.mark.parametrize("kw,want,why", [
    ({}, "ok", "실패: 전 0/10번 → 후 0/10번"),
    ({"after": (0,) * 9 + (1,)}, "ok", "후 1/10번"),
    ({"after": (0,) * 8 + (1, 1)}, "bad", "사이트 검사가 실패함"),
    ({"before": (1,) * 10, "after": (1,) * 10}, "unknown", "배포 전부터"),
    ({"after": (0,) * 4}, "unknown", "모자람"),
    ({"ra": 1.5}, "bad", "느려짐"),
    ({"ra": 0.9}, "ok", "0.10초 → 후 0.90초"),
    ({"rb": 0, "ra": 0}, "ok", "실행 중"),
    ({"running": 0}, "bad", "멈춰 있음"),
    ({"running": None}, "unknown", "상태 값이 없음"),
    ({"restarts": (0, 2)}, "bad", "저절로 다시 뜸"),
    ({"restarts": (3, 3)}, "ok", "횟수 0"),
    ({"events": [{"name": "x", "r_eventid": "0"}]}, "bad", "경보가 안 풀림"),
    ({"events": [{"name": "x", "r_eventid": "9"}]}, "ok", "1개 (안 풀린 것 0개)"),
])
def test_verdict(kw, want, why):
    verdict, lines = dc.compare(zabbix(**kw), "lighthouse", D)
    assert verdict == want and why in "\n".join(lines)


@pytest.mark.parametrize("title,pr", [("Merge pull request #23 from a/b", "23"), ("고침 (#7)", "7"), ("그냥 #9 고침", "")])
def test_pr_number(title, pr):
    assert dc.Deploy("abc1234", AT, title).pr == pr


class FakeGH:
    def __init__(self, fail=0):
        self.sent, self.fail = [], fail

    def dispatch(self, wf, ref, inputs):
        if self.fail:
            self.fail -= 1
            raise GitHubError("끊김")
        self.sent.append((wf, ref, inputs))


def watch(monkeypatch, found, now, gh=None, store=None):
    monkeypatch.setattr(dc, "deploys", lambda repo: found)
    w = dc.DeployWatch(store or IncidentStore(":memory:"), gh or FakeGH(), zabbix(), None, "lighthouse", lambda: now[0])
    return w, lambda: asyncio.run(w.tick())


def test_waits_then_reports_once(monkeypatch):
    now = [D.end + dc.SETTLE - 1]
    w, tick = watch(monkeypatch, [D], now)
    tick()
    assert w.gh.sent == []
    now[0] += 1
    tick()
    tick()
    (wf, ref, i), = w.gh.sent
    assert (wf, ref, i["pr"], i["verdict"]) == (dc.WORKFLOW, "main", "23", "ok")
    assert i["key"] == "abc1234-1797300000" and set(i) == {"pr", "key", "verdict", "report"}


def test_retries_when_github_fails(monkeypatch):
    w, tick = watch(monkeypatch, [D], [D.end + dc.SETTLE], gh=FakeGH(fail=1))
    tick()
    assert w.gh.sent == []
    tick()
    assert len(w.gh.sent) == 1


def test_old_deploys_are_ignored(monkeypatch):
    w, tick = watch(monkeypatch, [D], [AT + dc.MAX_AGE + 1])
    tick()
    assert w.gh.sent == []


def test_followed_by_another_deploy_is_unknown(monkeypatch):
    nxt = dc.Deploy("def5678", AT + 300, "x")
    w, tick = watch(monkeypatch, [nxt, D], [D.end + dc.SETTLE])
    tick()
    (_, _, i), = w.gh.sent
    assert i["verdict"] == "unknown" and "5분 뒤 다음 배포(def5678)" in i["report"]


def test_links_incident_issue_of_that_time(monkeypatch):
    store = IncidentStore(":memory:")
    for n, t in ((5, AT - 5000), (6, AT + 200)):
        inc = store.create(ZabbixEvent(str(n), str(n), True, "사이트 실패", "lighthouse", 4, t), t)
        store.update(inc.id, issue_number=n)
    w, tick = watch(monkeypatch, [D], [D.end + dc.SETTLE], store=store)
    tick()
    assert "#6" in w.gh.sent[0][2]["report"] and "#5" not in w.gh.sent[0][2]["report"]


# --- 워크플로 ---
WF = yaml.safe_load((ROOT / ".github/workflows/ops-deploy-report.yml").read_text(encoding="utf-8"))
STEP = WF["jobs"]["report"]["steps"][0]
FAKE = r"""gh() {
  printf '%s\n' "$*" >> "$LOG"
  case "$*" in *--jq*) printf '%s' "$FOUND" ;; esac
}
"""


def call(tmp_path, pr="23", key="abc1234-1797300000", verdict="ok", report="- a\n- $(touch x) `id`", found=""):
    log, summary = tmp_path / "gh.log", tmp_path / "sum.md"
    r = subprocess.run([BASH, "-c", FAKE + STEP["run"]], capture_output=True, text=True, encoding="utf-8", timeout=60,
                       cwd=tmp_path, env={**os.environ, "PR": pr, "KEY": key, "VERDICT": verdict, "REPORT": report,
                                          "OWNER": "me", "REPO": "me/repo", "FOUND": found, "LOG": log.as_posix(),
                                          "GITHUB_STEP_SUMMARY": summary.as_posix()})
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    return r.returncode, text.partition("-f body=")[2], summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_workflow_is_narrow():
    assert WF["permissions"] == {"pull-requests": "write"} and "permissions" not in WF["jobs"]["report"]
    assert "${{" not in STEP["run"]
    assert WF[True]["workflow_dispatch"]["inputs"]["verdict"]["options"] == list(dc.VERDICT)


@pytest.mark.parametrize("verdict,word", [("ok", "정상"), ("unknown", "판단 못 함"), ("bad", "나빠짐")])
def test_comment(tmp_path, verdict, word):
    code, body, _ = call(tmp_path, verdict=verdict)
    assert code == 0 and word in body.splitlines()[0] and "<!-- ops-deploy:abc1234-1797300000 -->" in body
    assert ("@me" in body) == ("Revert" in body) == (verdict == "bad")
    assert "$(touch x) `id`" in body and not (tmp_path / "x").exists()
    assert not re.search(r"^ {4}", body, re.M)  # 네 칸 들여쓰면 GitHub이 코드로 보여 준다


def test_no_pr_goes_to_summary_only(tmp_path):
    code, body, summary = call(tmp_path, pr="")
    assert code == 0 and body == "" and "정상" in summary


def test_same_deploy_is_written_once(tmp_path):
    code, body, _ = call(tmp_path, found="1")
    assert code == 0 and body == ""


@pytest.mark.parametrize("bad", [{"pr": "2/x"}, {"key": "x"}, {"key": "abc1234-1 -->"}, {"verdict": "z"}])
def test_bad_input(tmp_path, bad):
    code, body, _ = call(tmp_path, **bad)
    assert code != 0 and body == ""


def test_watch_is_on_only_with_git_dir():
    from ops_assistant.assistant import build_orchestrator
    env = {"ZBX_API_TOKEN": "t", "GH_TOKEN": "t", "GH_REPO": "a/b", "GH_OWNER": "a", "OPS_HOOK_TOKEN": "t",
           "SITE_HOST": "x.test", "SITE_TEXT": "글", "STATE_PATH": ":memory:"}
    assert build_orchestrator(env)[2] is None
    assert build_orchestrator({**env, "REPO_GIT_DIR": "/repo.git"})[2].repo.git_dir == "/repo.git"
    compose = yaml.safe_load((ROOT / "deploy/ops/compose.yml").read_text(encoding="utf-8"))["services"]["ops-assistant"]
    assert compose["environment"]["REPO_GIT_DIR"] == "/repo.git" and "../../.git:/repo.git:ro" in compose["volumes"]
