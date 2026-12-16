"""코드 수정 에이전트: 읽고 고칠 수 있는 범위, 패치 검사, 보고 글, 워크플로 권한."""
import asyncio
import json
import os
import subprocess

import pytest
import yaml
from langchain_core.messages import AIMessage

from ops_assistant import fix_agent as fa
from ops_assistant.tests.bash import BASH, ROOT
from ops_assistant.tests.fake_model import fake_model

CADDY = "deploy/app/Caddyfile"
ISSUE = {"title": "[장애] 사이트 실패", "body": "502", "user": {"login": "me"},
         "comment_list": [{"user": {"login": "me"}, "body": "힌트"}, {"user": {"login": "x"}, "body": "남의 글"}]}


@pytest.fixture
def repo(tmp_path):
    files = {CADDY: ":80 {\n\troot * /srvv\n}\n", "Dockerfile": "FROM a\n", "ops_assistant/x.py": "1\n",
             "data/secret.json": "기획", "README.md": "글", "deploy/ops/.env.example": "A=1", "gen_a.py": "b\n"}
    for p, t in files.items():
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text(t, encoding="utf-8", newline="\n")

    def git(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *a],
                       cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("commit", "-q", "-m", "처음")
    (tmp_path / "untracked.txt").write_text("x")
    return tmp_path


def tools(repo):
    return {t.name: (lambda t: lambda **k: t.invoke(k))(t) for t in fa.build_tools(repo)}


def test_reads_code_but_not_game_material(repo):
    t = tools(repo)
    assert t["list_files"]() == ["Dockerfile", CADDY, "ops_assistant/x.py"]
    assert "srvv" in t["read_file"](path=CADDY)
    for p in ("data/secret.json", "README.md", "gen_a.py", "../x", ".git/config", "untracked.txt", "deploy/ops/.env.example"):
        assert "error" in t["read_file"](path=p)


def test_writes_only_site_files_and_exact_text(repo):
    t = tools(repo)
    assert "error" in t["replace_text"](path="ops_assistant/x.py", old="1", new="2")
    assert "error" in t["replace_text"](path=".github/workflows/x.yml", old="a", new="b")
    assert "error" in t["replace_text"](path=CADDY, old="없는 글", new="b")
    assert "error" in t["replace_text"](path=CADDY, old="", new="b")
    assert "error" in t["replace_text"](path=CADDY, old="v", new="b")  # 두 번 나옴
    assert fa.git(repo, "diff") == ""
    assert t["replace_text"](path=CADDY, old="/srvv", new="/srv") == "고쳤음"
    assert fa.check_patch(fa.git(repo, "diff", "--no-renames")) == [CADDY]


def call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


def test_run_fixes_and_reports(repo):
    r = asyncio.run(fa.run_fix(repo, ISSUE, fake_model([
        call("read_file", path=CADDY), call("replace_text", path=CADDY, old="/srvv", new="/srv"),
        AIMessage(content="현상: 404")])))
    assert r["changed"] == [CADDY] and r["llm_calls"] == 3 and not r["failed"]


def test_failure_throws_half_done_work_away(repo):
    edit = call("replace_text", path=CADDY, old="/srvv", new="/srv")
    r = asyncio.run(fa.run_fix(repo, ISSUE, fake_model([edit, AIMessage(content="")])))
    assert r["failed"] and r["changed"] == [] and fa.git(repo, "diff") == ""
    r = asyncio.run(fa.run_fix(repo, ISSUE, fake_model([edit] * 9), max_calls=2))
    assert r["failed"] and fa.git(repo, "diff") == ""


def test_question_has_only_owner_comments():
    q = fa.issue_question(ISSUE)
    assert "502" in q and "힌트" in q and "남의 글" not in q


GOOD = f"diff --git a/{CADDY} b/{CADDY}\nindex 1..2 100644\n--- a/{CADDY}\n+++ b/{CADDY}\n@@ -1 +1 @@\n-a\n+b\n"


@pytest.mark.parametrize("bad", [
    "", "글", GOOD.replace(CADDY, ".github/workflows/deploy.yml"), GOOD.replace(CADDY, "ops_assistant/a.py"),
    GOOD.replace(f"+++ b/{CADDY}", "+++ b/ops_assistant/a.py"),
    GOOD.replace("index 1..2 100644", "old mode 100644\nnew mode 120000"),
    GOOD + "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n",
    GOOD.replace(f"b/{CADDY}\nindex", "b/Dockerfile\nindex"),
])
def test_check_patch_rejects(bad):
    with pytest.raises(ValueError):
        fa.check_patch(bad)


def test_check_patch_accepts():
    assert fa.check_patch(GOOD) == [CADDY]


def test_report_text_is_safe():
    r = {"text": "@someone <!-- x", "changed": [CADDY]}
    for kind in ("pr", "comment"):
        t = fa.report_text(r, kind)
        assert "@someone" not in t and "<!--" not in t
    assert CADDY in fa.report_text(r, "pr")


# --- 워크플로 ---
WF = yaml.safe_load((ROOT / ".github/workflows/ops-fix.yml").read_text(encoding="utf-8"))
JOBS = WF["jobs"]


def test_keys_writing_and_running_are_apart():
    assert WF["permissions"] == {}
    assert JOBS["agent"]["permissions"] == {"contents": "read", "issues": "read"}
    assert JOBS["test"]["permissions"] == {"contents": "read"}
    has_secret = {n for n, j in JOBS.items() if "secrets." in json.dumps(j)}
    runs_code = {n for n, j in JOBS.items() if "docker" in json.dumps([s.get("run") for s in j["steps"]])}
    writes = {n for n, j in JOBS.items() if "write" in j["permissions"].values()}
    assert (has_secret, runs_code, writes) == ({"agent"}, {"test"}, {"publish"})
    for j in JOBS.values():
        for s in j["steps"]:
            assert "${{" not in s.get("run", "")
    for n in ("agent", "test"):
        assert all(s["with"]["persist-credentials"] is False for s in JOBS[n]["steps"]
                   if "checkout" in s.get("uses", ""))


FAKE = r"""
gh() { printf '%s\n' "$*" >> "$LOG"; case "$*" in *"pr create"*) echo "https://pr/9" ;; esac; }
git() { printf 'git %s\n' "$*" >> "$LOG"; }
python3() { "$PY" -X utf8 "$@"; }
"""


def publish(tmp_path, *, report=True, patch=GOOD, test="success"):
    out = tmp_path / "fix"
    out.mkdir()
    if report:
        (out / "report.json").write_text(json.dumps({"text": "현상: 404", "changed": [CADDY]}), encoding="utf-8")
    if patch:
        (out / "fix.patch").write_text(patch, encoding="utf-8", newline="\n")
    import sys
    log = tmp_path / "log"
    r = subprocess.run([BASH, "-c", FAKE + JOBS["publish"]["steps"][-1]["run"]], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", timeout=60,
                       env={**os.environ, "RUNNER_TEMP": tmp_path.as_posix(), "REPO": "me/r", "OWNER": "me",
                            "ISSUE": "7", "BASE": "main", "TEST": test, "RUN_URL": "https://run", "LOG": log.as_posix(),
                            "PY": sys.executable.replace("\\", "/")})
    md = tmp_path / "fix.md"
    return r.returncode, log.read_text(encoding="utf-8") if log.exists() else "", \
        md.read_text(encoding="utf-8") if md.exists() else ""


def test_publish_opens_pr_after_test(tmp_path):
    code, log, md = publish(tmp_path)
    assert code == 0 and "push -q -f origin ops/fix-7" in log and "--base main --head ops/fix-7" in log
    assert "https://pr/9" in md and "@me" in md and "labels/fix-code" in log


@pytest.mark.parametrize("kw,word", [({"test": "failure"}, "통과하지 못해"), ({"patch": ""}, "고친 코드가 없어"),
                                     ({"report": False, "patch": ""}, "끝내지 못했습니다")])
def test_publish_only_comments_otherwise(tmp_path, kw, word):
    code, log, md = publish(tmp_path, **kw)
    assert code == 0 and word in md and "push" not in log and "pr create" not in log and "issue comment 7" in log


def test_publish_stops_on_bad_patch(tmp_path):
    code, log, _ = publish(tmp_path, patch=GOOD.replace(CADDY, "ops_assistant/a.py"))
    assert code != 0 and "push" not in log


def gate(tmp_path, **env):
    step = JOBS["agent"]["steps"][0]["run"]
    fake = 'gh() { echo called >> "$LOG"; echo "{}"; }\njq() { return 1; }\n'
    log = tmp_path / "log"
    r = subprocess.run([BASH, "-c", fake + step], capture_output=True, text=True, encoding="utf-8", timeout=60,
                       env={**os.environ, "REPO": "me/r", "OWNER": "Me", "ACTOR": "me", "ISSUE": "7", "BASE": "main",
                            "RUNNER_TEMP": tmp_path.as_posix(), "GITHUB_OUTPUT": (tmp_path / "o").as_posix(),
                            "LOG": log.as_posix(), **env})
    return r.returncode, log.exists()


@pytest.mark.parametrize("env", [{"ACTOR": "other"}, {"ACTOR": ""}, {"ISSUE": "7/x"}, {"BASE": "other"}, {"BASE": "drill/../x"}])
def test_gate_refuses_before_reading(tmp_path, env):
    assert gate(tmp_path, **env) == (1, False)


def test_gate_refuses_non_incident(tmp_path):
    assert gate(tmp_path) == (1, True)
