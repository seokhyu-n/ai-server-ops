"""서버 셸 스크립트를 테스트에서 돌린다. Windows에서는 WSL이 아니라 Git Bash를 쓴다."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_GIT = Path(r"C:\Program Files\Git\bin\bash.exe")
BASH = str(_GIT) if _GIT.exists() else shutil.which("bash")


def run(script: str, *args: str, env: dict | None = None, path_first: Path | None = None):
    e = {**os.environ, **(env or {})}
    if path_first:
        e["PATH"] = str(path_first) + os.pathsep + e["PATH"]
    return subprocess.run([BASH, (ROOT / script).as_posix(), *args], env=e, capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
