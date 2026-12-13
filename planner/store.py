"""SQLite WAL persistence store for runs, briefings, messages, facts, drafts, approvals, submissions, and traces (T2)."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from planner.models import (
    Approval,
    Fact,
    Message,
    PlanDraft,
    SecurityFlag,
    SnapshotDiff,
    Submission,
    Trace,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    master_json TEXT NOT NULL,
    calendar_json TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    briefing_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_briefings_run_day ON briefings(run_id, day, id DESC);

CREATE TABLE IF NOT EXISTS messages (
    run_id TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    sender TEXT NOT NULL,
    channel TEXT NOT NULL,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (run_id, msg_id)
);

CREATE TABLE IF NOT EXISTS snapshot_diffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS facts (
    fact_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    source_msg_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    type TEXT NOT NULL,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL,
    confidence REAL NOT NULL,
    uncertainty TEXT,
    extractor_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    corrected_by TEXT,
    reconciled_with TEXT,
    superseded_by TEXT,
    payload_json TEXT NOT NULL,
    full_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_run ON facts(run_id, day);

CREATE TABLE IF NOT EXISTS security_flags (
    flag_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    reason TEXT NOT NULL,
    matched_pattern TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (
    draft_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    version INTEGER NOT NULL,
    input_revision TEXT NOT NULL,
    status TEXT NOT NULL,
    ai_status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    full_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drafts_run_day ON drafts(run_id, day, version DESC);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    actor TEXT NOT NULL,
    at TEXT NOT NULL,
    UNIQUE(draft_id, item_id)
);

CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    draft_id TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    status TEXT NOT NULL,
    response_json TEXT,
    UNIQUE(run_id, day)
);

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    kind TEXT NOT NULL,
    prompt_version TEXT,
    model TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    validation TEXT NOT NULL,
    retries INTEGER NOT NULL,
    fallback_used INTEGER NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS extraction_cache (
    text_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (text_hash, prompt_version, model)
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    """Thread-safe SQLite WAL store for planner state and audit records."""

    def __init__(self, db_path: str = "planner.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._is_memory = db_path == ":memory:"
        if not self._is_memory:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if not self._is_memory:
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # --- Runs ---
    def create_run(self, master: dict[str, Any], run_id: str | None = None) -> str:
        rid = run_id or f"run-{uuid.uuid4().hex[:10]}"
        with self.tx() as conn:
            conn.execute("UPDATE runs SET active = 0 WHERE active = 1")
            conn.execute(
                "INSERT INTO runs (run_id, created_at, master_json, calendar_json, active) VALUES (?, ?, ?, ?, 1)",
                (
                    rid,
                    _now_iso(),
                    json.dumps(master),
                    json.dumps(master.get("calendar", {})),
                ),
            )
        return rid

    def get_active_run(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE active = 1 ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            return {
                "run_id": row["run_id"],
                "created_at": row["created_at"],
                "master": json.loads(row["master_json"]),
                "calendar": json.loads(row["calendar_json"]),
            }

    # --- Briefings ---
    def save_briefing(self, run_id: str, day: int, briefing_hash: str, payload: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO briefings (run_id, day, briefing_hash, payload_json, fetched_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, day, briefing_hash, json.dumps(payload), _now_iso()),
            )

    def get_latest_briefing(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, briefing_hash, fetched_at FROM briefings WHERE run_id = ? ORDER BY id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "briefing": json.loads(row["payload_json"]),
                "briefing_hash": row["briefing_hash"],
                "fetched_at": row["fetched_at"],
            }

    # --- Messages ---
    def save_messages(self, messages: list[Message]) -> list[Message]:
        """Insert messages keyed by (run_id, msg_id). Returns only newly inserted messages."""
        inserted: list[Message] = []
        with self.tx() as conn:
            for m in messages:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO messages
                    (run_id, msg_id, day, sender, channel, text, text_hash, received_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m.run_id,
                        m.msg_id,
                        m.day,
                        m.sender,
                        m.channel,
                        m.text,
                        m.text_hash,
                        m.received_at.isoformat(),
                    ),
                )
                if cur.rowcount > 0:
                    inserted.append(m)
        return inserted

    def list_messages(self, run_id: str) -> list[Message]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE run_id = ? ORDER BY day ASC, msg_id ASC",
                (run_id,),
            ).fetchall()
            return [
                Message(
                    run_id=r["run_id"],
                    msg_id=r["msg_id"],
                    day=r["day"],
                    sender=r["sender"],
                    channel=r["channel"],
                    text=r["text"],
                    text_hash=r["text_hash"],
                    received_at=datetime.fromisoformat(r["received_at"]),
                )
                for r in rows
            ]

    # --- Snapshot diffs ---
    def save_snapshot_diff(self, diff: SnapshotDiff) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO snapshot_diffs (run_id, day, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (diff.run_id, diff.day, diff.model_dump_json(), _now_iso()),
            )

    def list_snapshot_diffs(self, run_id: str, day: int | None = None) -> list[SnapshotDiff]:
        with self._lock:
            if day is None:
                rows = self._conn.execute(
                    "SELECT payload_json FROM snapshot_diffs WHERE run_id = ? ORDER BY id DESC LIMIT 50",
                    (run_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM snapshot_diffs WHERE run_id = ? AND day = ? ORDER BY id DESC",
                    (run_id, day),
                ).fetchall()
            return [SnapshotDiff.model_validate_json(r["payload_json"]) for r in rows]

    # --- Facts & Security flags ---
    def save_fact(self, fact: Fact) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO facts (
                    fact_id, run_id, source_msg_id, day, type, evidence, status,
                    confidence, uncertainty, extractor_version, prompt_version, schema_version,
                    corrected_by, reconciled_with, superseded_by, payload_json, full_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fact.fact_id,
                    fact.run_id,
                    fact.source_msg_id,
                    fact.day,
                    fact.type,
                    fact.evidence,
                    fact.status,
                    fact.confidence,
                    fact.uncertainty,
                    fact.extractor_version,
                    fact.prompt_version,
                    fact.schema_version,
                    fact.corrected_by,
                    fact.reconciled_with,
                    fact.superseded_by,
                    fact.payload.model_dump_json(),
                    fact.model_dump_json(),
                ),
            )

    def list_facts(self, run_id: str, status: str | None = None) -> list[Fact]:
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT full_json FROM facts WHERE run_id = ? ORDER BY day ASC, fact_id ASC",
                    (run_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT full_json FROM facts WHERE run_id = ? AND status = ? ORDER BY day ASC, fact_id ASC",
                    (run_id, status),
                ).fetchall()
            return [Fact.model_validate_json(r["full_json"]) for r in rows]

    def get_fact(self, fact_id: str) -> Fact | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT full_json FROM facts WHERE fact_id = ?", (fact_id,)
            ).fetchone()
            return Fact.model_validate_json(row["full_json"]) if row else None

    def save_security_flag(self, flag: SecurityFlag) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO security_flags
                (flag_id, run_id, msg_id, day, reason, matched_pattern, excerpt, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    flag.flag_id,
                    flag.run_id,
                    flag.msg_id,
                    flag.day,
                    flag.reason,
                    flag.matched_pattern,
                    flag.excerpt,
                    flag.created_at.isoformat(),
                ),
            )

    def list_security_flags(self, run_id: str) -> list[SecurityFlag]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM security_flags WHERE run_id = ? ORDER BY day DESC, created_at DESC",
                (run_id,),
            ).fetchall()
            return [
                SecurityFlag(
                    flag_id=r["flag_id"],
                    run_id=r["run_id"],
                    msg_id=r["msg_id"],
                    day=r["day"],
                    reason=r["reason"],
                    matched_pattern=r["matched_pattern"],
                    excerpt=r["excerpt"],
                    created_at=datetime.fromisoformat(r["created_at"]),
                )
                for r in rows
            ]

    # --- Drafts & Approvals ---
    def next_draft_version(self, run_id: str, day: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM drafts WHERE run_id = ? AND day = ?",
                (run_id, day),
            ).fetchone()
            return int(row["v"]) + 1

    def save_draft(self, draft: PlanDraft) -> None:
        """Persist new draft and supersede previous unsubmitted drafts for the same run/day."""
        with self.tx() as conn:
            rows = conn.execute(
                "SELECT draft_id, full_json FROM drafts WHERE run_id = ? AND day = ? AND status IN ('draft', 'approved')",
                (draft.run_id, draft.day),
            ).fetchall()
            for r in rows:
                if r["draft_id"] != draft.draft_id:
                    old = PlanDraft.model_validate_json(r["full_json"])
                    old.status = "superseded"
                    conn.execute(
                        "UPDATE drafts SET status = 'superseded', full_json = ? WHERE draft_id = ?",
                        (old.model_dump_json(), old.draft_id),
                    )
            conn.execute(
                """
                INSERT OR REPLACE INTO drafts
                (draft_id, run_id, day, version, input_revision, status, ai_status, created_at, full_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.draft_id,
                    draft.run_id,
                    draft.day,
                    draft.version,
                    draft.input_revision,
                    draft.status,
                    draft.ai_status,
                    draft.created_at.isoformat(),
                    draft.model_dump_json(),
                ),
            )

    def get_latest_draft(self, run_id: str, day: int | None = None) -> PlanDraft | None:
        with self._lock:
            if day is None:
                row = self._conn.execute(
                    "SELECT full_json FROM drafts WHERE run_id = ? ORDER BY day DESC, version DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT full_json FROM drafts WHERE run_id = ? AND day = ? ORDER BY version DESC LIMIT 1",
                    (run_id, day),
                ).fetchone()
            return PlanDraft.model_validate_json(row["full_json"]) if row else None

    def get_draft(self, draft_id: str) -> PlanDraft | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT full_json FROM drafts WHERE draft_id = ?", (draft_id,)
            ).fetchone()
            return PlanDraft.model_validate_json(row["full_json"]) if row else None

    def list_drafts(self, run_id: str, day: int | None = None, limit: int = 20) -> list[PlanDraft]:
        with self._lock:
            if day is None:
                rows = self._conn.execute(
                    "SELECT full_json FROM drafts WHERE run_id = ? ORDER BY day DESC, version DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT full_json FROM drafts WHERE run_id = ? AND day = ? ORDER BY version DESC LIMIT ?",
                    (run_id, day, limit),
                ).fetchall()
            return [PlanDraft.model_validate_json(r["full_json"]) for r in rows]

    def save_approval(self, approval: Approval) -> PlanDraft | None:
        """Record an approval decision and update the draft status if all items are approved."""
        with self.tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO approvals (draft_id, item_id, decision, actor, at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    approval.draft_id,
                    approval.item_id,
                    approval.decision,
                    approval.actor,
                    approval.at.isoformat(),
                ),
            )
            row = conn.execute(
                "SELECT full_json FROM drafts WHERE draft_id = ?", (approval.draft_id,)
            ).fetchone()
            if not row:
                return None
            draft = PlanDraft.model_validate_json(row["full_json"])
            if draft.status in ("superseded", "submitted"):
                return draft
            decisions = {
                r["item_id"]: r["decision"]
                for r in conn.execute(
                    "SELECT item_id, decision FROM approvals WHERE draft_id = ?",
                    (approval.draft_id,),
                ).fetchall()
            }
            needed_ids = {item.item_id for item in draft.approvals_needed}
            if needed_ids and all(decisions.get(iid) == "approve" for iid in needed_ids):
                draft.status = "approved"
            elif any(decisions.get(iid) == "reject" for iid in needed_ids):
                draft.status = "draft"
            conn.execute(
                "UPDATE drafts SET status = ?, full_json = ? WHERE draft_id = ?",
                (draft.status, draft.model_dump_json(), draft.draft_id),
            )
            return draft

    def list_approvals(self, draft_id: str) -> list[Approval]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE draft_id = ? ORDER BY id ASC",
                (draft_id,),
            ).fetchall()
            return [
                Approval(
                    draft_id=r["draft_id"],
                    item_id=r["item_id"],
                    decision=r["decision"],
                    actor=r["actor"],
                    at=datetime.fromisoformat(r["at"]),
                )
                for r in rows
            ]

    # --- Submissions (atomic day-level lock) ---
    def acquire_submission_lock(self, sub: Submission) -> bool:
        """Insert a submission row atomically. Returns False if (run_id, day) already exists."""
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO submissions
                (run_id, day, draft_id, payload_sha256, sent_at, status, response_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sub.run_id,
                    sub.day,
                    sub.draft_id,
                    sub.payload_sha256,
                    sub.sent_at.isoformat(),
                    sub.status,
                    json.dumps(sub.response) if sub.response is not None else None,
                ),
            )
            return cur.rowcount == 1

    def update_submission(
        self, run_id: str, day: int, status: str, response: dict[str, Any] | None
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE submissions SET status = ?, response_json = ? WHERE run_id = ? AND day = ?",
                (
                    status,
                    json.dumps(response) if response is not None else None,
                    run_id,
                    day,
                ),
            )
            if status in ("accepted", "executed"):
                row = conn.execute(
                    "SELECT draft_id FROM submissions WHERE run_id = ? AND day = ?",
                    (run_id, day),
                ).fetchone()
                if row:
                    d_row = conn.execute(
                        "SELECT full_json FROM drafts WHERE draft_id = ?",
                        (row["draft_id"],),
                    ).fetchone()
                    if d_row:
                        d = PlanDraft.model_validate_json(d_row["full_json"])
                        d.status = "submitted"
                        conn.execute(
                            "UPDATE drafts SET status = 'submitted', full_json = ? WHERE draft_id = ?",
                            (d.model_dump_json(), d.draft_id),
                        )

    def release_failed_submission_lock(self, run_id: str, day: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "DELETE FROM submissions WHERE run_id = ? AND day = ? AND status = 'failed'",
                (run_id, day),
            )

    def get_submission(self, run_id: str, day: int) -> Submission | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM submissions WHERE run_id = ? AND day = ?", (run_id, day)
            ).fetchone()
            if not row:
                return None
            return Submission(
                run_id=row["run_id"],
                day=row["day"],
                draft_id=row["draft_id"],
                payload_sha256=row["payload_sha256"],
                sent_at=datetime.fromisoformat(row["sent_at"]),
                status=row["status"],
                response=json.loads(row["response_json"]) if row["response_json"] else None,
            )

    def list_submissions(self, run_id: str) -> list[Submission]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM submissions WHERE run_id = ? ORDER BY day DESC", (run_id,)
            ).fetchall()
            return [
                Submission(
                    run_id=r["run_id"],
                    day=r["day"],
                    draft_id=r["draft_id"],
                    payload_sha256=r["payload_sha256"],
                    sent_at=datetime.fromisoformat(r["sent_at"]),
                    status=r["status"],
                    response=json.loads(r["response_json"]) if r["response_json"] else None,
                )
                for r in rows
            ]

    # --- Traces & Extraction Cache ---
    def save_trace(self, trace: Trace) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO traces (
                    trace_id, run_id, day, kind, prompt_version, model,
                    input_tokens, output_tokens, cached_tokens, duration_ms,
                    validation, retries, fallback_used, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace.trace_id,
                    trace.run_id,
                    trace.day,
                    trace.kind,
                    trace.prompt_version,
                    trace.model,
                    trace.input_tokens,
                    trace.output_tokens,
                    trace.cached_tokens,
                    trace.duration_ms,
                    trace.validation,
                    trace.retries,
                    1 if trace.fallback_used else 0,
                    trace.error,
                    trace.created_at.isoformat(),
                ),
            )

    def list_traces(self, run_id: str | None = None, limit: int = 200) -> list[Trace]:
        with self._lock:
            if run_id:
                rows = self._conn.execute(
                    "SELECT * FROM traces WHERE run_id = ? ORDER BY created_at DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM traces ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [
                Trace(
                    trace_id=r["trace_id"],
                    run_id=r["run_id"],
                    day=r["day"],
                    kind=r["kind"],
                    prompt_version=r["prompt_version"],
                    model=r["model"],
                    input_tokens=r["input_tokens"],
                    output_tokens=r["output_tokens"],
                    cached_tokens=r["cached_tokens"],
                    duration_ms=r["duration_ms"],
                    validation=r["validation"],
                    retries=r["retries"],
                    fallback_used=bool(r["fallback_used"]),
                    error=r["error"],
                    created_at=datetime.fromisoformat(r["created_at"]),
                )
                for r in rows
            ]

    def get_cached_extraction(self, text_hash: str, prompt_version: str, model: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT envelope_json FROM extraction_cache WHERE text_hash = ? AND prompt_version = ? AND model = ?",
                (text_hash, prompt_version, model),
            ).fetchone()
            return str(row["envelope_json"]) if row else None

    def save_cached_extraction(
        self, text_hash: str, prompt_version: str, model: str, envelope_json: str
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO extraction_cache
                (text_hash, prompt_version, model, envelope_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (text_hash, prompt_version, model, envelope_json, _now_iso()),
            )
