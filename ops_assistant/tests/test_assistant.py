import time

from starlette.testclient import TestClient

from ops_assistant.assistant import build_app

RAW = {"event_id": "101", "trigger_id": "55", "value": "1", "name": "사이트 실패", "host": "lighthouse",
       "severity": "4", "clock": "1797300000"}


class FakeOrch:
    def __init__(self, fail=False):
        self.events, self.ticks, self.fail = [], 0, fail

    async def handle_event(self, ev):
        self.events.append(ev)
        if self.fail:
            raise RuntimeError("SECRET")

    async def tick(self):
        self.ticks += 1
        raise RuntimeError("SECRET")


def wait_for(cond):
    for _ in range(100):
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_hook_rejects_bad_token():
    o = FakeOrch()
    with TestClient(build_app(o, "tok")) as c:
        for h in ({}, {"X-Ops-Token": "no"}, {"X-Ops-Token": ""}, {"X-Ops-Token": "한글".encode()}):
            assert c.post("/zabbix", json=RAW, headers=h).status_code == 401
    assert o.events == []


def test_hook_rejects_bad_body():
    o = FakeOrch()
    with TestClient(build_app(o, "tok")) as c:
        for body in (b"{", b"[]", b'{"event_id": "1"}', b"\xff"):
            assert c.post("/zabbix", content=body, headers={"X-Ops-Token": "tok"}).status_code == 400
    assert o.events == []


def test_hook_accepts_and_queues():
    o = FakeOrch()
    with TestClient(build_app(o, "tok")) as c:
        assert c.post("/zabbix", json=RAW, headers={"X-Ops-Token": "tok"}).status_code == 202
        assert wait_for(lambda: o.events) and o.events[0].event_id == "101"


def test_healthz():
    with TestClient(build_app(FakeOrch(), "tok")) as c:
        r = c.get("/healthz")
        assert (r.status_code, r.text) == (200, "ok")


def test_errors_are_logged_without_detail_and_loop_survives(caplog):
    o = FakeOrch(fail=True)
    with TestClient(build_app(o, "tok", tick_seconds=0.01)) as c:
        c.post("/zabbix", json=RAW, headers={"X-Ops-Token": "tok"})
        assert wait_for(lambda: o.ticks >= 3 and o.events)
        assert c.get("/healthz").status_code == 200
    assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text


def test_deploy_watch_runs_even_when_orchestrator_tick_fails():
    o, d = FakeOrch(), FakeOrch()
    with TestClient(build_app(o, "tok", tick_seconds=0.01, deploys=d)):
        assert wait_for(lambda: d.ticks >= 2 and o.ticks >= 2)
