"""Backup encryption, checksum sidecar, freshness and alert-sink tests."""

from __future__ import annotations

import base64
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core import backup_encryption as be
from app.core.alerts import (
    Alert,
    FileAlertSink,
    InMemoryAlertSink,
    NoopAlertSink,
    dispatch,
)
from app.core.backup_encryption import (
    BackupIntegrityError,
    BackupKeyError,
    InMemoryBackupKeyProvider,
    decrypt_backup_bytes,
    encrypt_backup_bytes,
    verify_sidecar,
    write_sidecar,
)
from app.core.config import settings
from scripts import check_backup_freshness as freshness

_ALT_KID = "kunkor-backup-v1:alt"
_CUR_KID = "kunkor-backup-v1:test"


def _provider() -> InMemoryBackupKeyProvider:
    return InMemoryBackupKeyProvider(
        {_CUR_KID: secrets.token_bytes(32)}, _CUR_KID
    )


# --- envelope: round trip and authentication ---------------------------------


def test_encrypt_then_decrypt_round_trip():
    provider = _provider()
    plaintext = b"kunkor backup payload \x00\x01\x02"
    blob = encrypt_backup_bytes(plaintext, provider=provider)
    # Version byte followed by a one-byte key-id length, then the ASCII kid.
    assert blob[0] == 1 and blob[1] == len(_CUR_KID)
    assert blob[2 : 2 + len(_CUR_KID)] == _CUR_KID.encode("ascii")
    assert decrypt_backup_bytes(blob, provider=provider) == plaintext


def test_ciphertext_tamper_is_rejected():
    provider = _provider()
    blob = bytearray(encrypt_backup_bytes(b"payload", provider=provider))
    blob[-1] ^= 0x01
    with pytest.raises(BackupIntegrityError, match="authentication"):
        decrypt_backup_bytes(bytes(blob), provider=provider)


def test_truncated_envelope_is_rejected():
    provider = _provider()
    blob = encrypt_backup_bytes(b"payload", provider=provider)
    with pytest.raises(BackupIntegrityError):
        decrypt_backup_bytes(blob[:10], provider=provider)


def test_wrong_key_is_rejected_without_leaking_plaintext():
    cipher = _provider()
    wrong = InMemoryBackupKeyProvider({_CUR_KID: secrets.token_bytes(32)}, _CUR_KID)
    blob = encrypt_backup_bytes(b"secret backup", provider=cipher)
    with pytest.raises(BackupIntegrityError, match="authentication"):
        decrypt_backup_bytes(blob, provider=wrong)


def test_empty_plaintext_is_refused():
    with pytest.raises(BackupIntegrityError, match="empty"):
        encrypt_backup_bytes(b"", provider=_provider())


# --- key separation ----------------------------------------------------------


def test_field_key_identifier_cannot_be_a_backup_key():
    with pytest.raises(BackupKeyError, match="field encryption key"):
        InMemoryBackupKeyProvider(
            {"kunkor-field-v1:test-1": secrets.token_bytes(32)}, "kunkor-field-v1:test-1"
        )


def test_backup_provider_ignores_field_key_settings(monkeypatch):
    monkeypatch.setattr(
        settings,
        "KUNKOR_FIELD_KEYS",
        {"kunkor-field-v1:test-1": SecretStr(base64.b64encode(b"x" * 32).decode())},
    )
    monkeypatch.setattr(settings, "KUNKOR_FIELD_KEY_CURRENT", "kunkor-field-v1:test-1")
    monkeypatch.setattr(settings, "KUNKOR_BACKUP_KEYS", {})
    monkeypatch.setattr(settings, "KUNKOR_BACKUP_KEY_CURRENT", "")
    # The field keyring is populated but must not enable backup cryptography.
    with pytest.raises(BackupKeyError):
        be.backup_key_provider()


def test_backup_key_is_rejected_as_a_field_key():
    from app.core.field_encryption import InMemoryKeyProvider

    with pytest.raises(ValueError, match="field encryption keyring"):
        InMemoryKeyProvider({_CUR_KID: secrets.token_bytes(32)}, _CUR_KID)


def test_backup_key_provider_reads_only_backup_settings(monkeypatch):
    raw = secrets.token_bytes(32)
    encoded = base64.b64encode(raw).decode()
    monkeypatch.setattr(settings, "KUNKOR_FIELD_KEYS", {})
    monkeypatch.setattr(settings, "KUNKOR_FIELD_KEY_CURRENT", "")
    monkeypatch.setattr(settings, "KUNKOR_BACKUP_KEYS", {_CUR_KID: SecretStr(encoded)})
    monkeypatch.setattr(settings, "KUNKOR_BACKUP_KEY_CURRENT", _CUR_KID)
    provider = be.backup_key_provider()
    assert provider.current_kid() == _CUR_KID
    assert provider.get(_CUR_KID) == raw


def test_field_encryption_and_backup_use_disjoint_keyrings():
    field_kid = "kunkor-field-v1:test-1"
    backup_kid = _CUR_KID
    assert field_kid != backup_kid
    with pytest.raises(BackupKeyError):
        InMemoryBackupKeyProvider({field_kid: secrets.token_bytes(32)}, field_kid)


# --- sidecar checksum --------------------------------------------------------


def test_sidecar_round_trip(tmp_path: Path):
    artifact = tmp_path / "dump.enc"
    artifact.write_bytes(b"ciphertext")
    sidecar = write_sidecar(artifact)
    assert sidecar.name == "dump.enc.sha256"
    assert sidecar.read_text().startswith(be.sha256_file(artifact))
    verify_sidecar(artifact)  # must not raise


def test_sidecar_detects_tampered_artifact(tmp_path: Path):
    artifact = tmp_path / "dump.enc"
    artifact.write_bytes(b"ciphertext")
    write_sidecar(artifact)
    artifact.write_bytes(b"ciphertext-tampered")
    with pytest.raises(BackupIntegrityError, match="mismatch"):
        verify_sidecar(artifact)


def test_sidecar_missing_fails_closed(tmp_path: Path):
    artifact = tmp_path / "dump.enc"
    artifact.write_bytes(b"ciphertext")
    with pytest.raises(BackupIntegrityError, match="sidecar is missing"):
        verify_sidecar(artifact)


def test_artifact_missing_fails_closed(tmp_path: Path):
    with pytest.raises(BackupIntegrityError, match="artifact is missing"):
        verify_sidecar(tmp_path / "absent.dump.enc")


def test_malformed_sidecar_fails_closed(tmp_path: Path):
    artifact = tmp_path / "dump.enc"
    artifact.write_bytes(b"ciphertext")
    (tmp_path / "dump.enc.sha256").write_text("not-a-checksum\n")
    with pytest.raises(BackupIntegrityError, match="malformed"):
        verify_sidecar(artifact)


# --- freshness check ---------------------------------------------------------


def _manifest(tmp_path: Path, *, age_hours: float, include_sha: bool = True) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    artifact = tmp_path / "backup.dump.enc"
    artifact.write_bytes(b"opaque ciphertext")
    created = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    entry: dict[str, object] = {"path": artifact.name, "created_at": created.isoformat()}
    if include_sha:
        entry["sha256"] = be.sha256_file(artifact)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"artifacts": [entry]}), encoding="utf-8")
    return manifest


def test_freshness_ok_when_within_window(tmp_path: Path):
    manifest = _manifest(tmp_path, age_hours=1)
    result = freshness.evaluate(manifest, 24)
    assert result["status"] == "ok"
    assert result["age_hours"] >= 0.9


def test_freshness_stale_when_older_than_window(tmp_path: Path):
    manifest = _manifest(tmp_path, age_hours=48)
    result = freshness.evaluate(manifest, 24)
    assert result["status"] == "stale"
    assert result["age_hours"] > 24


def test_freshness_missing_manifest(tmp_path: Path):
    result = freshness.evaluate(tmp_path / "absent.json", 24)
    assert result["status"] == "missing"


def test_freshness_missing_artifact(tmp_path: Path):
    manifest = _manifest(tmp_path, age_hours=1)
    (tmp_path / "backup.dump.enc").unlink()
    assert freshness.evaluate(manifest, 24)["status"] == "missing"


def test_freshness_invalid_manifest_json(tmp_path: Path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{not json", encoding="utf-8")
    assert freshness.evaluate(manifest, 24)["status"] == "invalid"


def test_freshness_invalid_when_empty_artifacts(tmp_path: Path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"artifacts": []}), encoding="utf-8")
    assert freshness.evaluate(manifest, 24)["status"] == "invalid"


def test_freshness_invalid_when_naive_timestamp(tmp_path: Path):
    manifest = _manifest(tmp_path, age_hours=1)
    payload = json.loads(manifest.read_text())
    payload["artifacts"][0]["created_at"] = "2026-12-16T00:00:00"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    assert freshness.evaluate(manifest, 24)["status"] == "invalid"


def test_freshness_checksum_mismatch(tmp_path: Path):
    manifest = _manifest(tmp_path, age_hours=1)
    (tmp_path / "backup.dump.enc").write_bytes(b"tampered")
    assert freshness.evaluate(manifest, 24)["status"] == "checksum_mismatch"


def test_freshness_main_exit_codes(tmp_path: Path):
    # Separate directories: `_manifest` writes a fixed filename, so two calls in
    # one directory would overwrite each other and the test would prove nothing.
    fresh = str(_manifest(tmp_path / "fresh", age_hours=1))
    stale = str(_manifest(tmp_path / "stale", age_hours=48))
    assert freshness.main(["--manifest", fresh, "--max-age-hours", "24"]) == 0
    assert freshness.main(["--manifest", stale, "--max-age-hours", "24"]) == 1


def test_freshness_main_emits_alert_to_sink(tmp_path: Path):
    sink = InMemoryAlertSink()
    stale = str(_manifest(tmp_path, age_hours=48))
    assert freshness.main(["--manifest", stale, "--max-age-hours", "24"], sink=sink) == 1
    assert sink.codes() == ["backup.stale"]
    assert sink.alerts[0].severity == "warning"


def test_freshness_main_emits_no_alert_when_ok(tmp_path: Path):
    sink = InMemoryAlertSink()
    fresh = str(_manifest(tmp_path, age_hours=1))
    assert freshness.main(["--manifest", fresh, "--max-age-hours", "24"], sink=sink) == 0
    assert sink.alerts == []


# --- alert sinks -------------------------------------------------------------


def test_in_memory_sink_records_order():
    sink = InMemoryAlertSink()
    sink.emit(Alert(code="a", severity="warning", message="first"))
    sink.emit(Alert(code="b", severity="critical", message="second"))
    assert sink.codes() == ["a", "b"]


def test_noop_sink_accepts_without_storing():
    sink = NoopAlertSink()
    assert sink.emit(Alert(code="x", severity="warning", message="ignored")) is True


def test_file_sink_appends_jsonl(tmp_path: Path):
    target = tmp_path / "alerts" / "ops.jsonl"
    sink = FileAlertSink(target)
    stale = Alert(code="backup.stale", severity="warning", message="old", observed=30, threshold=24)
    assert sink.emit(stale) is True
    assert sink.emit(Alert(code="backup.missing", severity="warning", message="gone")) is True
    lines = target.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["code"] == "backup.stale"
    assert json.loads(lines[0])["observed"] == 30.0
    assert json.loads(lines[1])["code"] == "backup.missing"


def test_file_sink_reports_oserror_as_failed_delivery(tmp_path: Path):
    # A path whose parent is a regular file cannot be created.
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    sink = FileAlertSink(blocker / "alerts.jsonl")
    assert sink.emit(Alert(code="x", severity="warning", message="m")) is False


def test_dispatch_converts_raising_sink_into_false():
    class Boom:
        def emit(self, alert: Alert) -> bool:
            raise RuntimeError("transport down")

    assert dispatch(Boom(), Alert(code="x", severity="warning", message="m")) is False


def test_dispatch_returns_sink_result():
    assert dispatch(NoopAlertSink(), Alert(code="x", severity="warning", message="m")) is True


def test_alert_dict_exposes_no_secret_fields():
    payload = Alert(code="backup.stale", severity="warning", message="old").as_dict()
    assert set(payload) == {"code", "severity", "message", "observed", "threshold", "emitted_at"}


def test_backup_envelope_does_not_leak_the_payload():
    provider = _provider()
    # The header deliberately carries the key identifier (which begins with the
    # project name), so only the payload terms must be absent from the bytes.
    blob = encrypt_backup_bytes(b"... synthetic student payload ...", provider=provider)
    assert b"synthetic" not in blob
    assert b"student payload" not in blob


def test_backup_domain_aad_differs_from_field_domain():
    assert be._AAD_DOMAIN == b"kunkor-backup\x00"


def test_env_has_no_backup_key_by_default(monkeypatch):
    monkeypatch.delenv("KUNKOR_BACKUP_KEYS", raising=False)
    monkeypatch.delenv("KUNKOR_BACKUP_KEY_CURRENT", raising=False)
    fresh = type(settings)(_env_file=None)
    assert fresh.KUNKOR_BACKUP_KEYS == {}
    assert fresh.KUNKOR_BACKUP_KEY_CURRENT == ""
