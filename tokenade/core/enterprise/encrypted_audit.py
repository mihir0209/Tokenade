"""
Encrypted Audit Logging for Tokenade.

Provides encrypted audit logging with:
- AES-256-GCM encryption for log entries
- Key rotation support
- Secure key storage
- Tamper-evident logging
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_GENESIS_HASH = "0" * 64


@dataclass
class EncryptedAuditConfig:
    """Configuration for encrypted audit logging."""

    log_dir: str = "~/.tokenade/audit"
    encryption_key: Optional[str] = None
    key_rotation_days: int = 30
    max_entries_per_file: int = 10000

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'EncryptedAuditConfig':
        return cls(
            log_dir=data.get("log_dir", "~/.tokenade/audit"),
            encryption_key=data.get("encryption_key"),
            key_rotation_days=data.get("key_rotation_days", 30),
            max_entries_per_file=data.get("max_entries_per_file", 10000),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "log_dir": self.log_dir,
            "key_rotation_days": self.key_rotation_days,
            "max_entries_per_file": self.max_entries_per_file,
        }


class EncryptedAuditLogger:
    """
    Encrypted audit logging system.
    
    Features:
    - AES-256-GCM encryption for log entries
    - Key rotation support
    - Secure key storage
    - Tamper-evident hash-chained logging
    - Query capabilities
    """

    def __init__(self, config: Optional[EncryptedAuditConfig] = None):
        self.config = config or EncryptedAuditConfig()
        self._log_dir = Path(self.config.log_dir).expanduser()
        self._log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._current_file: Optional[Path] = None
        self._current_count = 0
        self._prev_hash = _GENESIS_HASH
        self._encryption_key = self._get_or_create_key()
        self._init_current_file()

    def _get_or_create_key(self) -> bytes:
        """Honor config.encryption_key if set, else read/create private audit.key."""
        if self.config.encryption_key:
            raw_cfg = self.config.encryption_key
            try:
                decoded = base64.b64decode(raw_cfg, validate=True)
                if len(decoded) == 32:
                    return decoded
            except Exception:
                pass
            return hashlib.sha256(raw_cfg.encode("utf-8")).digest()

        from tokenade.core.crypto.at_rest import atomic_write_private

        key_file = self._log_dir / "audit.key"
        if key_file.exists():
            return key_file.read_bytes()

        key = secrets.token_bytes(32)
        atomic_write_private(key_file, key)
        return key

    @staticmethod
    def _count_lines(path: Path) -> int:
        with open(path, encoding="utf-8") as f:
            return sum(1 for _ in f)

    def _init_current_file(self, force_new: bool = False):
        """Initialize current log file and recover latest chain hash."""
        today = time.strftime("%Y-%m-%d")
        base_file = self._log_dir / f"encrypted_audit_{today}.jsonl"
        target = base_file
        seq = 1
        if force_new or (
            base_file.exists()
            and self._count_lines(base_file) >= self.config.max_entries_per_file
        ):
            while True:
                candidate = self._log_dir / f"encrypted_audit_{today}_{seq}.jsonl"
                if not candidate.exists():
                    target = candidate
                    break
                if not force_new:
                    if self._count_lines(candidate) < self.config.max_entries_per_file:
                        target = candidate
                        break
                seq += 1

        self._current_file = target
        self._current_count = 0
        self._prev_hash = _GENESIS_HASH
        if self._current_file.exists():
            last_line = ""
            with open(self._current_file, encoding="utf-8") as f:
                for line in f:
                    self._current_count += 1
                    if line.strip():
                        last_line = line.strip()
            if last_line:
                try:
                    self._prev_hash = json.loads(last_line).get("entry_hash", _GENESIS_HASH)
                except Exception:
                    pass

    def log(
        self,
        user_id: str,
        action: str,
        resource: str,
        resource_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None,
        success: bool = True,
        error_message: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Log an encrypted, hash-chained audit event."""
        entry_data = {
            "timestamp": time.time(),
            "user_id": user_id,
            "action": action,
            "resource": resource,
            "resource_id": resource_id,
            "details": details or {},
            "ip_address": ip_address,
            "success": success,
            "error_message": error_message,
        }

        self._ensure_current_file()
        encrypted_entry = self._encrypt_entry(entry_data, prev_hash=self._prev_hash)
        self._write_encrypted_entry(encrypted_entry)
        self._prev_hash = encrypted_entry["entry_hash"]

        return {
            "timestamp": entry_data["timestamp"],
            "checksum": encrypted_entry["checksum"],
            "entry_hash": encrypted_entry["entry_hash"],
        }

    def query(
        self,
        user_id: Optional[str] = None,
        action: Optional[str] = None,
        resource: Optional[str] = None,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        success_only: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Query encrypted audit logs (skipping entries that fail integrity check)."""
        results = []

        for log_file in sorted(self._log_dir.glob("encrypted_audit_*.jsonl"), reverse=True):
            if len(results) >= limit:
                break

            try:
                with open(log_file, encoding="utf-8") as f:
                    for line in f:
                        if len(results) >= limit:
                            break

                        try:
                            encrypted_data = json.loads(line.strip())
                            entry_data = self._decrypt_entry(encrypted_data)
                            if not entry_data:
                                continue

                            if user_id and entry_data.get("user_id") != user_id:
                                continue
                            if action and entry_data.get("action") != action:
                                continue
                            if resource and entry_data.get("resource") != resource:
                                continue
                            if start_time and entry_data.get("timestamp", 0) < start_time:
                                continue
                            if end_time and entry_data.get("timestamp", 0) > end_time:
                                continue
                            if success_only and not entry_data.get("success", True):
                                continue

                            results.append(entry_data)

                        except json.JSONDecodeError:
                            continue

            except Exception as e:
                logger.warning(f"Failed to read encrypted audit file {log_file}: {e}")

        return results[:limit]

    def verify_chain(self, log_file: Optional[Path] = None) -> bool:
        """Verify hash chain and per-entry checksum integrity."""
        files = [log_file] if log_file else sorted(self._log_dir.glob("encrypted_audit_*.jsonl"))
        for path in files:
            if not path or not path.exists():
                return False
            prev_hash = _GENESIS_HASH
            with open(path, encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except json.JSONDecodeError:
                        return False
                    if "prev_hash" in record:
                        if not hmac.compare_digest(str(record["prev_hash"]), prev_hash):
                            return False
                        expected = self._compute_entry_hash(record)
                        if not hmac.compare_digest(str(record.get("entry_hash", "")), expected):
                            return False
                        prev_hash = expected
                    if self._decrypt_entry(record) is None:
                        return False
        return True

    def rotate_key(self) -> Dict[str, Any]:
        """Atomically rotate encryption key and re-encrypt all existing logs."""
        from tokenade.core.crypto.at_rest import atomic_write_private

        if self.config.encryption_key:
            raise RuntimeError(
                "Cannot rotate externally configured encryption_key; update config.encryption_key instead"
            )

        old_key = self._encryption_key
        new_key = secrets.token_bytes(32)
        key_file = self._log_dir / "audit.key"

        staged_files: List[tuple[Path, bytes, bytes]] = []
        re_encrypted = 0

        # Phase 1: Decrypt and re-encrypt everything in memory BEFORE mutating disk
        for log_file in sorted(self._log_dir.glob("encrypted_audit_*.jsonl")):
            entries: List[Dict[str, Any]] = []
            original_bytes = log_file.read_bytes()
            for line_no, line in enumerate(original_bytes.decode("utf-8").splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    encrypted_data = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(f"Corrupt JSON in {log_file}:{line_no}") from exc
                entry_data = self._decrypt_entry(encrypted_data, old_key)
                if entry_data is None:
                    raise RuntimeError(f"Failed to decrypt {log_file}:{line_no} during key rotation")
                entries.append(entry_data)

            prev_hash = _GENESIS_HASH
            lines_out: List[str] = []
            for entry_data in entries:
                encrypted_entry = self._encrypt_entry(entry_data, key=new_key, prev_hash=prev_hash)
                prev_hash = encrypted_entry["entry_hash"]
                lines_out.append(json.dumps(encrypted_entry))
            new_bytes = ("\n".join(lines_out) + ("\n" if lines_out else "")).encode("utf-8")
            staged_files.append((log_file, original_bytes, new_bytes))
            re_encrypted += len(entries)

        # Phase 2: Persist new key and atomically replace log files, rolling back on failure
        written_files: List[tuple[Path, bytes]] = []
        key_written = False
        try:
            for log_file, orig_bytes, new_bytes in staged_files:
                atomic_write_private(log_file, new_bytes)
                written_files.append((log_file, orig_bytes))
            atomic_write_private(key_file, new_key)
            key_written = True
        except Exception:
            if key_written:
                atomic_write_private(key_file, old_key)
            for log_file, orig_bytes in written_files:
                try:
                    atomic_write_private(log_file, orig_bytes)
                except Exception:
                    logger.error("Failed to roll back %s after rotation failure", log_file)
            raise

        self._encryption_key = new_key
        self._init_current_file()

        return {
            "success": True,
            "re_encrypted_count": re_encrypted,
        }

    def _encrypt_entry(
        self,
        entry_data: Dict[str, Any],
        key: Optional[bytes] = None,
        prev_hash: str = _GENESIS_HASH,
    ) -> Dict[str, str]:
        """Encrypt an audit entry with checksum and hash-chain link."""
        enc_key = key or self._encryption_key
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            iv = secrets.token_bytes(12)
            aesgcm = AESGCM(enc_key)

            plaintext = json.dumps(entry_data).encode("utf-8")
            ciphertext = aesgcm.encrypt(iv, plaintext, None)

            record = {
                "iv": base64.b64encode(iv).decode("ascii"),
                "data": base64.b64encode(ciphertext).decode("ascii"),
                "checksum": self._compute_checksum(entry_data),
                "prev_hash": prev_hash,
            }
            record["entry_hash"] = self._compute_entry_hash(record)
            return record

        except ImportError as e:
            raise RuntimeError("cryptography is required for encrypted audit logs") from e

    def _decrypt_entry(self, encrypted_data: Dict[str, str], key: Optional[bytes] = None) -> Optional[Dict[str, Any]]:
        """Decrypt an audit entry and verify its checksum."""
        enc_key = key or self._encryption_key

        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            iv = base64.b64decode(encrypted_data["iv"])
            ciphertext = base64.b64decode(encrypted_data["data"])

            aesgcm = AESGCM(enc_key)
            plaintext = aesgcm.decrypt(iv, ciphertext, None)
            entry_data = json.loads(plaintext.decode("utf-8"))

            stored_checksum = encrypted_data.get("checksum")
            if stored_checksum is not None:
                expected = self._compute_checksum(entry_data)
                if not hmac.compare_digest(str(stored_checksum), expected):
                    logger.error("Audit entry checksum mismatch")
                    return None

            return entry_data

        except ImportError as e:
            raise RuntimeError("cryptography is required for encrypted audit logs") from e

        except Exception as e:
            logger.error(f"Failed to decrypt audit entry: {e}")
            return None

    def _compute_checksum(self, entry_data: Dict[str, Any]) -> str:
        """Compute full SHA-256 checksum for tamper detection."""
        data_str = json.dumps(entry_data, sort_keys=True)
        return hashlib.sha256(data_str.encode("utf-8")).hexdigest()

    @staticmethod
    def _compute_entry_hash(record: Dict[str, str]) -> str:
        chain_payload = json.dumps(
            {
                "iv": record["iv"],
                "data": record["data"],
                "checksum": record["checksum"],
                "prev_hash": record["prev_hash"],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(chain_payload).hexdigest()

    def _ensure_current_file(self) -> None:
        if self._current_file is None or self._current_count >= self.config.max_entries_per_file:
            self._init_current_file(force_new=True)

    def _write_encrypted_entry(self, encrypted_entry: Dict[str, str]):
        """Append encrypted entry to log file with 0o600 permissions."""
        self._ensure_current_file()

        fd = os.open(self._current_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(encrypted_entry) + "\n")

        self._current_count += 1
