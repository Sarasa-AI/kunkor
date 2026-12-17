"""Encryption at rest for database backup artifacts.

Deliberately separate from `app.core.field_encryption`:

* different keyring environment variables (`KUNKOR_BACKUP_KEYS` /
  `KUNKOR_BACKUP_KEY_CURRENT`, never `KUNKOR_FIELD_KEYS`),
* a different key-identifier prefix (`kunkor-backup-v1:` vs `kunkor-field-v1:`),
* a different AAD domain separator.

A backup file contains every table, including the encrypted field envelopes and
the operational identifiers the field keys do not protect. Reusing the field
keyring for backups would mean one leaked key compromises both the live column
values and every archived copy. The provider refuses a keyring that contains a
field key identifier, so a misconfiguration surfaces as a test failure rather
than as silent key reuse.

Envelope layout (identical shape to the field envelope, separate domain):

    [version = 1][kid length][kid bytes][nonce 12][ciphertext || tag 16]

The whole file is one AEAD message. That keeps the format trivial to audit and
means a truncated or reordered file cannot authenticate. Practical limit: the
artifact is held in memory while encrypting, so this is intended for the drill
and for backup artifacts within the host's memory budget. Streaming AEAD for
multi-gigabyte dumps is a deliberate follow-up, not claimed here.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings

_BACKUP_KID = re.compile(r"kunkor-backup-v1:[A-Za-z0-9_-]{1,48}", re.ASCII)
_FIELD_KID = re.compile(r"kunkor-field-v1:[A-Za-z0-9_-]{1,48}", re.ASCII)
_NONCE_SIZE = 12
_TAG_SIZE = 16
_KEY_SIZE = 32
_AAD_DOMAIN = b"kunkor-backup\x00"
_SHA256_SUFFIX = ".sha256"


class BackupKeyError(LookupError):
    """The backup key is unavailable or the keyring is invalid."""


class BackupIntegrityError(ValueError):
    """The backup artifact failed authentication or checksum verification."""


class BackupKeyProvider(Protocol):
    def get(self, kid: str) -> bytes: ...
    def current_kid(self) -> str: ...


class InMemoryBackupKeyProvider:
    def __init__(self, keys: Mapping[str, bytes], current: str) -> None:
        for kid, key in keys.items():
            # Ordered deliberately: a field kid would also fail the generic
            # format check, and the specific message is the actionable one.
            if _FIELD_KID.fullmatch(kid):
                raise BackupKeyError("A field encryption key cannot be a backup key.")
            if not _BACKUP_KID.fullmatch(kid):
                raise BackupKeyError("Invalid backup key identifier.")
            if len(key) != _KEY_SIZE:
                raise BackupKeyError("Invalid AES-256 backup key length.")
        if current not in keys:
            raise BackupKeyError("Current backup key is unavailable.")
        self._keys = dict(keys)
        self._current = current

    def get(self, kid: str) -> bytes:
        try:
            return self._keys[kid]
        except KeyError:
            raise BackupKeyError("Backup key is unavailable.") from None

    def current_kid(self) -> str:
        return self._current


def backup_key_provider() -> BackupKeyProvider:
    """Build the provider from the backup-specific settings only."""
    try:
        keys = {
            kid: base64.b64decode(secret.get_secret_value(), validate=True)
            for kid, secret in settings.KUNKOR_BACKUP_KEYS.items()
        }
    except (ValueError, binascii.Error):
        raise BackupKeyError("Invalid backup keyring encoding.") from None
    return InMemoryBackupKeyProvider(keys, settings.KUNKOR_BACKUP_KEY_CURRENT)


def _header(kid: str) -> bytes:
    if not _BACKUP_KID.fullmatch(kid):
        raise BackupKeyError("Invalid backup key identifier.")
    raw = kid.encode("ascii")
    return bytes((1, len(raw))) + raw


def _parse(envelope: bytes) -> tuple[str, bytes, bytes, bytes]:
    if len(envelope) < 2 or envelope[0] != 1:
        raise BackupIntegrityError("Unknown backup envelope version.")
    end = 2 + envelope[1]
    if len(envelope) < end + _NONCE_SIZE + _TAG_SIZE:
        raise BackupIntegrityError("Truncated backup envelope.")
    try:
        kid = envelope[2:end].decode("ascii")
    except UnicodeDecodeError:
        raise BackupIntegrityError("Invalid backup key identifier.") from None
    if not _BACKUP_KID.fullmatch(kid):
        raise BackupIntegrityError("Invalid backup key identifier.")
    return (
        kid,
        envelope[:end],
        envelope[end : end + _NONCE_SIZE],
        envelope[end + _NONCE_SIZE :],
    )


def _aad(header: bytes) -> bytes:
    return _AAD_DOMAIN + header


def encrypt_backup_bytes(plaintext: bytes, *, provider: BackupKeyProvider) -> bytes:
    if not plaintext:
        raise BackupIntegrityError("Refusing to encrypt an empty backup artifact.")
    kid = provider.current_kid()
    header = _header(kid)
    key = provider.get(kid)
    if len(key) != _KEY_SIZE:
        raise BackupKeyError("Invalid AES-256 backup key length.")
    # A random nonce per encryption; a backup file is written once, never edited.
    nonce = secrets.token_bytes(_NONCE_SIZE)
    return header + nonce + AESGCM(key).encrypt(nonce, plaintext, _aad(header))


def decrypt_backup_bytes(envelope: bytes, *, provider: BackupKeyProvider) -> bytes:
    kid, header, nonce, ciphertext = _parse(envelope)
    key = provider.get(kid)
    if len(key) != _KEY_SIZE:
        raise BackupKeyError("Invalid AES-256 backup key length.")
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, _aad(header))
    except InvalidTag:
        # Wrong key or tampered ciphertext — indistinguishable by design.
        raise BackupIntegrityError("Backup artifact failed authentication.") from None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_sidecar(path: Path) -> Path:
    """Write `<artifact>.sha256` next to the artifact. Returns the sidecar path."""
    sidecar = path.with_name(path.name + _SHA256_SUFFIX)
    sidecar.write_text(f"{sha256_file(path)}  {path.name}\n", encoding="utf-8")
    return sidecar


def verify_sidecar(path: Path) -> None:
    """Fail closed unless the sidecar exists and matches the artifact exactly."""
    sidecar = path.with_name(path.name + _SHA256_SUFFIX)
    if not path.is_file():
        raise BackupIntegrityError("Backup artifact is missing.")
    if not sidecar.is_file():
        raise BackupIntegrityError("Backup checksum sidecar is missing.")
    try:
        recorded, _, name = sidecar.read_text(encoding="utf-8").strip().partition("  ")
    except OSError:
        raise BackupIntegrityError("Backup checksum sidecar is unreadable.") from None
    if not recorded or len(recorded) != 64 or name != path.name:
        raise BackupIntegrityError("Backup checksum sidecar is malformed.")
    if recorded != sha256_file(path):
        raise BackupIntegrityError("Backup checksum mismatch.")
