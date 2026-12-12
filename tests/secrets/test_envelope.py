"""Tests for C6.1: AES-256-GCM envelope encryption for stored API credentials."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session
from tests.secrets.test_keywrap import FakeKmsClient

from purse.db.repo import Repo, create_user, create_workspace
from purse.secrets.envelope import EncryptedCredential, EnvelopeCipher, build_aad
from purse.secrets.errors import EnvelopeError, KeyWrapError
from purse.secrets.keywrap import (
    KeyWrapper,
    KmsKeyWrapper,
    LocalKeyfileWrapper,
    generate_master_key,
    write_keyfile,
)
from purse.secrets.types import SecretValue

CRED_A = "sk-test-credential-alpha-9551ac3afd42"
CRED_B = "sk-test-credential-bravo-7b8e12c09f11"


def _make_wrappers(tmp_path: Path) -> list[KeyWrapper]:
    keyfile = write_keyfile(tmp_path / "local.key")
    kms = FakeKmsClient()
    kms.create_key("kms/staging-1")
    return [
        LocalKeyfileWrapper.from_file(keyfile),
        KmsKeyWrapper(kms, key_id="kms/staging-1"),
    ]


def test_envelope_round_trip_across_interchangeable_backends(tmp_path: Path) -> None:
    aad = build_aad(uuid.uuid4(), "stripe")
    for wrapper in _make_wrappers(tmp_path):
        cipher = EnvelopeCipher(wrapper)
        encrypted = cipher.encrypt(SecretValue(CRED_A), aad=aad)

        # Ciphertext and wrapped DEK must never contain plaintext.
        assert CRED_A.encode() not in encrypted.key_ciphertext
        assert CRED_A.encode() not in encrypted.dek_wrapped
        assert CRED_A not in repr(encrypted)

        decrypted = cipher.decrypt(encrypted, aad=aad)
        assert isinstance(decrypted, SecretValue)
        assert decrypted.reveal() == CRED_A


def test_envelope_uses_distinct_per_credential_deks() -> None:
    cipher = EnvelopeCipher(LocalKeyfileWrapper(generate_master_key()))
    aad = build_aad(uuid.uuid4(), "openai")

    first = cipher.encrypt(SecretValue(CRED_A), aad=aad)
    second = cipher.encrypt(SecretValue(CRED_A), aad=aad)

    assert first.key_ciphertext != second.key_ciphertext
    assert first.dek_wrapped != second.dek_wrapped
    assert cipher.decrypt(first, aad=aad).reveal() == CRED_A
    assert cipher.decrypt(second, aad=aad).reveal() == CRED_A


def test_envelope_rejects_tampered_ciphertext_wrong_aad_and_wrong_key() -> None:
    wrapper_1 = LocalKeyfileWrapper(generate_master_key())
    wrapper_2 = LocalKeyfileWrapper(generate_master_key())
    cipher_1 = EnvelopeCipher(wrapper_1)
    cipher_2 = EnvelopeCipher(wrapper_2)

    ws_id = uuid.uuid4()
    aad = build_aad(ws_id, "stripe")
    encrypted = cipher_1.encrypt(SecretValue(CRED_A), aad=aad)

    # Wrong master key
    with pytest.raises(KeyWrapError) as key_err:
        cipher_2.decrypt(encrypted, aad=aad)
    assert CRED_A not in str(key_err.value)

    # Tampered ciphertext
    tampered_ct = bytearray(encrypted.key_ciphertext)
    tampered_ct[-1] ^= 0x01
    with pytest.raises(EnvelopeError) as env_err:
        cipher_1.decrypt(
            EncryptedCredential(
                key_ciphertext=bytes(tampered_ct),
                dek_wrapped=encrypted.dek_wrapped,
            ),
            aad=aad,
        )
    assert CRED_A not in str(env_err.value)

    # Cross-API / cross-workspace AAD transplant
    other_aad = build_aad(ws_id, "github")
    with pytest.raises((KeyWrapError, EnvelopeError)) as aad_err:
        cipher_1.decrypt(encrypted, aad=other_aad)
    assert CRED_A not in str(aad_err.value)

    # Truncated and unknown version
    with pytest.raises(EnvelopeError):
        cipher_1.decrypt(
            EncryptedCredential(key_ciphertext=b"\x01tiny", dek_wrapped=encrypted.dek_wrapped),
            aad=aad,
        )
    bad_ver = bytearray(encrypted.key_ciphertext)
    bad_ver[0] = 0x02
    with pytest.raises(EnvelopeError):
        cipher_1.decrypt(
            EncryptedCredential(
                key_ciphertext=bytes(bad_ver),
                dek_wrapped=encrypted.dek_wrapped,
            ),
            aad=aad,
        )


@pytest.mark.db
def test_envelope_persists_across_restart_and_rejects_wrong_key(
    db_session: Session, tmp_path: Path
) -> None:
    """Issue #19 verification: generate keyfile, encrypt 2 creds, reload, verify distinct DEKs & wrong-key rejection."""
    keyfile_1 = write_keyfile(tmp_path / "master-1.key")
    keyfile_2 = write_keyfile(tmp_path / "master-2.key")

    user = create_user(db_session, email=f"envelope-{uuid.uuid4().hex[:8]}@example.test")
    workspace = create_workspace(db_session, user_id=user.id, name="Personal")
    repo = Repo.open(db_session, workspace.id)

    cipher_before_restart = EnvelopeCipher(LocalKeyfileWrapper.from_file(keyfile_1))
    enc_a = cipher_before_restart.encrypt(SecretValue(CRED_A), aad=build_aad(workspace.id, "alpha"))
    enc_b = cipher_before_restart.encrypt(SecretValue(CRED_B), aad=build_aad(workspace.id, "bravo"))

    repo.add_api(
        name="alpha",
        provider="alpha-provider",
        base_url="https://api.alpha.example",
        auth_style="bearer",
        allowed_hosts=["api.alpha.example"],
        key_ciphertext=enc_a.key_ciphertext,
        dek_wrapped=enc_a.dek_wrapped,
    )
    repo.add_api(
        name="bravo",
        provider="bravo-provider",
        base_url="https://api.bravo.example",
        auth_style="header",
        allowed_hosts=["api.bravo.example"],
        key_ciphertext=enc_b.key_ciphertext,
        dek_wrapped=enc_b.dek_wrapped,
    )
    db_session.flush()

    # Simulate process restart: fresh wrapper loaded from disk.
    cipher_after_restart = EnvelopeCipher(LocalKeyfileWrapper.from_file(keyfile_1))
    row_a = repo.get_api("alpha")
    row_b = repo.get_api("bravo")
    assert row_a is not None and row_a.key_ciphertext and row_a.dek_wrapped
    assert row_b is not None and row_b.key_ciphertext and row_b.dek_wrapped

    # Distinct wrapped DEKs stored in DB; no plaintext on disk.
    assert row_a.dek_wrapped != row_b.dek_wrapped
    assert CRED_A.encode() not in row_a.key_ciphertext
    assert CRED_B.encode() not in row_b.key_ciphertext

    dec_a = cipher_after_restart.decrypt(
        EncryptedCredential(row_a.key_ciphertext, row_a.dek_wrapped),
        aad=build_aad(workspace.id, "alpha"),
    )
    dec_b = cipher_after_restart.decrypt(
        EncryptedCredential(row_b.key_ciphertext, row_b.dek_wrapped),
        aad=build_aad(workspace.id, "bravo"),
    )
    assert dec_a.reveal() == CRED_A
    assert dec_b.reveal() == CRED_B

    # Wrong master key fails cleanly without exposing credentials.
    wrong_cipher = EnvelopeCipher(LocalKeyfileWrapper.from_file(keyfile_2))
    with pytest.raises(KeyWrapError) as exc_info:
        wrong_cipher.decrypt(
            EncryptedCredential(row_a.key_ciphertext, row_a.dek_wrapped),
            aad=build_aad(workspace.id, "alpha"),
        )
    assert CRED_A not in str(exc_info.value)
