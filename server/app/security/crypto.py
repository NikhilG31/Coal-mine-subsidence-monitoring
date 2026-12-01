"""Symmetric authenticated encryption helpers for stored per-user notification secrets.

Owns Fernet encryption, decryption, and safe masking of Telegram bot tokens.
Must NOT log plaintext tokens, expose raw secrets in errors, or access the database.
"""
from cryptography.fernet import Fernet, InvalidToken

from app.config import TELEGRAM_ENCRYPTION_KEY


def _get_fernet() -> Fernet:
    key = (TELEGRAM_ENCRYPTION_KEY or "").strip()
    if not key:
        raise ValueError("TELEGRAM_ENCRYPTION_KEY is not configured")
    return Fernet(key.encode("utf-8"))


def encrypt_secret(plaintext: str) -> str:
    """Encrypts a secret string using Fernet symmetric authenticated encryption."""
    if not plaintext or not plaintext.strip():
        raise ValueError("Cannot encrypt empty secret")
    f = _get_fernet()
    return f.encrypt(plaintext.strip().encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    """Decrypts a Fernet-encrypted secret string."""
    if not ciphertext:
        raise ValueError("Cannot decrypt empty ciphertext")
    f = _get_fernet()
    try:
        return f.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt stored credential (invalid key or corrupted ciphertext)") from exc


def mask_bot_token(token: str) -> str:
    """Returns a non-reversible masked preview of a Telegram bot token (e.g. 123456:****abcd)."""
    clean = (token or "").strip()
    if not clean:
        return ""
    tail = clean[-4:] if len(clean) >= 4 else clean
    if ":" in clean:
        prefix = clean.split(":", 1)[0]
        return f"{prefix}:****{tail}"
    return f"****{tail}"
