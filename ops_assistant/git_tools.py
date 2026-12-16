"""개발 에이전트의 도구: 서버 저장소의 git 기록을 읽기만 한다. 서버의 reflog가 곧 배포 기록이다."""
from __future__ import annotations

import re
import subprocess

MAX_ROWS = 20
DIFF_CHARS = 6000
# diff 내용까지 보여 주는 파일(배포·실행 설정). 나머지는 이름과 줄 수만.
CONFIG_PATHS = ("docker-compose.yml", "Dockerfile", "Caddyfile", "*.Caddyfile", "deploy", ".github/workflows",
                "ops_assistant/requirements.txt", "ops_assistant/Dockerfile")


class GitError(Exception):
    pass


class GitRepo:
    def __init__(self, git_dir: str):
        self.git_dir = git_dir

    def run(self, *args: str) -> str:
        cmd = ["git", "-c", f"safe.directory={self.git_dir}", "-c", "core.quotepath=off",
               f"--git-dir={self.git_dir}", *args]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise GitError(f"git 실패 ({type(e).__name__})") from None
        if r.returncode:
            raise GitError("git 기록을 읽지 못함")
        return r.stdout


def _rows(limit: int) -> int:
    if not 1 <= limit <= MAX_ROWS:
        raise ValueError(f"limit는 1~{MAX_ROWS}")
    return limit


def _split(text: str, keys: tuple[str, ...]) -> list[dict]:
    return [dict(zip(keys, line.split("\x1f"))) for line in text.splitlines() if line]


def recent_deploys(repo: GitRepo, limit: int = 5) -> dict:
    out = repo.run("log", "-g", "--date=iso-strict", f"-n{_rows(limit)}", "--format=%h%x1f%gd%x1f%s", "HEAD")
    rows = _split(out, ("commit", "deployed_at", "title"))
    for r in rows:
        m = re.search(r"\{(.*)\}", r["deployed_at"])
        r["deployed_at"] = m.group(1) if m else r["deployed_at"]
    return {"deploys": rows}


def recent_commits(repo: GitRepo, limit: int = 10) -> dict:
    out = repo.run("log", f"-n{_rows(limit)}", "--no-merges", "--format=%h%x1f%cI%x1f%s", "HEAD")
    return {"commits": _split(out, ("commit", "at", "title"))}


def show_commit(repo: GitRepo, commit: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise ValueError("commit은 7~40자리 커밋 번호")
    head = repo.run("show", "-s", "--format=%h%x1f%cI%x1f%s", commit, "--")
    stat = repo.run("show", "-m", "--first-parent", "--stat=120", "--format=", commit, "--")
    diff = repo.run("show", "-m", "--first-parent", "--format=", "--unified=2", commit, "--", *CONFIG_PATHS)
    return {**_split(head, ("commit", "at", "title"))[0], "files": stat[-3000:], "config_diff": diff[:DIFF_CHARS],
            "config_diff_cut": len(diff) > DIFF_CHARS}
