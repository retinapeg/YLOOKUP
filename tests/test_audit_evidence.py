"""Source fingerprints and replay protection in the existing audit log."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models import AuditEvent, ReviewDecision
from app.storage import AuditStore, get_latest_decision, list_audit_events, record_decision


FINGERPRINTS = {
    "source_sha256": sha256(b"synthetic notice").hexdigest(),
    "register_sha256": sha256(b"synthetic register").hexdigest(),
    "register_location": "register.xlsx · LP Register!I2",
    "evidence_sha256": sha256(b"Capital call: GBP 650,000").hexdigest(),
    "chunk_id": "daaca425762c:0003",
}


def test_persisted_fingerprints_and_cell_are_part_of_the_original_event(tmp_path):
    path = tmp_path / "history.db"
    saved = record_decision(
        "call", "capital_call_amount", "needs investigation",
        document_id="package", source_document="notice.pdf", source_location="PDF page 2",
        note="Amount differs from the register.", request_id=str(uuid4()),
        db_path=path, **FINGERPRINTS,
    )
    assert saved.model_dump(include=set(FINGERPRINTS)) == FINGERPRINTS
    assert list_audit_events(db_path=path) == [saved]
    assert get_latest_decision(
        "call", "capital_call_amount", document_id="package", db_path=path,
    ) == saved

    # A fresh human decision can disagree, but cannot erase the original one.
    store = AuditStore(path)
    later = store.append(saved.model_copy(update={
        "id": None, "decision": ReviewDecision.REJECTED, "request_id": str(uuid4()),
    }))
    assert later.id != saved.id
    assert store.list_events() == [later, saved]
    assert b"Capital call: GBP 650,000" not in path.read_bytes()


def test_migration_preserves_prior_rows_without_fabricating_missing_evidence(tmp_path):
    path = tmp_path / "old.db"
    request = str(uuid4())
    with sqlite3.connect(path) as db:
        # A pre-fingerprint schema permitted duplicate submissions. Never
        # rewrite them during migration to enforce the newer replay policy.
        db.execute("""
            CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, document_id TEXT,
                source_document TEXT, source_location TEXT, field TEXT, expected_value TEXT,
                observed_value TEXT, expected_currency TEXT, observed_currency TEXT,
                difference TEXT, reviewer_status TEXT, request_id TEXT, decision TEXT,
                created_at TEXT, note TEXT, actor TEXT
            )
        """)
        for _ in range(2):
            db.execute("""
                INSERT INTO audit_events
                    (case_id, document_id, field, source_location, request_id, decision,
                     created_at, note, actor)
                VALUES ('case', 'pkg', 'due_date', 'PDF page 1', ?, 'REJECTED',
                        '2026-09-01T00:00:00+00:00', 'Too early', 'Reviewer')
            """, (request,))
    first_read = AuditStore(path).list_events()
    assert [event.id for event in first_read] == [2, 1]
    assert all(event.source_location == "PDF page 1" for event in first_read)
    assert all(getattr(event, key) is None for event in first_read for key in FINGERPRINTS)
    store = AuditStore(path)
    with pytest.raises(sqlite3.IntegrityError, match="duplicate request"):
        store.append(first_read[0])
    changed = store.record_decision(
        "case", "due_date", "APPROVED", document_id="pkg",
        request_id=str(uuid4()), **FINGERPRINTS,
    )
    assert store.list_events() == [changed, *first_read]


@pytest.mark.parametrize("name", ["source_sha256", "register_sha256", "evidence_sha256"])
def test_invalid_digests_cannot_enter_via_model_copy_or_direct_sql(tmp_path, name):
    path = tmp_path / "history.db"
    store = AuditStore(path)
    event = AuditEvent(
        case_id="case", field="currency", decision=ReviewDecision.NEEDS_INVESTIGATION
    )
    invalid = "f" * 63 + "g"
    with pytest.raises(ValidationError):
        store.append(event.model_copy(update={name: invalid}))
    with sqlite3.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            db.execute(f"""
                INSERT INTO audit_events (case_id, field, decision, created_at, actor, {name})
                VALUES ('case', 'currency', 'REJECTED', '2026-09-01T09:00:00', 'Reviewer', ?)
            """, (invalid,))
    assert store.list_events() == []


def test_evidence_and_correlated_decisions_cannot_be_replaced(tmp_path):
    path = tmp_path / "history.db"
    store = AuditStore(path)
    saved = store.record_decision(
        "case", "due_date", "REJECTED", document_id="pkg",
        request_id=str(uuid4()), **FINGERPRINTS,
    )
    with sqlite3.connect(path) as db:
        # REPLACE skips delete triggers under SQLite's default settings.
        db.execute("PRAGMA recursive_triggers = OFF")
        for query in (
            "UPDATE audit_events SET source_sha256 = NULL",
            "DELETE FROM audit_events",
            """INSERT OR REPLACE INTO audit_events
              (id, case_id, document_id, field, decision, created_at, actor)
              SELECT id, case_id, document_id, field, 'APPROVED', created_at, actor
              FROM audit_events""",
            """INSERT OR REPLACE INTO audit_events
              (case_id, document_id, field, decision, created_at, actor, request_id)
              SELECT case_id, document_id, field, 'APPROVED', created_at, actor, request_id
              FROM audit_events""",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(query)
    assert store.list_events() == [saved]


def test_two_sessions_cannot_replay_the_same_submission(tmp_path):
    path = tmp_path / "sessions.db"
    request = str(uuid4())
    barrier = Barrier(2)

    def submit(decision):
        barrier.wait(timeout=5)
        store = AuditStore(path)
        try:
            return store.record_decision(
                "case", "due_date", decision, request_id=request,
                document_id="pkg", **FINGERPRINTS,
            )
        except sqlite3.IntegrityError as error:
            assert "duplicate request" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = list(pool.map(submit, ("REJECTED", "APPROVED")))
    successful = [event for event in submitted if event is not None]
    assert len(successful) == 1
    assert AuditStore(path).list_events() == successful
