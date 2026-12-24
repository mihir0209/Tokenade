"""Regression tests for Wave 3A crypto, key-derivation, and secure storage hardening."""

import base64
import hashlib
import io
import json
import os
import secrets
import struct
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenade.core.crypto.at_rest import atomic_write_private, is_encrypted_file
from tokenade.core.crypto.encryptor import (
    MAGIC,
    VERSION,
    TokenadeEncryptor,
    decrypt_session,
)
from tokenade.core.enterprise.encrypted_audit import (
    EncryptedAuditConfig,
    EncryptedAuditLogger,
)
from tokenade.core.importer.session_sharer import (
    SessionSharer as ImporterSessionSharer,
    ShareConfig as ImporterShareConfig,
)
from tokenade.core.security.credentials import (
    AccountCredentials,
    CredentialManager,
    SecureSessionStorage,
)
from tokenade.core.sharing.sharer import (
    SessionSharer as CoreSessionSharer,
    ShareConfig as CoreShareConfig,
    ShareResult,
)
from tokenade.core.sharing.supabase_store import SupabaseConfig, SupabaseShareStore
from tokenade.core.sharing.url_shortener import (
    SessionURLShortener,
    TinyURLShortener,
    URLShortenerConfig,
)
from tokenade.core.vault.vault import SessionVault, VaultConfig


class TestAtRestAndEncryptor:
    def test_atomic_write_private_permissions_and_missing_parent(self, tmp_path):
        target = tmp_path / "secret.bin"
        atomic_write_private(target, b"hello")
        assert target.read_bytes() == b"hello"
        if os.name != "nt":
            assert (target.stat().st_mode & 0o777) == 0o600
        with pytest.raises(FileNotFoundError):
            atomic_write_private(tmp_path / "missing" / "file.bin", b"x")

    def test_is_encrypted_file_checks_v1_hmac_size(self, tmp_path):
        short_v1 = tmp_path / "short_v1.bin"
        # header + salt(16) + nonce(12) + tag(16) without 32-byte HMAC
        short_v1.write_bytes(MAGIC + struct.pack(">I", 1) + b"\x00" * (16 + 12 + 16))
        assert is_encrypted_file(str(short_v1)) is False

        valid_v1 = tmp_path / "valid_v1.bin"
        valid_v1.write_bytes(MAGIC + struct.pack(">I", 1) + b"\x00" * (16 + 12 + 16 + 32))
        assert is_encrypted_file(str(valid_v1)) is True

    def test_encryptor_rejects_truncated_inputs(self):
        enc = TokenadeEncryptor()
        with pytest.raises(ValueError, match="Invalid file format"):
            enc.decrypt(b"short", "pw")
        with pytest.raises(ValueError, match="Unsupported version: 99"):
            enc.decrypt(MAGIC + struct.pack(">I", 99) + b"\x00" * 80, "pw")
        with pytest.raises(ValueError, match="Wrong password or corrupted data"):
            enc.decrypt(MAGIC + struct.pack(">I", VERSION) + b"\x00" * 10, "pw")
        with pytest.raises(ValueError, match="Wrong password or corrupted data"):
            enc.decrypt(MAGIC + struct.pack(">I", 1) + b"\x00" * 50, "pw")

    def test_decrypt_session_preserves_parent_dir_named_encrypted(self, tmp_path):
        parent = tmp_path / "dir.encrypted"
        parent.mkdir()
        plain = parent / "s.json"
        enc_path = parent / "s.json.encrypted"
        plain.write_text('{"ok": true}', encoding="utf-8")
        enc = TokenadeEncryptor()
        enc.encrypt_file(str(plain), str(enc_path), "StrongPassword1!")
        plain.unlink()
        out = decrypt_session(str(enc_path), "StrongPassword1!")
        assert Path(out) == parent / "s.json"
        assert Path(out).read_text(encoding="utf-8") == '{"ok": true}'

    def test_encrypt_file_no_umask_mutation(self, tmp_path):
        src = tmp_path / "in.json"
        dst = tmp_path / "out.enc"
        src.write_bytes(b'{"a":1}')
        with patch("os.umask", side_effect=AssertionError("umask must not be mutated")):
            TokenadeEncryptor().encrypt_file(str(src), str(dst), "StrongPassword1!")
        if os.name != "nt":
            assert (dst.stat().st_mode & 0o777) == 0o600


class TestCredentialsHardening:
    def test_decrypt_data_rejects_short_payload(self, tmp_path):
        cm = CredentialManager(accounts_file=str(tmp_path / "accounts.json"))
        token = base64.b64encode(b"TKCRED2\x00" + b"short").decode()
        with pytest.raises(ValueError, match="Invalid encrypted credential payload"):
            cm._decrypt_data(token, "pw")

    def test_save_accounts_keeps_password_when_keyring_fails(self, tmp_path):
        cm = CredentialManager(accounts_file=str(tmp_path / "accounts.json"))
        cm._keyring_available = True
        acc = AccountCredentials(number=1, email="u@example.com", password="keep-me-on-failure")
        with patch.object(cm, "_set_keyring_password", return_value=False):
            cm.save_accounts([acc], use_keyring=True)
        saved = json.loads(cm.accounts_file.read_text(encoding="utf-8"))
        assert saved[0]["password"] == "keep-me-on-failure"

    def test_secure_session_storage_traversal_and_low_iters(self, tmp_path):
        store = SecureSessionStorage(sessions_dir=str(tmp_path))
        with pytest.raises(ValueError, match="Invalid session filename"):
            store.save_session({"a": 1}, "../escape.json", "StrongPassword1!")
        bad_file = tmp_path / "weak.json"
        bad_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "kdf": "pbkdf2-hmac-sha256",
                    "iterations": 1000,
                    "salt": base64.b64encode(b"\x01" * 16).decode(),
                    "nonce": base64.b64encode(b"\x02" * 12).decode(),
                    "tag": base64.b64encode(b"\x03" * 16).decode(),
                    "ciphertext": base64.b64encode(b"abc").decode(),
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid PBKDF2 iteration count"):
            store.load_session("weak.json", "StrongPassword1!")


class TestSharingAndSupabase:
    def test_core_sharer_redacts_dicts_and_reloads_tokens(self, tmp_path):
        cfg = CoreShareConfig(encryption_key="short-key", require_password=True)
        assert "encryption_key" not in cfg.to_dict()
        assert cfg.to_dict()["has_encryption_key"] is True

        res = ShareResult(share_id="id1", encrypted_data="SECRET" * 30)
        assert "encrypted_data" not in res.to_dict()
        assert res.to_dict()["has_encrypted_data"] is True

        sess_file = tmp_path / "sess.json"
        sess_file.write_bytes(b'{"k":"v"}')
        sharer = CoreSessionSharer(cfg)
        sharer._token_store = tmp_path / "tokens.json"
        sharer._tokens = {}
        created = sharer.share_session(str(sess_file), password="pw123456")
        assert created.share_id

        reloaded = CoreSessionSharer(cfg)
        reloaded._token_store = tmp_path / "tokens.json"
        reloaded._tokens = {}
        reloaded._load_tokens()
        assert created.share_id in reloaded._tokens
        out = tmp_path / "out.json"
        assert reloaded.retrieve_session(created.share_id, password="pw123456", output_path=str(out)) == b'{"k":"v"}'
        if os.name != "nt":
            assert (out.stat().st_mode & 0o777) == 0o600

    def test_url_shortener_tvs2_legacy_revocation_and_ssrf(self, tmp_path):
        cfg = URLShortenerConfig(password_min_length=0)
        assert cfg.password_min_length == 1

        s = SessionURLShortener(URLShortenerConfig(password_min_length=4))
        s._url_store = tmp_path / "shortened_urls.json"
        s._urls = {}

        # TVS2 round-trip and truncated rejection
        ct = s._encrypt_with_password(b'{"ok":true}', "pass1234")
        assert base64.urlsafe_b64decode(ct + "=" * (-len(ct) % 4)).startswith(b"TVS2")
        assert s._decrypt_with_password(ct, "pass1234") == b'{"ok":true}'
        with pytest.raises(ValueError, match="truncated"):
            s._decrypt_with_password(base64.urlsafe_b64encode(b"TVS2short").decode(), "pass1234")

        # Legacy 480k payload decrypt compat
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

        salt = secrets.token_bytes(16)
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000)
        legacy_ct = Fernet(base64.urlsafe_b64encode(kdf.derive(b"pass1234"))).encrypt(b'{"legacy":1}')
        legacy_b64 = base64.urlsafe_b64encode(salt + legacy_ct).decode()
        assert s._decrypt_with_password(legacy_b64, "pass1234") == b'{"legacy":1}'

        # Local revocation blocks ?data= embedded retrieve too
        sess = tmp_path / "s.tokenade"
        sess.write_text('{"site_name":"ex","cookies":[]}', encoding="utf-8")
        with patch("tokenade.core.sharing.supabase_store.SupabaseShareStore.available", new=False):
            share = s.create_share(str(sess), password="pass1234")
        assert s.revoke(share["short_id"]) is True
        res = s.retrieve_session(share["full_url"], password="pass1234")
        assert res["success"] is False
        assert "revoked" in res["error"].lower()

        # TinyURL expand blocks internal SSRF URLs
        assert TinyURLShortener().expand("http://127.0.0.1:8080/admin") is None
        assert TinyURLShortener().expand("http://169.254.169.254/latest/meta-data/") is None

    def test_supabase_refuses_non_loopback_http(self):
        store = SupabaseShareStore(SupabaseConfig(url="http://evil.example.com", anon_key="anon"))
        with pytest.raises(ValueError, match="insecure http://"):
            store._rpc("tokenade_peek_share", {"p_short_id": "abcdefgh"})

    def test_importer_session_sharer_tks2_legacy_and_webhook_ssrf(self, tmp_path):
        sharer = ImporterSessionSharer(storage_dir=str(tmp_path / "shared"))
        session = {"site_name": "ex", "cookies": []}
        cfg = ImporterShareConfig(password_protected=True, password="secret")
        url, sid = sharer.create_share_link(session, cfg)
        assert sharer.load_from_url(url, password="secret") == session
        assert sharer.load_shared(sid, password="secret") == session

        # Legacy 200k URL payload still decrypts
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
        key = hashlib.pbkdf2_hmac("sha256", b"secret", salt, 200_000)
        ct = AESGCM(key).encrypt(iv, json.dumps(session).encode(), None)
        legacy_url = "tokenade://share/" + base64.urlsafe_b64encode(salt + iv + ct).decode().rstrip("=")
        assert sharer.load_from_url(legacy_url, password="secret") == session
        assert sharer.load_from_url("tokenade://share/AAAA", password="secret") is None

        # Legacy stored blob without kdf_iters still decrypts; invalid kdf_iters fails
        legacy_blob = {
            "__tokenade_encrypted__": True,
            "salt": base64.b64encode(salt).decode(),
            "iv": base64.b64encode(iv).decode(),
            "ciphertext": base64.b64encode(ct).decode(),
        }
        assert sharer._decrypt_stored_session(legacy_blob, "secret") == session
        legacy_blob["kdf_iters"] = 10
        with pytest.raises(ValueError, match="Invalid KDF iteration count"):
            sharer._decrypt_stored_session(legacy_blob, "secret")

        # SSRF blocked on webhook
        ok, msg = sharer.send_webhook(session, ImporterShareConfig(webhook_url="http://127.0.0.1/hook"))
        assert ok is False
        assert "Blocked unsafe webhook" in msg


class TestVaultAndEncryptedAudit:
    def test_vault_rejects_symlink_zip_and_backup_traversal(self, tmp_path):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("link")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "/etc/passwd")
        buf.seek(0)
        with zipfile.ZipFile(buf, "r") as zf:
            with pytest.raises(ValueError, match="symlinks"):
                SessionVault._safe_extract_zip(zf, tmp_path / "stage")

        master_key = base64.b64encode(secrets.token_bytes(32)).decode()
        vault = SessionVault(VaultConfig(vault_path=str(tmp_path / "vault"), master_key=master_key))
        res = vault.restore("../evil", "StrongPass!23")
        assert res.success is False

    def test_encrypted_audit_config_key_chain_rotation_and_rollback(self, tmp_path):
        # Honors config.encryption_key and refuses in-place rotate_key
        ext_key = base64.b64encode(secrets.token_bytes(32)).decode()
        ext_audit = EncryptedAuditLogger(
            EncryptedAuditConfig(log_dir=str(tmp_path / "ext"), encryption_key=ext_key)
        )
        ext_audit.log("u1", "login", "session")
        assert ext_audit.verify_chain() is True
        with pytest.raises(RuntimeError, match="externally configured"):
            ext_audit.rotate_key()

        # File rotation + full checksum + chain + atomic key rotation
        log_dir = tmp_path / "audit"
        audit = EncryptedAuditLogger(
            EncryptedAuditConfig(log_dir=str(log_dir), max_entries_per_file=2)
        )
        r1 = audit.log("u1", "create", "session", details={"i": 1})
        assert len(r1["checksum"]) == 64
        audit.log("u1", "read", "session", details={"i": 2})
        audit.log("u1", "delete", "session", details={"i": 3})
        files = sorted(log_dir.glob("encrypted_audit_*.jsonl"))
        assert len(files) == 2
        assert audit.verify_chain() is True
        if os.name != "nt":
            assert (files[0].stat().st_mode & 0o777) == 0o600
            assert ((log_dir / "audit.key").stat().st_mode & 0o777) == 0o600

        # Rotation re-encrypts all logs and keeps chain valid
        old_key = (log_dir / "audit.key").read_bytes()
        rot = audit.rotate_key()
        assert rot["success"] is True
        assert rot["re_encrypted_count"] == 3
        assert (log_dir / "audit.key").read_bytes() != old_key
        assert audit.verify_chain() is True
        assert len(audit.query(limit=10)) == 3

        # Tampering fails verify_chain
        lines = files[0].read_text(encoding="utf-8").splitlines()
        rec = json.loads(lines[0])
        rec["checksum"] = "0" * 64
        lines[0] = json.dumps(rec)
        files[0].write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert audit.verify_chain(files[0]) is False

        # Corrupted log prevents key mutation during rotate_key
        pre_fail_key = (log_dir / "audit.key").read_bytes()
        with pytest.raises(RuntimeError, match="Failed to decrypt"):
            audit.rotate_key()
        assert (log_dir / "audit.key").read_bytes() == pre_fail_key
