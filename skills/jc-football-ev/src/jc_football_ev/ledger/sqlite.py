"""SQLite/WAL execution ledger with transactional state transitions.

Every write takes an OS advisory writer lock and ``BEGIN IMMEDIATE``. SQLite is
still the source of serialization; the lock gives cooperating CLI processes a
clear single-writer boundary and avoids accidental write interleaving.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from jc_football_ev.domain import ExecutionState, Quote, TradeIntent


SCHEMA_VERSION = 1
LIVE_LEDGER_NAME = "execution_ledger.sqlite3"


class LedgerError(RuntimeError):
    pass


class IdempotencyConflict(LedgerError):
    pass


class StateTransitionError(LedgerError):
    pass


class UnknownExecutionError(LedgerError):
    pass


@dataclass(frozen=True, slots=True)
class IntentReceipt:
    intent_id: str
    idempotency_key: str
    state: str
    created: bool


_ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    ExecutionState.INTENT.value: {
        ExecutionState.QUOTED.value,
        ExecutionState.REJECTED.value,
    },
    ExecutionState.QUOTED.value: {
        ExecutionState.SUBMITTING.value,
        ExecutionState.REJECTED.value,
    },
    ExecutionState.SUBMITTING.value: {
        ExecutionState.ACKNOWLEDGED.value,
        ExecutionState.REJECTED.value,
        ExecutionState.UNKNOWN.value,
    },
    ExecutionState.ACKNOWLEDGED.value: {
        ExecutionState.FILLED.value,
        ExecutionState.REJECTED.value,
        ExecutionState.UNKNOWN.value,
        ExecutionState.RECONCILED.value,
    },
    ExecutionState.FILLED.value: {ExecutionState.RECONCILED.value},
    ExecutionState.REJECTED.value: {ExecutionState.RECONCILED.value},
    ExecutionState.UNKNOWN.value: {ExecutionState.RECONCILED.value},
    ExecutionState.RECONCILED.value: set(),
}


_MIGRATION_1 = (
    """
    CREATE TABLE IF NOT EXISTS execution_intents (
        intent_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        payload_hash TEXT NOT NULL,
        venue TEXT NOT NULL,
        event_id TEXT NOT NULL,
        market_id TEXT NOT NULL,
        token_id TEXT NOT NULL,
        period TEXT NOT NULL,
        settlement_scope TEXT NOT NULL,
        semantic_market_type TEXT NOT NULL,
        market_side TEXT NOT NULL,
        trade_side TEXT NOT NULL,
        strategy_instance_id TEXT NOT NULL,
        position_id TEXT,
        approval_hash TEXT,
        sell_plan_rule_id TEXT,
        amount_usdt REAL,
        shares REAL,
        price_cap REAL,
        min_receive REAL,
        max_fee_bps REAL NOT NULL,
        max_price_impact_bps REAL NOT NULL,
        mode TEXT NOT NULL DEFAULT 'live',
        origin TEXT NOT NULL DEFAULT 'live',
        config_hash TEXT,
        strategy_version TEXT,
        state TEXT NOT NULL CHECK (
            state IN ('intent','quote','submitting','acknowledged','filled','rejected','unknown','reconciled')
        ),
        reconciliation_outcome TEXT,
        exchange_order_id TEXT,
        last_error TEXT,
        metadata_json TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_intents_state ON execution_intents(state)",
    "CREATE INDEX IF NOT EXISTS idx_intents_token ON execution_intents(venue, token_id)",
    "CREATE INDEX IF NOT EXISTS idx_intents_rule ON execution_intents(sell_plan_rule_id)",
    """
    CREATE TABLE IF NOT EXISTS quotes (
        ledger_quote_id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id TEXT NOT NULL REFERENCES execution_intents(intent_id),
        quote_id TEXT NOT NULL UNIQUE,
        venue TEXT NOT NULL,
        token_id TEXT NOT NULL,
        trade_side TEXT NOT NULL,
        average_price REAL NOT NULL,
        amount_in REAL NOT NULL,
        amount_out REAL NOT NULL,
        min_receive REAL NOT NULL,
        fee_amount REAL NOT NULL,
        price_impact_bps REAL,
        expires_at INTEGER NOT NULL,
        received_at INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_quotes_intent ON quotes(intent_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS submission_attempts (
        attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id TEXT NOT NULL REFERENCES execution_intents(intent_id),
        attempt_no INTEGER NOT NULL,
        quote_id TEXT NOT NULL,
        state TEXT NOT NULL,
        exchange_order_id TEXT,
        response_json TEXT,
        error TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        UNIQUE(intent_id, attempt_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fills (
        fill_id TEXT PRIMARY KEY,
        intent_id TEXT NOT NULL REFERENCES execution_intents(intent_id),
        exchange_order_id TEXT,
        shares REAL NOT NULL,
        price REAL NOT NULL,
        fee REAL NOT NULL DEFAULT 0,
        gross_amount REAL,
        net_amount REAL,
        realized_pnl REAL,
        filled_at INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fills_intent ON fills(intent_id, filled_at)",
    """
    CREATE TABLE IF NOT EXISTS state_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id TEXT NOT NULL REFERENCES execution_intents(intent_id),
        from_state TEXT,
        to_state TEXT NOT NULL,
        detail_json TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_state_events_intent ON state_events(intent_id, event_id)",
    """
    CREATE TABLE IF NOT EXISTS positions (
        position_id TEXT PRIMARY KEY,
        venue TEXT NOT NULL,
        event_id TEXT,
        market_id TEXT,
        token_id TEXT NOT NULL,
        strategy_instance_id TEXT,
        source TEXT NOT NULL,
        status TEXT NOT NULL,
        shares REAL NOT NULL,
        avg_price REAL NOT NULL,
        current_price REAL,
        total_cost REAL,
        realized_pnl REAL,
        metadata_json TEXT NOT NULL,
        first_seen_at INTEGER NOT NULL,
        synced_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_positions_open ON positions(venue, status, token_id)",
    """
    CREATE TABLE IF NOT EXISTS legacy_order_imports (
        import_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_path TEXT NOT NULL,
        line_no INTEGER NOT NULL,
        line_hash TEXT NOT NULL UNIQUE,
        valid_json INTEGER NOT NULL,
        raw_json TEXT NOT NULL,
        imported_at INTEGER NOT NULL
    )
    """,
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class ExecutionLedger:
    """Transactional access to the live execution ledger."""

    def __init__(self, path: Path | str, *, busy_timeout_ms: int = 15_000) -> None:
        self.path = Path(path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".writer.lock")

    @classmethod
    def for_data_dir(cls, data_dir: Path | str) -> "ExecutionLedger":
        return cls(Path(data_dir) / LIVE_LEDGER_NAME)

    def _connect(self, *, write: bool = False) -> sqlite3.Connection:
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path),
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def _writer(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            conn = self._connect(write=True)
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
                fcntl.flock(lock, fcntl.LOCK_UN)

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        if not self.path.exists():
            raise LedgerError(f"ledger does not exist: {self.path}")
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def migrate(self) -> int:
        with self._writer() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at INTEGER NOT NULL
                )
                """
            )
            applied = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations")
            }
            if 1 not in applied:
                for statement in _MIGRATION_1:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (1, _now_ms()),
                )
            latest = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()
            return int(latest["version"])

    def health(self) -> dict[str, Any]:
        with self._reader() as conn:
            version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()["version"]
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        return {
            "path": str(self.path),
            "schema_version": int(version),
            "journal_mode": str(mode).lower(),
            "integrity": integrity,
        }

    @staticmethod
    def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        for name in ("metadata_json",):
            if name in data:
                try:
                    data[name.removesuffix("_json")] = json.loads(data[name] or "{}")
                except json.JSONDecodeError:
                    data[name.removesuffix("_json")] = {}
        return data

    def get_intent(
        self,
        *,
        intent_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any] | None:
        if not intent_id and not idempotency_key:
            raise ValueError("intent_id or idempotency_key is required")
        with self._reader() as conn:
            if intent_id:
                row = conn.execute(
                    "SELECT * FROM execution_intents WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM execution_intents WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
        return self._row_dict(row)

    def create_intent(
        self,
        intent: TradeIntent,
        *,
        mode: str = "live",
        origin: str = "live",
    ) -> IntentReceipt:
        payload = intent.fingerprint_payload()
        payload_hash = hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()
        metadata = dict(intent.metadata)
        now = _now_ms()
        with self._writer() as conn:
            existing = conn.execute(
                """
                SELECT intent_id, idempotency_key, payload_hash, state
                FROM execution_intents WHERE idempotency_key=?
                """,
                (intent.idempotency_key,),
            ).fetchone()
            if existing:
                if existing["payload_hash"] != payload_hash:
                    raise IdempotencyConflict(
                        f"idempotency key reused with different payload: {intent.idempotency_key}"
                    )
                return IntentReceipt(
                    intent_id=existing["intent_id"],
                    idempotency_key=existing["idempotency_key"],
                    state=existing["state"],
                    created=False,
                )
            conn.execute(
                """
                INSERT INTO execution_intents(
                    intent_id, idempotency_key, payload_hash, venue, event_id,
                    market_id, token_id, period, settlement_scope,
                    semantic_market_type, market_side, trade_side,
                    strategy_instance_id, position_id, approval_hash,
                    sell_plan_rule_id, amount_usdt, shares, price_cap, min_receive,
                    max_fee_bps, max_price_impact_bps, mode, origin, config_hash,
                    strategy_version, state, metadata_json, created_at, expires_at,
                    updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    intent.intent_id,
                    intent.idempotency_key,
                    payload_hash,
                    intent.market.venue.value,
                    intent.market.event_id,
                    intent.market.market_id,
                    intent.market.token_id,
                    intent.market.period,
                    intent.market.settlement_scope,
                    intent.market.semantic_market_type,
                    intent.market.side,
                    intent.side.value,
                    intent.strategy_instance_id,
                    intent.position_id,
                    intent.approval_hash,
                    metadata.get("sell_plan_rule_id"),
                    intent.amount_usdt,
                    intent.shares,
                    intent.price_cap,
                    intent.min_receive,
                    intent.max_fee_bps,
                    intent.max_price_impact_bps,
                    mode,
                    origin,
                    metadata.get("config_hash"),
                    metadata.get("strategy_version"),
                    ExecutionState.INTENT.value,
                    _json(metadata),
                    intent.created_at,
                    intent.expires_at,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO state_events(intent_id, from_state, to_state, detail_json, created_at)
                VALUES (?, NULL, ?, ?, ?)
                """,
                (intent.intent_id, ExecutionState.INTENT.value, "{}", now),
            )
        return IntentReceipt(
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            state=ExecutionState.INTENT.value,
            created=True,
        )

    def _transition(
        self,
        conn: sqlite3.Connection,
        intent_id: str,
        to_state: str,
        *,
        detail: Mapping[str, Any] | None = None,
        updates: Mapping[str, Any] | None = None,
    ) -> str:
        row = conn.execute(
            "SELECT state FROM execution_intents WHERE intent_id=?",
            (intent_id,),
        ).fetchone()
        if not row:
            raise LedgerError(f"unknown intent_id: {intent_id}")
        from_state = str(row["state"])
        if to_state == from_state:
            return from_state
        if to_state not in _ALLOWED_TRANSITIONS.get(from_state, set()):
            if from_state == ExecutionState.UNKNOWN.value:
                raise UnknownExecutionError(
                    "UNKNOWN intent must be queried and reconciled before any new submission"
                )
            raise StateTransitionError(f"invalid transition {from_state} -> {to_state}")
        assignments = ["state=?", "updated_at=?"]
        values: list[Any] = [to_state, _now_ms()]
        for name, value in (updates or {}).items():
            if name not in {
                "exchange_order_id",
                "last_error",
                "reconciliation_outcome",
            }:
                raise ValueError(f"unsupported intent update: {name}")
            assignments.append(f"{name}=?")
            values.append(value)
        values.append(intent_id)
        conn.execute(
            f"UPDATE execution_intents SET {', '.join(assignments)} WHERE intent_id=?",
            values,
        )
        conn.execute(
            """
            INSERT INTO state_events(intent_id, from_state, to_state, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (intent_id, from_state, to_state, _json(detail or {}), _now_ms()),
        )
        return to_state

    def record_quote(self, intent_id: str, quote: Quote) -> None:
        with self._writer() as conn:
            intent = conn.execute(
                "SELECT venue, token_id, trade_side, state FROM execution_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if not intent:
                raise LedgerError(f"unknown intent_id: {intent_id}")
            if (
                intent["venue"] != quote.venue.value
                or intent["token_id"] != quote.token_id
                or intent["trade_side"] != quote.side.value
            ):
                raise LedgerError("quote identity does not match persisted intent")
            existing = conn.execute(
                "SELECT intent_id FROM quotes WHERE quote_id=?",
                (quote.quote_id,),
            ).fetchone()
            if existing and existing["intent_id"] != intent_id:
                raise IdempotencyConflict(f"quote_id already belongs to another intent: {quote.quote_id}")
            if not existing:
                conn.execute(
                    """
                    INSERT INTO quotes(
                        intent_id, quote_id, venue, token_id, trade_side,
                        average_price, amount_in, amount_out, min_receive,
                        fee_amount, price_impact_bps, expires_at, received_at,
                        payload_json, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        intent_id,
                        quote.quote_id,
                        quote.venue.value,
                        quote.token_id,
                        quote.side.value,
                        quote.average_price,
                        quote.amount_in,
                        quote.amount_out,
                        quote.min_receive,
                        quote.fee_amount,
                        quote.price_impact_bps,
                        quote.expires_at,
                        quote.received_at,
                        _json(dict(quote.raw)),
                        _now_ms(),
                    ),
                )
            if intent["state"] == ExecutionState.INTENT.value:
                self._transition(
                    conn,
                    intent_id,
                    ExecutionState.QUOTED.value,
                    detail={"quote_id": quote.quote_id},
                )
            elif intent["state"] != ExecutionState.QUOTED.value:
                self._transition(conn, intent_id, ExecutionState.QUOTED.value)

    def begin_submission(self, intent_id: str, quote_id: str) -> int:
        with self._writer() as conn:
            row = conn.execute(
                "SELECT state FROM execution_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if not row:
                raise LedgerError(f"unknown intent_id: {intent_id}")
            if row["state"] == ExecutionState.UNKNOWN.value:
                raise UnknownExecutionError(
                    "UNKNOWN intent must be queried and reconciled before retry"
                )
            quote = conn.execute(
                "SELECT 1 FROM quotes WHERE intent_id=? AND quote_id=?",
                (intent_id, quote_id),
            ).fetchone()
            if not quote:
                raise LedgerError("submission quote is not persisted for this intent")
            attempt_no = int(
                conn.execute(
                    "SELECT COALESCE(MAX(attempt_no), 0) + 1 AS n FROM submission_attempts WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()["n"]
            )
            self._transition(
                conn,
                intent_id,
                ExecutionState.SUBMITTING.value,
                detail={"quote_id": quote_id, "attempt_no": attempt_no},
            )
            now = _now_ms()
            conn.execute(
                """
                INSERT INTO submission_attempts(
                    intent_id, attempt_no, quote_id, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    intent_id,
                    attempt_no,
                    quote_id,
                    ExecutionState.SUBMITTING.value,
                    now,
                    now,
                ),
            )
            return attempt_no

    def _update_attempt(
        self,
        conn: sqlite3.Connection,
        intent_id: str,
        state: str,
        *,
        exchange_order_id: str | None = None,
        response: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        row = conn.execute(
            """
            SELECT attempt_id FROM submission_attempts
            WHERE intent_id=? ORDER BY attempt_no DESC LIMIT 1
            """,
            (intent_id,),
        ).fetchone()
        if not row:
            raise LedgerError("intent has no submission attempt")
        conn.execute(
            """
            UPDATE submission_attempts
            SET state=?, exchange_order_id=?, response_json=?, error=?, updated_at=?
            WHERE attempt_id=?
            """,
            (
                state,
                exchange_order_id,
                _json(response) if response is not None else None,
                error,
                _now_ms(),
                row["attempt_id"],
            ),
        )

    def mark_acknowledged(
        self,
        intent_id: str,
        exchange_order_id: str,
        response: Mapping[str, Any],
    ) -> None:
        order_id = str(exchange_order_id or "").strip()
        if not order_id:
            raise LedgerError("acknowledged execution requires exchange_order_id")
        with self._writer() as conn:
            self._transition(
                conn,
                intent_id,
                ExecutionState.ACKNOWLEDGED.value,
                detail={"exchange_order_id": order_id},
                updates={"exchange_order_id": order_id, "last_error": None},
            )
            self._update_attempt(
                conn,
                intent_id,
                ExecutionState.ACKNOWLEDGED.value,
                exchange_order_id=order_id,
                response=response,
            )

    def mark_rejected(
        self,
        intent_id: str,
        error: str,
        *,
        response: Mapping[str, Any] | None = None,
    ) -> None:
        with self._writer() as conn:
            state = conn.execute(
                "SELECT state FROM execution_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if not state:
                raise LedgerError(f"unknown intent_id: {intent_id}")
            self._transition(
                conn,
                intent_id,
                ExecutionState.REJECTED.value,
                detail={"error": error},
                updates={"last_error": error},
            )
            if state["state"] in {
                ExecutionState.SUBMITTING.value,
                ExecutionState.ACKNOWLEDGED.value,
            }:
                self._update_attempt(
                    conn,
                    intent_id,
                    ExecutionState.REJECTED.value,
                    response=response,
                    error=error,
                )

    def mark_unknown(
        self,
        intent_id: str,
        error: str,
        *,
        response: Mapping[str, Any] | None = None,
    ) -> None:
        with self._writer() as conn:
            self._transition(
                conn,
                intent_id,
                ExecutionState.UNKNOWN.value,
                detail={"error": error, "query_exchange_before_retry": True},
                updates={"last_error": error},
            )
            self._update_attempt(
                conn,
                intent_id,
                ExecutionState.UNKNOWN.value,
                response=response,
                error=error,
            )

    def record_fill(
        self,
        intent_id: str,
        *,
        fill_id: str,
        exchange_order_id: str | None,
        shares: float,
        price: float,
        fee: float = 0.0,
        gross_amount: float | None = None,
        net_amount: float | None = None,
        realized_pnl: float | None = None,
        filled_at: int | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        with self._writer() as conn:
            state = conn.execute(
                "SELECT state FROM execution_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if not state:
                raise LedgerError(f"unknown intent_id: {intent_id}")
            if state["state"] == ExecutionState.ACKNOWLEDGED.value:
                self._transition(
                    conn,
                    intent_id,
                    ExecutionState.FILLED.value,
                    detail={"fill_id": fill_id},
                )
            elif state["state"] != ExecutionState.FILLED.value:
                raise StateTransitionError(
                    f"fill requires acknowledged state, got {state['state']}"
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO fills(
                    fill_id, intent_id, exchange_order_id, shares, price, fee,
                    gross_amount, net_amount, realized_pnl, filled_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(fill_id),
                    intent_id,
                    exchange_order_id,
                    float(shares),
                    float(price),
                    float(fee),
                    gross_amount,
                    net_amount,
                    realized_pnl,
                    int(filled_at or _now_ms()),
                    _json(payload or {}),
                ),
            )

    def reconcile(
        self,
        intent_id: str,
        *,
        observed_outcome: str,
        evidence: Mapping[str, Any],
        exchange_order_id: str | None = None,
    ) -> None:
        outcome = str(observed_outcome).lower()
        if outcome not in {
            ExecutionState.FILLED.value,
            ExecutionState.REJECTED.value,
            ExecutionState.ACKNOWLEDGED.value,
            "not_found",
        }:
            raise ValueError(f"unsupported reconciliation outcome: {observed_outcome}")
        with self._writer() as conn:
            self._transition(
                conn,
                intent_id,
                ExecutionState.RECONCILED.value,
                detail={"observed_outcome": outcome, "evidence": dict(evidence)},
                updates={
                    "reconciliation_outcome": outcome,
                    "exchange_order_id": exchange_order_id,
                    "last_error": None,
                },
            )

    def list_unknown(self) -> list[dict[str, Any]]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM execution_intents WHERE state=? ORDER BY updated_at",
                (ExecutionState.UNKNOWN.value,),
            ).fetchall()
        return [self._row_dict(row) or {} for row in rows]

    def count_rule_executions(self, rule_id: str) -> int:
        if not self.path.exists():
            return 0
        with self._reader() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM execution_intents
                WHERE sell_plan_rule_id=?
                  AND trade_side='SELL'
                  AND (
                    state='filled'
                    OR (state='reconciled' AND reconciliation_outcome IN ('filled','acknowledged'))
                  )
                """,
                (rule_id,),
            ).fetchone()
        return int(row["n"])

    def sell_plan_stage_counts(self, token_id: str, rule_id: str) -> dict[str, int]:
        """Count prior sell-plan stages from persisted SELL intents."""
        if not self.path.exists() or not token_id or not rule_id:
            return {}
        counts: dict[str, int] = {}
        with self._reader() as conn:
            rows = conn.execute(
                """
                SELECT metadata_json FROM execution_intents
                WHERE sell_plan_rule_id=? AND token_id=? AND trade_side='SELL'
                  AND state NOT IN ('rejected','intent')
                """,
                (rule_id, token_id),
            ).fetchall()
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except json.JSONDecodeError:
                metadata = {}
            stage = str(metadata.get("sell_plan_stage") or "").strip()
            if stage:
                counts[stage] = counts.get(stage, 0) + 1
        return counts

    def upsert_positions(
        self,
        positions: Sequence[Mapping[str, Any]],
        *,
        synced_at: int | None = None,
        close_missing: bool = True,
    ) -> None:
        stamp = int(synced_at or _now_ms())
        seen: set[str] = set()
        with self._writer() as conn:
            for position in positions:
                position_id = str(position.get("position_id") or "").strip()
                token_id = str(position.get("token_id") or "").strip()
                if not position_id or not token_id:
                    raise LedgerError("position sync requires position_id and token_id")
                seen.add(position_id)
                existing = conn.execute(
                    "SELECT first_seen_at FROM positions WHERE position_id=?",
                    (position_id,),
                ).fetchone()
                first_seen = int(existing["first_seen_at"]) if existing else stamp
                conn.execute(
                    """
                    INSERT INTO positions(
                        position_id, venue, event_id, market_id, token_id,
                        strategy_instance_id, source, status, shares, avg_price,
                        current_price, total_cost, realized_pnl, metadata_json,
                        first_seen_at, synced_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(position_id) DO UPDATE SET
                        venue=excluded.venue,
                        event_id=excluded.event_id,
                        market_id=excluded.market_id,
                        token_id=excluded.token_id,
                        strategy_instance_id=COALESCE(excluded.strategy_instance_id, positions.strategy_instance_id),
                        source=CASE
                            WHEN positions.source='bot' THEN positions.source
                            ELSE excluded.source
                        END,
                        status=excluded.status,
                        shares=excluded.shares,
                        avg_price=excluded.avg_price,
                        current_price=excluded.current_price,
                        total_cost=excluded.total_cost,
                        realized_pnl=excluded.realized_pnl,
                        metadata_json=excluded.metadata_json,
                        synced_at=excluded.synced_at
                    """,
                    (
                        position_id,
                        str(position.get("venue") or "binance"),
                        position.get("event_id"),
                        position.get("market_id"),
                        token_id,
                        position.get("strategy_instance_id"),
                        str(position.get("source") or "manual_position_sync"),
                        str(position.get("status") or "OPEN").upper(),
                        float(position.get("shares") or 0),
                        float(position.get("avg_price") or 0),
                        float(position.get("current_price") or 0),
                        float(position.get("total_cost") or 0),
                        float(position.get("realized_pnl") or 0),
                        _json(dict(position.get("metadata") or {})),
                        first_seen,
                        stamp,
                    ),
                )
            if close_missing:
                if seen:
                    placeholders = ",".join("?" for _ in seen)
                    conn.execute(
                        f"""
                        UPDATE positions SET status='CLOSED', shares=0, synced_at=?
                        WHERE venue='binance' AND status IN ('OPEN','') AND position_id NOT IN ({placeholders})
                        """,
                        (stamp, *sorted(seen)),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE positions SET status='CLOSED', shares=0, synced_at=?
                        WHERE venue='binance' AND status IN ('OPEN','')
                        """,
                        (stamp,),
                    )

    def open_positions(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._reader() as conn:
            rows = conn.execute(
                """
                SELECT * FROM positions
                WHERE status IN ('OPEN','') AND shares > 0
                ORDER BY first_seen_at
                """
            ).fetchall()
        output: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            try:
                metadata = json.loads(data.pop("metadata_json") or "{}")
            except json.JSONDecodeError:
                metadata = {}
            data.update(metadata)
            output.append(data)
        return output

    def risk_records(self) -> list[dict[str, Any]]:
        """Compatibility records backed only by reconciled ledger/positions."""
        records: list[dict[str, Any]] = []
        for position in self.open_positions():
            records.append(
                {
                    **position,
                    "ts": position.get("first_seen_at"),
                    "token_id": position.get("token_id"),
                    "amount_usdt": position.get("total_cost"),
                    "price": position.get("avg_price"),
                    "current_price": position.get("current_price"),
                    "status": "open",
                    "side": "BUY",
                    "mode": "manual" if position.get("source") == "manual_position_sync" else "live",
                }
            )
        with self._reader() as conn:
            rows = conn.execute(
                """
                SELECT i.*, COALESCE(SUM(f.realized_pnl), 0) AS realized_pnl,
                       COALESCE(SUM(f.shares), 0) AS filled_shares,
                       COALESCE(SUM(f.net_amount), 0) AS net_amount
                FROM execution_intents i
                LEFT JOIN fills f ON f.intent_id=i.intent_id
                WHERE i.trade_side='SELL'
                  AND (
                    i.state='filled'
                    OR (i.state='reconciled' AND i.reconciliation_outcome IN ('filled','acknowledged'))
                  )
                GROUP BY i.intent_id
                ORDER BY i.created_at
                """
            ).fetchall()
        for row in rows:
            data = dict(row)
            try:
                metadata = json.loads(data.pop("metadata_json") or "{}")
            except json.JSONDecodeError:
                metadata = {}
            records.append(
                {
                    **metadata,
                    "ts": data["created_at"],
                    "intent_id": data["intent_id"],
                    "token_id": data["token_id"],
                    "position_id": data["position_id"],
                    "strategy_instance_id": data["strategy_instance_id"],
                    "side": "SELL",
                    "status": "sold",
                    "shares": data["filled_shares"] or data["shares"],
                    "realized_pnl": data["realized_pnl"],
                    "received_usdt": data["net_amount"],
                    "sell_plan_rule_id": data["sell_plan_rule_id"],
                }
            )
        return records

    def import_legacy_jsonl(self, path: Path | str) -> dict[str, int]:
        """Import JSONL into an audit-only table.

        Imported rows never feed exposure, PnL, position, or execution queries.
        """
        source = Path(path)
        counts = {"imported": 0, "duplicate": 0, "invalid": 0}
        with self._writer() as conn:
            for line_no, raw in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
                text = raw.strip()
                if not text:
                    continue
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                exists = conn.execute(
                    "SELECT 1 FROM legacy_order_imports WHERE line_hash=?",
                    (digest,),
                ).fetchone()
                if exists:
                    counts["duplicate"] += 1
                    continue
                try:
                    json.loads(text)
                    valid = 1
                except json.JSONDecodeError:
                    valid = 0
                    counts["invalid"] += 1
                conn.execute(
                    """
                    INSERT INTO legacy_order_imports(
                        source_path, line_no, line_hash, valid_json, raw_json, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (str(source.resolve()), line_no, digest, valid, text, _now_ms()),
                )
                counts["imported"] += 1
        return counts
