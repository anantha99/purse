"""Interchangeable DEK key-wrapping backends (C6.1, PRD §8.6).

Every stored API credential is encrypted with its own random 256-bit data
encryption key (DEK). The DEK is then wrapped by a :class:`KeyWrapper` backend:

* :class:`LocalKeyfileWrapper` — self-hosted default. Wraps DEKs using AES-256-GCM
  under a 32-byte master key stored in a ``0600`` file (configured via
  ``PURSE_MASTER_KEY_FILE``).
* :class:`KmsKeyWrapper` — hosted / cloud-KMS backend. Delegates wrapping and
  unwrapping to any :class:`KmsClient` implementation (AWS KMS, GCP KMS, Vault
  Transit, or an in-memory test double).

Both backends satisfy the same :class:`KeyWrapper` protocol so the envelope
cipher (:mod:`purse.secrets.envelope`) and callers never care where the master
key lives.
"""

from __future__ import annotations

import base64
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from purse.secrets.errors import KeyWrapError
from purse.secrets.types import SecretBytes

__all__ = [
    "DEK_BYTES",
    "MASTER_KEY_BYTES",
    "MASTER_KEY_ENV_VAR",
    "KeyWrapper",
    "KmsClient",
    "KmsKeyWrapper",
    "LocalKeyfileWrapper",
    "generate_master_key",
    "write_keyfile",
]

#: Size in bytes of every per-credential DEK (256 bits).
DEK_BYTES = 32

#: Size in bytes of a local master keyfile key (256 bits).
MASTER_KEY_BYTES = 32

#: Default environment variable pointing to the local master keyfile.
MASTER_KEY_ENV_VAR = "PURSE_MASTER_KEY_FILE"

_LOCAL_WRAP_VERSION = 1
_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_MIN_LOCAL_WRAPPED_BYTES = 1 + _NONCE_BYTES + DEK_BYTES + _GCM_TAG_BYTES
_LOCAL_AAD_PREFIX = b"purse-dek-wrap-v1:"


@runtime_checkable
class KeyWrapper(Protocol):
    """Interface for wrapping and unwrapping per-credential 256-bit DEKs."""

    @property
    def key_id(self) -> str:
        """Non-secret identifier for the wrapping key / backend."""
        ...

    def wrap(self, dek: SecretBytes, *, context: bytes = b"") -> bytes:
        """Wrap *dek* (32 bytes) under the master key, binding optional *context*."""
        ...

    def unwrap(self, wrapped_dek: bytes, *, context: bytes = b"") -> SecretBytes:
        """Unwrap *wrapped_dek* back to a 32-byte :class:`SecretBytes`.

        Must raise :class:`~purse.secrets.errors.KeyWrapError` on any wrong key,
        tampered blob, mismatched context, or malformed input — without echoing
        key material in the error message.
        """
        ...


def _validate_dek_length(raw: bytes) -> None:
    if len(raw) != DEK_BYTES:
        raise KeyWrapError(f"DEK must be exactly {DEK_BYTES} bytes")


def generate_master_key() -> SecretBytes:
    """Generate a fresh 256-bit CSPRNG master key for :class:`LocalKeyfileWrapper`."""
    return SecretBytes(os.urandom(MASTER_KEY_BYTES))


def write_keyfile(
    path: Path | str,
    key: SecretBytes | None = None,
    *,
    overwrite: bool = False,
) -> Path:
    """Write a base64url-encoded 256-bit master key to *path* with mode ``0600``.

    Generates a fresh CSPRNG key when *key* is ``None``. Refuses to overwrite an
    existing file unless ``overwrite=True`` so accidental re-init cannot destroy
    the only key that decrypts existing credentials.
    """
    target = Path(path)
    master_key = generate_master_key() if key is None else key
    raw = master_key.reveal()
    if len(raw) != MASTER_KEY_BYTES:
        raise KeyWrapError(f"Master key must be exactly {MASTER_KEY_BYTES} bytes")

    encoded = base64.urlsafe_b64encode(raw).decode("ascii") + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)

    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    try:
        fd = os.open(target, flags, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError as exc:
        raise KeyWrapError(
            f"Master keyfile already exists at {target}; pass overwrite=True to replace"
        ) from exc
    except OSError as exc:
        raise KeyWrapError(f"Cannot create master keyfile at {target}: {exc.strerror}") from exc

    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(encoded)
    except OSError as exc:
        raise KeyWrapError(f"Failed writing master keyfile at {target}: {exc.strerror}") from exc

    return target


def _decode_keyfile_text(text: str) -> bytes:
    stripped = text.strip()
    if not stripped:
        raise KeyWrapError("Master keyfile is empty")
    try:
        raw = base64.urlsafe_b64decode(stripped.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise KeyWrapError("Master keyfile is not valid base64url") from exc
    if len(raw) != MASTER_KEY_BYTES:
        raise KeyWrapError(f"Master key must be exactly {MASTER_KEY_BYTES} bytes")
    return raw


class LocalKeyfileWrapper:
    """Local AES-256-GCM key wrapper backed by a 32-byte master keyfile.

    Wire format of ``wrapped_dek``:
    ``version (1B = 0x01) || nonce (12B) || aes_256_gcm(dek, aad=prefix+context)``
    """

    def __init__(self, master_key: SecretBytes, *, key_id: str = "local") -> None:
        raw = master_key.reveal()
        if len(raw) != MASTER_KEY_BYTES:
            raise KeyWrapError(f"Master key must be exactly {MASTER_KEY_BYTES} bytes")
        self._key_id = key_id
        self._aead = AESGCM(raw)

    @property
    def key_id(self) -> str:
        return self._key_id

    @classmethod
    def from_file(cls, path: Path | str, *, key_id: str = "local") -> LocalKeyfileWrapper:
        """Load a master key from *path* (written by :func:`write_keyfile`)."""
        source = Path(path)
        try:
            text = source.read_text(encoding="ascii")
        except FileNotFoundError as exc:
            raise KeyWrapError(f"Master keyfile not found: {source}") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise KeyWrapError(f"Unable to read master keyfile: {source}") from exc
        raw = _decode_keyfile_text(text)
        return cls(SecretBytes(raw), key_id=key_id)

    @classmethod
    def from_env(
        cls,
        env_var: str = MASTER_KEY_ENV_VAR,
        *,
        key_id: str = "local",
    ) -> LocalKeyfileWrapper:
        """Load a master keyfile from the path named by *env_var*."""
        configured = os.environ.get(env_var, "").strip()
        if not configured:
            raise KeyWrapError(f"Master keyfile environment variable {env_var} is not set")
        return cls.from_file(configured, key_id=key_id)

    def wrap(self, dek: SecretBytes, *, context: bytes = b"") -> bytes:
        raw_dek = dek.reveal()
        _validate_dek_length(raw_dek)
        nonce = os.urandom(_NONCE_BYTES)
        aad = _LOCAL_AAD_PREFIX + context
        ciphertext = self._aead.encrypt(nonce, raw_dek, aad)
        return bytes([_LOCAL_WRAP_VERSION]) + nonce + ciphertext

    def unwrap(self, wrapped_dek: bytes, *, context: bytes = b"") -> SecretBytes:
        if len(wrapped_dek) < _MIN_LOCAL_WRAPPED_BYTES:
            raise KeyWrapError("Wrapped DEK is truncated or malformed")
        version = wrapped_dek[0]
        if version != _LOCAL_WRAP_VERSION:
            raise KeyWrapError(f"Unsupported wrapped DEK version: {version}")
        nonce = wrapped_dek[1 : 1 + _NONCE_BYTES]
        ciphertext = wrapped_dek[1 + _NONCE_BYTES :]
        aad = _LOCAL_AAD_PREFIX + context
        try:
            raw_dek = self._aead.decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise KeyWrapError(
                "Failed to unwrap DEK: wrong master key, mismatched context, or tampered data"
            ) from exc
        _validate_dek_length(raw_dek)
        return SecretBytes(raw_dek)


@runtime_checkable
class KmsClient(Protocol):
    """Minimal cloud-KMS client seam (compatible with AWS KMS, GCP KMS, Vault Transit)."""

    def encrypt(
        self,
        *,
        key_id: str,
        plaintext: bytes,
        encryption_context: Mapping[str, str],
    ) -> bytes:
        """Encrypt *plaintext* under *key_id* bound to *encryption_context*."""
        ...

    def decrypt(
        self,
        *,
        key_id: str,
        ciphertext: bytes,
        encryption_context: Mapping[str, str],
    ) -> bytes:
        """Decrypt *ciphertext* under *key_id* verifying *encryption_context*."""
        ...


class KmsKeyWrapper:
    """Cloud-KMS :class:`KeyWrapper` delegating wrap/unwrap to a :class:`KmsClient`."""

    def __init__(self, client: KmsClient, *, key_id: str) -> None:
        if not key_id.strip():
            raise KeyWrapError("KMS key_id must not be empty")
        self._client = client
        self._key_id = key_id

    @property
    def key_id(self) -> str:
        return self._key_id

    @staticmethod
    def _build_context(context: bytes) -> dict[str, str]:
        if not context:
            return {"purse_purpose": "dek_wrap"}
        return {
            "purse_purpose": "dek_wrap",
            "purse_context": base64.urlsafe_b64encode(context).decode("ascii"),
        }

    def wrap(self, dek: SecretBytes, *, context: bytes = b"") -> bytes:
        raw_dek = dek.reveal()
        _validate_dek_length(raw_dek)
        try:
            wrapped = self._client.encrypt(
                key_id=self._key_id,
                plaintext=raw_dek,
                encryption_context=self._build_context(context),
            )
        except KeyWrapError:
            raise
        except Exception as exc:
            raise KeyWrapError(f"KMS wrap failed for key_id={self._key_id}") from exc
        if not wrapped:
            raise KeyWrapError("KMS returned empty wrapped DEK")
        return wrapped

    def unwrap(self, wrapped_dek: bytes, *, context: bytes = b"") -> SecretBytes:
        if not wrapped_dek:
            raise KeyWrapError("Wrapped DEK is empty")
        try:
            raw_dek = self._client.decrypt(
                key_id=self._key_id,
                ciphertext=wrapped_dek,
                encryption_context=self._build_context(context),
            )
        except KeyWrapError:
            raise
        except Exception as exc:
            raise KeyWrapError(f"KMS unwrap failed for key_id={self._key_id}") from exc
        _validate_dek_length(raw_dek)
        return SecretBytes(raw_dek)


def _main(argv: list[str] | None = None) -> int:
    """Minimal CLI: ``python -m purse.secrets.keywrap generate <path>``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] != "generate":
        sys.stderr.write("Usage: python -m purse.secrets.keywrap generate <path>\n")
        return 2
    target = write_keyfile(args[1])
    sys.stdout.write(f"Wrote master keyfile to {target} (mode 0600)\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
