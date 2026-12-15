import base64
import json
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidTag

from app.core.field_encryption import (
    EnvelopeError,
    InMemoryKeyProvider,
    KeyNotFoundError,
    decrypt_field,
    encrypt_field,
    envelope_kid,
    restore_fields,
)

K1 = "kunkor-field-v1:case1"
K2 = "kunkor-field-v1:case2"
ROW_ID = UUID(int=65)
MARKER = "Synthetic private value: نام نمونه"


def _keyring(kid: str = K1) -> InMemoryKeyProvider:
    return InMemoryKeyProvider({K1: bytes([11] * 32), K2: bytes([22] * 32)}, kid)


def _blob() -> bytes:
    blob = encrypt_field("students", "first_name", ROW_ID, MARKER, provider=_keyring())
    assert blob is not None
    return blob


def test_envelope_round_trip_is_randomized_and_typed():
    blob = _blob()
    assert MARKER.encode() not in blob
    assert blob != _blob()
    assert envelope_kid(blob) == K1
    assert decrypt_field("students", "first_name", ROW_ID, blob, provider=_keyring()) == MARKER
    assert encrypt_field("students", "first_name", ROW_ID, None, provider=_keyring()) is None
    value = {"days": [], "note": MARKER, "optional": None}
    obj = encrypt_field("intake_sessions", "slots", ROW_ID, value, provider=_keyring())
    assert decrypt_field("intake_sessions", "slots", ROW_ID, obj, provider=_keyring()) == value


def test_wrong_key_is_rejected():
    wrong = InMemoryKeyProvider({K1: bytes([33] * 32)}, K1)
    with pytest.raises(InvalidTag):
        decrypt_field("students", "first_name", ROW_ID, _blob(), provider=wrong)


@pytest.mark.parametrize("part", ["nonce", "ciphertext", "tag"])
def test_tampered_envelope_is_rejected(part):
    blob = bytearray(_blob())
    positions = {"nonce": 2 + blob[1], "ciphertext": 2 + blob[1] + 12, "tag": -1}
    blob[positions[part]] ^= 1
    with pytest.raises(InvalidTag):
        decrypt_field("students", "first_name", ROW_ID, bytes(blob), provider=_keyring())


@pytest.mark.parametrize(
    ("table", "field", "row_id"),
    [
        ("students", "first_name", UUID(int=66)),
        ("students", "telegram_username", ROW_ID),
        ("daily_progress_logs", "student_notes", ROW_ID),
    ],
)
def test_aad_blocks_cross_row_or_field_transplant(table, field, row_id):
    with pytest.raises(InvalidTag):
        decrypt_field(table, field, row_id, _blob(), provider=_keyring())


def test_missing_kid_and_invalid_version_fail_closed():
    new = InMemoryKeyProvider({K2: bytes([22] * 32)}, K2)
    old = _blob()
    with pytest.raises(KeyNotFoundError, match="unavailable"):
        decrypt_field("students", "first_name", ROW_ID, old, provider=new)
    with pytest.raises(EnvelopeError, match="version"):
        decrypt_field("students", "first_name", ROW_ID, b"\x00" + old[1:], provider=new)


def test_invalid_ciphertext_never_falls_back_to_legacy(monkeypatch):
    monkeypatch.setattr("app.core.field_encryption.key_provider", _keyring)
    blob = _blob()
    row = {"id": ROW_ID, "first_name": MARKER, "first_name_enc": blob[:-1] + bytes([blob[-1] ^ 1])}
    with pytest.raises(InvalidTag) as error:
        restore_fields(row, "students", "first_name")
    assert MARKER not in str(error.value)


def test_environment_keyring_keeps_key_bytes_out_of_settings_representation(monkeypatch):
    from app.core.config import Settings
    from app.core.field_encryption import key_provider

    encoded = base64.b64encode(bytes([11] * 32)).decode()
    monkeypatch.setenv("KUNKOR_FIELD_KEYS", json.dumps({K1: encoded}))
    monkeypatch.setenv("KUNKOR_FIELD_KEY_CURRENT", K1)
    config = Settings(_env_file=None)
    monkeypatch.setattr("app.core.field_encryption.settings", config)
    assert encoded not in repr(config)
    assert "KUNKOR_FIELD_KEYS" not in config.model_dump()
    assert key_provider().current_kid() == K1
    assert key_provider().get(K1) == _keyring().get(K1)
