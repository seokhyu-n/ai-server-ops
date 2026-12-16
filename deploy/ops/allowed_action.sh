#!/usr/bin/env bash
# 서버에서 할 수 있는 조치의 전부. ops-action.yml이 SSH로 이 스크립트만 부른다.
# 앞단 Caddy는 넣지 않는다(떨어지면 접속 길 전체가 끊김).
set -euo pipefail
if [ "$#" -ne 1 ]; then echo "사용법: allowed_action.sh <조치>"; exit 2; fi
case "$1" in
  restart:wiki-app)
    docker restart wiki-app
    docker inspect -f '{{.State.Status}}' wiki-app
    ;;
  *) echo "허용 안 된 조치: $1"; exit 2 ;;
esac
