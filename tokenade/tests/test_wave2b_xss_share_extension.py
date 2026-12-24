"""Regression tests for Wave 2B XSS, session_sharer, dashboard, and extension fixes."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_session_sharer_traversal_encryption_permissions_and_html_escape(tmp_path):
    from tokenade.core.importer.session_sharer import ShareConfig, SessionSharer, generate_share_html

    sharer = SessionSharer(str(tmp_path / "shared"))
    assert sharer.load_version("../escape") is None
    assert sharer._load_shared("../escape") is None
    sharer._delete_shared("../escape")

    # Password-protected share must fail closed without a password
    with pytest.raises(ValueError, match="password is required"):
        sharer.create_share_link({"cookies": []}, ShareConfig(password_protected=True, password=None))

    # Password-protected share must NOT store plaintext session_data on disk
    secret_session = {"site_name": "secret.example", "cookies": [{"name": "sid", "value": "TOP_SECRET_123"}]}
    _, sid = sharer.create_share_link(
        secret_session,
        ShareConfig(password_protected=True, password="strong-password"),
    )
    stored_path = sharer.storage_dir / f"{sid}.json"
    raw = stored_path.read_text(encoding="utf-8")
    assert "TOP_SECRET_123" not in raw
    if os.name != "nt":
        assert stat.S_IMODE(stored_path.stat().st_mode) == 0o600

    assert sharer.load_shared(sid, password="wrong") is None
    loaded = sharer.load_shared(sid, password="strong-password")
    assert loaded == secret_session

    # HTML export escapes HTML and </script> breakouts
    out_html = tmp_path / "share.html"
    evil = {"site_name": "</script><img src=x onerror=alert(1)>", "created_at": "<b>now</b>", "cookies": []}
    generate_share_html(evil, str(out_html))
    html_text = out_html.read_text(encoding="utf-8")
    assert "<img src=x" not in html_text
    assert "</script><img" not in html_text
    assert "\\u003c/script\\u003e" in html_text
    assert "&lt;/script&gt;" in html_text
    assert "onclick=" not in html_text


def test_session_sharer_send_email_passes_tls_context(tmp_path):
    from tokenade.core.importer.session_sharer import ShareConfig, SessionSharer

    sharer = SessionSharer(str(tmp_path / "shared"))
    smtp_inst = MagicMock()
    smtp_inst.__enter__.return_value = smtp_inst
    with patch("tokenade.core.importer.session_sharer.smtplib.SMTP", return_value=smtp_inst):
        ok, _ = sharer.send_email(
            {"site_name": "ex", "cookies": []},
            ShareConfig(smtp_host="smtp.example.com", email_recipients=["a@example.com"], smtp_from="b@example.com"),
        )
    assert ok is True
    assert smtp_inst.starttls.call_args.kwargs.get("context") is not None


def test_plugin_browser_escapes_script_and_single_quotes(tmp_path):
    from tokenade.core.integration.plugin_browser import generate_marketplace_html

    out = tmp_path / "market.html"
    plugins = [{
        "name": "p');alert(1)//</script>",
        "category": "cat",
        "description": "<b>desc</b>",
        "author": "a",
        "tags": ["'\"<>"],
    }]
    generate_marketplace_html(plugins, [{"name": "cat'\"<", "icon": "x"}], str(out), title="<script>bad</script>")
    content = out.read_text(encoding="utf-8")
    assert "<script>bad</script>" not in content
    assert "</script>" in content
    assert "alert(1)//</script>" not in content
    assert "\\u003c/script\\u003e" in content
    assert "data-action=\"install\"" in content
    assert "onclick=\"installPlugin" not in content
    assert "replace(/'/g, '&#39;')" in content


def test_dashboards_escape_titles_prune_tokens_and_use_byte_content_length(tmp_path):
    from tokenade.core.dashboard.server import DashboardConfig as LiveCfg, DashboardHandler as LiveHandler, DashboardServer as LiveServer
    from tokenade.core.dashboard.server_enhanced import DashboardConfig as EnhCfg, DashboardHandler as EnhHandler, DashboardServer as EnhServer

    # Live dashboard refreshes on get_stats / get_health and honors TOKENADE_SESSIONS_DIR
    (tmp_path / "demo.tokenade").write_text("{}")
    with patch.dict(os.environ, {"TOKENADE_SESSIONS_DIR": str(tmp_path)}):
        live = LiveServer(LiveCfg(title="<script>x</script>"))
        assert live.get_stats()["total"] == 1
        assert live.get_health()["total"] == 1

    lh = LiveHandler.__new__(LiveHandler)
    lh.dashboard = live
    captured = {}
    lh._send_html = lambda body, status=200: captured.update({"html": body, "status": status})
    lh._serve_index()
    assert "<script>x</script>" not in captured["html"]
    assert "&lt;script&gt;x&lt;/script&gt;" in captured["html"]
    assert "onclick=\"validate" not in captured["html"]

    # Enhanced dashboard sets HttpOnly/SameSite/Secure cookie, prunes expired tokens, uses byte length
    enh = EnhServer(EnhCfg(username="admin", password="pw", require_auth=True, ssl_certfile="c.pem", sessions_dir=str(tmp_path)))
    enh._auth_tokens["expired"] = {"username": "admin", "created_at": 0, "expires_at": time.time() - 10}
    assert enh.get_stats()["total"] == 1

    eh = EnhHandler.__new__(EnhHandler)
    eh.dashboard = enh
    login_out = {}
    eh._send_json = lambda data, status=200, extra_headers=None: login_out.update(
        {"data": data, "status": status, "headers": extra_headers or {}}
    )
    eh._handle_login({"username": "admin", "password": "pw"})
    assert login_out["status"] == 200
    assert "expired" not in enh._auth_tokens
    cookie = login_out["headers"]["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Secure" in cookie
    assert "document.cookie" not in eh._get_login_html()

    # UTF-8 byte Content-Length check
    headers_sent = []
    eh.send_response = lambda code: None
    eh.send_header = lambda k, v: headers_sent.append((k, v))
    eh.end_headers = lambda: None
    eh.wfile = MagicMock()
    eh._send_html("é" * 5)
    cl = dict(headers_sent)["Content-Length"]
    assert cl == str(len(("é" * 5).encode("utf-8")))


def test_multi_site_proxy_escapes_site_name():
    import asyncio
    from tokenade.core.proxy.multi_site_proxy import MultiSiteProxy

    proxy = MultiSiteProxy.__new__(MultiSiteProxy)
    proxy.host = "127.0.0.1"
    proxy._proxies = [{"session": {"site_name": "<img src=x onerror=alert(1)>", "cookies": []}, "port": 9001}]

    resp = asyncio.run(proxy._handle_master_gui(MagicMock()))
    assert "<img src=x" not in resp.text
    assert "&lt;img src=x" in resp.text
    assert "onclick=" not in resp.text


def test_extension_manifest_and_popup_hardening():
    manifest = json.loads((REPO_ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.4.1"
    assert "downloads" not in manifest["permissions"]
    assert manifest["browser_specific_settings"]["gecko"]["strict_min_version"]

    popup_js = (REPO_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    assert "function validateProxyUrl" in popup_js
    assert "fetchCookiesForDomains(targetDomains)" in popup_js
    assert "moz-extension" in popup_js
    assert "tokenade-extension-v1.4.1" in popup_js
    assert "params.set(\"tabId\"" in popup_js

    bg_js = (REPO_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    assert "_registerBridgeInFlight" in bg_js

    import shutil

    if shutil.which("node") is not None:
        res = subprocess.run(
            ["node", "--check", "extension/popup.js"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        res2 = subprocess.run(
            ["node", "--check", "extension/background.js"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        assert res2.returncode == 0, res2.stderr
