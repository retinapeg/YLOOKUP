"""SQLite persistence for human review decisions.

The audit log is deliberately append-only: callers can record a decision and read
history, but there is no update/delete API. Database triggers enforce that rule if
the SQLite file is accessed directly.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from app.models import AuditEvent, ReviewDecision


DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "fundops.db"
VALID_DECISIONS = frozenset({"APPROVED", "NEEDS_INVESTIGATION", "REJECTED"})
_DIGEST_COLUMNS = ("source_sha256", "register_sha256", "evidence_sha256")


class AuditStore:
    """Small connection-per-operation SQLite audit store."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                -- Serialize the schema check and migrations across app sessions.
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    case_id TEXT NOT NULL CHECK (length(trim(case_id)) > 0),
                    document_id TEXT NOT NULL DEFAULT 'unspecified'
                        CHECK (length(trim(document_id)) > 0),
                    source_document TEXT,
                    source_location TEXT,
                    field TEXT NOT NULL CHECK (length(trim(field)) > 0),
                    expected_value TEXT,
                    observed_value TEXT,
                    expected_currency TEXT CHECK (
                        expected_currency IS NULL OR (
                            length(expected_currency) = 3
                            AND expected_currency = upper(expected_currency)
                            AND expected_currency NOT GLOB '*[^A-Z]*'
                        )
                    ),
                    observed_currency TEXT CHECK (
                        observed_currency IS NULL OR (
                            length(observed_currency) = 3
                            AND observed_currency = upper(observed_currency)
                            AND observed_currency NOT GLOB '*[^A-Z]*'
                        )
                    ),
                    difference TEXT,
                    reviewer_status TEXT,
                    request_id TEXT CHECK (
                        request_id IS NULL OR (
                            length(request_id) = 36
                            AND substr(request_id, 9, 1) = '-'
                            AND substr(request_id, 14, 1) = '-'
                            AND substr(request_id, 19, 1) = '-'
                            AND substr(request_id, 24, 1) = '-'
                            AND length(replace(request_id, '-', '')) = 32
                            AND request_id NOT GLOB '*[^0-9a-f-]*'
                        )
                    ),
                    decision TEXT NOT NULL CHECK (
                        decision IN ('APPROVED', 'NEEDS_INVESTIGATION', 'REJECTED')
                    ),
                    created_at TEXT NOT NULL,
                    note TEXT,
                    actor TEXT NOT NULL CHECK (length(trim(actor)) > 0)
                );

                CREATE TRIGGER IF NOT EXISTS audit_events_prevent_update
                BEFORE UPDATE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit events are append-only');
                END;

                CREATE TRIGGER IF NOT EXISTS audit_events_prevent_delete
                BEFORE DELETE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit events are append-only');
                END;

                CREATE TRIGGER IF NOT EXISTS audit_events_prevent_replace
                BEFORE INSERT ON audit_events
                WHEN NEW.id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM audit_events WHERE id = NEW.id
                )
                BEGIN
                    SELECT RAISE(ABORT, 'audit events are append-only');
                END;
                """
            )
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(audit_events)")
            }
            if "document_id" not in columns:
                connection.execute(
                    "ALTER TABLE audit_events "
                    "ADD COLUMN document_id TEXT NOT NULL DEFAULT 'unspecified'"
                )
            if "source_document" not in columns:
                connection.execute(
                    "ALTER TABLE audit_events ADD COLUMN source_document TEXT"
                )
            for column in (
                "source_location",
                "expected_value",
                "observed_value",
                "expected_currency",
                "observed_currency",
                "difference",
                "reviewer_status",
                "request_id",
                "register_location",
                "chunk_id",
                *_DIGEST_COLUMNS,
            ):
                if column not in columns:
                    definition = {
                        "expected_currency": (
                            "TEXT CHECK (expected_currency IS NULL OR ("
                            "length(expected_currency) = 3 "
                            "AND expected_currency = upper(expected_currency) "
                            "AND expected_currency NOT GLOB '*[^A-Z]*'))"
                        ),
                        "observed_currency": (
                            "TEXT CHECK (observed_currency IS NULL OR ("
                            "length(observed_currency) = 3 "
                            "AND observed_currency = upper(observed_currency) "
                            "AND observed_currency NOT GLOB '*[^A-Z]*'))"
                        ),
                        "request_id": (
                            "TEXT CHECK (request_id IS NULL OR ("
                            "length(request_id) = 36 "
                            "AND substr(request_id, 9, 1) = '-' "
                            "AND substr(request_id, 14, 1) = '-' "
                            "AND substr(request_id, 19, 1) = '-' "
                            "AND substr(request_id, 24, 1) = '-' "
                            "AND length(replace(request_id, '-', '')) = 32 "
                            "AND request_id NOT GLOB '*[^0-9a-f-]*'))"
                        ),
                    }.get(column, "TEXT")
                    if column in _DIGEST_COLUMNS:
                        # Older decisions stay NULL. A fingerprint cannot be
                        # inferred later from the displayed value or file name.
                        definition = (
                            f"TEXT CHECK ({column} IS NULL OR ("
                            f"typeof({column}) = 'text' AND length({column}) = 64 "
                            f"AND {column} NOT GLOB '*[^0-9a-f]*'))"
                        )
                    connection.execute(
                        f"ALTER TABLE audit_events ADD COLUMN {column} {definition}"
                    )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_events_document_field_time
                    ON audit_events (
                        case_id, document_id, field, created_at DESC, id DESC
                    )
                """
            )

            # One request may cover multiple fields. A retry must not append a
            # second outcome for the same field in the same evidence package.
            # An insert trigger also blocks REPLACE without discarding any
            # duplicate rows that might already exist in a legacy database.
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_events_prevent_replay
                BEFORE INSERT ON audit_events
                WHEN NEW.request_id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM audit_events
                    WHERE case_id = NEW.case_id AND document_id = NEW.document_id
                      AND field = NEW.field AND request_id = NEW.request_id
                )
                BEGIN
                    SELECT RAISE(ABORT, 'audit events are append-only: duplicate request');
                END
                """
            )

    def append(self, event: AuditEvent) -> AuditEvent:
        """Append an explicit user-created event and return it with its database id."""

        # Validate a fresh snapshot even if a caller used model_copy(update=...),
        # which bypasses Pydantic's field validation.
        event = AuditEvent.model_validate(dict(event))
        event_time = _as_utc(event.created_at)
        clean_note = event.note or None
        values = event.model_dump(exclude={"id"})
        values.update(
            decision=event.decision.value, created_at=event_time.isoformat(), note=clean_note
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO audit_events (
                    case_id, document_id, source_document, source_location,
                    source_sha256, register_sha256, register_location, evidence_sha256, chunk_id,
                    field, expected_value, observed_value, expected_currency,
                    observed_currency, difference, reviewer_status, request_id,
                    decision, created_at, note, actor
                ) VALUES (
                    :case_id, :document_id, :source_document, :source_location,
                    :source_sha256, :register_sha256, :register_location, :evidence_sha256, :chunk_id,
                    :field, :expected_value, :observed_value, :expected_currency,
                    :observed_currency, :difference, :reviewer_status, :request_id,
                    :decision, :created_at, :note, :actor
                )
                """,
                values,
            )
            event_id = int(cursor.lastrowid)

        return event.model_copy(
            update={"id": event_id, "created_at": event_time, "note": clean_note}
        )

    def record_decision(
        self,
        case_id: str,
        field: str,
        decision: str | Enum,
        *,
        document_id: str = "unspecified",
        source_document: str | None = None,
        source_location: str | None = None,
        source_sha256: str | None = None,
        register_sha256: str | None = None,
        register_location: str | None = None,
        evidence_sha256: str | None = None,
        chunk_id: str | None = None,
        expected_value: str | None = None,
        observed_value: str | None = None,
        expected_currency: str | None = None,
        observed_currency: str | None = None,
        difference: str | None = None,
        reviewer_status: str | None = None,
        request_id: str | None = None,
        note: str | None = None,
        actor: str = "Reviewer",
        created_at: datetime | None = None,
    ) -> AuditEvent:
        """Convenience method used by UI button handlers."""

        return self.append(
            AuditEvent(
                case_id=case_id,
                document_id=document_id,
                source_document=source_document,
                source_location=source_location,
                source_sha256=source_sha256,
                register_sha256=register_sha256,
                register_location=register_location,
                evidence_sha256=evidence_sha256,
                chunk_id=chunk_id,
                field=field,
                expected_value=expected_value,
                observed_value=observed_value,
                expected_currency=expected_currency,
                observed_currency=observed_currency,
                difference=difference,
                reviewer_status=reviewer_status,
                request_id=request_id,
                decision=ReviewDecision(_normalize_decision(decision)),
                note=note,
                actor=actor,
                created_at=created_at or datetime.now(timezone.utc),
            )
        )

    def list_events(
        self,
        limit: int = 200,
        *,
        case_id: str | None = None,
        document_id: str | None = None,
    ) -> list[AuditEvent]:
        """List audit history newest-first, optionally scoped to a document."""

        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        query = "SELECT * FROM audit_events"
        clauses: list[str] = []
        values: list[str | int] = []
        if case_id is not None:
            clauses.append("case_id = ?")
            values.append(_required_text(case_id, "case_id"))
        if document_id is not None:
            clauses.append("document_id = ?")
            values.append(_required_text(document_id, "document_id"))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        values.append(limit)

        with self._connect() as connection:
            rows = connection.execute(query, tuple(values)).fetchall()
        return [_row_to_entry(row) for row in rows]

    def latest_decision(
        self,
        case_id: str,
        field: str,
        *,
        document_id: str | None = None,
    ) -> AuditEvent | None:
        """Return the newest decision for a case/field pair, if one exists."""

        clauses = ["case_id = ?", "field = ?"]
        values = [
            _required_text(case_id, "case_id"),
            _required_text(field, "field"),
        ]
        if document_id is not None:
            clauses.append("document_id = ?")
            values.append(_required_text(document_id, "document_id"))
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM audit_events WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC, id DESC LIMIT 1",
                tuple(values),
            ).fetchone()
        return _row_to_entry(row) if row is not None else None


def record_decision(
    case_id: str,
    field: str,
    decision: str | Enum,
    *,
    document_id: str = "unspecified",
    source_document: str | None = None,
    source_location: str | None = None,
    source_sha256: str | None = None,
    register_sha256: str | None = None,
    register_location: str | None = None,
    evidence_sha256: str | None = None,
    chunk_id: str | None = None,
    expected_value: str | None = None,
    observed_value: str | None = None,
    expected_currency: str | None = None,
    observed_currency: str | None = None,
    difference: str | None = None,
    reviewer_status: str | None = None,
    request_id: str | None = None,
    note: str | None = None,
    actor: str = "Reviewer",
    created_at: datetime | None = None,
    db_path: str | Path = DEFAULT_DB_PATH,
) -> AuditEvent:
    """Convenience wrapper for recording a decision with the default store."""

    return AuditStore(db_path).record_decision(
        case_id,
        field,
        decision,
        document_id=document_id,
        source_document=source_document,
        source_location=source_location,
        source_sha256=source_sha256,
        register_sha256=register_sha256,
        register_location=register_location,
        evidence_sha256=evidence_sha256,
        chunk_id=chunk_id,
        expected_value=expected_value,
        observed_value=observed_value,
        expected_currency=expected_currency,
        observed_currency=observed_currency,
        difference=difference,
        reviewer_status=reviewer_status,
        request_id=request_id,
        note=note,
        actor=actor,
        created_at=created_at,
    )


def list_audit_events(
    *,
    case_id: str | None = None,
    document_id: str | None = None,
    limit: int = 200,
    db_path: str | Path = DEFAULT_DB_PATH,
) -> list[AuditEvent]:
    """Convenience wrapper returning audit events newest-first."""

    return AuditStore(db_path).list_events(
        limit=limit,
        case_id=case_id,
        document_id=document_id,
    )


def get_latest_decision(
    case_id: str,
    field: str,
    *,
    document_id: str | None = None,
    db_path: str | Path = DEFAULT_DB_PATH,
) -> AuditEvent | None:
    """Convenience wrapper returning the latest decision for a case/field."""

    return AuditStore(db_path).latest_decision(
        case_id,
        field,
        document_id=document_id,
    )


def _normalize_decision(decision: str | Enum) -> str:
    raw_value = decision.value if isinstance(decision, Enum) else decision
    normalized = str(raw_value).strip().upper().replace("-", "_").replace(" ", "_")
    if normalized not in VALID_DECISIONS:
        choices = ", ".join(sorted(VALID_DECISIONS))
        raise ValueError(f"decision must be one of: {choices}")
    return normalized


def _required_text(value: str, name: str) -> str:
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    return normalized


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _row_to_entry(row: sqlite3.Row) -> AuditEvent:
    # Read only the canonical event fields. Very early databases stored
    # timestamps without an offset, which represented UTC.
    values = {name: row[name] for name in AuditEvent.model_fields}
    values["created_at"] = _as_utc(datetime.fromisoformat(row["created_at"]))
    return AuditEvent.model_validate(values)
