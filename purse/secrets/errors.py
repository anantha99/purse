"""Error hierarchy for the secrets subsystem (C6).

Every exception raised by :mod:`purse.secrets` must be safe to log and surface
as a structured error: messages describe the failure category (missing key,
tampered ciphertext, forbidden serialization) and never include plaintext
credentials, raw DEKs, or master key bytes.
"""

from __future__ import annotations

__all__ = [
    "EnvelopeError",
    "KeyWrapError",
    "SecretSerializationError",
    "SecretsError",
]


class SecretsError(Exception):
    """Base error for secret handling, key wrapping, and envelope encryption."""


class SecretSerializationError(SecretsError, TypeError):
    """Raised when code attempts to serialize a secret value (JSON, Pydantic, pickle).

    Inherits from :class:`TypeError` so callers expecting :func:`json.dumps` to
    raise ``TypeError`` on unserializable objects catch it automatically.
    """


class KeyWrapError(SecretsError):
    """Raised when loading a master key or wrapping/unwrapping a DEK fails."""


class EnvelopeError(SecretsError):
    """Raised when encrypting or decrypting a credential envelope fails."""
