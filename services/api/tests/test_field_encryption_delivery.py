"""Exercise encrypted delivery with an isolated mock, never Telegram transport."""

import logging
from uuid import uuid4

from app.core.config import settings
from app.core.db import get_db_connection
from app.modules.consultation.repository import ConsultationRepository
from app.modules.identity.repository import IdentityRepository
from app.workers import outbox_worker


def test_encrypted_worker_payload_stays_out_of_log_and_storage_on_transport_error(
    monkeypatch,
    caplog,
):
    marker = "Synthetic Persian note: محرمانه آزمایشی"
    chat_id = uuid4().int % (2**62) + 1
    assert not settings.TELEGRAM_DELIVERY_ENABLED
    sink = []

    def failed_mock_delivery(chat, message):
        sink.append((chat, message))
        raise RuntimeError(f"transport diagnostics: {message}")

    monkeypatch.setattr(outbox_worker, "send_message", failed_mock_delivery)
    with get_db_connection(test=True) as conn:
        student = IdentityRepository.get_or_create_student(conn, chat_id, chat_id)
        event_id = ConsultationRepository.enqueue_outbox_event(
            conn,
            student,
            "TELEGRAM_MESSAGE_REQUESTED",
            "student",
            str(student),
            {"telegram_chat_id": chat_id, "message_text": marker},
        )
        conn.execute(
            "UPDATE outbox_events SET occurred_at='1970-01-01'::timestamptz WHERE id=%s",
            (event_id,),
        )
        conn.commit()
    try:
        with caplog.at_level(logging.ERROR, logger=outbox_worker.logger.name):
            assert outbox_worker.process_pending_outbox_events(limit=1, test=True) == 0
        assert sink == [(chat_id, marker)]
        assert marker not in caplog.text
        with get_db_connection(test=True) as conn:
            row = conn.execute(
                "SELECT payload_enc, last_error, retry_count, processed_at FROM outbox_events "
                "WHERE id=%s",
                (event_id,),
            ).fetchone()
            assert row is not None
            assert marker.encode() not in row["payload_enc"]
            assert row["last_error"] == "RuntimeError"
            assert row["retry_count"] == 1
            assert row["processed_at"] is None
    finally:
        # The synthetic row remains erasable by the standard parent relationship.
        with get_db_connection(test=True) as conn:
            conn.execute("DELETE FROM outbox_events WHERE id=%s", (event_id,))
            conn.execute("DELETE FROM students WHERE id=%s", (student,))
            conn.commit()
