"""Regression tests for Wave 3B infra hardening, centralized paths, and proxy SSRF."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from tokenade.core.dashboard.server import DashboardConfig, DashboardServer
from tokenade.core.dashboard.server_enhanced import DashboardConfig as EnhancedConfig
from tokenade.core.dashboard.server_enhanced import DashboardServer as EnhancedServer
from tokenade.core.integration.container_orchestrator import (
    ContainerOrchestrator,
    generate_compose_override,
    generate_dockerfile_multiarch,
)
from tokenade.core.integration.docker_manager import DockerSessionManager
from tokenade.core.integration.kubernetes import KubernetesConfig, KubernetesManager
from tokenade.core.proxy import cdp_routing, server_routing
from tokenade.core.proxy.forward_proxy import _ForwardProxyProtocol
from tokenade.core.utils.paths import (
    tokenade_dir,
    tokenade_home,
    tokenade_sessions_dir,
    tokenade_vault_dir,
)


class TestPathsAndDashboardSessions:
    def test_paths_helpers_honor_env_overrides(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("TOKENADE_HOME", raising=False)
        monkeypatch.delenv("TOKENADE_DIR", raising=False)
        monkeypatch.delenv("TOKENADE_SESSIONS_DIR", raising=False)
        monkeypatch.delenv("TOKENADE_VAULT_DIR", raising=False)
        assert tokenade_home() == tmp_path
        assert tokenade_dir() == tmp_path / ".tokenade"
        assert tokenade_sessions_dir() == tmp_path / ".tokenade" / "sessions"
        assert tokenade_vault_dir() == tmp_path / ".tokenade" / "vault"

        custom = tmp_path / "custom_tok"
        monkeypatch.setenv("TOKENADE_HOME", str(custom))
        assert tokenade_dir() == custom
        assert tokenade_sessions_dir() == custom / "sessions"
        assert tokenade_vault_dir() == custom / "vault"

        custom_sess = tmp_path / "my_sessions"
        monkeypatch.setenv("TOKENADE_SESSIONS_DIR", str(custom_sess))
        assert tokenade_sessions_dir() == custom_sess

    def test_dashboard_refresh_sessions_reads_dot_tokenade_sessions(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("TOKENADE_HOME", raising=False)
        monkeypatch.delenv("TOKENADE_DIR", raising=False)
        monkeypatch.delenv("TOKENADE_SESSIONS_DIR", raising=False)
        sess_dir = tmp_path / ".tokenade" / "sessions"
        sess_dir.mkdir(parents=True)
        (sess_dir / "github.tokenade").write_text("{}", encoding="utf-8")

        basic = DashboardServer(DashboardConfig())
        basic._refresh_sessions()
        assert [s["name"] for s in basic._sessions] == ["github"]

        enhanced = EnhancedServer(EnhancedConfig())
        enhanced._refresh_sessions()
        assert [s["name"] for s in enhanced._sessions] == ["github"]


class TestInfraHardening:
    def test_kubernetes_hardened_manifests_and_validation(self):
        mgr = object.__new__(KubernetesManager)
        mgr.config = KubernetesConfig(
            namespace="prod",
            env_vars={"INJECT": "val\nkind: Evil"},
        )
        mgr._kubectl_available = True
        dep = yaml.safe_load(mgr.generate_deployment_yaml("sess-sec"))
        spec = dep["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False
        assert spec["securityContext"]["runAsNonRoot"] is True
        assert spec["volumes"][0]["secret"]["secretName"] == "sess-sec"
        container = spec["containers"][0]
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert "127.0.0.1" in container["args"]
        assert container["env"][0]["value"] == "val\nkind: Evil"

        sidecar = yaml.safe_load(mgr.generate_sidecar_yaml("app:1", "sess-sec"))
        sc_spec = sidecar["spec"]["template"]["spec"]
        assert sc_spec["containers"][0]["volumeMounts"][0]["readOnly"] is True
        assert sc_spec["volumes"][0]["secret"]["secretName"] == "sess-sec"

        secret = yaml.safe_load(mgr.generate_secret_yaml({"a.tokenade": "{}"}))
        assert secret["kind"] == "Secret"

        with pytest.raises(ValueError, match="Invalid Kubernetes"):
            mgr.get_logs("--all-namespaces")

    def test_docker_manager_validation_and_label_filter(self):
        mgr = object.__new__(DockerSessionManager)
        mgr._docker_available = True
        mgr.image_name = "tokenade"
        mgr.network = "tokenade-net"
        with pytest.raises(ValueError, match="Invalid Docker"):
            mgr.create_session_container("/tmp/a.json", "--privileged")
        with pytest.raises(ValueError, match="Invalid Docker host port"):
            mgr.create_session_container("/tmp/a.json", "ok", port=99999)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="")
            mgr.list_containers()
            cmd = mock_run.call_args[0][0]
            assert "label=tokenade=true" in cmd

    def test_compose_override_and_dockerfile_hardening(self):
        raw = generate_compose_override(["github.tokenade"], base_port=9300)
        parsed = yaml.safe_load(raw)
        svc = parsed["services"]["tokenade-session-0"]
        assert svc["ports"] == ["127.0.0.1:9300:9222"]
        assert "cap_add" not in svc
        assert svc["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in svc["security_opt"]

        with pytest.raises(ValueError, match="Invalid restart policy"):
            generate_compose_override(["a.tokenade"], restart_policy="always\nevil: 1")

        dockerfile = generate_dockerfile_multiarch()
        assert "--chown=tokenade:tokenade /root/.local /app/.local" in dockerfile
        assert "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright" in dockerfile

        orch = ContainerOrchestrator()
        res = orch.refresh_session_in_container(
            "tok-0", "/app/sessions/a.tokenade", target_url="http://169.254.169.254/latest/meta-data/"
        )
        assert res["success"] is False
        assert "Blocked unsafe" in res["error"]


class TestProxySSRFAndBaseHref:
    def test_forward_proxy_blocks_ssrf_http_and_connect(self):
        proxy = MagicMock()
        proxy.stats = {"requests": 0, "errors": 0, "bytes_sent": 0, "bytes_received": 0}
        proto = _ForwardProxyProtocol(proxy)
        proto.transport = MagicMock()

        asyncio.run(proto._handle_connect(b"", "127.0.0.1:22"))
        assert b"403 Forbidden" in proto.transport.write.call_args[0][0]

        proto.transport.reset_mock()
        asyncio.run(
            proto._handle_http("GET", "http://169.254.169.254/latest/meta-data/", b"GET http://169.254.169.254/ HTTP/1.1\r\nHost: 169.254.169.254\r\n\r\n")
        )
        assert b"403 Forbidden" in proto.transport.write.call_args[0][0]

    def test_server_routing_blocks_redirect_ssrf_and_preserves_port(self):
        proxy = MagicMock()
        proxy.fingerprint.get_headers.return_value = {}
        proxy.cookie_jar.get_for_request.return_value = ""
        proxy.stats = {"bytes_sent": 0}
        proxy.tls_matcher = MagicMock()
        r1 = MagicMock(status_code=302, headers={"Location": "/next"}, content=b"")
        r2 = MagicMock(status_code=200, headers={}, content=b"ok")
        proxy.tls_matcher.request.side_effect = [r1, r2]

        resp = asyncio.run(server_routing.forward_request(proxy, "GET", "https://example.com:8443/start", {}, None))
        assert resp.status == 200
        assert resp.url == "https://example.com:8443/next"

        r_bad = MagicMock(status_code=302, headers={"Location": "http://169.254.169.254/latest"}, content=b"")
        proxy.tls_matcher.request.side_effect = [r_bad]
        resp_bad = asyncio.run(server_routing.forward_request(proxy, "GET", "https://example.com/start", {}, None))
        assert resp_bad.status == 403

    def test_cdp_routing_blocks_redirect_ssrf_and_renders_base_href(self):
        proxy = MagicMock()
        proxy.fingerprint.get_headers.return_value = {}
        proxy.cookie_jar.get_for_request.return_value = ""
        proxy.stats = {"bytes_sent": 0}
        proxy.config.timeout = 5
        proxy.session = {}

        fake_curl = MagicMock()
        fake_curl.requests.request.return_value = MagicMock(
            status_code=302,
            headers={"Location": "http://127.0.0.1:9222/json"},
            content=b"",
        )
        with patch.dict("sys.modules", {"curl_cffi": fake_curl}):
            res = asyncio.run(cdp_routing.forward_via_curl_cffi(proxy, "GET", "https://example.com/", {}, None))
        assert res is None
        assert fake_curl.requests.request.call_args.kwargs["allow_redirects"] is False

        # Base href interpolates actual origin (previously literal "{base_url}")
        page = MagicMock()
        page.url = "https://example.com/app"
        page.content = AsyncMock(return_value="<html><head></head><body>hi</body></html>")
        proxy._pages = {"p1": page}
        req = MagicMock()
        req.path = "/api/page/p1"
        resp = asyncio.run(cdp_routing.handle_page_html(proxy, req))
        assert '<base href="https://example.com/">' in resp.text
        assert "{base_url}" not in resp.text
