import pytest

from ops_assistant.tests.bash import run

SCRIPT = "deploy/ops/allowed_action.sh"


def act(tmp_path, *args):
    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text('#!/usr/bin/env bash\necho "$*" >> "$DOCKER_LOG"\n', encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    r = run(SCRIPT, *args, env={"DOCKER_LOG": log.as_posix()}, path_first=tmp_path)
    return r.returncode, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_allows_restart_wiki_app(tmp_path):
    code, calls = act(tmp_path, "restart:wiki-app")
    assert code == 0 and calls[0] == "restart wiki-app" and calls[1].startswith("inspect") and len(calls) == 2


@pytest.mark.parametrize("args", [("restart:wiki-caddy-1",), ("restart:wiki-app; rm -rf /",), ("restart:*",), ("",),
                                  (), ("restart:wiki-app", "extra")],
                         ids=["caddy", "injection", "glob", "empty", "none", "extra"])
def test_refuses_everything_else(tmp_path, args):
    assert act(tmp_path, *args) == (2, [])
