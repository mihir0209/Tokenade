"""
Session sharing: generate shareable encrypted links, QR codes, email/webhook delivery.

Features:
- Time-limited encrypted share links
- Usage-limited links (optional max uses)
- Password protection (optional)
- QR code generation for mobile transfer
- Email delivery (SMTP integration)
- Webhook delivery (POST to any URL)
- Session versioning (track changes over time)
- Self-contained HTML pages for offline sharing
"""

import base64
import hashlib
import hmac
import html as html_mod
import json
import logging
import os
import secrets
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional, Dict, Tuple, List
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_SHARE_URL_V2_MAGIC = b"TKS2"
_PBKDF2_ITERATIONS = 600_000
_LEGACY_PBKDF2_ITERATIONS = 200_000
_KDF_MIN_ITERATIONS = 100_000
_KDF_MAX_ITERATIONS = 5_000_000


def _safe_child_path(base_dir: Path, raw_id: str, suffix: str = ".json") -> Path:
    """Resolve raw_id under base_dir, rejecting path traversal."""
    if not raw_id or "\x00" in raw_id or "/" in raw_id or "\\" in raw_id or raw_id in (".", "..") or ".." in raw_id:
        raise ValueError(f"Invalid identifier: {raw_id!r}")
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / f"{raw_id}{suffix}").resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError(f"Identifier escapes directory: {raw_id!r}")
    return candidate


def _write_private_text(path: Path, text: str) -> None:
    """Write UTF-8 text creating the file with 0o600 permissions."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _script_safe_json(obj: Dict) -> str:
    """Serialize JSON safe for embedding inside an inline <script> tag."""
    return (
        json.dumps(obj, indent=2)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


@dataclass
class ShareConfig:
    """Configuration for session sharing."""
    expiry_hours: int = 24  # Link expires after 24 hours
    max_uses: int = 0  # 0 = unlimited
    password_protected: bool = False
    password: Optional[str] = None
    # Email delivery
    email_recipients: List[str] = field(default_factory=list)
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from: Optional[str] = None
    # Webhook delivery
    webhook_url: Optional[str] = None
    webhook_secret: Optional[str] = None  # HMAC secret for signing


@dataclass
class SessionVersion:
    """A version of a shared session."""
    version_id: str
    created_at: float
    cookies_count: int
    changes: str  # Description of what changed
    session_data: Dict


@dataclass
class SharedSession:
    """A shared session with metadata."""
    session_id: str
    created_at: float
    expires_at: float
    max_uses: int
    use_count: int
    password_hash: Optional[str]
    session_data: Dict


class SessionSharer:
    """
    Generate shareable encrypted session links and QR codes.

    Features:
    - Time-limited links (configurable expiry)
    - Usage-limited links (optional max uses)
    - Password protection (optional)
    - QR code generation for mobile transfer
    - Email delivery (SMTP integration)
    - Webhook delivery (POST to any URL)
    - Session versioning (track changes over time)
    - Self-contained links (no server needed)
    """

    def __init__(self, storage_dir: Optional[str] = None):
        from tokenade.core.utils.paths import expand_user, tokenade_dir
        self.storage_dir = expand_user(storage_dir) if storage_dir else tokenade_dir() / "shared"
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.versions_dir = self.storage_dir / "versions"
        self.versions_dir.mkdir(parents=True, exist_ok=True)

    def create_share_link(
        self,
        session: Dict,
        config: Optional[ShareConfig] = None,
    ) -> Tuple[str, str]:
        """
        Create a shareable encrypted session link.

        Returns:
            Tuple of (share_url, session_id)
        """
        config = config or ShareConfig()

        # Generate session ID
        session_id = secrets.token_urlsafe(16)

        # Create expiry timestamp
        created_at = time.time()
        expires_at = created_at + (config.expiry_hours * 3600)

        # Hash password and encrypt stored payload if password-protected
        password_hash = None
        stored_session_data = session
        if config.password_protected:
            if not config.password:
                raise ValueError("password is required when password_protected=True")
            password_hash = hashlib.sha256(config.password.encode()).hexdigest()
            stored_session_data = self._encrypt_stored_session(session, config.password)

        # Create shared session
        shared = SharedSession(
            session_id=session_id,
            created_at=created_at,
            expires_at=expires_at,
            max_uses=config.max_uses,
            use_count=0,
            password_hash=password_hash,
            session_data=stored_session_data,
        )

        # Save to storage
        self._save_shared(shared)

        # Generate share URL (self-contained, no server needed)
        share_url = self._generate_share_url(session, session_id, config.password)

        logger.info(f"Created share link: {session_id} (expires in {config.expiry_hours}h)")

        return share_url, session_id

    def _generate_share_url(
        self,
        session: Dict,
        session_id: str,
        password: Optional[str] = None,
    ) -> str:
        """Generate an encrypted share URL.

        If a password is provided, the payload is encrypted with a
        password-derived key (PBKDF2 + AES-256-GCM).  Without a password
        the data is encrypted with a random key that is embedded in the
        URL (obfuscation only — anyone with the URL can decrypt).
        """
        payload_json = json.dumps(session, separators=(",", ":")).encode()

        # Random salt and IV for AES-GCM
        salt = secrets.token_bytes(16)
        iv = secrets.token_bytes(12)

        if password:
            # Derive key from password (PBKDF2-HMAC-SHA256, 600k iterations)
            key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
        else:
            # Random key (embedded later so the URL is self-contained)
            key = secrets.token_bytes(32)

        # AES-256-GCM encryption
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        aesgcm = AESGCM(key)
        ciphertext = aesgcm.encrypt(iv, payload_json, None)  # includes tag

        # Build binary payload: [TKS2] + salt(16) + iv(12) + key(32, only if no password) + ciphertext
        parts = [_SHARE_URL_V2_MAGIC, salt, iv] if password else [salt, iv, key]
        parts.append(ciphertext)
        raw = b"".join(parts)

        payload_b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        return f"tokenade://share/{payload_b64}"

    def create_qr_code(
        self,
        session: Dict,
        output_path: str,
        config: Optional[ShareConfig] = None,
    ) -> str:
        """
        Generate a QR code for mobile transfer.

        Returns:
            Path to QR code image
        """
        try:
            import qrcode
        except ImportError:
            raise ImportError(
                "qrcode is required for QR code generation. "
                "Install with: pip install qrcode[pil]"
            )

        # Create share URL
        share_url, session_id = self.create_share_link(session, config)

        # Generate QR code
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
        )
        qr.add_data(share_url)
        qr.make(fit=True)

        # Create QR code image
        img = qr.make_image(fill_color="black", back_color="white")

        # Save to file
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(output_path))

        logger.info(f"QR code saved to {output_path}")

        return str(output_path)

    def load_shared(
        self,
        session_id: str,
        password: Optional[str] = None,
    ) -> Optional[Dict]:
        """
        Load a shared session by ID.

        Returns:
            Session data or None if expired/invalid
        """
        shared = self._load_shared(session_id)
        if not shared:
            return None

        # Check expiry
        if time.time() > shared.expires_at:
            logger.warning(f"Shared session {session_id} has expired")
            self._delete_shared(session_id)
            return None

        # Check usage limit
        if shared.max_uses > 0 and shared.use_count >= shared.max_uses:
            logger.warning(f"Shared session {session_id} has reached max uses")
            self._delete_shared(session_id)
            return None

        # Check password
        if shared.password_hash:
            if not password:
                logger.warning(f"Shared session {session_id} requires password")
                return None
            password_hash = hashlib.sha256(password.encode()).hexdigest()
            if not hmac.compare_digest(password_hash, shared.password_hash):
                logger.warning(f"Invalid password for shared session {session_id}")
                return None

        session_data = shared.session_data
        if isinstance(session_data, dict) and session_data.get("__tokenade_encrypted__"):
            if not password:
                return None
            try:
                session_data = self._decrypt_stored_session(session_data, password)
            except Exception as exc:
                logger.warning(f"Failed to decrypt shared session {session_id}: {exc}")
                return None

        # Increment use count
        shared.use_count += 1
        self._save_shared(shared)

        return session_data

    @staticmethod
    def _encrypt_stored_session(session: Dict, password: str) -> Dict:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        salt = secrets.token_bytes(16)
        iv = secrets.token_bytes(12)
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
        plaintext = json.dumps(session, separators=(",", ":")).encode("utf-8")
        ct = AESGCM(key).encrypt(iv, plaintext, None)
        return {
            "__tokenade_encrypted__": True,
            "kdf_iters": _PBKDF2_ITERATIONS,
            "salt": base64.b64encode(salt).decode("ascii"),
            "iv": base64.b64encode(iv).decode("ascii"),
            "ciphertext": base64.b64encode(ct).decode("ascii"),
        }

    @staticmethod
    def _decrypt_stored_session(blob: Dict, password: str) -> Dict:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        salt = base64.b64decode(blob["salt"])
        iv = base64.b64decode(blob["iv"])
        ct = base64.b64decode(blob["ciphertext"])
        if len(salt) != 16 or len(iv) != 12 or len(ct) < 16:
            raise ValueError("Invalid encrypted session payload")
        iters = blob.get("kdf_iters", _LEGACY_PBKDF2_ITERATIONS)
        if not isinstance(iters, int) or isinstance(iters, bool) or not (
            _KDF_MIN_ITERATIONS <= iters <= _KDF_MAX_ITERATIONS
        ):
            raise ValueError("Invalid KDF iteration count")
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iters)
        plaintext = AESGCM(key).decrypt(iv, ct, None)
        return json.loads(plaintext.decode("utf-8"))

    def load_from_url(self, share_url: str, password: Optional[str] = None) -> Optional[Dict]:
        """
        Load session from an encrypted share URL.

        Returns:
            Session data or None if invalid / wrong password
        """
        try:
            # Parse URL
            if share_url.startswith("tokenade://share/"):
                payload_b64 = share_url[len("tokenade://share/"):]
            else:
                payload_b64 = share_url

            # Restore base64 padding
            payload_b64 += "=" * (4 - len(payload_b64) % 4) if len(payload_b64) % 4 else ""

            raw = base64.urlsafe_b64decode(payload_b64)

            # Binary layout: [TKS2] + salt(16) + iv(12) + [key(32)] + ciphertext
            if password:
                if raw.startswith(_SHARE_URL_V2_MAGIC):
                    if len(raw) < len(_SHARE_URL_V2_MAGIC) + 16 + 12 + 16:
                        raise ValueError("Share URL payload too short")
                    offset = len(_SHARE_URL_V2_MAGIC)
                    salt = raw[offset:offset + 16]
                    iv = raw[offset + 16:offset + 28]
                    ciphertext = raw[offset + 28:]
                    iterations = _PBKDF2_ITERATIONS
                else:
                    if len(raw) < 16 + 12 + 16:
                        raise ValueError("Share URL payload too short")
                    salt = raw[:16]
                    iv = raw[16:28]
                    ciphertext = raw[28:]
                    iterations = _LEGACY_PBKDF2_ITERATIONS
                key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
            else:
                # Key is embedded in the payload
                if len(raw) < 16 + 12 + 32 + 16:
                    raise ValueError("Share URL payload too short")
                iv = raw[16:28]
                key = raw[28:60]
                ciphertext = raw[60:]

            # AES-256-GCM decryption
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            aesgcm = AESGCM(key)
            payload_json = aesgcm.decrypt(iv, ciphertext, None)
            payload = json.loads(payload_json)

            return payload

        except Exception as e:
            logger.error(f"Failed to load share URL: {e}")
            return None

    def list_shared(self) -> list:
        """List all active shared sessions."""
        shared_list = []

        for path in self.storage_dir.glob("*.json"):
            try:
                with open(path, "r") as f:
                    data = json.load(f)

                shared = SharedSession(**data)

                # Check if expired
                if time.time() > shared.expires_at:
                    self._delete_shared(shared.session_id)
                    continue

                shared_list.append({
                    "session_id": shared.session_id,
                    "created_at": shared.created_at,
                    "expires_at": shared.expires_at,
                    "use_count": shared.use_count,
                    "max_uses": shared.max_uses,
                    "has_password": shared.password_hash is not None,
                })
            except Exception as e:
                logger.warning(f"Failed to load shared session {path}: {e}")

        return shared_list

    def revoke_share(self, session_id: str) -> bool:
        """Revoke a shared session."""
        try:
            self._delete_shared(session_id)
            logger.info(f"Revoked shared session {session_id}")
            return True
        except Exception:
            return False

    def send_email(
        self,
        session: Dict,
        config: ShareConfig,
        subject: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        Send session share link via email.

        Returns:
            Tuple of (success, message)
        """
        if not config.smtp_host:
            return False, "SMTP host not configured"
        if not config.email_recipients:
            return False, "No email recipients"

        # Create share link
        share_url, session_id = self.create_share_link(session, config)

        site_name = session.get("site_name", "Unknown")
        subject = subject or f"Tokenade Session Share: {site_name}"

        # Build email body
        body = f"""Tokenade Shared Session

Site: {site_name}
Cookies: {len(session.get('cookies', []))}
Expires: {config.expiry_hours} hours from now
{'Password protected: Yes' if config.password_protected else ''}

To import this session:
1. Install Tokenade: pip install tokenade
2. Run: tokenade import {share_url}

Or open this link directly in your browser to download the session file.

---
Generated by Tokenade v2.5.0
"""

        try:
            msg = MIMEMultipart()
            msg["From"] = config.smtp_from or config.smtp_user
            msg["To"] = ", ".join(config.email_recipients)
            msg["Subject"] = subject
            msg.attach(MIMEText(body, "plain"))

            with smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=15) as server:
                server.starttls(context=ssl.create_default_context())
                if config.smtp_user and config.smtp_password:
                    server.login(config.smtp_user, config.smtp_password)
                server.sendmail(
                    config.smtp_from or config.smtp_user,
                    config.email_recipients,
                    msg.as_string(),
                )

            logger.info(f"Email sent to {len(config.email_recipients)} recipients")
            return True, f"Email sent to {len(config.email_recipients)} recipients"

        except Exception as e:
            logger.error(f"Email send failed: {e}")
            return False, str(e)

    def send_webhook(
        self,
        session: Dict,
        config: ShareConfig,
    ) -> Tuple[bool, str]:
        """
        Send session data to a webhook URL via HTTP POST.

        Returns:
            Tuple of (success, message)
        """
        import hmac
        import urllib.request
        import urllib.error
        from tokenade.core.proxy.cdp_stealth import is_safe_url

        if not config.webhook_url:
            return False, "Webhook URL not configured"

        # Validate URL scheme first, then reject internal/private SSRF targets
        parsed = urlparse(config.webhook_url)
        if parsed.scheme not in ("http", "https"):
            return False, "Invalid webhook URL scheme"
        if not is_safe_url(config.webhook_url):
            return False, "Blocked unsafe webhook URL target"

        # Create share link
        share_url, session_id = self.create_share_link(session, config)

        # Build payload
        payload = {
            "event": "session_shared",
            "session_id": session_id,
            "share_url": share_url,
            "site_name": session.get("site_name", "unknown"),
            "cookies_count": len(session.get("cookies", [])),
            "expires_in_hours": config.expiry_hours,
            "password_protected": config.password_protected,
            "timestamp": time.time(),
        }

        # Sign payload if secret is provided
        headers = {"Content-Type": "application/json"}
        if config.webhook_secret:
            signature = hmac.HMAC(
                config.webhook_secret.encode(),
                json.dumps(payload, separators=(",", ":")).encode(),
                hashlib.sha256,
            ).hexdigest()
            headers["X-Tokenade-Signature"] = f"sha256={signature}"

        try:
            data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            req = urllib.request.Request(
                config.webhook_url,
                data=data,
                headers=headers,
                method="POST",
            )

            with urllib.request.urlopen(req, timeout=10) as resp:
                status_code = resp.getcode()
                response_text = resp.read().decode("utf-8", errors="replace")

            if 200 <= status_code < 300:
                logger.info(f"Webhook delivered to {config.webhook_url}")
                return True, f"Webhook delivered (HTTP {status_code})"
            else:
                return False, f"Webhook failed (HTTP {status_code}): {response_text}"

        except urllib.error.HTTPError as e:
            logger.error(f"Webhook delivery failed: HTTP {e.code}")
            return False, f"Webhook failed (HTTP {e.code}): {e.read().decode('utf-8', errors='replace')}"
        except Exception as e:
            logger.error(f"Webhook delivery failed: {e}")
            return False, str(e)

    def create_version(
        self,
        session: Dict,
        changes: str = "Initial version",
    ) -> str:
        """
        Create a new version of a session.

        Returns:
            Version ID
        """
        site_name = session.get("site_name", "unknown")
        # Monotonic created_at: versions stamped within one clock tick
        # (common on Windows, whose clock granularity is coarse) would
        # otherwise tie and make newest-first listing nondeterministic.
        now = time.time()
        last = getattr(self, "_last_version_ts", 0.0)
        if now <= last:
            now = last + 0.001
        self._last_version_ts = now
        version_id = f"{site_name}_{int(now)}_{secrets.token_hex(4)}"

        version = SessionVersion(
            version_id=version_id,
            created_at=now,
            cookies_count=len(session.get("cookies", [])),
            changes=changes,
            session_data=session,
        )

        # Save version
        version_path = _safe_child_path(self.versions_dir, version_id)
        _write_private_text(version_path, json.dumps({
            "version_id": version.version_id,
            "created_at": version.created_at,
            "cookies_count": version.cookies_count,
            "changes": version.changes,
            "session_data": version.session_data,
        }, indent=2))

        logger.info(f"Created session version: {version_id}")
        return version_id

    def list_versions(self, site_name: Optional[str] = None) -> List[Dict]:
        """List all session versions, optionally filtered by site name."""
        versions = []

        for path in self.versions_dir.glob("*.json"):
            try:
                with open(path, "r") as f:
                    data = json.load(f)

                if site_name and not data.get("version_id", "").startswith(site_name):
                    continue

                versions.append({
                    "version_id": data["version_id"],
                    "created_at": data["created_at"],
                    "cookies_count": data["cookies_count"],
                    "changes": data["changes"],
                })
            except Exception as e:
                logger.warning(f"Failed to load version {path}: {e}")

        return sorted(versions, key=lambda v: v["created_at"], reverse=True)

    def load_version(self, version_id: str) -> Optional[Dict]:
        """Load a specific session version."""
        try:
            version_path = _safe_child_path(self.versions_dir, version_id)
        except ValueError:
            return None

        if not version_path.exists():
            return None

        try:
            with open(version_path, "r") as f:
                data = json.load(f)
            return data.get("session_data")
        except Exception:
            return None

    def rollback_version(self, version_id: str) -> Optional[Dict]:
        """
        Rollback to a previous session version.

        Returns:
            The session data from the specified version, or None
        """
        session_data = self.load_version(version_id)
        if session_data:
            logger.info(f"Rolled back to version: {version_id}")
        return session_data

    def _save_shared(self, shared: SharedSession):
        """Save shared session to storage."""
        path = _safe_child_path(self.storage_dir, shared.session_id)

        data = {
            "session_id": shared.session_id,
            "created_at": shared.created_at,
            "expires_at": shared.expires_at,
            "max_uses": shared.max_uses,
            "use_count": shared.use_count,
            "password_hash": shared.password_hash,
            "session_data": shared.session_data,
        }

        _write_private_text(path, json.dumps(data, indent=2))

    def _load_shared(self, session_id: str) -> Optional[SharedSession]:
        """Load shared session from storage."""
        try:
            path = _safe_child_path(self.storage_dir, session_id)
        except ValueError:
            return None

        if not path.exists():
            return None

        try:
            with open(path, "r") as f:
                data = json.load(f)
            return SharedSession(**data)
        except Exception:
            return None

    def _delete_shared(self, session_id: str):
        """Delete shared session from storage."""
        try:
            path = _safe_child_path(self.storage_dir, session_id)
        except ValueError:
            return
        if path.exists():
            path.unlink()


def generate_share_html(session: Dict, output_path: str) -> str:
    """
    Generate an HTML page that can decode and display a shared session.

    This allows sharing via simple HTML files that work offline.
    """
    session_json = _script_safe_json(session)
    site_name_escaped = html_mod.escape(str(session.get("site_name", "unknown")), quote=True)
    created_at_escaped = html_mod.escape(str(session.get("created_at", "unknown")), quote=True)

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Tokenade Shared Session</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #0a0a0a; color: #fff; min-height: 100vh;
            display: flex; justify-content: center; align-items: center;
        }}
        .container {{ max-width: 600px; padding: 40px; width: 100%; }}
        h1 {{ color: #00ff88; margin-bottom: 20px; }}
        .info {{ color: #888; margin-bottom: 30px; line-height: 1.6; }}
        .card {{
            background: #1a1a1a; border-radius: 12px; padding: 24px;
            margin-bottom: 20px; border: 1px solid #333;
        }}
        .card h3 {{ color: #00ff88; margin-bottom: 12px; }}
        .info-row {{ display: flex; justify-content: space-between; margin: 8px 0; }}
        .info-label {{ color: #888; }}
        .info-value {{ color: #fff; font-weight: 500; }}
        .btn {{
            background: #00ff88; color: #000; padding: 12px 24px;
            border-radius: 8px; border: none; font-size: 1em; font-weight: 600;
            cursor: pointer; width: 100%; margin-top: 20px;
        }}
        .btn:hover {{ background: #00cc6a; }}
        .btn:disabled {{ background: #333; color: #666; cursor: not-allowed; }}
        .status {{
            padding: 8px 16px; border-radius: 20px;
            display: inline-block; margin: 10px 0;
        }}
        .status-ok {{ background: #00ff8822; color: #00ff88; border: 1px solid #00ff88; }}
        .status-expired {{ background: #ff6b6b22; color: #ff6b6b; border: 1px solid #ff6b6b; }}
    </style>
</head>
<body>
    <div class="container">
        <h1>Tokenade Shared Session</h1>
        <p class="info">
            This page contains a shared browser session. Click below to download the session file.
        </p>

        <div class="card">
            <h3>Session Info</h3>
            <div class="info-row">
                <span class="info-label">Site</span>
                <span class="info-value">{site_name_escaped}</span>
            </div>
            <div class="info-row">
                <span class="info-label">Cookies</span>
                <span class="info-value">{len(session.get('cookies', []))}</span>
            </div>
            <div class="info-row">
                <span class="info-label">Created</span>
                <span class="info-value">{created_at_escaped}</span>
            </div>
        </div>

        <button class="btn" id="download-btn">
            Download Session File (.tokenade)
        </button>

        <p class="info" style="margin-top: 20px; font-size: 0.9em;">
            Use with Tokenade: <code>tokenade proxy -s downloaded_file.tokenade</code>
        </p>
    </div>

    <script>
        const sessionData = {session_json};

        document.getElementById('download-btn').addEventListener('click', function downloadSession() {{
            const blob = new Blob([JSON.stringify(sessionData, null, 2)], {{ type: 'application/json' }});
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            const safeName = String(sessionData.site_name || 'session').replace(/[^a-zA-Z0-9._-]/g, '_');
            a.download = `${{safeName}}.tokenade`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        }});
    </script>
</body>
</html>"""

    _write_private_text(Path(output_path), html)

    return output_path
