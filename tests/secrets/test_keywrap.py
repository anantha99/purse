"""Tests for C6.1: interchangeable DEK key-wrapping backends (local keyfile & KMS)."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from purse.secrets.errors import KeyWrapError
from purse.secrets.keywrap import (
    DEK_BYTES,
    MASTER_KEY_ENV_VAR,
    KeyWrapper,
    KmsKeyWrapper,
    LocalKeyfileWrapper,
    _main,
    generate_master_key,
    write_keyfile,
)
from purse.secrets.types import SecretBytes


class FakeKmsClient:
    """In-memory KMS test double enforcing key_id and encryption_context."""

    def __init__(self) -> None:
        self._keys: dict[str, bytes] = {}
        self.fail_next = False

    def create_key(self, key_id: str) -> None:
        self._keys[key_id] = os.urandom(32)

    @staticmethod
    def _aad(key_id: str, context: Mapping[str, str]) -> bytes:
        pairs = "|".join(f"{k}={v}" for k, v in sorted(context.items()))
        return f"kms:{key_id}:{pairs}".encode()

    def encrypt(
        self,
        *,
        key_id: str,
        plaintext: bytes,
        encryption_context: Mapping[str, str],
    ) -> bytes:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("simulated KMS outage")
        if key_id not in self._keys:
            raise KeyError(f"unknown key {key_id}")
        nonce = os.urandom(12)
        ct = AESGCM(self._keys[key_id]).encrypt(
            nonce, plaintext, self._aad(key_id, encryption_context)
        )
        return nonce + ct

    def decrypt(
        self,
        *,
        key_id: str,
        ciphertext: bytes,
        encryption_context: Mapping[str, str],
    ) -> bytes:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("simulated KMS outage")
        if key_id not in self._keys:
            raise KeyError(f"unknown key {key_id}")
        nonce, ct = ciphertext[:12], ciphertext[12:]
        try:
            return AESGCM(self._keys[key_id]).decrypt(
                nonce, ct, self._aad(key_id, encryption_context)
            )
        except InvalidTag as exc:
            raise ValueError("KMS decrypt failed") from exc


def test_local_keyfile_write_permissions_and_overwrite_guard(tmp_path: Path) -> None:
    keyfile = tmp_path / "keys" / "master.key"
    written = write_keyfile(keyfile)
    assert written == keyfile
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600

    with pytest.raises(KeyWrapError, match="already exists"):
        write_keyfile(keyfile)

    write_keyfile(keyfile, overwrite=True)
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600


def test_local_keyfile_cli_generate_and_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keyfile = tmp_path / "master.key"
    assert _main(["generate", str(keyfile)]) == 0
    assert keyfile.exists()

    monkeypatch.setenv(MASTER_KEY_ENV_VAR, str(keyfile))
    wrapper = LocalKeyfileWrapper.from_env()
    assert isinstance(wrapper, KeyWrapper)

    dek = SecretBytes(os.urandom(DEK_BYTES))
    wrapped = wrapper.wrap(dek, context=b"ws:1|api:stripe")
    unwrapped = wrapper.unwrap(wrapped, context=b"ws:1|api:stripe")
    assert unwrapped.reveal() == dek.reveal()


def test_local_keyfile_wrap_uses_fresh_nonce_and_rejects_wrong_key_or_tamper(
    tmp_path: Path,
) -> None:
    key_a = tmp_path / "a.key"
    key_b = tmp_path / "b.key"
    write_keyfile(key_a)
    write_keyfile(key_b)

    wrapper_a = LocalKeyfileWrapper.from_file(key_a)
    wrapper_b = LocalKeyfileWrapper.from_file(key_b)

    dek = SecretBytes(os.urandom(DEK_BYTES))
    wrapped_1 = wrapper_a.wrap(dek, context=b"ctx")
    wrapped_2 = wrapper_a.wrap(dek, context=b"ctx")
    assert wrapped_1 != wrapped_2

    # Wrong master key
    with pytest.raises(KeyWrapError):
        wrapper_b.unwrap(wrapped_1, context=b"ctx")

    # Wrong AAD context
    with pytest.raises(KeyWrapError):
        wrapper_a.unwrap(wrapped_1, context=b"other-ctx")

    # Tampered ciphertext byte
    tampered = bytearray(wrapped_1)
    tampered[-1] ^= 0xFF
    with pytest.raises(KeyWrapError):
        wrapper_a.unwrap(bytes(tampered), context=b"ctx")

    # Truncated and unsupported version
    with pytest.raises(KeyWrapError):
        wrapper_a.unwrap(b"\x01short")
    bad_ver = bytearray(wrapped_1)
    bad_ver[0] = 0x99
    with pytest.raises(KeyWrapError):
        wrapper_a.unwrap(bytes(bad_ver), context=b"ctx")


def test_local_keyfile_missing_or_malformed_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(MASTER_KEY_ENV_VAR, raising=False)
    with pytest.raises(KeyWrapError, match=MASTER_KEY_ENV_VAR):
        LocalKeyfileWrapper.from_env()

    with pytest.raises(KeyWrapError, match="not found"):
        LocalKeyfileWrapper.from_file(tmp_path / "missing.key")

    empty = tmp_path / "empty.key"
    empty.write_text("", encoding="ascii")
    with pytest.raises(KeyWrapError, match="empty"):
        LocalKeyfileWrapper.from_file(empty)

    bad_b64 = tmp_path / "bad.key"
    bad_b64.write_text("!!!not-base64!!!\n", encoding="ascii")
    with pytest.raises(KeyWrapError, match="base64url"):
        LocalKeyfileWrapper.from_file(bad_b64)

    short_key = tmp_path / "short.key"
    short_key.write_text("AAAA\n", encoding="ascii")
    with pytest.raises(KeyWrapError, match="32 bytes"):
        LocalKeyfileWrapper.from_file(short_key)


def test_kms_key_wrapper_round_trip_and_failure_isolation() -> None:
    kms = FakeKmsClient()
    kms.create_key("kms/key-1")
    kms.create_key("kms/key-2")

    wrapper_1 = KmsKeyWrapper(kms, key_id="kms/key-1")
    wrapper_2 = KmsKeyWrapper(kms, key_id="kms/key-2")
    assert isinstance(wrapper_1, KeyWrapper)
    assert wrapper_1.key_id == "kms/key-1"

    dek = generate_master_key()
    wrapped = wrapper_1.wrap(dek, context=b"ws:1|api:github")
    assert wrapper_1.unwrap(wrapped, context=b"ws:1|api:github").reveal() == dek.reveal()

    # Different KMS key rejects
    with pytest.raises(KeyWrapError):
        wrapper_2.unwrap(wrapped, context=b"ws:1|api:github")

    # Different context rejects
    with pytest.raises(KeyWrapError):
        wrapper_1.unwrap(wrapped, context=b"ws:2|api:github")

    # Backend outage translates to KeyWrapError without leaking DEK
    kms.fail_next = True
    with pytest.raises(KeyWrapError):
        wrapper_1.wrap(dek)
