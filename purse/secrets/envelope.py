"""Envelope encryption for stored API credentials (C6.1, PRD §8.6, §13).

Each credential is encrypted with a fresh random 256-bit data encryption key
(DEK) using AES-256-GCM. The DEK is wrapped by a configured :class:`KeyWrapper`
(local master keyfile or cloud KMS). Only ``key_ciphertext`` and ``dek_wrapped``
are persisted to ``apis``; neither the plaintext credential nor the raw DEK ever
touches disk.

Ciphertext wire format (``key_ciphertext``):
``version (1B = 0x01) || nonce (12B) || aes_256_gcm(plaintext, aad=prefix+aad)``
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from purse.secrets.errors import EnvelopeError
from purse.secrets.keywrap import DEK_BYTES, KeyWrapper
from purse.secrets.types import SecretBytes, SecretValue

__all__ = [
    "EncryptedCredential",
    "EnvelopeCipher",
    "build_aad",
]

_ENVELOPE_VERSION = 1
_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_MIN_CIPHERTEXT_BYTES = 1 + _NONCE_BYTES + _GCM_TAG_BYTES
_AAD_PREFIX = b"purse-cred-v1:"


def build_aad(workspace_id: uuid.UUID, api_name: str) -> bytes:
    """Build deterministic AAD binding a credential to its workspace and API name.

    Binding ``(workspace_id, api_name)`` prevents a database-level attacker from
    transplanting ``(key_ciphertext, dek_wrapped)`` from one workspace or API
    row into another and having it decrypt cleanly.
    """
    return f"workspace:{workspace_id}|api:{api_name}".encode()


@dataclass(frozen=True)
class EncryptedCredential:
    """The two binary columns stored on ``apis``: ciphertext + wrapped DEK.

    ``__repr__`` reports only byte lengths so raw ciphertext/DEK bytes never
    flood logs or tracebacks.
    """

    key_ciphertext: bytes
    dek_wrapped: bytes

    def __repr__(self) -> str:
        return (
            f"EncryptedCredential("
            f"ciphertext_len={len(self.key_ciphertext)}, "
            f"dek_wrapped_len={len(self.dek_wrapped)})"
        )


class EnvelopeCipher:
    """AES-256-GCM envelope cipher parameterized by any :class:`KeyWrapper`."""

    def __init__(self, wrapper: KeyWrapper) -> None:
        self._wrapper = wrapper

    @property
    def key_id(self) -> str:
        return self._wrapper.key_id

    def encrypt(self, secret: SecretValue, *, aad: bytes = b"") -> EncryptedCredential:
        """Encrypt *secret* with a fresh per-call 256-bit DEK and wrap that DEK."""
        if not isinstance(secret, SecretValue):
            raise TypeError("EnvelopeCipher.encrypt requires a SecretValue")

        raw_dek = os.urandom(DEK_BYTES)
        nonce = os.urandom(_NONCE_BYTES)
        plaintext_bytes = secret.reveal().encode("utf-8")
        ciphertext = AESGCM(raw_dek).encrypt(nonce, plaintext_bytes, _AAD_PREFIX + aad)
        key_ciphertext = bytes([_ENVELOPE_VERSION]) + nonce + ciphertext
        dek_wrapped = self._wrapper.wrap(SecretBytes(raw_dek), context=aad)
        return EncryptedCredential(key_ciphertext=key_ciphertext, dek_wrapped=dek_wrapped)

    def decrypt(self, encrypted: EncryptedCredential, *, aad: bytes = b"") -> SecretValue:
        """Unwrap the DEK and decrypt *encrypted* back into a :class:`SecretValue`.

        Raises :class:`~purse.secrets.errors.KeyWrapError` when the master key
        cannot unwrap the DEK, and :class:`~purse.secrets.errors.EnvelopeError`
        when the ciphertext is malformed, tampered, or bound to different AAD.
        """
        blob = encrypted.key_ciphertext
        if len(blob) < _MIN_CIPHERTEXT_BYTES:
            raise EnvelopeError("Encrypted credential ciphertext is truncated or malformed")
        version = blob[0]
        if version != _ENVELOPE_VERSION:
            raise EnvelopeError(f"Unsupported credential envelope version: {version}")

        dek = self._wrapper.unwrap(encrypted.dek_wrapped, context=aad)
        nonce = blob[1 : 1 + _NONCE_BYTES]
        ciphertext = blob[1 + _NONCE_BYTES :]
        try:
            plaintext_bytes = AESGCM(dek.reveal()).decrypt(nonce, ciphertext, _AAD_PREFIX + aad)
        except InvalidTag as exc:
            raise EnvelopeError(
                "Failed to decrypt credential: tampered ciphertext or mismatched context"
            ) from exc

        try:
            plaintext = plaintext_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EnvelopeError("Decrypted credential is not valid UTF-8") from exc

        if not plaintext:
            raise EnvelopeError("Decrypted credential is empty")
        return SecretValue(plaintext)
