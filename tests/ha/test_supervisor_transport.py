"""How the integration reaches the Supervisor.

HA 2026.12+ connects Core to the Supervisor over a Unix socket that identifies
it, and the Supervisor raises a Repairs issue (breaking in 2027.6) when Core's
token is used over TCP. The bridge must use Core's connection: no token, and
ingress traffic on the same session. HA 2026.11 has no socket helper, so the
bridge falls back to TCP + SUPERVISOR_TOKEN there, as Core itself does.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

pytest.importorskip("homeassistant")

from homeassistant.helpers import llm as ha_llm  # noqa: E402

import custom_components.esphome_mcp_bridge.llm as bridge  # noqa: E402
from esphome_mcp_client import ESPHomeMCPError  # noqa: E402

SLUG = "5c53de3b_esphome"
ADDONS = {"result": "ok", "data": {"addons": [
    {"slug": SLUG, "name": "ESPHome Device Builder", "version": "2026.12.2", "state": "started"},
]}}
INGRESS_INFO = {"result": "ok", "data": {"ingress_entry": "/api/hassio_ingress/tok123"}}
DIRECT_INFO = {"result": "ok", "data": {"hostname": "5c53de3b-esphome", "ingress_port": 6052}}

CTX = ha_llm.LLMContext(platform="test", context=None, language=None, assistant=None, device_id=None)


@dataclass
class FakeConnection:
    """Shape of Core 2026.12's hassio.handler.SupervisorConnection."""

    session: aiohttp.ClientSession
    base_url: URL
    unix_socket: Path | None = None

    @property
    def auth_headers(self) -> dict[str, str]:
        if self.unix_socket is not None:
            return {}
        return {"Authorization": "Bearer from-env"}


class FakeHass:
    def __init__(self):
        self.data: dict = {}


@pytest.fixture
async def supervisor_socket(tmp_path):
    """A fake Supervisor on a Unix socket; yields (session, socket, seen auth)."""
    seen: list = []
    info = {"body": INGRESS_INFO}

    def recorded(payload):
        async def handler(request: web.Request) -> web.Response:
            seen.append(request.headers.get("Authorization"))
            return web.json_response(payload() if callable(payload) else payload)

        return handler

    app = web.Application()
    app.router.add_get("/addons", recorded(ADDONS))
    app.router.add_get(f"/addons/{SLUG}/info", recorded(lambda: info["body"]))
    app.router.add_post("/ingress/session", recorded({"result": "ok", "data": {"session": "sess"}}))
    runner = web.AppRunner(app)
    await runner.setup()
    sock = tmp_path / "supervisor.sock"
    await web.UnixSite(runner, str(sock)).start()
    session = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock)))
    try:
        yield session, sock, seen, info
    finally:
        await session.close()
        await runner.cleanup()


@pytest.fixture
def ha_session(monkeypatch):
    sentinel = object()  # HA's ordinary (TCP) client session
    monkeypatch.setattr(bridge, "async_get_clientsession", lambda hass: sentinel)
    return sentinel


def test_uses_core_helper_when_available():
    handler = pytest.importorskip("homeassistant.components.hassio.handler")
    assert bridge.get_supervisor_connection is getattr(handler, "get_supervisor_connection", None)


async def test_socket_sends_no_token_and_carries_ingress(monkeypatch, supervisor_socket, ha_session):
    session, sock, seen, _ = supervisor_socket
    conn = FakeConnection(session, URL("http://localhost"), sock)
    monkeypatch.setattr(bridge, "get_supervisor_connection", lambda hass: conn)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)

    used, dash, slug = await bridge._async_connection(FakeHass(), None, "user-1")

    assert slug == SLUG
    assert used is session  # ingress goes over the socket session, not HA's
    assert dash.base_url == "http://localhost/ingress/tok123"
    assert dash.headers == {"Cookie": "ingress_session=sess"}
    assert seen == [None, None, None]  # /addons, /info, /ingress/session: no token


async def test_direct_target_uses_ha_session(monkeypatch, supervisor_socket, ha_session):
    session, sock, _, info = supervisor_socket
    info["body"] = DIRECT_INFO
    conn = FakeConnection(session, URL("http://localhost"), sock)
    monkeypatch.setattr(bridge, "get_supervisor_connection", lambda hass: conn)

    used, dash, _ = await bridge._async_connection(FakeHass(), SLUG, "user-1")

    assert used is ha_session  # a container hostname is not reachable via the socket
    assert dash.base_url == "http://5c53de3b-esphome:6052"


async def test_list_addons_over_socket(monkeypatch, supervisor_socket):
    session, sock, seen, _ = supervisor_socket
    conn = FakeConnection(session, URL("http://localhost"), sock)
    monkeypatch.setattr(bridge, "get_supervisor_connection", lambda hass: conn)

    tool = bridge.ListAddonsTool()
    result = await tool.async_call(
        FakeHass(), ha_llm.ToolInput(tool_name=tool.name, tool_args={}), CTX
    )

    assert result.data["default_slug"] == SLUG
    assert set(seen) == {None}


def test_tcp_connection_on_new_core_uses_its_headers(monkeypatch):
    """2026.12 without a socket: Core's connection still sends the token."""
    sentinel = object()
    conn = FakeConnection(sentinel, URL("http://supervisor"))
    monkeypatch.setattr(bridge, "get_supervisor_connection", lambda hass: conn)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "from-env")

    client, used = bridge._supervisor(FakeHass())

    assert used is sentinel
    assert client._headers == {"Authorization": "Bearer from-env"}


def test_old_core_falls_back_to_token(monkeypatch, ha_session):
    monkeypatch.setattr(bridge, "get_supervisor_connection", None)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")

    client, used = bridge._supervisor(FakeHass())

    assert used is ha_session
    assert client._headers == {"Authorization": "Bearer tok"}


async def test_no_supervisor_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(bridge, "get_supervisor_connection", None)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)

    with pytest.raises(ESPHomeMCPError, match="running under the Supervisor"):
        bridge._supervisor(FakeHass())
    tool = bridge.ListAddonsTool()
    result = await tool.async_call(
        FakeHass(), ha_llm.ToolInput(tool_name=tool.name, tool_args={}), CTX
    )
    assert result.error is True
