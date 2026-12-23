"""Regression tests for PR #7 extension, bundler, CLI, daemon, and manifest fixes."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import struct
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestExtensionBundlerManifests:
    def test_chrome_zip_strips_firefox_keys(self, tmp_path):
        from tokenade.core.browser.extension_bundler import ExtensionBundler

        bundler = ExtensionBundler(REPO_ROOT / "extension")
        out = bundler.build_chrome_zip(tmp_path / "chrome.zip")
        with zipfile.ZipFile(out) as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert "browser_specific_settings" not in manifest
        assert "scripts" not in manifest.get("background", {})
        assert manifest["background"]["service_worker"] == "background.js"

    def test_firefox_xpi_strips_service_worker(self, tmp_path):
        from tokenade.core.browser.extension_bundler import ExtensionBundler

        bundler = ExtensionBundler(REPO_ROOT / "extension")
        out = bundler.build_firefox_xpi(tmp_path / "firefox.xpi")
        with zipfile.ZipFile(out) as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert "browser_specific_settings" in manifest
        assert "service_worker" not in manifest.get("background", {})
        assert manifest["background"]["scripts"] == ["background.js"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
class TestExtensionCryptoHardening:
    def _run_node(self, script: str, payload: bytes, password: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["TEST_PAYLOAD_HEX"] = payload.hex()
        env["TEST_PASSWORD"] = password
        return subprocess.run(
            ["node", "-e", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_rejects_unknown_version_and_truncated_payload(self):
        script = (
            "const { TokenadeWebCrypto } = require('./extension/crypto.js');"
            "const b = Buffer.from(process.env.TEST_PAYLOAD_HEX, 'hex');"
            "TokenadeWebCrypto.decrypt(new Uint8Array(b), process.env.TEST_PASSWORD)"
            ".then(() => process.exit(2))"
            ".catch((e) => { console.log(e.message); process.exit(0); });"
        )
        unknown_ver = b"TOKENADE_ENCRYPTED" + struct.pack(">I", 99) + b"\x00" * 80
        res = self._run_node(script, unknown_ver, "pw")
        assert res.returncode == 0
        assert "Unsupported encrypted format version" in res.stdout

        truncated_v2 = b"TOKENADE_ENCRYPTED" + struct.pack(">I", 2) + b"\x00" * 10
        res2 = self._run_node(script, truncated_v2, "pw")
        assert res2.returncode == 0
        assert "truncated" in res2.stdout.lower()

    def test_v1_hmac_verified_and_tamper_rejected(self):
        password = "secret-password"
        salt = b"\x11" * 16
        nonce = b"\x22" * 12
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600000, dklen=32)
        ct = AESGCM(key).encrypt(nonce, b'{"ok":true}', None)
        payload = nonce + ct
        mac = hmac.new(key, payload, hashlib.sha256).digest()
        good_v1 = b"TOKENADE_ENCRYPTED" + struct.pack(">I", 1) + salt + payload + mac
        bad_v1 = good_v1[:-1] + bytes([good_v1[-1] ^ 0xFF])

        ok_script = (
            "const { TokenadeWebCrypto } = require('./extension/crypto.js');"
            "const b = Buffer.from(process.env.TEST_PAYLOAD_HEX, 'hex');"
            "TokenadeWebCrypto.decrypt(new Uint8Array(b), process.env.TEST_PASSWORD)"
            ".then((s) => { console.log(s); process.exit(0); })"
            ".catch((e) => { console.error(e.message); process.exit(1); });"
        )
        res_ok = self._run_node(ok_script, good_v1, password)
        assert res_ok.returncode == 0, res_ok.stderr
        assert res_ok.stdout.strip() == '{"ok":true}'

        bad_script = (
            "const { TokenadeWebCrypto } = require('./extension/crypto.js');"
            "const b = Buffer.from(process.env.TEST_PAYLOAD_HEX, 'hex');"
            "TokenadeWebCrypto.decrypt(new Uint8Array(b), process.env.TEST_PASSWORD)"
            ".then(() => process.exit(2))"
            ".catch((e) => { console.log(e.message); process.exit(0); });"
        )
        res_bad = self._run_node(bad_script, bad_v1, password)
        assert res_bad.returncode == 0
        assert "HMAC verification failed" in res_bad.stdout


class TestCDPRoutingPostSessions:
    @pytest.mark.asyncio
    async def test_post_api_sessions_routes_to_store(self):
        from tokenade.core.proxy import cdp_routing

        proxy = MagicMock()
        request = MagicMock()
        request.path = "/api/sessions"
        request.method = "POST"
        request.headers = {}

        fake_resp = MagicMock()
        with patch.object(cdp_routing, "handle_api_store", new=AsyncMock(return_value=fake_resp)) as mock_store:
            resp = await cdp_routing.handle_api(proxy, request)
        assert resp is fake_resp
        mock_store.assert_awaited_once_with(proxy, request)


class TestSessionExportEncryptBranch:
    def test_encrypt_password_uses_save_encrypted_without_double_encrypt(self, tmp_path):
        from tokenade.cli import session_export
        from tokenade.core.crypto.at_rest import load_encrypted, save_encrypted

        out_file = tmp_path / "exported.tokenade"
        package = {
            "site_name": "example",
            "auth_status": "authenticated",
            "cookies": [{"name": "sid", "value": "abc", "domain": ".example.com"}],
            "metadata": {"cookie_count": 1, "critical_cookie_count": 1},
        }
        saved = save_encrypted(package, str(out_file), password="strong-password")
        loaded = load_encrypted(saved, password="strong-password")
        assert loaded["site_name"] == "example"
        src = Path(session_export.__file__).read_text(encoding="utf-8")
        assert "SessionEncryptor" not in src
        assert "save_encrypted(package, output, password=encrypt_password)" in src


class TestYamlManifestsParse:
    def test_compose_k8s_and_workflows_parse(self):
        yaml_paths = [
            REPO_ROOT / "docker-compose.yml",
            *sorted((REPO_ROOT / "deploy" / "k8s").glob("*.yaml")),
            *sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")),
        ]
        for path in yaml_paths:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
            assert docs and all(d is not None for d in docs), f"Empty YAML in {path}"
