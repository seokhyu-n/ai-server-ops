#!/usr/bin/env bash
# 서버에 2GB 스왑을 켠다. 이미 스왑이 있으면 아무것도 안 한다(멱등). sudo로 실행.
set -euo pipefail
if swapon --show=NAME --noheadings | grep -q .; then echo "스왑 이미 있음"; swapon --show; exit 0; fi
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
fi
swapon /swapfile
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl -q vm.swappiness=10
echo 'vm.swappiness=10' > /etc/sysctl.d/99-ops-swap.conf
echo "스왑 2GB 켬"
free -m
