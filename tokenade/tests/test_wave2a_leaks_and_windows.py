"""Regression tests for Wave 2A resource-leak, async, and Windows fixes."""

from __future__ import annotations

import asyncio
import atexit
import os
import signal
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def test_peer_pid_alive_uses_windows_helper_and_handles_permission_error(tmp_path):
    from tokenade.core.sync.peer import _pid_alive

    lock = tmp_path / "sync.lock"
    lock.write_text("12345:abc")

    with patch("tokenade.core.sync.peer.os.name", "nt"), patch(
        "tokenade.core.utils.process.windows_pid_alive", return_value=False
    ) as mock_win:
        assert _pid_alive(lock) is False
        mock_win.assert_called_once_with(12345)

    with patch("tokenade.core.sync.peer.os.name", "posix"), patch(
        "tokenade.core.sync.peer.os.kill", side_effect=PermissionError
    ):
        assert _pid_alive(lock) is True

    with patch("tokenade.core.sync.peer.os.name", "posix"), patch(
        "tokenade.core.sync.peer.os.kill", side_effect=ProcessLookupError
    ):
        assert _pid_alive(lock) is False


def test_vault_pid_lock_alive_uses_windows_helper_and_handles_permission_error(tmp_path):
    from tokenade.core.vault.vault import SessionVault

    lock = tmp_path / "vault.lock"
    lock.write_text("54321:xyz")

    with patch("tokenade.core.vault.vault.os.name", "nt"), patch(
        "tokenade.core.utils.process.windows_pid_alive", return_value=False
    ) as mock_win:
        assert SessionVault._pid_lock_alive(lock) is False
        mock_win.assert_called_once_with(54321)

    with patch("tokenade.core.vault.vault.os.name", "posix"), patch(
        "tokenade.core.vault.vault.os.kill", side_effect=PermissionError
    ):
        assert SessionVault._pid_lock_alive(lock) is True


def test_session_daemon_windows_guards_and_permission_error():
    from tokenade.core.daemon.session_daemon import SessionDaemon

    daemon = SessionDaemon()
    with patch("tokenade.core.daemon.session_daemon.os.name", "posix"), patch(
        "tokenade.core.daemon.session_daemon.os.kill", side_effect=PermissionError
    ):
        assert daemon._is_alive("999") is True

    with patch("tokenade.core.daemon.session_daemon.os.fork", None):
        # Simulate missing os.fork via delattr on a fake module view
        pass

    orig_fork = getattr(os, "fork", None)
    with patch("tokenade.core.daemon.session_daemon.os", wraps=os) as mock_os:
        del mock_os.fork
        assert daemon._daemonize() is False
    assert getattr(os, "fork", None) == orig_fork

    # _setup_signal_handlers must not touch SIGHUP when absent
    orig_sighup = getattr(signal, "SIGHUP", None)
    try:
        if orig_sighup is not None:
            delattr(signal, "SIGHUP")
        registered = []
        with patch("tokenade.core.daemon.session_daemon.signal.getsignal", return_value=signal.SIG_DFL), patch(
            "tokenade.core.daemon.session_daemon.signal.signal",
            side_effect=lambda sig, handler: registered.append(sig),
        ):
            daemon._setup_signal_handlers()
        assert signal.SIGTERM in registered
        assert signal.SIGINT in registered
    finally:
        if orig_sighup is not None:
            setattr(signal, "SIGHUP", orig_sighup)


def test_session_daemon_save_history_bounds_in_memory(tmp_path):
    from tokenade.core.daemon import session_daemon as sd

    daemon = sd.SessionDaemon()
    daemon._history = [
        sd.RefreshResult(session_path=f"s{i}.tokenade", site_name="ex", success=True)
        for i in range(1200)
    ]
    hist_file = tmp_path / "history.json"
    with patch.object(sd, "DAEMON_HISTORY_FILE", hist_file):
        daemon._save_history()
    assert len(daemon._history) == 1000
    assert daemon._history[0].session_path == "s200.tokenade"


def test_session_daemon_refresh_uses_actual_port_and_closes_launcher(tmp_path):
    from tokenade.core.daemon import session_daemon as sd

    session_file = tmp_path / "demo.tokenade"
    session_file.write_text("{}")
    daemon = sd.SessionDaemon()
    entry = sd.SessionEntry(path=str(session_file), site_name="demo", target_url="https://example.com")

    fake_proc = MagicMock(port=9555)
    fake_launcher = MagicMock()
    fake_launcher.launch.return_value = fake_proc
    fake_packager = MagicMock()
    fake_packager.load.return_value = {"cookies": [{"name": "a", "value": "b", "domain": ".example.com"}]}

    with patch("tokenade.core.importer.session_packager.SessionPackager", return_value=fake_packager), patch(
        "tokenade.core.browser.undetectable.SystemBrowserLauncher", return_value=fake_launcher
    ), patch("tokenade.cli.management._refresh_session_cookies", return_value=([], {}, {})) as mock_refresh:
        daemon._refresh_session(entry)

    assert mock_refresh.call_args.args[1] == 9555
    fake_launcher.close_all.assert_called_once()


def test_scheduler_stop_wakes_immediately_and_locks_reads():
    from tokenade.core.events.bus import EventBus
    from tokenade.core.events.scheduler import Scheduler

    sched = Scheduler(EventBus(), check_interval=60.0)
    sched.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    sched.stop()
    assert time.monotonic() - t0 < 2.0
    assert sched.get_task("missing") is None
    assert sched.get_tasks() == []


def test_gateway_timers_do_not_rearm_after_close():
    from tokenade.core.gateway.session_router import RoutingConfig
    from tokenade.core.gateway.server import GatewayControlPlane, GatewayServerConfig

    plane = GatewayControlPlane(
        server_config=GatewayServerConfig(host="127.0.0.1", port=0),
        routing_config=RoutingConfig(switch_interval_seconds=60, health_check_interval_seconds=60),
        sessions=[],
    )
    plane.close()
    assert plane._closed is True
    assert plane._auto_rotate_timer is None
    assert plane._health_timer is None
    plane._start_auto_rotate_timer()
    plane._start_health_monitor()
    assert plane._auto_rotate_timer is None
    assert plane._health_timer is None


def test_cdp_connection_pops_callbacks_and_fails_pending_on_disconnect():
    from tokenade.core.browser.cdp_connection import CDPConnection

    async def _run():
        conn = CDPConnection("http://127.0.0.1:9222")

        class _FakeWS:
            state = None

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise ConnectionError("boom")

            async def send(self, _msg):
                raise RuntimeError("send failed")

        conn._ws = _FakeWS()
        with patch.object(conn, "_is_closed", return_value=False):
            with pytest.raises(RuntimeError, match="send failed"):
                await conn.send_command("Page.enable", timeout=1.0)
        assert conn._callbacks == {}

        fut = asyncio.get_running_loop().create_future()
        conn._callbacks[7] = fut
        await conn._read_loop()
        assert conn._callbacks == {}
        assert fut.done()
        with pytest.raises(RuntimeError, match="CDP connection closed"):
            fut.result()

    asyncio.run(_run())


def test_consumer_clears_pending_futures_on_timeout_and_close():
    from tokenade.core.tunnel.consumer import ConsumerCircuit, TunnelError

    async def _run():
        circuit = ConsumerCircuit("wss://relay.example", "ref1", "tok1")
        circuit._ws = MagicMock()

        async def _noop_send(_frame):
            return None

        circuit._send = _noop_send
        with pytest.raises(TunnelError, match="timed out"):
            await circuit.query("ua", timeout=0.01)
        assert circuit._pending_query == {}

        with pytest.raises(TunnelError, match="timed out"):
            await circuit.egress_echo("https://example.com", timeout=0.01)
        assert circuit._pending_echo == {}

        fut = asyncio.get_running_loop().create_future()
        circuit._pending_open[1] = fut
        circuit._ws.close = lambda: asyncio.sleep(0)
        await circuit.close()
        assert circuit._pending_open == {}
        assert fut.done()
        with pytest.raises(TunnelError, match="circuit closed"):
            fut.result()

    asyncio.run(_run())


def test_tunnel_close_unregisters_atexit():
    from tokenade.core.tunnel.connect import TunnelSession
    from tokenade.core.tunnel.ssh_reverse import SshTunnelSession

    with patch.object(atexit, "unregister") as mock_unreg:
        ts = TunnelSession("wss://relay.example", "ref", "tok")
        ts.close()
        mock_unreg.assert_called_once_with(ts.close)

    with patch.object(atexit, "unregister") as mock_unreg:
        ss = SshTunnelSession("127.0.0.1", 22, 8080, "tok")
        ss.close()
        mock_unreg.assert_called_once_with(ss.close)


def test_forward_proxy_single_process_guard_and_lazy_lock():
    from tokenade.core.proxy.forward_proxy import ForwardProxy, _ForwardProxyProtocol

    # Must construct cleanly outside any running loop
    proxy = ForwardProxy({"cookies": []}, port=0)
    assert proxy._session_lock is None

    proto = _ForwardProxyProtocol(proxy)
    calls = []

    async def _fake_process():
        calls.append(1)

    proto._process = _fake_process

    async def _run():
        proto.data_received(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        proto.data_received(b"extra-chunk")
        await asyncio.sleep(0)

    asyncio.run(_run())
    assert len(calls) == 1


def test_performance_wait_for_connection_updates_stats():
    from tokenade.core.utils.performance import ConnectionPool

    async def _run():
        pool = ConnectionPool(max_connections=1, connection_timeout=1)
        fake_conn = object()
        pool._connections["example.com"] = [fake_conn]
        got = await pool._wait_for_connection("example.com")
        assert got is fake_conn
        assert pool._active_count == 1
        assert pool._stats["reused"] == 1

    asyncio.run(_run())


def test_cloak_serve_cdp_cleans_profile_and_process_on_failure(tmp_path):
    from tokenade.core.browser.stealth.cloak import CloakBrowserBackend

    fake_bin = tmp_path / "chrome"
    fake_bin.write_text("#!/bin/sh\n")
    backend = CloakBrowserBackend()

    created_dirs = []
    real_mkdtemp = tempfile.mkdtemp

    def _track_mkdtemp(*args, **kwargs):
        d = real_mkdtemp(*args, **kwargs)
        created_dirs.append(Path(d))
        return d

    fake_proc = MagicMock(pid=424242)
    fake_proc.poll.return_value = 1
    fake_proc.returncode = 1

    with patch.object(backend, "ensure_ready", return_value=True), patch(
        "tokenade.core.browser.stealth.cloak.get_binary_info", return_value={"binary_path": str(fake_bin)}
    ), patch("tempfile.mkdtemp", side_effect=_track_mkdtemp), patch(
        "tokenade.core.browser.stealth.cloak.subprocess.Popen", return_value=fake_proc
    ) as mock_popen:
        with pytest.raises(RuntimeError, match="exited early"):
            backend.serve_cdp(port=9299, ready_timeout=2.0)

    assert mock_popen.call_args.kwargs["stderr"] is not None
    assert mock_popen.call_args.kwargs["stderr"] != -1  # not subprocess.PIPE
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()


def test_cli_runner_closes_log_file_on_popen_error(tmp_path):
    from tokenade.tui import cli_runner

    closed = []

    class _FakeFile:
        def write(self, _s):
            pass

        def flush(self):
            pass

        def close(self):
            closed.append(True)

    with patch("tokenade.tui.cli_runner._bg_log_dir", return_value=tmp_path), patch(
        "builtins.open", return_value=_FakeFile()
    ), patch("tokenade.tui.cli_runner.subprocess.Popen", side_effect=OSError("no exec")):
        res = cli_runner.run_tokenade(["status"], background=True)

    assert res.returncode == 1
    assert closed == [True]
