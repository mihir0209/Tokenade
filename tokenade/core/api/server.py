"""
REST API server for Tokenade.

Provides HTTP API endpoints for session management, proxy control,
and integration with external tools.
"""
import json
import logging
import time
from pathlib import Path
from typing import Optional, Dict, List
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class APIServerConfig:
    """API server configuration."""
    host: str = "127.0.0.1"
    port: int = 9224
    api_key: Optional[str] = None
    sessions_dir: str = "~/.tokenade/sessions"
    cors_origins: List[str] = None

    def __post_init__(self):
        if self.cors_origins is None:
            self.cors_origins = ["*"]


class TokenadeAPIServer:
    """REST API server for Tokenade."""

    def __init__(self, config: Optional[APIServerConfig] = None):
        self.config = config or APIServerConfig()
        self.sessions_dir = Path(self.config.sessions_dir).expanduser()
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._app = None
        self._runner = None
        self._monitor = None

    def _check_auth(self, request) -> bool:
        """Check API key authentication."""
        import hmac

        if not self.config.api_key:
            return True

        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return hmac.compare_digest(auth_header[7:], self.config.api_key)

        api_key = request.headers.get("X-API-Key", "")
        return bool(api_key) and hmac.compare_digest(api_key, self.config.api_key)

    def _resolve_session_file(self, session_id: str) -> Optional[Path]:
        if not session_id or any(ch in session_id for ch in ("/", "\\", "*", "?", "[", "]", "\x00")) or session_id in (".", ".."):
            return None
        base = self.sessions_dir.resolve()
        for candidate_name in (f"{session_id}.tokenade", f"{session_id}.json", session_id):
            candidate = (base / candidate_name).resolve()
            if candidate.is_relative_to(base) and candidate.is_file():
                return candidate
        return None

    def _json_response(self, data: Dict, status: int = 200, request=None):
        """Create a JSON response with configured CORS headers."""
        from aiohttp import web

        response = web.json_response(data, status=status)
        origins = self.config.cors_origins or []
        req_origin = request.headers.get("Origin", "") if request is not None else ""
        if "*" in origins:
            response.headers["Access-Control-Allow-Origin"] = "*"
        elif req_origin and req_origin in origins:
            response.headers["Access-Control-Allow-Origin"] = req_origin
            response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-API-Key"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        return response

    def _error_response(self, message: str, status: int = 400, request=None):
        """Create an error response."""
        return self._json_response({"error": message}, status=status, request=request)

    async def _handle_sessions_list(self, request):
        """GET /api/sessions - List all sessions."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        from tokenade.core.importer.session_manager import SessionManager
        manager = SessionManager(str(self.sessions_dir))
        sessions = manager.list_sessions()

        return self._json_response({
            "sessions": [
                {
                    "path": s.path,
                    "site_name": s.site_name,
                    "cookie_count": s.cookie_count,
                    "created_at": s.created_at,
                    "source_browser": s.source_browser,
                    "file_size": s.file_size,
                }
                for s in sessions
            ],
            "total": len(sessions),
        }, request=request)

    async def _handle_session_get(self, request):
        """GET /api/sessions/{id} - Get session details."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        session_id = request.match_info["id"]
        session_file = self._resolve_session_file(session_id)
        if session_file is None:
            return self._error_response("Session not found", 404)

        with open(session_file, encoding="utf-8") as f:
            session = json.load(f)

        return self._json_response({
            "id": session_id,
            "file": str(session_file),
            "session": session,
        }, request=request)

    async def _handle_session_delete(self, request):
        """DELETE /api/sessions/{id} - Delete a session."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        session_id = request.match_info["id"]
        session_file = self._resolve_session_file(session_id)
        if session_file is None:
            return self._error_response("Session not found", 404)

        session_file.unlink()
        return self._json_response({"deleted": True}, request=request)

    async def _handle_health_check(self, request):
        """GET /api/health - Health check endpoint."""
        from tokenade import __version__
        return self._json_response({
            "status": "healthy",
            "version": __version__,
            "sessions_dir": str(self.sessions_dir),
        }, request=request)

    async def _handle_proxy_status(self, request):
        """GET /api/proxy/status - Proxy status."""
        return self._json_response({
            "proxy_running": False,
            "message": "Use 'tokenade proxy' to start the proxy",
        }, request=request)

    async def _handle_export(self, request):
        """POST /api/export - Export session."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        try:
            data = await request.json()
        except Exception:
            return self._error_response("Invalid JSON")

        browser = str(data.get("browser", "chrome"))
        domains = data.get("domains", [])
        output = data.get("output")

        if browser.startswith("-"):
            return self._error_response("Invalid browser name", 400)
        if not isinstance(domains, list) or any(str(d).startswith("-") for d in domains):
            return self._error_response("Invalid domains list", 400)

        import subprocess
        cmd = ["tokenade", "export", "--browser-name", browser]
        if domains:
            cmd.extend(["--domains", ",".join(str(d) for d in domains)])
        if output:
            out_str = str(output)
            out_path = (self.sessions_dir / out_str).resolve()
            if out_str.startswith("-") or not out_path.is_relative_to(self.sessions_dir.resolve()):
                return self._error_response("Output path must reside inside sessions_dir", 400)
            cmd.extend(["-o", str(out_path)])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

        if result.returncode == 0:
            return self._json_response({"success": True, "output": result.stdout}, request=request)
        else:
            return self._error_response(result.stderr, 500, request=request)

    async def _handle_share_create(self, request):
        """POST /api/share - Create shareable link."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        try:
            data = await request.json()
        except Exception:
            return self._error_response("Invalid JSON")

        session_file = data.get("session_file")
        password = data.get("password")
        expiry_hours = data.get("expiry_hours", 24)

        if not session_file:
            return self._error_response("session_file required")

        sf_str = str(session_file)
        sf_path = (self.sessions_dir / sf_str).resolve()
        if sf_str.startswith("-") or not sf_path.is_relative_to(self.sessions_dir.resolve()) or not sf_path.is_file():
            return self._error_response("Invalid session_file", 400)

        import subprocess
        cmd = ["tokenade", "share", "-s", str(sf_path)]
        if password:
            pw_str = str(password)
            if pw_str.startswith("-"):
                return self._error_response("Invalid password format", 400)
            cmd.extend(["--password", pw_str])
        if expiry_hours:
            try:
                exp = int(expiry_hours)
            except (TypeError, ValueError):
                return self._error_response("Invalid expiry_hours", 400)
            cmd.extend(["--expiry", str(exp)])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

        if result.returncode == 0:
            return self._json_response({"success": True, "output": result.stdout}, request=request)
        else:
            return self._error_response(result.stderr, 500, request=request)

    async def _handle_monitor_status(self, request):
        """GET /api/monitor/status - Get monitoring status."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        if not self._monitor:
            return self._json_response({
                "monitoring": False,
                "message": "Monitor not started",
            }, request=request)

        summary = self._monitor.get_summary()
        return self._json_response({
            "monitoring": True,
            **summary,
        }, request=request)

    async def _handle_monitor_session(self, request):
        """GET /api/monitor/sessions/{id} - Get session monitoring details."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        session_id = request.match_info["id"]

        if not self._monitor:
            return self._error_response("Monitor not started", 404)

        status = self._monitor.get_status(session_id)
        if not status:
            return self._error_response("Session not monitored", 404)

        return self._json_response({
            "session_id": status.session_id,
            "site_name": status.site_name,
            "health_score": status.health_score,
            "cookie_count": status.cookie_count,
            "healthy_cookies": status.healthy_cookies,
            "warning_cookies": status.warning_cookies,
            "expired_cookies": status.expired_cookies,
            "last_check": status.last_check,
            "last_refresh": status.last_refresh,
            "refresh_count": status.refresh_count,
            "issues": status.issues,
            "recommendations": status.recommendations,
            "cookies": [
                {
                    "name": c.name,
                    "domain": c.domain,
                    "health": c.health,
                    "remaining_seconds": c.remaining_seconds,
                    "secure": c.is_secure,
                    "http_only": c.is_http_only,
                    "same_site": c.same_site,
                }
                for c in status.cookies
            ],
        }, request=request)

    async def _handle_monitor_cookies(self, request):
        """GET /api/monitor/sessions/{id}/cookies - Get cookie expiry timeline."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        session_id = request.match_info["id"]

        if not self._monitor:
            return self._error_response("Monitor not started", 404)

        status = self._monitor.get_status(session_id)
        if not status:
            return self._error_response("Session not monitored", 404)

        now = time.time()
        timeline = []
        for c in status.cookies:
            if c.expires and c.expires > 0:
                timeline.append({
                    "name": c.name,
                    "domain": c.domain,
                    "expires_at": c.expires,
                    "remaining_seconds": c.remaining_seconds,
                    "health": c.health,
                })

        timeline.sort(key=lambda x: x.get("remaining_seconds") or float("inf"))

        return self._json_response({
            "session_id": session_id,
            "now": now,
            "cookies": timeline,
        }, request=request)

    async def _handle_monitor_events(self, request):
        """GET /api/monitor/events - Get monitor event history."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        try:
            limit = int(request.query.get("limit", "50"))
        except (TypeError, ValueError):
            return self._error_response("Invalid limit", 400, request=request)
        if limit < 1 or limit > 1000:
            return self._error_response("limit must be between 1 and 1000", 400, request=request)

        if not self._monitor:
            return self._json_response({"events": [], "total": 0}, request=request)

        events = self._monitor.get_event_history(limit=limit)
        return self._json_response({
            "events": events,
            "total": len(events),
        }, request=request)

    async def _handle_monitor_start(self, request):
        """POST /api/monitor/start - Start monitoring sessions."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        try:
            data = await request.json()
        except Exception:
            data = {}

        from tokenade.core.monitoring.session_monitor import SessionMonitor, MonitorConfig

        req_sessions_dir = data.get("sessions_dir")
        if req_sessions_dir is not None:
            candidate = Path(str(req_sessions_dir)).expanduser().resolve()
            if not candidate.is_relative_to(self.sessions_dir.resolve()):
                return self._error_response("sessions_dir must reside inside configured sessions_dir", 400)
            sessions_dir = str(candidate)
        else:
            sessions_dir = str(self.sessions_dir)
        raw_interval = data.get("interval", 60)
        try:
            interval = float(raw_interval)
        except (TypeError, ValueError):
            return self._error_response("Invalid interval", 400, request=request)
        if interval < 1:
            return self._error_response("interval must be >= 1", 400, request=request)

        if self._monitor:
            self._monitor.stop()

        config = MonitorConfig(
            check_interval=interval,
            sessions_dir=sessions_dir,
        )
        self._monitor = SessionMonitor(config)
        registered = self._monitor.scan_sessions_dir()
        self._monitor.start()

        return self._json_response({
            "success": True,
            "sessions_monitored": len(registered),
            "interval": interval,
        }, request=request)

    async def _handle_monitor_stop(self, request):
        """POST /api/monitor/stop - Stop monitoring."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)

        if self._monitor:
            self._monitor.stop()
            self._monitor = None

        return self._json_response({"success": True}, request=request)

    async def _handle_options(self, request):
        """Handle CORS preflight."""
        from aiohttp import web
        headers = {
            "Access-Control-Allow-Headers": "Authorization, Content-Type, X-API-Key",
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        }
        origins = self.config.cors_origins or []
        req_origin = request.headers.get("Origin", "")
        if "*" in origins:
            headers["Access-Control-Allow-Origin"] = "*"
        elif req_origin and req_origin in origins:
            headers["Access-Control-Allow-Origin"] = req_origin
            headers["Vary"] = "Origin"
        return web.Response(status=204, headers=headers)

    async def _handle_dashboard(self, request):
        """Serve the web dashboard."""
        from aiohttp import web
        dashboard_path = Path(__file__).parent / "dashboard" / "index.html"
        if dashboard_path.exists():
            return web.FileResponse(dashboard_path)
        return self._error_response("Dashboard not found", 404)

    def create_app(self):
        """Create the aiohttp application."""
        from aiohttp import web

        self._app = web.Application()

        self._app.router.add_get("/api/sessions", self._handle_sessions_list)
        self._app.router.add_get("/api/sessions/{id}", self._handle_session_get)
        self._app.router.add_delete("/api/sessions/{id}", self._handle_session_delete)
        self._app.router.add_get("/api/health", self._handle_health_check)
        self._app.router.add_get("/api/proxy/status", self._handle_proxy_status)
        self._app.router.add_post("/api/export", self._handle_export)
        self._app.router.add_post("/api/share", self._handle_share_create)

        self._app.router.add_get("/api/monitor/status", self._handle_monitor_status)
        self._app.router.add_get("/api/monitor/sessions/{id}", self._handle_monitor_session)
        self._app.router.add_get("/api/monitor/sessions/{id}/cookies", self._handle_monitor_cookies)
        self._app.router.add_get("/api/monitor/events", self._handle_monitor_events)
        self._app.router.add_post("/api/monitor/start", self._handle_monitor_start)
        self._app.router.add_post("/api/monitor/stop", self._handle_monitor_stop)

        self._app.router.add_get("/api/sync", self._handle_sync_list)
        self._app.router.add_post("/api/sync/run", self._handle_sync_run)

        self._app.router.add_get("/", self._handle_dashboard)
        self._app.router.add_get("/dashboard", self._handle_dashboard)
        self._app.router.add_get("/dashboard/", self._handle_dashboard)

        self._app.router.add_route("OPTIONS", "/api/{tail:.*}", self._handle_options)

        return self._app

    async def _handle_sync_list(self, request):
        """List sync targets."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)
        from tokenade.core.importer.session_sync import SessionSyncDaemon
        daemon = SessionSyncDaemon.load_config()
        targets = daemon.get_status()
        return self._json_response({"targets": targets}, request=request)

    async def _handle_sync_run(self, request):
        """Run one-time sync."""
        if not self._check_auth(request):
            return self._error_response("Unauthorized", 401)
        from tokenade.core.importer.session_sync import SessionSyncDaemon
        daemon = SessionSyncDaemon.load_config()
        results = daemon.check_once()
        return self._json_response({"results": results}, request=request)

    async def start(self):
        """Start the API server."""
        from aiohttp import web

        if not self.config.api_key and self.config.host not in ("127.0.0.1", "localhost", "::1"):
            logger.warning("API server binding to %s without api_key configured", self.config.host)

        app = self.create_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()

        site = web.TCPSite(self._runner, self.config.host, self.config.port)
        await site.start()

        logger.info(f"API server listening on http://{self.config.host}:{self.config.port}")

    async def stop(self):
        """Stop the API server."""
        if self._monitor:
            self._monitor.stop()
            self._monitor = None
        if self._runner:
            await self._runner.cleanup()

    def get_endpoints(self) -> List[Dict]:
        """List all API endpoints."""
        return [
            {"method": "GET", "path": "/api/health", "description": "Health check"},
            {"method": "GET", "path": "/api/sessions", "description": "List sessions"},
            {"method": "GET", "path": "/api/sessions/{id}", "description": "Get session"},
            {"method": "DELETE", "path": "/api/sessions/{id}", "description": "Delete session"},
            {"method": "GET", "path": "/api/proxy/status", "description": "Proxy status"},
            {"method": "POST", "path": "/api/export", "description": "Export session"},
            {"method": "POST", "path": "/api/share", "description": "Create share link"},
            {"method": "GET", "path": "/api/monitor/status", "description": "Monitoring status"},
            {"method": "GET", "path": "/api/monitor/sessions/{id}", "description": "Session monitoring details"},
            {"method": "GET", "path": "/api/monitor/sessions/{id}/cookies", "description": "Cookie expiry timeline"},
            {"method": "GET", "path": "/api/monitor/events", "description": "Monitor event history"},
            {"method": "POST", "path": "/api/monitor/start", "description": "Start monitoring"},
            {"method": "POST", "path": "/api/monitor/stop", "description": "Stop monitoring"},
            {"method": "GET", "path": "/api/sync", "description": "List sync targets"},
            {"method": "POST", "path": "/api/sync/run", "description": "Run one-time sync"},
        ]
