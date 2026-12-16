"""환경 변수에서 설정을 읽는다. 값(토큰)은 어디에도 찍지 않는다."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

DEFAULT_ZBX_URL = "http://zabbix-web:8080/api_jsonrpc.php"


@dataclass(frozen=True)
class Settings:
    zabbix_url: str
    api_token: str = field(repr=False)
    host_name: str = "lighthouse"
    wiki_host: str = ""
    mcp_token: str = field(default="", repr=False)


def load_settings(env: Mapping[str, str]) -> Settings:
    token = env.get("ZBX_API_TOKEN", "").strip()
    if not token:
        raise SystemExit("ZBX_API_TOKEN 없음 — 서버 ~/ops/.env 에 읽기 전용 사용자 토큰을 넣으세요.")
    return Settings(
        zabbix_url=env.get("ZBX_URL", "").strip() or DEFAULT_ZBX_URL,
        api_token=token,
        host_name=env.get("ZBX_HOST_NAME", "").strip() or "lighthouse",
        wiki_host=env.get("WIKI_HOST", "").strip(),
        mcp_token=env.get("MCP_TOKEN", "").strip(),
    )


DEFAULT_ACTIONS = ("restart:wiki-app",)


@dataclass(frozen=True)
class OpsConfig:
    """총괄(3단계) 설정."""
    gh_repo: str
    gh_owner: str
    gh_token: str = field(repr=False)
    hook_token: str = field(repr=False)
    site_host: str
    site_text: str
    allowed_actions: tuple[str, ...] = DEFAULT_ACTIONS
    state_path: str = "/data/state/incidents.sqlite3"
    diag_daily_limit: int = 20
    dedupe_seconds: int = 30 * 60        # 같은 트리거가 다시 오면 같은 장애로 보는 시간
    group_seconds: int = 5 * 60          # 같은 호스트의 다른 경보를 첫 장애에 묶는 시간
    remind_first_seconds: int = 60 * 60  # 안 풀린 채 이만큼 지나면 주인을 다시 부른다
    remind_every_seconds: int = 240 * 60  # 그 뒤로는 이 간격으로


def _minutes(env: Mapping[str, str], key: str, default: int) -> int:
    """분 단위 환경 변수 → 초."""
    raw = (env.get(key) or "").strip() or str(default)
    if not (raw.isascii() and raw.isdecimal() and 1 <= int(raw) <= 10080):
        raise SystemExit(f"{key}은(는) 1~10080 사이의 정수(분)여야 합니다.")
    return int(raw) * 60


def load_ops_config(env: Mapping[str, str]) -> OpsConfig:
    v = {}
    for k in ("GH_TOKEN", "GH_REPO", "GH_OWNER", "OPS_HOOK_TOKEN", "SITE_HOST", "SITE_TEXT"):
        v[k] = (env.get(k) or "").strip()
        if not v[k]:
            raise SystemExit(f"{k} 없음 — 서버 ~/ops/.env 에 넣으세요.")
    if len([p for p in v["GH_REPO"].split("/") if p]) != 2:
        raise SystemExit("GH_REPO 형식 오류 — owner/name 이어야 합니다.")
    actions = tuple(a.strip() for a in (env.get("ALLOWED_ACTIONS") or "").split(",") if a.strip()) or DEFAULT_ACTIONS
    if any("caddy" in a.lower() for a in actions):
        raise SystemExit("ALLOWED_ACTIONS에 앞단 Caddy는 넣을 수 없습니다(사람이 직접).")
    limit = (env.get("DIAG_DAILY_LIMIT") or "").strip() or "20"
    if not limit.isdecimal():
        raise SystemExit("DIAG_DAILY_LIMIT은 0 이상의 정수여야 합니다.")
    return OpsConfig(gh_repo=v["GH_REPO"], gh_owner=v["GH_OWNER"], gh_token=v["GH_TOKEN"],
                     hook_token=v["OPS_HOOK_TOKEN"], site_host=v["SITE_HOST"], site_text=v["SITE_TEXT"],
                     allowed_actions=actions, diag_daily_limit=int(limit),
                     dedupe_seconds=_minutes(env, "DEDUPE_MINUTES", 30),
                     group_seconds=_minutes(env, "GROUP_MINUTES", 5),
                     remind_first_seconds=_minutes(env, "REMIND_FIRST_MINUTES", 60),
                     remind_every_seconds=_minutes(env, "REMIND_EVERY_MINUTES", 240),
                     state_path=(env.get("STATE_PATH") or "").strip() or "/data/state/incidents.sqlite3")
