#!/usr/bin/env bash
# 메모리 기록(마크다운). 사용: ssh 서버 "bash -s" < deploy/ops/mem_snapshot.sh > docs/ops/memory-xxx.md
set -euo pipefail
echo "# 메모리 기록 — $(date -u +%Y-%m-%dT%H:%MZ)"
echo
echo '```'
free -m
echo
docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}"
echo '```'
