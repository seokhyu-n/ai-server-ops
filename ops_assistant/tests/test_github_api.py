import json

import httpx
import pytest

from ops_assistant.github_api import GitHub, GitHubError


def gh(handler):
    return GitHub("me/repo", "SECRET", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_open_issue_returns_number_and_sends_labels():
    seen = {}

    def h(r):
        seen.update(path=r.url.path, auth=r.headers["Authorization"], body=json.loads(r.content))
        return httpx.Response(201, json={"number": 7})

    assert gh(h).open_issue("제목", "본문", ["ops-incident"]) == 7
    assert seen == {"path": "/repos/me/repo/issues", "auth": "Bearer SECRET",
                    "body": {"title": "제목", "body": "본문", "labels": ["ops-incident"]}}


def test_comment_close_reopen_labels():
    seen = []

    def h(r):
        seen.append((r.method, r.url.path, json.loads(r.content) if r.content else None))
        return httpx.Response(200, json={})

    g = gh(h)
    g.comment(7, "글")
    g.close(7)
    g.reopen(7)
    g.add_labels(7, ["handed-off"])
    g.remove_label(7, "approve")
    base = "/repos/me/repo/issues/7"
    assert seen == [("POST", base + "/comments", {"body": "글"}), ("PATCH", base, {"state": "closed"}),
                    ("PATCH", base, {"state": "open"}), ("POST", base + "/labels", {"labels": ["handed-off"]}),
                    ("DELETE", base + "/labels/approve", None)]


def test_remove_label_already_gone_is_ok():
    gh(lambda r: httpx.Response(404, json={})).remove_label(7, "approve")


def _approval(labels, pages):
    def h(r):
        if r.url.path.endswith("/events"):
            page = int(r.url.params.get("page", "1"))
            headers = {"Link": f'<https://api.github.com{r.url.path}?per_page=100&page={page + 1}>; rel="next"'} \
                if page < len(pages) else {}
            return httpx.Response(200, json=pages[page - 1], headers=headers)
        return httpx.Response(200, json={"labels": [{"name": n} for n in labels]})
    return gh(h)


def _lab(who, name="approve", event="labeled"):
    return {"event": event, "label": {"name": name}, "actor": {"login": who}}


def test_approval_actor_from_last_labeled_event():
    g = _approval(["approve"], [[_lab("me"), _lab("me", event="unlabeled"), _lab("other"), _lab("me", name="x")]])
    assert g.label_actor(7, "approve") == "other"


def test_approval_actor_reads_all_event_pages():
    assert _approval(["approve"], [[_lab("me")], [_lab("other")]]).label_actor(7, "approve") == "other"


def test_approval_actor_none_when_label_removed():
    assert _approval(["ops-incident"], [[_lab("me"), _lab("me", event="unlabeled")]]).label_actor(7, "approve") is None


def test_approval_actor_deleted_account_is_not_owner():
    assert _approval(["approve"], [[{**_lab("x"), "actor": None}]]).label_actor(7, "approve") == ""


def test_dispatch_posts_inputs():
    seen = {}

    def h(r):
        seen.update(path=r.url.path, body=json.loads(r.content))
        return httpx.Response(204)

    gh(h).dispatch("ops-action.yml", "main", {"action": "restart:wiki-app", "issue": "7"})
    assert seen == {"path": "/repos/me/repo/actions/workflows/ops-action.yml/dispatches",
                    "body": {"ref": "main", "inputs": {"action": "restart:wiki-app", "issue": "7"}}}


def test_error_hides_token():
    def down(r):
        raise httpx.ConnectError("SECRET host")

    for h in (lambda r: httpx.Response(401, json={"message": "Bad SECRET"}), down):
        g = gh(h)
        with pytest.raises(GitHubError) as e:
            g.comment(7, "x")
        assert "SECRET" not in str(e.value) and "SECRET" not in repr(e.value) and "SECRET" not in repr(g)
        assert "POST /repos/me/repo/issues/7/comments" in str(e.value)


def test_unexpected_body_is_github_error():
    with pytest.raises(GitHubError):
        gh(lambda r: httpx.Response(201, text="<html>")).open_issue("t", "b", [])


def test_error_carries_status():
    def down(r):
        raise httpx.ConnectTimeout("x")

    for h, want in ((lambda r: httpx.Response(403, json={}), 403), (down, None)):
        with pytest.raises(GitHubError) as e:
            gh(h).dispatch("w.yml", "main", {})
        assert e.value.status == want


def test_label_actor_resets_when_owner_removed_it():
    # 주인이 뗀 뒤 목록에만 아직 남아 보이는 순간: 옛 "붙임"을 승인으로 보지 않는다
    assert _approval(["approve"], [[_lab("me"), _lab("me", event="unlabeled")]]).label_actor(7, "approve") == ""


def test_labeled_issues_skips_pull_requests_and_reads_all_pages():
    seen = []

    def h(r):
        seen.append(dict(r.url.params))
        if r.url.params.get("page") == "1":
            return httpx.Response(200, json=[{"number": 7}, {"number": 8, "pull_request": {}}],
                                  headers={"Link": '<https://api.github.com/x?page=2>; rel="next"'})
        return httpx.Response(200, json=[{"number": 9}])

    assert gh(h).labeled_issues("rediagnose") == [7, 9]
    assert seen[0] == {"labels": "rediagnose", "state": "open", "per_page": "100", "page": "1"}


def test_issue_open():
    assert gh(lambda r: httpx.Response(200, json={"state": "open"})).issue_open(7) is True
    assert gh(lambda r: httpx.Response(200, json={"state": "closed"})).issue_open(7) is False
