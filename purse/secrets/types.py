"""Secret-type hygiene and serialization guard (C6.5, PRD §13).

Credentials entering or leaving Purse's crypto boundary are wrapped in
:class:`SecretValue` (for UTF-8 API keys / tokens) or :class:`SecretBytes` (for
raw DEKs / KEKs). Both types enforce three invariants:

1. **Redacted formatting.** ``str()``, ``repr()``, f-strings, ``%``-formatting,
   and ``logging`` all emit ``[REDACTED]`` — never the underlying material and
   never even a prefix or length hint.
2. **Explicit, greppable reveal.** Plaintext is reachable only through
   :meth:`reveal`, intended strictly for intentional ingestion (encryption) and
   execution (``use_api``) boundaries.
3. **Hard failure on serialization.** Passing a secret value to
   :func:`safe_json_dumps`, :class:`SecretSafeJSONEncoder`, Pydantic's
   ``model_dump_json()`` / ``model_dump(mode="json")``, or :mod:`pickle` raises
   :class:`~purse.secrets.errors.SecretSerializationError` without including the
   secret in the exception message.
"""

from __future__ import annotations

import json
import logging
from typing import Any, NoReturn, final

from pydantic import GetCoreSchemaHandler
from pydantic import SecretBytes as PydanticSecretBytes
from pydantic import SecretStr as PydanticSecretStr
from pydantic_core import core_schema

from purse.auth.tokens import RawToken
from purse.secrets.errors import SecretSerializationError

__all__ = [
    "REDACTED",
    "SecretBytes",
    "SecretRedactingFilter",
    "SecretSafeJSONEncoder",
    "SecretValue",
    "safe_json_dumps",
]

#: Canonical placeholder emitted whenever a secret is formatted or logged.
REDACTED = "[REDACTED]"


def _refuse_serialization(type_name: str) -> NoReturn:
    raise SecretSerializationError(
        f"Refusing to serialize {type_name}: secret material must never be serialized"
    )


@final
class SecretValue:
    """A UTF-8 credential wrapped so it cannot leak through formatting or JSON.

    Unhashable and non-comparable by design: ``__eq__`` on a secret invites
    timing side channels and accidental dict/set placement.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("SecretValue requires a str")
        if not value:
            raise ValueError("SecretValue must not be empty")
        self._value = value

    def reveal(self) -> str:
        """Return the plaintext credential.

        Call only at intentional ingestion (encryption) or outbound execution
        (``use_api``) boundaries.
        """
        return self._value

    def __str__(self) -> str:
        return REDACTED

    def __repr__(self) -> str:
        return f"SecretValue({REDACTED!r})"

    def __format__(self, format_spec: str) -> str:
        return REDACTED

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self) -> NoReturn:
        _refuse_serialization("SecretValue")

    def __getstate__(self) -> NoReturn:
        _refuse_serialization("SecretValue")

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        _handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        def _validate(value: Any) -> SecretValue:
            if isinstance(value, cls):
                return value
            if isinstance(value, PydanticSecretStr):
                return cls(value.get_secret_value())
            if isinstance(value, str):
                return cls(value)
            raise TypeError("SecretValue requires a str, SecretStr, or SecretValue")

        def _serialize_forbidden(_value: SecretValue) -> NoReturn:
            _refuse_serialization("SecretValue")

        return core_schema.no_info_plain_validator_function(
            _validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                _serialize_forbidden,
                when_used="always",
            ),
        )


@final
class SecretBytes:
    """Raw key material (DEK / KEK) wrapped against accidental formatting or serialization."""

    __slots__ = ("_value",)

    def __init__(self, value: bytes) -> None:
        if not isinstance(value, bytes):
            raise TypeError("SecretBytes requires bytes")
        if not value:
            raise ValueError("SecretBytes must not be empty")
        self._value = value

    def reveal(self) -> bytes:
        """Return the raw key bytes. Call only at the cryptographic primitive boundary."""
        return self._value

    def __str__(self) -> str:
        return REDACTED

    def __repr__(self) -> str:
        return f"SecretBytes({REDACTED!r})"

    def __format__(self, format_spec: str) -> str:
        return REDACTED

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self) -> NoReturn:
        _refuse_serialization("SecretBytes")

    def __getstate__(self) -> NoReturn:
        _refuse_serialization("SecretBytes")

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        _handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        def _validate(value: Any) -> SecretBytes:
            if isinstance(value, cls):
                return value
            if isinstance(value, PydanticSecretBytes):
                return cls(value.get_secret_value())
            if isinstance(value, bytes):
                return cls(value)
            raise TypeError("SecretBytes requires bytes or SecretBytes")

        def _serialize_forbidden(_value: SecretBytes) -> NoReturn:
            _refuse_serialization("SecretBytes")

        return core_schema.no_info_plain_validator_function(
            _validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                _serialize_forbidden,
                when_used="always",
            ),
        )


#: Types that :class:`SecretSafeJSONEncoder` refuses to serialize under any circumstances.
_FORBIDDEN_TYPES: tuple[type[Any], ...] = (
    SecretValue,
    SecretBytes,
    PydanticSecretStr,
    PydanticSecretBytes,
    RawToken,
    bytes,
    bytearray,
    memoryview,
)


class SecretSafeJSONEncoder(json.JSONEncoder):
    """JSON encoder that hard-fails whenever secret or raw-byte types appear anywhere in a payload."""

    def default(self, o: Any) -> Any:
        if isinstance(o, _FORBIDDEN_TYPES):
            _refuse_serialization(type(o).__name__)
        return super().default(o)


def safe_json_dumps(
    obj: Any,
    *,
    indent: int | str | None = None,
    sort_keys: bool = False,
) -> str:
    """Serialize *obj* to JSON, hard-failing if any secret wrapper or raw bytes are present."""
    return json.dumps(
        obj,
        cls=SecretSafeJSONEncoder,
        indent=indent,
        sort_keys=sort_keys,
    )


class SecretRedactingFilter(logging.Filter):
    """Logging filter that guarantees any secret wrapper passed in ``record.args`` is redacted.

    ``SecretValue.__str__`` already returns ``[REDACTED]``; this filter adds
    defense-in-depth for ``pydantic.SecretStr`` / ``SecretBytes`` or custom
    structured log extras that bypass ``str()``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, _FORBIDDEN_TYPES):
            record.msg = REDACTED
        if isinstance(record.args, tuple):
            record.args = tuple(
                REDACTED if isinstance(arg, _FORBIDDEN_TYPES) else arg for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: (REDACTED if isinstance(v, _FORBIDDEN_TYPES) else v)
                for k, v in record.args.items()
            }
        return True
