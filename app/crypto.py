"""Secrets at rest: encrypt signing secrets, hash API keys, mint tokens."""
import hashlib
import os
import secrets

from cryptography.fernet import Fernet, MultiFernet


def _fernet() -> MultiFernet:
    # ENCRYPTION_KEY is one or more comma-separated Fernet keys, newest first.
    # MultiFernet encrypts with the first key and decrypts with any of them, so
    # adding a new key in front rotates the encryption key without a data migration.
    keys = [k.strip() for k in os.environ["ENCRYPTION_KEY"].split(",") if k.strip()]
    return MultiFernet([Fernet(k) for k in keys])


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()


def mint_token(nbytes: int = 32) -> str:
    return secrets.token_hex(nbytes)


def hash_key(key: str) -> str:
    # API keys are high-entropy random tokens, so a plain SHA-256 is enough to
    # store them unrecoverably; a slow KDF (bcrypt/argon2) only guards weak secrets.
    return hashlib.sha256(key.encode()).hexdigest()
