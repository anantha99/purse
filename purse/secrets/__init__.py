"""Secrets (C6): secret-type hygiene, envelope encryption, and proxy execution."""

from __future__ import annotations

from purse.secrets.envelope import EncryptedCredential, EnvelopeCipher, build_aad
from purse.secrets.errors import (
    EnvelopeError,
    KeyWrapError,
    SecretSerializationError,
    SecretsError,
)
from purse.secrets.keywrap import (
    DEK_BYTES,
    MASTER_KEY_BYTES,
    MASTER_KEY_ENV_VAR,
    KeyWrapper,
    KmsClient,
    KmsKeyWrapper,
    LocalKeyfileWrapper,
    generate_master_key,
    write_keyfile,
)
from purse.secrets.types import (
    REDACTED,
    SecretBytes,
    SecretRedactingFilter,
    SecretSafeJSONEncoder,
    SecretValue,
    safe_json_dumps,
)

__all__ = [
    "DEK_BYTES",
    "MASTER_KEY_BYTES",
    "MASTER_KEY_ENV_VAR",
    "REDACTED",
    "EncryptedCredential",
    "EnvelopeCipher",
    "EnvelopeError",
    "KeyWrapError",
    "KeyWrapper",
    "KmsClient",
    "KmsKeyWrapper",
    "LocalKeyfileWrapper",
    "SecretBytes",
    "SecretRedactingFilter",
    "SecretSafeJSONEncoder",
    "SecretSerializationError",
    "SecretValue",
    "SecretsError",
    "build_aad",
    "generate_master_key",
    "safe_json_dumps",
    "write_keyfile",
]
