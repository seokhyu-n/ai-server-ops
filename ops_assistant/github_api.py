"""GitHub REST 클라이언트: 이슈·라벨·workflow_dispatch. 오류는 모두 GitHubError로, 토큰은 오류에 넣지 않는다."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

API = "https://api.github.com"


class GitHubError(Exception):
    """status: GitHub이 답한 코드. 답을 못 받았으면 None(요청이 실행됐는지 모름)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class GitHub:
    def __init__(self, repo: str, token: str, client: httpx.Client | None = None, timeout: float = 15.0):
        self.repo = repo
        self._token = token
        self._client = client or httpx.Client(timeout=timeout)

    def __repr__(self) -> str:
        return f"GitHub(repo={self.repo!r})"

    def _send(self, method: str, path: str, *, ok404: bool = False, params: dict | None = None,
              body: dict | None = None) -> httpx.Response:
        path = f"/repos/{self.repo}{path}"
        try:
            r = self._client.request(method, API + path, params=params, json=body, headers={
                "Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"})
        except httpx.HTTPError as e:
            raise GitHubError(f"GitHub API 오류: 연결 실패({type(e).__name__}) {method} {path}") from None
        if not r.is_success and not (ok404 and r.status_code == 404):
            raise GitHubError(f"GitHub API 오류: {r.status_code} {method} {path}", status=r.status_code)
        return r

    @staticmethod
    def _json(r: httpx.Response, kind: type) -> Any:
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, kind):
            raise GitHubError(f"GitHub API 오류: 알 수 없는 응답 {r.request.method} {r.request.url.path}")
        return data

    def open_issue(self, title: str, body: str, labels: list[str]) -> int:
        data = self._json(self._send("POST", "/issues", body={"title": title, "body": body, "labels": labels}), dict)
        if not isinstance(data.get("number"), int):
            raise GitHubError("GitHub API 오류: 이슈 번호 없음")
        return data["number"]

    def comment(self, number: int, body: str) -> None:
        self._send("POST", f"/issues/{number}/comments", body={"body": body})

    def close(self, number: int) -> None:
        self._send("PATCH", f"/issues/{number}", body={"state": "closed"})

    def reopen(self, number: int) -> None:
        self._send("PATCH", f"/issues/{number}", body={"state": "open"})

    def add_labels(self, number: int, labels: list[str]) -> None:
        self._send("POST", f"/issues/{number}/labels", body={"labels": labels})

    def remove_label(self, number: int, label: str) -> None:
        """없는 라벨이면 아무 일도 없다."""
        self._send("DELETE", f"/issues/{number}/labels/{quote(label, safe='')}", ok404=True)

    def _pages(self, path: str, params: dict):
        page = 1
        while True:
            r = self._send("GET", path, params={**params, "per_page": 100, "page": page})
            yield from self._json(r, list)
            if "next" not in r.links:
                return
            page += 1

    def label_actor(self, number: int, label: str) -> str | None:
        """지금 label이 붙어 있으면 마지막으로 단 사람의 login(모르면 ""), 안 붙어 있으면 None."""
        issue = self._json(self._send("GET", f"/issues/{number}"), dict)
        if label not in {x.get("name") for x in issue.get("labels", [])}:
            return None
        actor = ""
        for e in self._pages(f"/issues/{number}/events", {}):  # 오래된 것부터 온다 — 끝까지 읽어야 마지막을 안다
            if (e.get("label") or {}).get("name") == label:
                if e.get("event") == "labeled":
                    actor = (e.get("actor") or {}).get("login") or ""
                elif e.get("event") == "unlabeled":
                    actor = ""
        return actor

    def labeled_issues(self, label: str) -> list[int]:
        """label이 붙은 열린 이슈 번호(PR 제외)."""
        return [i["number"] for i in self._pages("/issues", {"labels": label, "state": "open"})
                if "pull_request" not in i]

    def issue_open(self, number: int) -> bool:
        return self._json(self._send("GET", f"/issues/{number}"), dict).get("state") == "open"

    def dispatch(self, workflow: str, ref: str, inputs: dict[str, str]) -> None:
        self._send("POST", f"/actions/workflows/{workflow}/dispatches", body={"ref": ref, "inputs": inputs})
