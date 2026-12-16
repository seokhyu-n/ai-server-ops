from ops_assistant.tests.bash import run

SCRIPT = "deploy/ops/init_env.sh"


def _run(home):
    r = run(SCRIPT, env={"HOME": home.as_posix()})
    assert r.returncode == 0, r.stderr
    text = (home / "ops" / ".env").read_text(encoding="utf-8")
    return r.stdout + r.stderr, dict(line.split("=", 1) for line in text.splitlines() if "=" in line), text


def _existing(tmp_path, text):
    (tmp_path / "ops").mkdir()
    (tmp_path / "ops" / ".env").write_text(text, encoding="utf-8", newline="\n")


def test_adds_hook_token_once_and_keeps_rest(tmp_path):
    _existing(tmp_path, "MCP_TOKEN=keep\nGH_TOKEN=mine")  # 끝에 줄바꿈 없음
    out, env, text = _run(tmp_path)
    assert env["MCP_TOKEN"] == "keep" and env["GH_TOKEN"] == "mine" and len(env["OPS_HOOK_TOKEN"]) == 48
    assert env["OPS_HOOK_TOKEN"] not in out and "keep" not in out
    assert _run(tmp_path)[2] == text


def test_fills_empty_hook_token_line(tmp_path):
    _existing(tmp_path, "OPS_HOOK_TOKEN=\nMCP_TOKEN=keep\n")
    _, env, text = _run(tmp_path)
    assert len(env["OPS_HOOK_TOKEN"]) == 48 and text.count("OPS_HOOK_TOKEN=") == 1 and env["MCP_TOKEN"] == "keep"
