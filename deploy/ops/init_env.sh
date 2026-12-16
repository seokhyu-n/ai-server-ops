#!/usr/bin/env bash
# ~/ops/.env 가 없으면 만들고, 있으면 OPS_HOOK_TOKEN만 비었을 때 채운다(다른 줄은 그대로). 값은 화면에 찍지 않는다.
set -euo pipefail
f="$HOME/ops/.env"
umask 077
if [ -f "$f" ]; then
  if grep -q '^OPS_HOOK_TOKEN=.' "$f"; then echo "이미 있음: ~/ops/.env (그대로 둠)"; exit 0; fi
  t=$(mktemp "$HOME/ops/.env.XXXXXX")
  grep -v '^OPS_HOOK_TOKEN=' "$f" > "$t" || true
  echo "OPS_HOOK_TOKEN=$(openssl rand -hex 24)" >> "$t"
  chmod 600 "$t"
  mv "$t" "$f"
  echo "더함: ~/ops/.env 의 OPS_HOOK_TOKEN (다른 줄은 그대로)"
  exit 0
fi
mkdir -p "$HOME/ops"
gid=$(getent group docker | cut -d: -f3)
host=$(grep -s '^WIKI_HOST=' "$HOME/wiki/.env" | cut -d= -f2- || true)
{
  echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
  echo "MCP_TOKEN=$(openssl rand -hex 24)"
  echo "OPS_HOOK_TOKEN=$(openssl rand -hex 24)"
  echo "DOCKER_GID=$gid"
  echo "ZBX_API_TOKEN="
  echo "ZBX_ADMIN_TOKEN="
  echo "ZBX_HOST_NAME=lighthouse"
  echo "WIKI_HOST=$host"
  echo "LLM_PROVIDER="
  echo "ANTHROPIC_API_KEY="
  echo "LLM_BASE_URL="
  echo "LLM_MODEL="
  echo "LLM_API_KEY="
  echo "GH_TOKEN="
  echo "GH_REPO="
  echo "GH_OWNER="
} > "$f"
chmod 600 "$f"
echo "만듦: ~/ops/.env (ZBX_*·LLM·GH_* 는 비어 있음 — 직접 넣기)"
