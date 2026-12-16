"""ops-notify.yml의 셸 부분을 가짜 gh로 돌린다(GitHub에 아무것도 쓰지 않음)."""
import os
import subprocess

import pytest
import yaml

from ops_assistant.tests.bash import BASH, ROOT

WF = yaml.safe_load((ROOT / ".github/workflows/ops-notify.yml").read_text(encoding="utf-8"))
FAKE = r"""gh() {
  printf '%s\n' "$*" >> "$LOG"
  case "$*" in
    *--jq*comments*|*comments*--jq*) printf '%s' "$FOUND" ;;
    *--jq*) printf '%s' "$OPEN" ;;
  esac
}
"""


def call(tmp_path, issue="7", kind="opened", seq="1", opened="true", found=""):
    log = tmp_path / "gh.log"
    script = WF["jobs"]["notify"]["steps"][0]["run"]
    r = subprocess.run([BASH, "-c", FAKE + script], capture_output=True, text=True, encoding="utf-8", timeout=60,
                       env={**os.environ, "ISSUE": issue, "KIND": kind, "SEQ": seq, "OWNER": "me", "REPO": "me/repo",
                            "OPEN": opened, "FOUND": found, "LOG": log.as_posix()})
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    return r.returncode, text, text.partition("-f body=")[2]


def test_permissions_are_only_issue_writing():
    assert WF["permissions"] == {"issues": "write"} and "permissions" not in WF["jobs"]["notify"]
    inputs = WF[True]["workflow_dispatch"]["inputs"]
    assert inputs["kind"]["options"] == ["opened", "reminder"] and set(inputs) == {"issue", "kind", "seq"}
    assert "${{" not in WF["jobs"]["notify"]["steps"][0]["run"]  # 입력을 셸 글에 바로 끼우지 않는다


@pytest.mark.parametrize("kind", ["opened", "reminder"])
def test_mentions_owner_with_marker(tmp_path, kind):
    code, _, body = call(tmp_path, kind=kind, seq="3")
    assert code == 0 and body.startswith("@me ") and "<!-- ops-notify:3 -->" in body


def test_same_number_is_not_mentioned_twice(tmp_path):
    code, _, body = call(tmp_path, found="12345")
    assert code == 0 and body == ""


def test_closed_or_unrelated_issue_is_skipped(tmp_path):
    code, _, body = call(tmp_path, opened="false")
    assert code == 0 and body == ""


@pytest.mark.parametrize("bad", [{"issue": "7/comments"}, {"issue": ""}, {"issue": "0"}, {"seq": "1 -->"}, {"seq": ""},
                                 {"kind": "x"}])
def test_bad_input_never_reaches_github(tmp_path, bad):
    code, log, _ = call(tmp_path, **bad)
    assert code != 0 and log == ""
