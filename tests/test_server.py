import socket
import threading
import time

import anyio
import httpx
import pytest
import uvicorn
from mcp.client.client import Client

from qqmail_mcp import server as srv
from qqmail_mcp.config import ConfigError, MailConfig, ServerConfig
from qqmail_mcp.mail import MailError

TOKEN = "t" * 32


@pytest.fixture(scope="module")
def base_url():
    mp = pytest.MonkeyPatch()
    mp.setattr(srv.QQMailClient, "list_folders", lambda self: [{"name": "已发送", "flags": []}])

    def get_message(self, folder, uid, max_chars):
        raise MailError(f"No message with UID {uid} in {folder!r}.")

    mp.setattr(srv.QQMailClient, "get_message", get_message)
    app = srv.create_app(
        MailConfig(address="me@qq.com", auth_code="secret-code"),
        ServerConfig(host="127.0.0.1", auth_token=TOKEN),
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(5)
    mp.undo()


def test_rejects_without_secret(base_url):
    assert httpx.get(f"{base_url}/healthz").text == "ok"
    for path in ["/mcp", "/wrong/mcp", f"/{TOKEN[:-1]}/mcp"]:
        r = httpx.post(base_url + path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 404, path
    r = httpx.post(f"{base_url}/mcp", headers={"Authorization": "Bearer nope"}, json={})
    assert r.status_code == 404


def test_mcp_roundtrip_via_secret_path(base_url):
    async def go():
        async with Client(f"{base_url}/{TOKEN}/mcp") as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == {"list_folders", "list_messages", "search_messages", "get_message", "send_message"}
            assert tools["get_message"].annotations.read_only_hint is True
            assert tools["send_message"].annotations.destructive_hint is True

            res = await client.call_tool("list_folders", {})
            assert not res.is_error
            assert res.structured_content == {"folders": [{"name": "已发送", "flags": []}]}

            res = await client.call_tool("get_message", {"uid": 42})
            assert res.is_error
            assert "No message with UID 42" in res.content[0].text

    anyio.run(go)


def test_bearer_header_also_works(base_url):
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
            async with Client(streamable_http_client(f"{base_url}/mcp", http_client=http)) as client:
                assert (await client.call_tool("list_folders", {})).structured_content["folders"]

    anyio.run(go)


def test_send_tool_hidden_when_disabled():
    mcp = srv.build_server(srv.QQMailClient(MailConfig(address="a@qq.com", auth_code="x", enable_send=False)))
    names = {t.name for t in anyio.run(mcp.list_tools)}
    assert "send_message" not in names and "get_message" in names


def test_config_requires_token(monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("MCP_ALLOW_NO_AUTH", raising=False)
    with pytest.raises(ConfigError, match="MCP_AUTH_TOKEN"):
        ServerConfig.from_env()
    monkeypatch.setenv("MCP_AUTH_TOKEN", "short")
    with pytest.raises(ConfigError, match="too short"):
        ServerConfig.from_env()
    monkeypatch.setenv("QQMAIL_ADDRESS", "a@qq.com")
    monkeypatch.setenv("QQMAIL_AUTH_CODE", "abcd")
    assert "abcd" not in repr(MailConfig.from_env())
