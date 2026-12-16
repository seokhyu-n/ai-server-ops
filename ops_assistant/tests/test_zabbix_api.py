import json

import httpx
import pytest

from ops_assistant.settings import load_settings
from ops_assistant.zabbix_api import ZabbixAPI, ZabbixError


def _api(handler, token="t"):
    return ZabbixAPI("http://z/api_jsonrpc.php", token, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_call_sends_jsonrpc_with_bearer():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": [{"hostid": "1"}], "id": 1})

    api = _api(handler, "tok123")
    assert api.call("host.get", {"output": ["hostid"]}) == [{"hostid": "1"}]
    assert seen["auth"] == "Bearer tok123"
    assert seen["body"]["method"] == "host.get" and seen["body"]["jsonrpc"] == "2.0"


def test_auth_error_is_clear_and_hides_token():
    def handler(req):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                         "error": {"code": -32602, "message": "Invalid params.", "data": "Not authorized."}})

    api = _api(handler, "secret-tok")
    with pytest.raises(ZabbixError) as e:
        api.call("problem.get", {})
    assert "Not authorized" in str(e.value) and "secret-tok" not in str(e.value)
    assert "secret-tok" not in repr(api)


def test_connection_error():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(ZabbixError, match="연결"):
        _api(handler).call("host.get", {})


def test_http_error_status():
    with pytest.raises(ZabbixError, match="502"):
        _api(lambda req: httpx.Response(502, text="bad gateway")).call("host.get", {})


def test_settings_requires_token():
    with pytest.raises(SystemExit):
        load_settings({})
    assert load_settings({"ZBX_API_TOKEN": "x"}).zabbix_url.endswith("/api_jsonrpc.php")
