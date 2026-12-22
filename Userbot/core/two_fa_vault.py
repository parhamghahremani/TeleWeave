"""
Userbot/core/two_fa_vault.py
════════════════════════════════════════════════════════════════
TwoFaVault — Encrypted 2FA password storage for session rotation.

⚠ STATUS: DEPRECATED / NOT WIRED IN. Nothing in core/ imports this module:
the session rotator reads the 2FA password from ``AccountConfig.two_fa``
(account.json, plaintext — the project's accepted storage model), and
SessionsDoc has no ``two_fa`` field. Do not rely on this module for
protecting secrets:
- wrap_passphrase() derives its key from the session string, which is
  stored in the same sessions.json — whoever can read that file can unwrap
  the passphrase, so it offers obscurity, not protection.
- The PBKDF2 salt is derived from the (guessable) account index and the
  iteration count is below current recommendations.
It is kept only so existing imports elsewhere keep working; remove it once
nothing outside core/ references it.

Uses AES-256-GCM (authenticated encryption) with a per-account master key
derived from a passphrase via PBKDF2-HMAC-SHA256 (100,000 iterations).

Optional dependency: `cryptography` (if not installed, 2FA features disabled).

Storage format in sessions.json (base64url):
  v1:k1:<nonce12||ciphertext||tag16>

Key derivation:
  master_key = PBKDF2-HMAC-SHA256(passphrase, salt, 100000, 32)
  salt = first 16 bytes of SHA256(account_id + "teleweave-2fa-salt")

The master key is never persisted — derived on-demand from the passphrase
entered via CLI. This means:
- No plaintext 2FA password ever written to disk
- If passphrase lost, 2FA cannot be recovered (by design)
- Different accounts have different keys (salt includes account_id)
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Optional

from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

# Check for cryptography availability
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    _CRYPTO_AVAILABLE = True
except ImportError:
    _CRYPTO_AVAILABLE = False
    AESGCM = None
    PBKDF2HMAC = None
    hashes = None

# Constants
KDF_ITERATIONS = 100_000
KEY_SIZE = 32  # 256 bits
NONCE_SIZE = 12  # 96 bits for GCM
TAG_SIZE = 16  # 128 bits
SALT_SIZE = 16
VERSION = "v1:k1"  # Version:key_derivation_scheme


class TwoFaVault:
    """
    Encrypted 2FA password vault per account.

    The vault does NOT store the encryption key. It derives it on-demand
    from a passphrase provided by the user at runtime (via CLI).

    Usage:
        vault = TwoFaVault(account_index=1)
        await vault.set_password("user_passphrase", "2fa_password")
        password = await vault.get_password("user_passphrase")

    If cryptography is not installed, all operations log a warning and
    return None/do nothing — 2FA features are gracefully disabled.
    """

    def __init__(self, account_index: int) -> None:
        self._account_index = account_index
        self._salt = self._derive_salt(account_index)

    def _derive_salt(self, account_index: int) -> bytes:
        """Derive per-account salt from account_id."""
        seed = f"{account_index}:teleweave-2fa-salt".encode()
        return hashlib.sha256(seed).digest()[:SALT_SIZE]

    def _derive_key(self, passphrase: str) -> bytes:
        """Derive AES-256 key from passphrase using PBKDF2."""
        if not _CRYPTO_AVAILABLE:
            raise RuntimeError("cryptography not installed — 2FA features unavailable")

        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=KEY_SIZE,
            salt=self._salt,
            iterations=KDF_ITERATIONS,
        )
        return kdf.derive(passphrase.encode())

    @staticmethod
    def _encode_blob(nonce: bytes, ciphertext: bytes, tag: bytes) -> str:
        """Encode nonce||ciphertext||tag as base64url."""
        raw = nonce + ciphertext + tag
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def _decode_blob(blob: str) -> tuple[bytes, bytes, bytes]:
        """Decode base64url blob into nonce, ciphertext, tag."""
        # Add padding if needed
        padding = 4 - (len(blob) % 4)
        if padding != 4:
            blob += "=" * padding
        raw = base64.urlsafe_b64decode(blob)
        if len(raw) < NONCE_SIZE + TAG_SIZE:
            raise ValueError("Invalid blob length")
        nonce = raw[:NONCE_SIZE]
        tag = raw[-TAG_SIZE:]
        ciphertext = raw[NONCE_SIZE:-TAG_SIZE]
        return nonce, ciphertext, tag

    # ── Public API ──────────────────────────────────────────────────────────────

    async def set_password(self, passphrase: str, password: str) -> str:
        """
        Encrypt and store 2FA password.

        Returns the encrypted blob (for persisting to sessions.json).
        """
        if not _CRYPTO_AVAILABLE:
            log.warning("TwoFaVault: cryptography not installed — cannot encrypt 2FA")
            return ""

        if not password:
            return ""

        key = self._derive_key(passphrase)
        aesgcm = AESGCM(key)
        nonce = secrets.token_bytes(NONCE_SIZE)

        # AESGCM encrypt returns ciphertext + tag combined
        encrypted = aesgcm.encrypt(nonce, password.encode(), None)
        # Split: last 16 bytes = tag
        ciphertext = encrypted[:-TAG_SIZE]
        tag = encrypted[-TAG_SIZE:]

        blob = self._encode_blob(nonce, ciphertext, tag)
        full_blob = f"{VERSION}:{blob}"
        log.info("[Account%d] 2FA password encrypted and stored", self._account_index)
        return full_blob

    async def get_password(self, passphrase: str, encrypted_blob: str) -> Optional[str]:
        """
        Decrypt and return 2FA password.

        Returns None if decryption fails (wrong passphrase, corrupted data,
        or cryptography not available).
        """
        if not _CRYPTO_AVAILABLE:
            log.warning("TwoFaVault: cryptography not installed — cannot decrypt 2FA")
            return None

        if not encrypted_blob:
            return None

        try:
            # Parse version prefix
            if not encrypted_blob.startswith(VERSION + ":"):
                log.warning("TwoFaVault: unknown blob version: %s", encrypted_blob[:20])
                return None

            blob = encrypted_blob[len(VERSION) + 1:]
            nonce, ciphertext, tag = self._decode_blob(blob)

            key = self._derive_key(passphrase)
            aesgcm = AESGCM(key)

            # Reconstruct ciphertext+tag for decrypt
            encrypted = ciphertext + tag
            password_bytes = aesgcm.decrypt(nonce, encrypted, None)

            log.info("[Account%d] 2FA password decrypted successfully", self._account_index)
            return password_bytes.decode()

        except Exception as exc:
            log.warning("[Account%d] 2FA decryption failed: %s", self._account_index, exc)
            return None

    @staticmethod
    def is_available() -> bool:
        """Check if cryptography is installed and 2FA features work."""
        return _CRYPTO_AVAILABLE

    def has_passphrase(self, sessions_doc) -> bool:
        """
        Check if a passphrase has been set (by checking if 2FA blob exists in sessions.json).

        The vault itself doesn't store the passphrase — it's derived on-demand.
        We check the SessionsDoc for an existing two_fa blob to know if
        a passphrase was previously configured.
        """
        # SessionsDoc has no ``two_fa`` attribute (the vault is not integrated),
        # so tolerate its absence instead of raising AttributeError.
        return sessions_doc is not None and getattr(sessions_doc, "two_fa", None) is not None

    def clear(self) -> None:
        """
        Clear the vault — this is a no-op since the vault doesn't store state.
        The actual clearing happens in SessionStore by removing the two_fa field.
        """
        pass

    @staticmethod
    def _derive_session_key(session_string: str, account_index: int) -> bytes:
        """Derive encryption key from active session string (for encrypting passphrase)."""
        seed = f"{account_index}:{session_string}:teleweave-passphrase-wrap".encode()
        return hashlib.sha256(seed).digest()[:KEY_SIZE]

    async def wrap_passphrase(self, passphrase: str, active_session_string: str, account_index: int) -> str:
        """
        Encrypt the passphrase using a key derived from the active session string.
        This allows automated standby creation to retrieve the passphrase without user interaction.
        """
        if not _CRYPTO_AVAILABLE:
            raise RuntimeError("cryptography not installed — 2FA features unavailable")

        if not passphrase:
            return ""

        key = self._derive_session_key(active_session_string, account_index)
        aesgcm = AESGCM(key)
        nonce = secrets.token_bytes(NONCE_SIZE)

        encrypted = aesgcm.encrypt(nonce, passphrase.encode(), None)
        ciphertext = encrypted[:-TAG_SIZE]
        tag = encrypted[-TAG_SIZE:]

        blob = self._encode_blob(nonce, ciphertext, tag)
        full_blob = f"{VERSION}:w1:{blob}"  # w1 = wrapped passphrase v1
        log.info("[Account%d] Passphrase wrapped for automated access", account_index)
        return full_blob

    async def unwrap_passphrase(self, wrapped_blob: str, active_session_string: str, account_index: int) -> Optional[str]:
        """
        Decrypt the passphrase using a key derived from the active session string.
        Returns the passphrase, or None if decryption fails.
        """
        if not _CRYPTO_AVAILABLE:
            log.warning("TwoFaVault: cryptography not installed — cannot unwrap passphrase")
            return None

        if not wrapped_blob:
            return None

        try:
            if not wrapped_blob.startswith(VERSION + ":w1:"):
                log.warning("TwoFaVault: unknown wrapped blob version: %s", wrapped_blob[:20])
                return None

            blob = wrapped_blob[len(VERSION) + 4:]  # Skip "v1:k1:" or "v1:w1:"
            nonce, ciphertext, tag = self._decode_blob(blob)

            key = self._derive_session_key(active_session_string, account_index)
            aesgcm = AESGCM(key)

            encrypted = ciphertext + tag
            passphrase_bytes = aesgcm.decrypt(nonce, encrypted, None)

            log.info("[Account%d] Passphrase unwrapped for automated access", account_index)
            return passphrase_bytes.decode()

        except Exception as exc:
            log.warning("[Account%d] Passphrase unwrap failed: %s", account_index, exc)
            return None


__all__ = ["TwoFaVault"]