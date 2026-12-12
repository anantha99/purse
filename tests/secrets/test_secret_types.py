"""Tests for C6.5: secret-type hygiene, redaction, and serialization guards."""

from __future__ import annotations

import logging
import pickle
import uuid

import pytest
from pydantic import BaseModel
from pydantic import SecretBytes as PydanticSecretBytes
from pydantic import SecretStr as PydanticSecretStr
from pydantic_core import PydanticSerializationError
from sqlalchemy.orm import Session

from purse.auth.tokens import generate_token
from purse.db.export import export_vault
from purse.db.models import AuthMode
from purse.db.repo import Repo, create_user, create_workspace
from purse.gateway.mcp import MCPErrorCode, MCPToolError
from purse.secrets.envelope import EnvelopeCipher, build_aad
from purse.secrets.errors import SecretSerializationError
from purse.secrets.keywrap import LocalKeyfileWrapper, generate_master_key
from purse.secrets.types import (
    REDACTED,
    SecretBytes,
    SecretRedactingFilter,
    SecretValue,
    safe_json_dumps,
)

SENTINEL = "sk-live-disposable-sentinel-9551ac3afd42"
BYTES_SENTINEL = b"raw-dek-disposable-sentinel-bytes!"


def test_secret_value_redacts_all_string_representations() -> None:
    secret = SecretValue(SENTINEL)

    assert str(secret) == REDACTED
    assert repr(secret) == f"SecretValue({REDACTED!r})"
    assert f"value={secret}" == f"value={REDACTED}"
    assert f"{secret!r}" == f"SecretValue({REDACTED!r})"
    assert f"value={secret:>20}" == f"value={REDACTED}"
    assert ("value=%s" % secret) == f"value={REDACTED}"  # noqa: UP031

    for rendered in (str(secret), repr(secret), f"{secret}", "%s" % secret):  # noqa: UP031
        assert SENTINEL not in rendered
        assert SENTINEL[:8] not in rendered

    assert secret.reveal() == SENTINEL


def test_secret_bytes_redacts_all_string_representations() -> None:
    secret = SecretBytes(BYTES_SENTINEL)

    assert str(secret) == REDACTED
    assert repr(secret) == f"SecretBytes({REDACTED!r})"
    assert f"{secret}" == REDACTED
    assert BYTES_SENTINEL.decode("ascii") not in repr(secret)
    assert secret.reveal() == BYTES_SENTINEL


def test_secret_wrappers_reject_empty_wrong_type_hashing_and_pickle() -> None:
    with pytest.raises(ValueError):
        SecretValue("")
    with pytest.raises(TypeError):
        SecretValue(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SecretBytes(b"")
    with pytest.raises(TypeError):
        SecretBytes("not-bytes")  # type: ignore[arg-type]

    sv = SecretValue(SENTINEL)
    sb = SecretBytes(BYTES_SENTINEL)

    with pytest.raises(TypeError):
        hash(sv)
    with pytest.raises(TypeError):
        hash(sb)

    with pytest.raises(SecretSerializationError) as exc_info:
        pickle.dumps(sv)
    assert SENTINEL not in str(exc_info.value)

    with pytest.raises(SecretSerializationError) as exc_info:
        pickle.dumps(sb)
    assert BYTES_SENTINEL.decode("ascii") not in str(exc_info.value)


@pytest.mark.parametrize(
    "forbidden",
    [
        SecretValue(SENTINEL),
        SecretBytes(BYTES_SENTINEL),
        PydanticSecretStr(SENTINEL),
        PydanticSecretBytes(BYTES_SENTINEL),
        generate_token(),
        b"raw-ciphertext-bytes",
    ],
)
def test_safe_json_dumps_hard_fails_without_leaking_secret(forbidden: object) -> None:
    payload = {"api": {"name": "stripe", "credential": forbidden}}
    with pytest.raises(SecretSerializationError) as exc_info:
        safe_json_dumps(payload)

    assert isinstance(exc_info.value, TypeError)
    assert SENTINEL not in str(exc_info.value)
    assert BYTES_SENTINEL.decode("ascii") not in str(exc_info.value)


def test_pydantic_model_with_secret_refuses_serialization() -> None:
    class IngestPayload(BaseModel):
        api_name: str
        credential: SecretValue

    parsed = IngestPayload(api_name="openai", credential=SENTINEL)  # type: ignore[arg-type]
    assert parsed.credential.reveal() == SENTINEL

    with pytest.raises((SecretSerializationError, PydanticSerializationError)) as exc_info:
        parsed.model_dump_json()
    assert "SecretSerializationError" in str(exc_info.value)
    assert SENTINEL not in str(exc_info.value)

    with pytest.raises((SecretSerializationError, PydanticSerializationError)) as exc_info:
        parsed.model_dump(mode="json")
    assert "SecretSerializationError" in str(exc_info.value)
    assert SENTINEL not in str(exc_info.value)


def test_safe_metadata_remains_json_serializable() -> None:
    metadata = {
        "name": "stripe",
        "provider": "stripe",
        "base_url": "https://api.stripe.com",
        "auth_style": "bearer",
        "allowed_hosts": ["api.stripe.com"],
    }
    encoded = safe_json_dumps(metadata, sort_keys=True)
    assert '"name": "stripe"' in encoded
    assert '"allowed_hosts": ["api.stripe.com"]' in encoded


def test_logging_redacts_secrets_in_messages_and_args(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("purse.secrets.test_redaction")
    redacting_filter = SecretRedactingFilter()
    logger.addFilter(redacting_filter)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            logger.info("ingested credential=%s", SecretValue(SENTINEL))
            logger.info("pydantic credential=%s", PydanticSecretStr(SENTINEL))
            logger.info("fstring credential=%s", f"{SecretValue(SENTINEL)}")
    finally:
        logger.removeFilter(redacting_filter)

    combined = "\n".join(record.getMessage() for record in caplog.records)
    assert REDACTED in combined
    assert SENTINEL not in combined


def test_mcp_error_envelope_uses_safe_json_dumps() -> None:
    err = MCPToolError(MCPErrorCode.VALIDATION, "invalid api name")
    assert '"code": "VALIDATION"' in str(err)
    assert SENTINEL not in str(err)


@pytest.mark.db
def test_export_audit_and_error_paths_never_disclose_secret(db_session: Session) -> None:
    user = create_user(db_session, email=f"secret-guard-{uuid.uuid4().hex[:8]}@example.test")
    workspace = create_workspace(db_session, user_id=user.id, name="Personal")
    repo = Repo.open(db_session, workspace.id)
    conn = repo.add_connection(
        client_name="test-client",
        auth_mode=AuthMode.PAT,
        scopes=["apis:manage"],
        writes_enabled=True,
    )

    cipher = EnvelopeCipher(LocalKeyfileWrapper(generate_master_key()))
    aad = build_aad(workspace.id, "stripe")
    encrypted = cipher.encrypt(SecretValue(SENTINEL), aad=aad)

    api = repo.add_api(
        name="stripe",
        provider="stripe",
        base_url="https://api.stripe.com",
        auth_style="bearer",
        allowed_hosts=["api.stripe.com"],
        key_ciphertext=encrypted.key_ciphertext,
        dek_wrapped=encrypted.dek_wrapped,
    )
    repo.record_audit(
        connection_id=conn.id,
        action="api.add",
        target_type="api",
        target_id=str(api.id),
    )
    db_session.flush()

    # Export must include safe metadata and serialize cleanly via safe_json_dumps,
    # with zero key material or sentinel leakage.
    exported = export_vault(db_session, user.id)
    exported_json = safe_json_dumps(exported, indent=2)
    assert '"name": "stripe"' in exported_json
    assert '"key_ciphertext"' not in exported_json
    assert '"dek_wrapped"' not in exported_json
    assert SENTINEL not in exported_json

    # Audit log must carry only action/target IDs, never credential values.
    audit_entries = repo.list_audit(limit=10)
    assert len(audit_entries) == 1
    audit_json = safe_json_dumps(
        [
            {
                "action": e.action,
                "target_type": e.target_type,
                "target_id": str(e.target_id),
            }
            for e in audit_entries
        ]
    )
    assert "api.add" in audit_json
    assert SENTINEL not in audit_json
