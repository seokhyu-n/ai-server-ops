"""Zabbix 7 JSON-RPC 클라이언트 (Bearer 토큰). 오류는 모두 ZabbixError로, 토큰은 오류에 넣지 않는다."""
from __future__ import annotations

import itertools
from typing import Any

import httpx


class ZabbixError(Exception):
    pass


class ZabbixAPI:
    def __init__(self, url: str, token: str, client: httpx.Client | None = None, timeout: float = 10.0):
        self.url = url
        self._token = token
        self._client = client or httpx.Client(timeout=timeout)
        self._ids = itertools.count(1)

    def __repr__(self) -> str:
        return f"ZabbixAPI(url={self.url!r})"

    def call(self, method: str, params: dict) -> Any:
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": next(self._ids)}
        try:
            r = self._client.post(self.url, json=body, headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json-rpc"})
        except httpx.HTTPError as e:
            raise ZabbixError(f"Zabbix API 오류: 연결 실패 ({type(e).__name__})") from None
        if r.status_code != 200:
            raise ZabbixError(f"Zabbix API 오류: HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise ZabbixError("Zabbix API 오류: JSON이 아닌 응답") from None
        if "error" in data:
            err = data["error"] or {}
            msg = f"Zabbix API 오류: {err.get('message', '?')} ({err.get('data', '')})"
            raise ZabbixError(msg.replace(self._token, "***") if self._token else msg)
        return data.get("result")
