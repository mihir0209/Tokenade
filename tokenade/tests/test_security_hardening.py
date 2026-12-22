"""Regression tests for security and reliability hardening fixes."""

from __future__ import annotations

import asyncio
import builtins
import json
import os
import stat
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


class TestHardenedSSRF:
    def test_blocks_schemes_and_bypass_forms(self):
        from tokenade.core.proxy.cdp_stealth import is_safe_url

        for url in (
            "file:///etc/passwd",
            "ftp://example.com/file",
            "http://[::]/admin",
            "http://[::ffff:127.0.0.1]/admin",
            "http://2130706433/admin",
            "http://0x7f000001/admin",
            "http://127.1/admin",
            "http://LOCALHOST./admin",
            "http://100.64.0.1/admin",
            "http://[fe80::1]/admin",
        ):
            assert not is_safe_url(url), f"Expected blocked: {url}"

        assert is_safe_url("https://example.com/ok")


class TestMacCookieGCMVerification:
    def test_rejects_tampered_ciphertext(self):
        from tokenade.core.crypto.cookie_crypto import MacCookieCrypto

        crypto = MacCookieCrypto()
        encrypted = bytearray(crypto.encrypt_cookie("session=secret", b"peanuts"))
        encrypted[-1] ^= 0xFF  # flip GCM tag bit
        assert crypto.decrypt_cookie(bytes(encrypted), b"peanuts") is None


class TestBrowserProfilesHardening:
    def test_rejects_path_traversal_names(self, tmp_path):
        from tokenade.core.browser.profiles import BrowserProfile, ProfileManager

        mgr = ProfileManager(profiles_dir=tmp_path)
        for bad in ("../escape", "/abs", ".", "..", "a/b"):
            with pytest.raises(ValueError):
                BrowserProfile(name=bad).save(tmp_path)
            with pytest.raises(ValueError):
                mgr.delete_profile(bad)
            with pytest.raises(ValueError):
                mgr.export_profile(bad, str(tmp_path / "out.zip"))

    def test_rejects_zip_slip_archive(self, tmp_path):
        from tokenade.core.browser.profiles import ProfileManager

        mgr = ProfileManager(profiles_dir=tmp_path / "profiles")
        archive = tmp_path / "evil.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("profile.json", json.dumps({"name": "ok"}))
            zf.writestr("../escape.txt", "pwned")
        with pytest.raises(ValueError, match="traversal"):
            mgr.import_profile(str(archive))
        assert not (tmp_path / "escape.txt").exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
    def test_saves_profile_with_0600_mode(self, tmp_path):
        from tokenade.core.browser.profiles import BrowserProfile

        path = BrowserProfile(name="safe").save(tmp_path)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


class TestPluginRegistryHardening:
    def test_rejects_unsafe_git_inputs(self, tmp_path):
        from tokenade.core.integration.plugin_registry import PluginRegistry

        reg = PluginRegistry(plugins_dir=tmp_path)
        assert reg.install_from_git("file:///tmp/repo") is False
        assert reg.install_from_git("--upload-pack=id") is False
        assert reg.install_from_git("https://github.com/org/repo.git", branch="-c") is False

    def test_rejects_traversal_in_uninstall_and_remote_file(self, tmp_path):
        from tokenade.core.integration.plugin_registry import PluginRegistry

        reg = PluginRegistry(plugins_dir=tmp_path)
        outside = tmp_path.parent / "keep_me_safe"
        outside.mkdir(exist_ok=True)
        try:
            assert reg.uninstall("../keep_me_safe") is False
            assert outside.exists()
            assert reg._download_plugin({"name": "../escape", "files": ["plugin.py"]}) is False
            target = tmp_path / "demo"
            target.mkdir()
            assert reg._download_plugin_remote("demo", ["../escape.py"], target) is False
        finally:
            outside.rmdir()


class TestCDPRoutingHardening:
    async def test_rejects_third_party_origin_and_traversal_names(self, tmp_path, monkeypatch):
        from tokenade.core.proxy.cdp_routing import handle_api, handle_api_inject, handle_api_sessions_list

        monkeypatch.setenv("HOME", str(tmp_path))
        proxy = SimpleNamespace(session={"site_name": "test", "cookies": [], "auth_status": "ok"})

        bad_req = SimpleNamespace(path="/api/sessions", method="GET", headers={"Origin": "https://evil.example"})
        resp = await handle_api(proxy, bad_req)
        assert resp.status == 403

        ext_req = SimpleNamespace(path="/api/sessions", method="GET", headers={"Origin": "chrome-extension://abc"})
        resp_ext = await handle_api(proxy, ext_req)
        assert resp_ext.status == 200
        assert resp_ext.headers.get("Access-Control-Allow-Origin") == "chrome-extension://abc"

        async def _dot_json():
            return {"name": ".."}

        dot_req = SimpleNamespace(headers={}, json=_dot_json)
        resp_dot = await handle_api_inject(proxy, dot_req)
        assert resp_dot.status == 400

        sdir = tmp_path / ".tokenade" / "sessions"
        sdir.mkdir(parents=True)
        (sdir / "corrupt.tokenade").write_text("{not valid json", encoding="utf-8")
        list_resp = await handle_api_sessions_list(proxy, SimpleNamespace(headers={}))
        body = json.loads(list_resp.body)
        entry = body["stored_sessions"][0]
        assert entry["is_encrypted"] is False
        assert entry["corrupt"] is True


class TestSyncAndCryptoFailClosed:
    def test_ssh_rejects_shell_injection_and_bad_port(self):
        from tokenade.core.sync.syncer import RsyncTransport, SubprocessSSHTransport

        t = SubprocessSSHTransport(host="example.com", port=99999)
        with pytest.raises(ValueError):
            t.list_remote("/tmp")

        t2 = SubprocessSSHTransport(host="-oProxyCommand=id")
        with pytest.raises(ValueError):
            t2.list_remote("/tmp")

        r = RsyncTransport(host="example.com", port=22, username="alice")
        with patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="a\n")) as m:
            r.list_remote("/tmp/a;id")
        cmd = m.call_args[0][0]
        assert cmd[3] == "--"
        assert cmd[4] == "alice@example.com"
        assert "'/tmp/a;id'" in cmd[5]

    def test_packager_encrypt_true_fails_closed(self, tmp_path):
        from tokenade.core.importer.session_packager import SessionPackager

        packager = SessionPackager()
        out = tmp_path / "s.tokenade"
        with patch("tokenade.core.crypto.at_rest.save_encrypted", side_effect=ValueError("no password")):
            with pytest.raises(ValueError, match="no password"):
                packager.save({"cookies": []}, str(out), encrypt=True)
        assert not out.exists()

    def test_sharing_and_audit_fail_closed_without_cryptography(self, tmp_path, monkeypatch):
        from tokenade.core.enterprise.encrypted_audit import EncryptedAuditConfig, EncryptedAuditLogger
        from tokenade.core.sharing.sharer import SessionSharer, ShareConfig
        from tokenade.core.sharing.url_shortener import SessionURLShortener

        monkeypatch.setenv("HOME", str(tmp_path))
        real_import = builtins.__import__

        def _block_crypto(name, *args, **kwargs):
            if name.startswith("cryptography"):
                raise ImportError("blocked")
            return real_import(name, *args, **kwargs)

        sharer = SessionSharer(ShareConfig(encryption_key="a" * 32))
        shortener = SessionURLShortener()
        audit = EncryptedAuditLogger(EncryptedAuditConfig(log_dir=str(tmp_path / "audit")))
        with patch("builtins.__import__", side_effect=_block_crypto):
            with pytest.raises(RuntimeError, match="cryptography"):
                sharer._encrypt(b"secret")
            with pytest.raises(RuntimeError, match="cryptography"):
                shortener._encrypt_with_password(b"secret", "pw")
            with pytest.raises(RuntimeError, match="cryptography"):
                audit._encrypt_entry({"event": "x"})

    def test_connection_pool_wait_returns_connection(self):
        from tokenade.core.utils.performance import ConnectionPool

        pool = ConnectionPool()
        fake = object()
        pool._connections["h"] = [fake]
        assert asyncio.run(pool._wait_for_connection("h")) is fake

    def test_profile_cloner_samesite_mapping(self):
        from tokenade.core.browser.profile_cloner import ProfileCloner

        assert ProfileCloner._same_site_value("None") == 0
        assert ProfileCloner._same_site_value("Lax") == 1
        assert ProfileCloner._same_site_value("Strict") == 2

    def test_ssh_paramiko_uses_reject_policy(self):
        import paramiko
        from tokenade.core.sync.connection_pool import ConnectionPool
        from tokenade.core.sync.syncer import SSHTransport

        fake_client = MagicMock()
        with patch.object(paramiko, "SSHClient", return_value=fake_client):
            SSHTransport("example.com").connect()
            ConnectionPool()._create_connection("example.com", 22, "u")
        assert fake_client.set_missing_host_key_policy.call_count == 2
        for call in fake_client.set_missing_host_key_policy.call_args_list:
            assert isinstance(call[0][0], paramiko.RejectPolicy)
