"""Payment clearing batch incident diagnosis and recovery (Harbor task #16949).

Public API
----------
Constants: STUCK_TIMEOUT_SEC, MAX_ATTEMPTS, BACKOFF_CAP_SEC, PAYMENT_STATUSES,
ACTIVE_SETTLEMENT_STATUSES, SETTLEMENT_STATUSES
Data: Issue, RecoveryReport, Payment
Exceptions: UnknownBatch, CheckpointRegression, InvalidArgument
Functions: init_db, insert_payment, insert_settlement, diagnose, recover,
get_checkpoint, advance_checkpoint, resume, reconcile
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

STUCK_TIMEOUT_SEC = 600.0
MAX_ATTEMPTS = 3
BACKOFF_CAP_SEC = 60.0
PAYMENT_STATUSES = (
    "INITIATED",
    "AUTHORIZED",
    "SUBMITTED",
    "CAPTURED",
    "SETTLED",
    "FAILED",
    "DISPUTED",
)
ACTIVE_SETTLEMENT_STATUSES = ("PENDING", "SETTLED")
SETTLEMENT_STATUSES = ("PENDING", "SETTLED", "VOID", "REJECTED")


class UnknownBatch(KeyError):
    """Raised when a batch has no payments at all."""


class CheckpointRegression(ValueError):
    """Raised when a cursor would move backwards."""


class InvalidArgument(ValueError):
    """Raised for caller mistakes such as a non-positive limit or unknown status."""


@dataclass(frozen=True)
class Issue:
    code: str
    payment_id: str
    detail: str


@dataclass(frozen=True)
class RecoveryReport:
    batch_id: str
    diagnosed: tuple[Issue, ...]
    requeued: tuple[str, ...]
    dead_lettered: tuple[str, ...]
    settlements_created: tuple[str, ...]
    duplicates_voided: tuple[str, ...]
    orphans_rejected: tuple[str, ...]
    disputed: tuple[str, ...]


@dataclass(frozen=True)
class Payment:
    payment_id: str
    batch_id: str
    merchant_id: str
    amount_cents: int
    status: str
    attempts: int
    next_attempt_at: float
    updated_at: float


_SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    payment_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    merchant_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
    settlement_id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_settlements_payment ON settlements(payment_id);
CREATE TABLE IF NOT EXISTS checkpoints (
    batch_id TEXT PRIMARY KEY,
    cursor TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recovery_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    action TEXT NOT NULL,
    code TEXT NOT NULL,
    detail TEXT NOT NULL,
    at REAL NOT NULL
);
"""


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_non_negative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


def _log(conn: sqlite3.Connection, batch_id: str, payment_id: str, action: str, code: str,
         detail: str, at: float) -> None:
    conn.execute(
        "INSERT INTO recovery_log (batch_id, payment_id, action, code, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
        (batch_id, payment_id, action, code, detail, at),
    )


def insert_payment(conn: sqlite3.Connection, payment_id: str, batch_id: str, merchant_id: str,
                   amount_cents: int, status: str, now: float, attempts: int = 0) -> None:
    if not payment_id or not batch_id or not merchant_id:
        raise InvalidArgument("payment_id, batch_id and merchant_id are required")
    if status not in PAYMENT_STATUSES:
        raise InvalidArgument(f"unknown payment status: {status}")
    if not _is_positive_int(amount_cents):
        raise InvalidArgument("amount_cents must be a positive integer")
    if not _is_non_negative_int(attempts):
        raise InvalidArgument("attempts must be a non-negative integer")
    conn.execute(
        "INSERT INTO payments (payment_id, batch_id, merchant_id, amount_cents, status, attempts, "
        "next_attempt_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
        (payment_id, batch_id, merchant_id, amount_cents, status, attempts, now),
    )


def insert_settlement(conn: sqlite3.Connection, settlement_id: str, payment_id: str, batch_id: str,
                      amount_cents: int, status: str, now: float) -> None:
    if not settlement_id or not payment_id or not batch_id:
        raise InvalidArgument("settlement_id, payment_id and batch_id are required")
    if status not in SETTLEMENT_STATUSES:
        raise InvalidArgument(f"unknown settlement status: {status}")
    if not _is_positive_int(amount_cents):
        raise InvalidArgument("amount_cents must be a positive integer")
    conn.execute(
        "INSERT INTO settlements (settlement_id, payment_id, batch_id, amount_cents, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (settlement_id, payment_id, batch_id, amount_cents, status, now),
    )


def _batch_exists(conn: sqlite3.Connection, batch_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM payments WHERE batch_id = ? LIMIT 1", (batch_id,)).fetchone()
    return row is not None


def _active_settlements(conn: sqlite3.Connection, batch_id: str,
                        payment_id: str) -> list[tuple[str, int, float]]:
    rows = conn.execute(
        "SELECT settlement_id, amount_cents, created_at FROM settlements "
        "WHERE batch_id = ? AND payment_id = ? AND status IN ('PENDING', 'SETTLED') "
        "ORDER BY created_at, settlement_id",
        (batch_id, payment_id),
    ).fetchall()
    return [(str(r[0]), int(r[1]), float(r[2])) for r in rows]


def diagnose(conn: sqlite3.Connection, batch_id: str, now: float,
             stuck_timeout_sec: float = STUCK_TIMEOUT_SEC) -> list[Issue]:
    if isinstance(stuck_timeout_sec, bool) or not isinstance(stuck_timeout_sec, (int, float)) \
            or stuck_timeout_sec <= 0:
        raise InvalidArgument("stuck_timeout_sec must be > 0")
    if not _batch_exists(conn, batch_id):
        raise UnknownBatch(batch_id)
    issues: list[Issue] = []
    pays = conn.execute(
        "SELECT payment_id, amount_cents, status, updated_at FROM payments WHERE batch_id = ? "
        "ORDER BY payment_id",
        (batch_id,),
    ).fetchall()
    for pid_raw, amount_raw, status_raw, updated_raw in pays:
        pid = str(pid_raw)
        amount = int(amount_raw)
        status = str(status_raw)
        age = float(now) - float(updated_raw)
        if status == "SUBMITTED" and age >= float(stuck_timeout_sec):
            issues.append(Issue("STUCK_SUBMITTED", pid, f"submitted {age:.0f}s ago"))
        active = _active_settlements(conn, batch_id, pid)
        if status == "CAPTURED" and not active:
            issues.append(Issue("MISSING_SETTLEMENT", pid, "captured payment has no active settlement"))
        if len(active) > 1:
            issues.append(Issue("DUPLICATE_SETTLEMENT", pid, f"{len(active)} active settlements"))
        if status != "DISPUTED" and any(s_amount != amount for _, s_amount, _ in active):
            issues.append(Issue("AMOUNT_MISMATCH", pid, "settlement amount differs from payment amount"))
    orphans = conn.execute(
        "SELECT s.settlement_id, s.payment_id FROM settlements s "
        "LEFT JOIN payments p ON p.payment_id = s.payment_id "
        "WHERE s.batch_id = ? AND s.status IN ('PENDING', 'SETTLED') AND p.payment_id IS NULL "
        "ORDER BY s.settlement_id",
        (batch_id,),
    ).fetchall()
    for sid_raw, pid_raw in orphans:
        issues.append(Issue("ORPHAN_SETTLEMENT", str(pid_raw), f"settlement {sid_raw} has no payment"))
    issues.sort(key=lambda item: (item.payment_id, item.code, item.detail))
    return issues


def recover(conn: sqlite3.Connection, batch_id: str, now: float,
            max_attempts: int = MAX_ATTEMPTS) -> RecoveryReport:
    if not _is_positive_int(max_attempts):
        raise InvalidArgument("max_attempts must be an integer >= 1")
    requeued: list[str] = []
    dead_lettered: list[str] = []
    created: list[str] = []
    voided: list[str] = []
    rejected: list[str] = []
    disputed: list[str] = []
    try:
        issues = diagnose(conn, batch_id, now)
        by_payment: dict[str, set[str]] = {}
        for issue in issues:
            by_payment.setdefault(issue.payment_id, set()).add(issue.code)
        for pid in sorted(by_payment):
            codes = by_payment[pid]
            # 1) DUPLICATE_SETTLEMENT: keep the earliest by (created_at, settlement_id), void the rest.
            if "DUPLICATE_SETTLEMENT" in codes:
                active = _active_settlements(conn, batch_id, pid)
                for sid, _, _ in active[1:]:
                    conn.execute("UPDATE settlements SET status = 'VOID' WHERE settlement_id = ?", (sid,))
                    voided.append(sid)
                    _log(conn, batch_id, pid, "VOID_DUPLICATE", "DUPLICATE_SETTLEMENT", f"voided {sid}", now)
            # 2) ORPHAN_SETTLEMENT: reject every active settlement of this missing payment in the batch.
            if "ORPHAN_SETTLEMENT" in codes:
                orphans = conn.execute(
                    "SELECT s.settlement_id FROM settlements s "
                    "LEFT JOIN payments p ON p.payment_id = s.payment_id "
                    "WHERE s.batch_id = ? AND s.payment_id = ? AND s.status IN ('PENDING', 'SETTLED') "
                    "AND p.payment_id IS NULL ORDER BY s.settlement_id",
                    (batch_id, pid),
                ).fetchall()
                for (sid_raw,) in orphans:
                    sid = str(sid_raw)
                    conn.execute("UPDATE settlements SET status = 'REJECTED' WHERE settlement_id = ?", (sid,))
                    rejected.append(sid)
                    _log(conn, batch_id, pid, "REJECT_ORPHAN", "ORPHAN_SETTLEMENT", f"rejected {sid}", now)
                continue
            row = conn.execute(
                "SELECT status, amount_cents, attempts FROM payments WHERE payment_id = ? AND batch_id = ?",
                (pid, batch_id),
            ).fetchone()
            if row is None:
                continue
            status = str(row[0])
            amount_cents = int(row[1])
            attempts = int(row[2])
            # 3) AMOUNT_MISMATCH: judged on the active settlements left after step 1.
            remaining = _active_settlements(conn, batch_id, pid)
            if status != "DISPUTED" and any(s_amount != amount_cents for _, s_amount, _ in remaining):
                conn.execute("UPDATE payments SET status = 'DISPUTED', updated_at = ? WHERE payment_id = ?",
                             (now, pid))
                disputed.append(pid)
                _log(conn, batch_id, pid, "DISPUTE", "AMOUNT_MISMATCH", "payment held for manual review", now)
                continue
            # 4) STUCK_SUBMITTED: bounded exponential backoff or dead letter.
            if "STUCK_SUBMITTED" in codes and status == "SUBMITTED":
                new_attempts = attempts + 1
                if new_attempts >= max_attempts:
                    conn.execute(
                        "UPDATE payments SET status = 'FAILED', attempts = ?, updated_at = ? WHERE payment_id = ?",
                        (new_attempts, now, pid),
                    )
                    dead_lettered.append(pid)
                    _log(conn, batch_id, pid, "DEAD_LETTER", "STUCK_SUBMITTED",
                         f"attempts={new_attempts}", now)
                else:
                    delay = min(2.0 ** new_attempts, BACKOFF_CAP_SEC)
                    conn.execute(
                        "UPDATE payments SET status = 'AUTHORIZED', attempts = ?, next_attempt_at = ?, "
                        "updated_at = ? WHERE payment_id = ?",
                        (new_attempts, now + delay, now, pid),
                    )
                    requeued.append(pid)
                    _log(conn, batch_id, pid, "REQUEUE", "STUCK_SUBMITTED",
                         f"attempts={new_attempts} delay={delay:.0f}s", now)
            # 5) MISSING_SETTLEMENT: deterministic primary key, created once.
            if "MISSING_SETTLEMENT" in codes:
                sid = f"stl-{pid}-{batch_id}"
                exists = conn.execute("SELECT 1 FROM settlements WHERE settlement_id = ?", (sid,)).fetchone()
                if exists is None:
                    conn.execute(
                        "INSERT INTO settlements (settlement_id, payment_id, batch_id, amount_cents, status, "
                        "created_at) VALUES (?, ?, ?, ?, 'PENDING', ?)",
                        (sid, pid, batch_id, amount_cents, now),
                    )
                    created.append(sid)
                    _log(conn, batch_id, pid, "CREATE_SETTLEMENT", "MISSING_SETTLEMENT", sid, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return RecoveryReport(
        batch_id=batch_id,
        diagnosed=tuple(issues),
        requeued=tuple(requeued),
        dead_lettered=tuple(dead_lettered),
        settlements_created=tuple(created),
        duplicates_voided=tuple(voided),
        orphans_rejected=tuple(rejected),
        disputed=tuple(disputed),
    )


def get_checkpoint(conn: sqlite3.Connection, batch_id: str) -> str | None:
    row = conn.execute("SELECT cursor FROM checkpoints WHERE batch_id = ?", (batch_id,)).fetchone()
    return None if row is None else str(row[0])


def advance_checkpoint(conn: sqlite3.Connection, batch_id: str, cursor: str, now: float) -> str:
    if not batch_id or not cursor:
        raise InvalidArgument("batch_id and cursor must be non-empty")
    current = get_checkpoint(conn, batch_id)
    if current is not None and cursor < current:
        raise CheckpointRegression(f"cursor {cursor!r} < stored {current!r}")
    if current is not None and cursor == current:
        return current
    try:
        conn.execute(
            "INSERT INTO checkpoints (batch_id, cursor, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(batch_id) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
            (batch_id, cursor, now),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cursor


def resume(conn: sqlite3.Connection, batch_id: str, now: float, limit: int = 100) -> list[Payment]:
    if not _is_positive_int(limit):
        raise InvalidArgument("limit must be a positive integer")
    if not _batch_exists(conn, batch_id):
        raise UnknownBatch(batch_id)
    cursor = get_checkpoint(conn, batch_id) or ""
    rows = conn.execute(
        "SELECT payment_id, batch_id, merchant_id, amount_cents, status, attempts, next_attempt_at, updated_at "
        "FROM payments WHERE batch_id = ? AND payment_id > ? ORDER BY payment_id LIMIT ?",
        (batch_id, cursor, limit),
    ).fetchall()
    out = [
        Payment(
            payment_id=str(r[0]),
            batch_id=str(r[1]),
            merchant_id=str(r[2]),
            amount_cents=int(r[3]),
            status=str(r[4]),
            attempts=int(r[5]),
            next_attempt_at=float(r[6]),
            updated_at=float(r[7]),
        )
        for r in rows
    ]
    if out:
        advance_checkpoint(conn, batch_id, out[-1].payment_id, now)
    return out


def reconcile(conn: sqlite3.Connection, batch_id: str) -> dict[str, object]:
    if not _batch_exists(conn, batch_id):
        raise UnknownBatch(batch_id)
    payments_total = int(conn.execute(
        "SELECT COUNT(*) FROM payments WHERE batch_id = ?", (batch_id,)).fetchone()[0])
    payments_settled = int(conn.execute(
        "SELECT COUNT(*) FROM payments WHERE batch_id = ? AND status = 'SETTLED'", (batch_id,)).fetchone()[0])
    captured_cents = int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM payments WHERE batch_id = ? "
        "AND status IN ('CAPTURED', 'SETTLED')", (batch_id,)).fetchone()[0])
    active_settlement_cents = int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM settlements WHERE batch_id = ? "
        "AND status IN ('PENDING', 'SETTLED')", (batch_id,)).fetchone()[0])
    dead_letters = int(conn.execute(
        "SELECT COUNT(*) FROM payments WHERE batch_id = ? AND status = 'FAILED'", (batch_id,)).fetchone()[0])
    disputed = int(conn.execute(
        "SELECT COUNT(*) FROM payments WHERE batch_id = ? AND status = 'DISPUTED'", (batch_id,)).fetchone()[0])
    actions = int(conn.execute(
        "SELECT COUNT(*) FROM recovery_log WHERE batch_id = ?", (batch_id,)).fetchone()[0])
    return {
        "payments_total": payments_total,
        "payments_settled": payments_settled,
        "captured_cents": captured_cents,
        "active_settlement_cents": active_settlement_cents,
        "balanced": captured_cents == active_settlement_cents,
        "dead_letters": dead_letters,
        "disputed": disputed,
        "recovery_actions": actions,
    }
