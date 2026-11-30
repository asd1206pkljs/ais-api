"""Training-server API keys: generated once, stored only as sha256(key) hex.

Pure functions so they can be unit-tested without a database.
"""
import hashlib
import hmac
import secrets

KEY_PREFIX = "ais_srv_"


def generate_api_key() -> str:
    """A fresh random key shown to the administrator exactly once."""
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def verify_api_key(key: str | None, key_hash: str | None) -> bool:
    """Constant-time comparison of sha256(key) with the stored hash."""
    if not key or not key_hash:
        return False
    return hmac.compare_digest(hash_api_key(key), key_hash)
