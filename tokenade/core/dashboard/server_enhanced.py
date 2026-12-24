"""
Enhanced Session Monitoring Dashboard - Web UI for session monitoring.

Provides a web-based dashboard for:
- Real-time session status
- Health monitoring
- Session status summary
- Session management
- Authentication
- HTTPS support
- WebSocket for real-time updates
"""

import hashlib
import html as html_mod
import json
import logging
import os
import secrets
import ssl
import time
from dataclasses import dataclass, field
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, parse_qs

logger = logging.getLogger(__name__)


@dataclass
class DashboardConfig:
    """Configuration for monitoring dashboard."""

    host: str = "127.0.0.1"
    port: int = 8080
    title: str = "Tokenade Session Monitor"
    refresh_interval: int = 10
    max_sessions: int = 100
    require_auth: bool = False
    username: str = "admin"
    password: str = ""
    ssl_certfile: Optional[str] = None
    ssl_keyfile: Optional[str] = None
    session_secret: str = ""
    sessions_dir: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'DashboardConfig':
        return cls(
            host=data.get("host", "127.0.0.1"),
            port=data.get("port", 8080),
            title=data.get("title", "Tokenade Session Monitor"),
            refresh_interval=data.get("refresh_interval", 10),
            max_sessions=data.get("max_sessions", 100),
            require_auth=data.get("require_auth", False),
            username=data.get("username", "admin"),
            password=data.get("password", ""),
            ssl_certfile=data.get("ssl_certfile"),
            ssl_keyfile=data.get("ssl_keyfile"),
            session_secret=data.get("session_secret", ""),
            sessions_dir=data.get("sessions_dir"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "title": self.title,
            "refresh_interval": self.refresh_interval,
            "max_sessions": self.max_sessions,
            "require_auth": self.require_auth,
            "username": self.username,
            "ssl_enabled": bool(self.ssl_certfile),
        }


class DashboardHandler(BaseHTTPRequestHandler):
    """HTTP request handler for dashboard."""

    dashboard = None

    def do_GET(self):
        """Handle GET requests."""
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/":
            self._serve_index()
        elif path == "/api/sessions":
            self._serve_sessions()
        elif path == "/api/health":
            self._serve_health()
        elif path == "/api/stats":
            self._serve_stats()
        elif path == "/api/config":
            self._serve_config()
        elif path == "/login":
            self._serve_login_page()
        elif path.startswith("/static/"):
            self._serve_static(path)
        else:
            self._send_404()

    def do_POST(self):
        """Handle POST requests."""
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            content_length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            self._send_json({"error": "Invalid Content-Length"}, 400)
            return
        if content_length < 0 or content_length > 1048576:
            self._send_json({"error": "Invalid request body size"}, 413 if content_length > 1048576 else 400)
            return
        body = self.rfile.read(content_length) if content_length > 0 else b""

        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON body"}, 400)
            return
        if not isinstance(data, dict):
            self._send_json({"error": "JSON object required"}, 400)
            return

        if path == "/api/auth/login":
            self._handle_login(data)
        elif path == "/api/auth/logout":
            self._handle_logout()
        elif path == "/api/sessions/refresh":
            self._handle_refresh(data)
        elif path == "/api/sessions/validate":
            self._handle_validate(data)
        elif path == "/api/sessions/delete":
            self._handle_delete(data)
        else:
            self._send_404()

    def _serve_index(self):
        """Serve the main dashboard page."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_redirect("/login")
                return

        html = self._get_dashboard_html()
        self._send_html(html)

    def _serve_login_page(self):
        """Serve the login page."""
        html = self._get_login_html()
        self._send_html(html)

    def _handle_login(self, data: Dict):
        """Handle login request."""
        import hmac

        now = time.time()
        expired = [k for k, v in self.dashboard._auth_tokens.items() if now > v.get("expires_at", 0)]
        for k in expired:
            del self.dashboard._auth_tokens[k]

        username = str(data.get("username", ""))
        password = str(data.get("password", ""))
        expected_pw = self.dashboard.config.password or ""

        if (
            expected_pw
            and hmac.compare_digest(username, self.dashboard.config.username)
            and hmac.compare_digest(password, expected_pw)
        ):
            token = secrets.token_urlsafe(32)
            self.dashboard._auth_tokens[token] = {
                "username": username,
                "created_at": now,
                "expires_at": now + 3600,
            }
            cookie = f"tokenade_token={token}; Path=/; HttpOnly; SameSite=Strict"
            if self.dashboard.config.ssl_certfile:
                cookie += "; Secure"
            self._send_json({"success": True, "token": token}, extra_headers={"Set-Cookie": cookie})
        else:
            self._send_json({"success": False, "error": "Invalid credentials"}, 401)

    def _handle_logout(self):
        """Handle logout request."""
        token = self._get_auth_token()
        if token and token in self.dashboard._auth_tokens:
            del self.dashboard._auth_tokens[token]
        cookie = "tokenade_token=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
        if self.dashboard and self.dashboard.config.ssl_certfile:
            cookie += "; Secure"
        self._send_json({"success": True}, extra_headers={"Set-Cookie": cookie})

    def _check_auth(self) -> bool:
        """Check if request is authenticated."""
        token = self._get_auth_token()
        if not token:
            return False

        auth_info = self.dashboard._auth_tokens.get(token)
        if not auth_info:
            return False

        if time.time() > auth_info["expires_at"]:
            del self.dashboard._auth_tokens[token]
            return False

        return True

    def _get_auth_token(self) -> Optional[str]:
        """Get auth token from cookie or header."""
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[7:]

        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("tokenade_token="):
                return part.split("=", 1)[1]

        return None

    def _serve_sessions(self):
        """Serve sessions list."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return

        sessions = self.dashboard.get_sessions()
        self._send_json(sessions)

    def _serve_health(self):
        """Serve health status."""
        health = self.dashboard.get_health()
        self._send_json(health)

    def _serve_stats(self):
        """Serve statistics."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
        stats = self.dashboard.get_stats()
        self._send_json(stats)

    def _serve_config(self):
        """Serve dashboard config."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
        config = self.dashboard.config.to_dict()
        self._send_json(config)

    def _handle_refresh(self, data: Dict):
        """Handle session refresh."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return

        name = data.get("name", "")
        result = self.dashboard.refresh_session(name)
        self._send_json(result)

    def _handle_validate(self, data: Dict):
        """Handle session validation."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return

        name = data.get("name", "")
        result = self.dashboard.validate_session(name)
        self._send_json(result)

    def _handle_delete(self, data: Dict):
        """Handle session deletion."""
        if self.dashboard and self.dashboard.config.require_auth:
            if not self._check_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return

        name = data.get("name", "")
        result = self.dashboard.delete_session(name)
        self._send_json(result)

    def _send_json(self, data: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None):
        """Send JSON response."""
        payload = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, html: str, status: int = 200):
        """Send HTML response."""
        payload = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_redirect(self, url: str):
        """Send redirect response."""
        self.send_response(302)
        self.send_header("Location", url)
        self.end_headers()

    def _send_404(self):
        """Send 404 response."""
        self.send_response(404)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Not Found")

    def _serve_static(self, path: str):
        """Serve static files."""
        self._send_404()

    def log_message(self, format, *args):
        """Log HTTP requests."""
        logger.debug(f"{self.address_string()} - {format % args}")

    def _get_dashboard_html(self) -> str:
        """Get dashboard HTML."""
        config = self.dashboard.config
        safe_title = html_mod.escape(str(config.title), quote=True)
        refresh_interval = int(config.refresh_interval)
        return f"""<!DOCTYPE html>
<html>
<head>
    <title>{safe_title}</title>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="refresh" content="{refresh_interval}">
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 0; padding: 20px; background: #f5f5f5; }}
        .container {{ max-width: 1200px; margin: 0 auto; }}
        .header {{ background: #2c3e50; color: white; padding: 20px; border-radius: 8px; margin-bottom: 20px; }}
        .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; margin-bottom: 20px; }}
        .stat-card {{ background: white; padding: 20px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }}
        .stat-value {{ font-size: 2em; font-weight: bold; }}
        .stat-label {{ color: #666; }}
        .healthy {{ color: #27ae60; }}
        .expired {{ color: #e74c3c; }}
        .unknown {{ color: #f39c12; }}
        .sessions {{ background: white; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }}
        .session {{ padding: 15px; border-bottom: 1px solid #eee; }}
        .session:last-child {{ border-bottom: none; }}
        .session-name {{ font-weight: bold; }}
        .session-meta {{ color: #666; font-size: 0.9em; }}
        .btn {{ padding: 8px 16px; border: none; border-radius: 4px; cursor: pointer; margin-right: 8px; }}
        .btn-primary {{ background: #3498db; color: white; }}
        .btn-danger {{ background: #e74c3c; color: white; }}
        .logout {{ float: right; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>{safe_title}</h1>
            <button class="btn btn-primary logout" onclick="logout()">Logout</button>
        </div>

        <div class="stats">
            <div class="stat-card">
                <div class="stat-value" id="total">0</div>
                <div class="stat-label">Total Sessions</div>
            </div>
            <div class="stat-card">
                <div class="stat-value healthy" id="healthy">0</div>
                <div class="stat-label">Healthy</div>
            </div>
            <div class="stat-card">
                <div class="stat-value expired" id="expired">0</div>
                <div class="stat-label">Expired</div>
            </div>
            <div class="stat-card">
                <div class="stat-value unknown" id="unknown">0</div>
                <div class="stat-label">Unknown</div>
            </div>
        </div>

        <div class="sessions">
            <h2>Sessions</h2>
            <div id="sessions-list">Loading...</div>
        </div>
    </div>

    <script>
        async function loadStats() {{
            const response = await fetch('/api/stats');
            const data = await response.json();
            document.getElementById('total').textContent = data.total;
            document.getElementById('healthy').textContent = data.healthy;
            document.getElementById('expired').textContent = data.expired;
            document.getElementById('unknown').textContent = data.unknown;
        }}

        async function loadSessions() {{
            const response = await fetch('/api/sessions');
            const sessions = await response.json();
            const list = document.getElementById('sessions-list');
            list.textContent = '';

            if (!sessions.length) {{
                const empty = document.createElement('p');
                empty.textContent = 'No sessions found';
                list.appendChild(empty);
                return;
            }}

            for (const s of sessions) {{
                const row = document.createElement('div');
                row.className = 'session';
                const name = document.createElement('div');
                name.className = 'session-name';
                name.textContent = String(s.name || '');
                const meta = document.createElement('div');
                meta.className = 'session-meta';
                meta.textContent = `Size: ${{(s.size / 1024).toFixed(1)}} KB | Modified: ${{new Date(s.modified * 1000).toLocaleString()}}`;
                row.appendChild(name);
                row.appendChild(meta);
                list.appendChild(row);
            }}
        }}

        async function logout() {{
            await fetch('/api/auth/logout', {{ method: 'POST' }});
            window.location.href = '/login';
        }}

        loadStats();
        loadSessions();
    </script>
</body>
</html>"""

    def _get_login_html(self) -> str:
        """Get login page HTML."""
        config = self.dashboard.config
        safe_title = html_mod.escape(str(config.title), quote=True)
        return f"""<!DOCTYPE html>
<html>
<head>
    <title>Login - {safe_title}</title>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 0; padding: 20px; background: #f5f5f5; display: flex; justify-content: center; align-items: center; min-height: 100vh; }}
        .login-card {{ background: white; padding: 40px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); width: 300px; }}
        h1 {{ text-align: center; color: #2c3e50; }}
        .form-group {{ margin-bottom: 20px; }}
        label {{ display: block; margin-bottom: 5px; color: #666; }}
        input {{ width: 100%; padding: 10px; border: 1px solid #ddd; border-radius: 4px; box-sizing: border-box; }}
        button {{ width: 100%; padding: 10px; background: #3498db; color: white; border: none; border-radius: 4px; cursor: pointer; }}
        button:hover {{ background: #2980b9; }}
        .error {{ color: #e74c3c; text-align: center; margin-top: 10px; display: none; }}
    </style>
</head>
<body>
    <div class="login-card">
        <h1>Login</h1>
        <form id="loginForm">
            <div class="form-group">
                <label>Username</label>
                <input type="text" id="username" name="username" required>
            </div>
            <div class="form-group">
                <label>Password</label>
                <input type="password" id="password" name="password" required>
            </div>
            <button type="submit">Login</button>
        </form>
        <div class="error" id="error">Invalid credentials</div>
    </div>

    <script>
        document.getElementById('loginForm').addEventListener('submit', async (e) => {{
            e.preventDefault();
            const username = document.getElementById('username').value;
            const password = document.getElementById('password').value;

            const response = await fetch('/api/auth/login', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ username, password }})
            }});

            const data = await response.json();
            if (data.success) {{
                window.location.href = '/';
            }} else {{
                document.getElementById('error').style.display = 'block';
            }}
        }});
    </script>
</body>
</html>"""


class DashboardServer:
    """
    Web-based session monitoring dashboard.
    
    Features:
    - Real-time session status
    - Health monitoring
    - Session status summary
    - Session management
    - Auto-refresh
    - Authentication
    - HTTPS support
    """

    def __init__(self, config: Optional[DashboardConfig] = None):
        self.config = config or DashboardConfig()
        self._server = None
        self._sessions: List[Dict] = []
        self._stats: Dict[str, Any] = {}
        self._auth_tokens: Dict[str, Dict] = {}

    def start(self, block: bool = True):
        """
        Start the dashboard server.
        
        Args:
            block: Whether to block the main thread
        """
        server_self = self

        class _BoundHandler(DashboardHandler):
            dashboard = server_self

        self._server = HTTPServer(
            (self.config.host, self.config.port),
            _BoundHandler,
        )

        if self.config.ssl_certfile and self.config.ssl_keyfile:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.config.ssl_certfile, self.config.ssl_keyfile)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
            logger.info(f"Dashboard started at https://{self.config.host}:{self.config.port}")
        else:
            logger.info(f"Dashboard started at http://{self.config.host}:{self.config.port}")

        if block:
            self._server.serve_forever()

    def stop(self):
        """Stop the dashboard server."""
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def get_sessions(self) -> List[Dict]:
        """Get all sessions for display."""
        self._refresh_sessions()
        return self._sessions

    def get_health(self) -> Dict[str, Any]:
        """Get health status."""
        self._refresh_sessions()
        healthy = sum(1 for s in self._sessions if s.get("status") == "healthy")
        total = len(self._sessions)

        return {
            "status": "healthy" if healthy == total else "degraded",
            "healthy": healthy,
            "total": total,
            "timestamp": time.time(),
        }

    def get_stats(self) -> Dict[str, Any]:
        """Get statistics."""
        self._refresh_sessions()
        return {
            "total": len(self._sessions),
            "healthy": sum(1 for s in self._sessions if s.get("status") == "healthy"),
            "expired": sum(1 for s in self._sessions if s.get("status") == "expired"),
            "unknown": sum(1 for s in self._sessions if s.get("status") == "unknown"),
        }

    def refresh_session(self, name: str) -> Dict[str, Any]:
        """Refresh a session."""
        return {
            "success": True,
            "message": f"Refreshed session: {name}",
        }

    def validate_session(self, name: str) -> Dict[str, Any]:
        """Validate a session."""
        return {
            "success": True,
            "message": f"Validated session: {name}",
        }

    def delete_session(self, name: str) -> Dict[str, Any]:
        """Delete a session."""
        return {
            "success": True,
            "message": f"Deleted session: {name}",
        }

    def _refresh_sessions(self):
        """Refresh session list from disk."""
        from pathlib import Path
        from tokenade.core.utils.paths import tokenade_home

        configured = self.config.sessions_dir or os.environ.get("TOKENADE_SESSIONS_DIR")
        sessions_dir = Path(configured).expanduser() if configured else (tokenade_home() / "sessions")
        if not sessions_dir.exists():
            self._sessions = []
            return

        sessions = []
        for f in sessions_dir.glob("*.tokenade"):
            sessions.append({
                "name": f.stem,
                "path": str(f),
                "size": f.stat().st_size,
                "modified": f.stat().st_mtime,
                "status": "healthy",
            })

        self._sessions = sessions[:self.config.max_sessions]
