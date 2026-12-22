"""Regression tests for PR #6 API, tunnel, ExtensionBridge, gateway, dashboard, and LDAP security fixes."""

from __future__ import annotations

import asyncio
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


class TestAPIServerSecurity:
    def test_resolve_session_file_rejects_globs_and_traversal(self, tmp_path):
        from tokenade.core.api.server import APIServerConfig, TokenadeAPIServer

        (tmp_path / "alpha.tokenade").write_text("{}", encoding="utf-8")
        srv = TokenadeAPIServer(APIServerConfig(sessions_dir=str(tmp_path)))
        assert srv._resolve_session_file("*") is None
        assert srv._resolve_session_file("../alpha") is None
        assert srv._resolve_session_file("a?pha") is None
        assert srv._resolve_session_file("alpha") == (tmp_path / "alpha.tokenade").resolve()

    def test_cors_honors_explicit_allowlist(self, tmp_path):
        from tokenade.core.api.server import APIServerConfig, TokenadeAPIServer

        srv = TokenadeAPIServer(
            APIServerConfig(sessions_dir=str(tmp_path), cors_origins=["https://app.example"])
        )
        ok = srv._json_response({}, request=SimpleNamespace(headers={"Origin": "https://app.example"}))
        bad = srv._json_response({}, request=SimpleNamespace(headers={"Origin": "https://evil.example"}))
        assert ok.headers["Access-Control-Allow-Origin"] == "https://app.example"
        assert "Access-Control-Allow-Origin" not in bad.headers

    @pytest.mark.asyncio
    async def test_sync_endpoints_require_auth_when_api_key_set(self, aiohttp_client, tmp_path):
        from tokenade.core.api.server import APIServerConfig, TokenadeAPIServer

        srv = TokenadeAPIServer(APIServerConfig(sessions_dir=str(tmp_path), api_key="topsecret"))
        client = await aiohttp_client(srv.create_app())
        assert (await client.get("/api/sync")).status == 401
        assert (await client.post("/api/sync/run")).status == 401
        assert (await client.get("/api/does-not-exist")).status in (404, 405)


class TestTunnelSecurity:
    def test_ssh_reverse_strips_proxy_auth_and_blocks_echo_file_url(self):
        from tokenade.core.tunnel.ssh_reverse import TokenGatedEgressProxy

        proxy = TokenGatedEgressProxy(consumer_tokens={"tok123"}, snapshot_values={})
        raw = (
            b"GET http://example.com/ HTTP/1.1\r\n"
            b"Host: example.com\r\n"
            b"Proxy-Authorization: Bearer tok123\r\n\r\n"
        )
        stripped = proxy._strip_proxy_auth(raw)
        assert b"Proxy-Authorization" not in stripped
        assert b"Host: example.com" in stripped

        written = bytearray()

        class _Writer:
            def write(self, data):
                written.extend(data)

            async def drain(self):
                pass

        asyncio.run(proxy._serve_echo(_Writer(), "http://tokenade.echo/?url=file:///etc/passwd"))
        assert b"403 Forbidden" in written
        written.clear()
        asyncio.run(proxy._serve_echo(_Writer(), "http://tokenade.echo/?url=http://127.0.0.1:80/"))
        assert b"403 Forbidden" in written

        # Even with allow_private_echo=True (used by local loopback tests), non-http schemes stay blocked.
        local_proxy = TokenGatedEgressProxy(consumer_tokens={"tok123"}, snapshot_values={}, allow_private_echo=True)
        written.clear()
        asyncio.run(local_proxy._serve_echo(_Writer(), "http://tokenade.echo/?url=file:///etc/passwd"))
        assert b"403 Forbidden" in written

    def test_relay_assigns_unique_opaque_consumer_ids(self):
        from tokenade.core.tunnel.relay import RelayServer

        async def _run():
            relay = RelayServer()
            sent = []

            async def _fake_send(ws, frame):
                sent.append((ws, frame))

            relay._send = _fake_send

            class _WS:
                def __init__(self, msgs):
                    self._msgs = msgs

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if not self._msgs:
                        raise StopAsyncIteration
                    return self._msgs.pop(0)

            ws1 = _WS([json.dumps({"t": "hello", "role": "consumer", "remote_ref": "r", "token": "secret-tok-1"})])
            ws2 = _WS([json.dumps({"t": "hello", "role": "consumer", "remote_ref": "r", "token": ""})])
            await relay._connection(ws1)
            await relay._connection(ws2)
            assert ws1._consumer_id != "anon"
            assert "secret-tok" not in ws1._consumer_id
            assert ws1._consumer_id != ws2._consumer_id

        asyncio.run(_run())


class TestExtensionBridgeSecurity:
    def test_origin_allowlist_and_auth_token(self):
        from tokenade.core.proxy.extension_bridge import ExtensionBridge

        bridge = ExtensionBridge(auth_token="tok-xyz")
        assert bridge._is_allowed_origin("chrome-extension://abcdef")
        assert bridge._is_allowed_origin("http://127.0.0.1:9222")
        assert not bridge._is_allowed_origin("https://evil.example")
        assert not bridge._is_authorized(SimpleNamespace(request_headers={}))
        assert bridge._is_authorized(SimpleNamespace(request_headers={"Authorization": "Bearer tok-xyz"}))


class TestGatewayAndDashboardSecurity:
    def test_gateway_rejects_oversized_content_length(self):
        from tokenade.core.gateway.server import GatewayControlPlane

        routing_cfg = SimpleNamespace(
            switch_interval_seconds=0,
            health_check_interval_seconds=0,
            strategy="sticky",
        )
        cp = GatewayControlPlane(MagicMock(), routing_cfg, [])
        handler_cls = cp.make_handler()
        h = handler_cls.__new__(handler_cls)
        h.headers = {"Content-Length": str(2 * 1024 * 1024)}
        h.rfile = io.BytesIO(b"")
        with pytest.raises(ValueError, match="too large"):
            h._read_json()

    def test_dashboard_rejects_empty_password_login(self):
        from tokenade.core.dashboard.server_enhanced import DashboardConfig, DashboardHandler

        h = DashboardHandler.__new__(DashboardHandler)
        h.dashboard = SimpleNamespace(
            config=DashboardConfig(username="admin", password="", require_auth=True),
            _auth_tokens={},
        )
        sent = {}
        h._send_json = lambda payload, status=200: sent.update({"payload": payload, "status": status})
        h._handle_login({"username": "admin", "password": ""})
        assert sent["status"] == 401


class TestLDAPEscaping:
    def test_authenticate_escapes_username_filter(self):
        from tokenade.core.security.audit import LDAPAuthenticator, LDAPConfig

        fake_conv = SimpleNamespace(escape_filter_chars=lambda s: f"ESC<{s}>")
        fake_ldap3 = SimpleNamespace(
            ALL="ALL",
            Server=MagicMock(),
            Connection=MagicMock(),
            utils=SimpleNamespace(conv=fake_conv),
        )
        conn_inst = MagicMock()
        conn_inst.entries = []
        fake_ldap3.Connection.return_value = conn_inst

        with patch.dict(sys.modules, {"ldap3": fake_ldap3, "ldap3.utils": fake_ldap3.utils, "ldap3.utils.conv": fake_conv}):
            auth = LDAPAuthenticator(LDAPConfig(server="ldap://example", bind_dn="cn=bind", bind_password="pw"))
            auth._ldap3_available = True
            assert auth.authenticate("admin)(|(uid=*", "pw") is False
        sent_filter = conn_inst.search.call_args.kwargs["search_filter"]
        assert "ESC<admin)(|(uid=*>" in sent_filter
