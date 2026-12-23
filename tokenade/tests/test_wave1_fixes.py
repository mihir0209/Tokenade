"""Regression tests for Wave 1 critical bug fixes and security hardening."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestTunnelWave1Fixes:
    def test_origin_blocks_private_dial_and_file_echo_by_default(self):
        from tokenade.core.tunnel.origin import OriginEndpoint

        origin = OriginEndpoint("ws://127.0.0.1:9999", "ref", consumer_tokens={"tok"})
        sent = []

        async def _fake_send(frame):
            sent.append(frame)

        origin._send = _fake_send
        origin._approved.add("c1")

        async def _run():
            await origin._on_open({"consumer": "c1", "stream": 1, "host": "127.0.0.1", "port": 22})
            assert sent[-1]["t"] == "refused"
            assert sent[-1]["reason"] == "blocked target"

            body, err = await origin._fetch_echo("file:///etc/passwd")
            assert body is None and err == "blocked URL"

            body2, err2 = await origin._fetch_echo("http://127.0.0.1:80/")
            assert body2 is None and err2 == "blocked URL"

        asyncio.run(_run())

    def test_ssh_proxy_blocks_private_connect_and_closes_live_oracle(self):
        from tokenade.core.tunnel.ssh_reverse import TokenGatedEgressProxy

        proxy = TokenGatedEgressProxy(consumer_tokens={"tok"})
        fake_live = MagicMock()
        proxy._live = fake_live
        written = bytearray()

        class _Reader:
            async def readuntil(self, _sep):
                return (
                    b"CONNECT 127.0.0.1:22 HTTP/1.1\r\n"
                    b"Host: 127.0.0.1:22\r\n"
                    b"Proxy-Authorization: Bearer tok\r\n\r\n"
                )

        class _Writer:
            def write(self, data):
                written.extend(data)

            async def drain(self):
                pass

        async def _run():
            await proxy._handle(_Reader(), _Writer())
            assert b"403 Forbidden" in written
            await proxy.aclose()
            fake_live.stop.assert_called_once()

        asyncio.run(_run())

    def test_ssh_reverse_runner_full_duplex_no_deadlock(self):
        from tokenade.core.tunnel.ssh_reverse import AsyncProxyRunner, TokenGatedEgressProxy

        async def _run():
            proxy = TokenGatedEgressProxy(
                consumer_tokens={"tok"},
                snapshot_values={"navigator.platform": "Win32"},
                oracle_allowlist=["navigator.platform"],
            )
            port = await proxy.serve(0)
            runner = AsyncProxyRunner({"tok"}, {}, [])
            runner._proxy = proxy
            try:
                # Simulate a client sending two back-to-back reads/writes via a fake Paramiko channel.
                import socket

                a, b = socket.socketpair()
                a.settimeout(5)
                b.settimeout(5)

                class _Channel:
                    def __init__(self, s):
                        self._s = s

                    def settimeout(self, t):
                        self._s.settimeout(t)

                    def recv(self, n):
                        return self._s.recv(n)

                    def sendall(self, data):
                        self._s.sendall(data)

                    def shutdown_write(self):
                        self._s.shutdown(socket.SHUT_WR)

                    def close(self):
                        self._s.close()

                runner.accepts_paramiko_channel(_Channel(b), ("127.0.0.1", 1), ("127.0.0.1", port))
                req = (
                    b"GET http://tokenade.oracle/q?method=navigator.platform HTTP/1.1\r\n"
                    b"Host: tokenade.oracle\r\n"
                    b"Proxy-Authorization: Bearer tok\r\n\r\n"
                )

                def _client_io():
                    a.sendall(req)
                    a.shutdown(socket.SHUT_WR)
                    chunks = []
                    while True:
                        data = a.recv(4096)
                        if not data:
                            break
                        chunks.append(data)
                    a.close()
                    return b"".join(chunks)

                resp = await asyncio.get_running_loop().run_in_executor(None, _client_io)
                assert b"200 OK" in resp
                assert b"Win32" in resp
            finally:
                await proxy.aclose()

        asyncio.run(_run())

    def test_relay_rejects_missing_target_and_evicts_empty_circuit(self):
        from tokenade.core.tunnel.relay import RelayServer

        async def _run():
            relay = RelayServer()
            sent = []

            async def _fake_send(ws, frame):
                sent.append((ws, frame))

            relay._send = _fake_send
            origin_ws = object()
            class _Consumer:
                _consumer_id = "id1"

            c1 = _Consumer()
            circuit = {"origin": origin_ws, "consumers": {c1}}
            await relay._handle_origin(origin_ws, circuit, {"t": "data", "bytes": ""})
            assert sent[-1][0] is origin_ws
            assert sent[-1][1]["t"] == "reject"

            class _WS:
                def __init__(self, msgs):
                    self._msgs = msgs

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if not self._msgs:
                        raise StopAsyncIteration
                    return self._msgs.pop(0)

            ws = _WS([json.dumps({"t": "hello", "role": "consumer", "remote_ref": "ephemeral"})])
            await relay._connection(ws)
            assert "ephemeral" not in relay._circuits

        asyncio.run(_run())

    def test_live_oracle_cleans_up_on_launch_error(self):
        from tokenade.core.tunnel.live_oracle import LiveBrowserOracle

        oracle = LiveBrowserOracle()
        fake_pw = MagicMock()
        fake_pw.chromium.launch.side_effect = RuntimeError("no chromium")
        fake_sync = MagicMock()
        fake_sync.return_value.start.return_value = fake_pw

        with patch.dict(sys.modules, {"playwright.sync_api": SimpleNamespace(sync_playwright=fake_sync)}):
            with pytest.raises(RuntimeError, match="no chromium"):
                oracle.start()
        fake_pw.stop.assert_called_once()
        assert oracle._playwright is None
        assert oracle._browser is None

    def test_origin_uses_single_thread_for_live_oracle(self):
        from tokenade.core.tunnel.origin import OriginEndpoint

        seen_threads = []

        class _FakeLive:
            def start(self):
                seen_threads.append(threading.get_ident())

            def answer(self, method):
                seen_threads.append(threading.get_ident())
                return "Win32", None

            def stop(self):
                seen_threads.append(threading.get_ident())

        origin = OriginEndpoint("ws://127.0.0.1:9", "ref", live_oracle=True)
        origin._live = _FakeLive()

        async def _run():
            v1, e1, s1 = await origin._answer_query("navigator.platform")
            v2, e2, s2 = await origin._answer_query("navigator.platform")
            assert (v1, e1, s1) == ("Win32", None, "live")
            assert (v2, e2, s2) == ("Win32", None, "live")
            await origin.stop()

        asyncio.run(_run())
        assert len(seen_threads) == 5
        assert len(set(seen_threads)) == 1


class TestGatewayAndAPIWave1Fixes:
    def test_gateway_blocks_unsafe_webhook_and_target_urls(self):
        from tokenade.core.gateway.server import GatewayConfigError, GatewayControlPlane

        routing = SimpleNamespace(switch_interval_seconds=0, health_check_interval_seconds=0, strategy="sticky", default_scope="open-target")
        cp = GatewayControlPlane(MagicMock(), routing, [], runtime=MagicMock(), webhooks={"on_rotate": "file:///etc/passwd"})
        with patch("threading.Thread") as mock_thread:
            cp._fire_webhook("rotate", {})
            mock_thread.assert_not_called()

        with pytest.raises(GatewayConfigError, match="Blocked unsafe target URL"):
            cp._apply_route_scope(MagicMock(), {"scope": "open-target", "url": "http://127.0.0.1:80/"})

        cp.active_session = MagicMock()
        with pytest.raises(GatewayConfigError, match="Blocked unsafe target URL"):
            cp.tabs_new({"url": "file:///etc/passwd"})

    @pytest.mark.asyncio
    async def test_api_server_cors_bounds_and_monitor_cleanup(self, aiohttp_client, tmp_path):
        from tokenade.core.api.server import APIServerConfig, TokenadeAPIServer

        srv = TokenadeAPIServer(APIServerConfig(sessions_dir=str(tmp_path), cors_origins=["https://ui.example"]))
        client = await aiohttp_client(srv.create_app())
        resp = await client.get("/api/health", headers={"Origin": "https://ui.example"})
        assert resp.headers.get("Access-Control-Allow-Origin") == "https://ui.example"

        bad_limit = await client.get("/api/monitor/events?limit=abc")
        assert bad_limit.status == 400
        huge_limit = await client.get("/api/monitor/events?limit=5000")
        assert huge_limit.status == 400
        bad_interval = await client.post("/api/monitor/start", json={"interval": 0})
        assert bad_interval.status == 400

        endpoints = {e["path"] for e in srv.get_endpoints()}
        assert "/api/sync" in endpoints
        assert "/api/sync/run" in endpoints

        fake_mon = MagicMock()
        srv._monitor = fake_mon
        await srv.stop()
        fake_mon.stop.assert_called_once()


class TestAdaptersBattleAndCLIWave1Fixes:
    def test_plugin_adapter_fails_closed_on_missing_add_cookies_and_validate_error(self):
        from tokenade.handlers.plugin_adapters import LegacyHandlerAdapter

        class _NoInject:
            def validate_session(self, _cookies):
                raise RuntimeError("boom")

        adapter = LegacyHandlerAdapter()
        adapter._legacy = _NoInject()
        assert adapter.inject_session(None, {"cookies": [{"name": "a"}]}).success is False
        val = adapter.validate({"cookies": []})
        assert val.success is False
        assert "boom" in (val.error or "")

    def test_battle_firefox_not_overridden_and_weights_by_display_name(self):
        from tokenade.core.browser.battle import BattleTestSuite, BattleVerdict, DETECTION_SITES, SiteResult, _run_battle_site

        first_key = next(iter(DETECTION_SITES))
        first_cfg = DETECTION_SITES[first_key]
        second_key = list(DETECTION_SITES.keys())[1]
        second_cfg = DETECTION_SITES[second_key]

        suite = BattleTestSuite(browser="firefox", sites=[first_key, second_key])
        r1 = SiteResult(first_cfg["name"], first_cfg["url"], BattleVerdict.CLEAN, 100.0)
        r2 = SiteResult(second_cfg["name"], second_cfg["url"], BattleVerdict.DETECTED, 0.0)
        w1 = first_cfg.get("weight", 0.5)
        w2 = second_cfg.get("weight", 0.5)
        expected = (100.0 * w1) / ((w1 + w2) * 100.0) * 100.0

        async def _fake_run(browser_type, site_config, **_kwargs):
            return r1 if site_config["name"] == first_cfg["name"] else r2

        with patch("tokenade.core.browser.battle._run_battle_site", new=AsyncMock(side_effect=_fake_run)):
            report = asyncio.run(suite.run_all())
        assert abs(report.overall_score - expected) < 0.01

        # Verify firefox path uses playwright rather than cloakbrowser.
        with patch("cloakbrowser.launch_async", side_effect=AssertionError("must not call cloakbrowser")):
            fake_bt = MagicMock()
            fake_bt.launch = AsyncMock(side_effect=RuntimeError("stop-here"))
            fake_pw = SimpleNamespace(firefox=fake_bt)
            fake_ctx = AsyncMock()
            fake_ctx.__aenter__.return_value = fake_pw
            fake_ctx.__aexit__.return_value = False
            with patch("playwright.async_api.async_playwright", return_value=fake_ctx):
                res = asyncio.run(_run_battle_site("firefox", first_cfg, ""))
        assert res.verdict == BattleVerdict.ERROR
        assert "stop-here" in (res.error or "")
        fake_ctx.__aexit__.assert_awaited_once()

    def test_cli_load_accepts_short_f_flag_and_serve_reads_env_api_key(self, monkeypatch):
        from tokenade.cli import _build_parser, cmd_serve

        parser = _build_parser()
        args = parser.parse_args(["load", "-f", "session.tokenade"])
        assert args.file == "session.tokenade"

        monkeypatch.setenv("TOKENADE_API_KEY", "env-key-123")
        captured = {}

        class _FakeServer:
            def __init__(self, cfg):
                captured["api_key"] = cfg.api_key

            async def start(self):
                raise KeyboardInterrupt

            async def stop(self):
                pass

        with patch("tokenade.core.api.server.TokenadeAPIServer", _FakeServer):
            cmd_serve(SimpleNamespace(host="127.0.0.1", port=9224, api_key=None, sessions_dir=None, cors=None))
        assert captured["api_key"] == "env-key-123"
