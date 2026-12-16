"""테스트용 가짜 Zabbix: 메서드 이름 → 돌려줄 값. 부른 기록을 calls에 쌓는다."""
from typing import Any


class FakeZabbix:
    def __init__(self, data: dict[str, Any] | None = None):
        self.data = data or {}
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict) -> Any:
        self.calls.append((method, params))
        v = self.data.get(method, [])
        return v(params) if callable(v) else v
