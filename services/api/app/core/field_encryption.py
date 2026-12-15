"""Application-only encryption for explicitly classified student fields."""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import Connection
from psycopg.rows import tuple_row

from app.core.config import settings

PROTECTED_FIELDS: Mapping[str, tuple[str, ...]] = {
    "students": ("first_name", "telegram_username"),
    "daily_progress_logs": ("student_notes",),
    "outbox_events": ("payload",),
    "intake_sessions": ("slots",),
    "study_plans": ("intake_slots", "raw_proposal"),
}
_KID = re.compile(r"kunkor-field-v1:[A-Za-z0-9_-]{1,48}", re.ASCII)
_NONCE_SIZE = 12
_TAG_SIZE = 16


class KeyNotFoundError(LookupError):
    """The envelope's key is not in the configured keyring."""


class EnvelopeError(ValueError):
    """Invalid envelope or field payload; diagnostic text contains no values."""


class KeyProvider(Protocol):
    def get(self, kid: str) -> bytes: ...
    def current_kid(self) -> str: ...


class InMemoryKeyProvider:
    def __init__(self, keys: Mapping[str, bytes], current: str) -> None:
        if any(not _KID.fullmatch(kid) or len(key) != 32 for kid, key in keys.items()):
            raise ValueError("Invalid field encryption keyring.")
        if current not in keys:
            raise KeyNotFoundError("Current field encryption key is unavailable.")
        self._keys = dict(keys)
        self._current = current

    def get(self, kid: str) -> bytes:
        try:
            return self._keys[kid]
        except KeyError:
            raise KeyNotFoundError("Field encryption key is unavailable.") from None

    def current_kid(self) -> str:
        return self._current


def key_provider() -> KeyProvider:
    try:
        keys = {
            kid: base64.b64decode(secret.get_secret_value(), validate=True)
            for kid, secret in settings.KUNKOR_FIELD_KEYS.items()
        }
    except (ValueError, binascii.Error):
        raise ValueError("Invalid field encryption keyring encoding.") from None
    return InMemoryKeyProvider(keys, settings.KUNKOR_FIELD_KEY_CURRENT)


def _key(provider: KeyProvider, kid: str) -> bytes:
    key = provider.get(kid)
    if len(key) != 32:
        raise ValueError("Invalid AES-256 field key length.")
    return key


def _header(kid: str) -> bytes:
    if not _KID.fullmatch(kid):
        raise EnvelopeError("Invalid field encryption key identifier.")
    raw_kid = kid.encode("ascii")
    return bytes((1, len(raw_kid))) + raw_kid


def _parse(envelope: bytes | memoryview) -> tuple[str, bytes, bytes, bytes]:
    blob = bytes(envelope)
    if len(blob) < 2 or blob[0] != 1:
        raise EnvelopeError("Unknown field envelope version.")
    end = 2 + blob[1]
    if len(blob) < end + _NONCE_SIZE + _TAG_SIZE:
        raise EnvelopeError("Truncated field envelope.")
    try:
        kid = blob[2:end].decode("ascii")
    except UnicodeDecodeError:
        raise EnvelopeError("Invalid field encryption key identifier.") from None
    if not _KID.fullmatch(kid):
        raise EnvelopeError("Invalid field encryption key identifier.")
    return kid, blob[:end], blob[end : end + _NONCE_SIZE], blob[end + _NONCE_SIZE :]


def envelope_kid(envelope: bytes | memoryview) -> str:
    """Read the untrusted key selector. This does not authenticate ciphertext."""
    return _parse(envelope)[0]


def _aad(table: str, field: str, row_id: UUID | str, header: bytes) -> bytes:
    if field not in PROTECTED_FIELDS.get(table, ()):
        raise ValueError("Field is not classified for encryption.")
    identity = UUID(str(row_id))
    return (
        b"kunkor-field\x00"
        + header
        + table.encode()
        + b"\x00"
        + field.encode()
        + b"\x00"
        + identity.bytes
    )


def encrypt_field(
    table: str,
    field: str,
    row_id: UUID | str,
    value: Any,
    *,
    provider: KeyProvider | None = None,
) -> bytes | None:
    if value is None:
        return None
    keys = provider if provider is not None else key_provider()
    kid = keys.current_kid()
    header = _header(kid)
    nonce = secrets.token_bytes(_NONCE_SIZE)
    plaintext = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return (
        header
        + nonce
        + AESGCM(_key(keys, kid)).encrypt(nonce, plaintext, _aad(table, field, row_id, header))
    )


def decrypt_field(
    table: str,
    field: str,
    row_id: UUID | str,
    envelope: bytes | memoryview | None,
    *,
    provider: KeyProvider | None = None,
) -> Any:
    if envelope is None:
        return None
    kid, header, nonce, ciphertext = _parse(envelope)
    keys = provider if provider is not None else key_provider()
    plaintext = AESGCM(_key(keys, kid)).decrypt(
        nonce, ciphertext, _aad(table, field, row_id, header)
    )
    try:
        return json.loads(plaintext)
    except (UnicodeError, ValueError):
        raise EnvelopeError("Invalid decrypted field encoding.") from None


def restore_fields(row: dict[str, Any], table: str, *fields: str) -> dict[str, Any]:
    for field in fields:
        envelope = row.pop(f"{field}_enc")
        if envelope is not None or field not in row:
            row[field] = decrypt_field(table, field, row["id"], envelope)
    return row


def legacy_columns(conn: Connection[Any], table: str) -> bool:
    """During 0015 only; empty schema probes do not expose data or cache across DDL."""
    fields = PROTECTED_FIELDS[table]
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM pg_catalog.pg_attribute "
            "WHERE attrelid = pg_catalog.to_regclass(%s) AND attname = ANY(%s) "
            "AND attnum > 0 AND NOT attisdropped",
            (f"public.{table}", list(fields)),
        )
        row = cur.fetchone()
    count = row[0] if row else 0
    if count not in (0, len(fields)):
        raise RuntimeError("Incomplete field encryption schema.")
    return count == len(fields)
