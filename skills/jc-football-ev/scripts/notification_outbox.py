#!/usr/bin/env python3
"""Durable, stdlib-only notification outbox.

The outbox is intentionally independent from any trading/execution ledger.  It
stores complete Feishu payloads, retries transport or business-code failures,
and acknowledges an event only after Feishu returns a documented success code.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError


SCHEMA_VERSION = 1
DEFAULT_MAX_ATTEMPTS = 8
DEFAULT_LEASE_SECONDS = 60


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def payload_hash(payload: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def load_env(path: Path | None) -> dict[str, str]:
    """Load a dotenv file, then let process environment override it."""
    values: dict[str, str] = {}
    if path and path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    values.update(os.environ)
    return values


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA busy_timeout=30000")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS notification_outbox (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            channel TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            next_attempt_at INTEGER NOT NULL,
            acked_at INTEGER,
            business_code TEXT,
            last_error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_notification_outbox_due
            ON notification_outbox(status, next_attempt_at);

        CREATE TABLE IF NOT EXISTS notification_dedupe (
            dedupe_key TEXT PRIMARY KEY,
            artifact_hash TEXT NOT NULL,
            event_id TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS notification_heartbeat (
            component TEXT PRIMARY KEY,
            last_attempt_at INTEGER NOT NULL,
            last_success_at INTEGER,
            detail TEXT
        );

        CREATE TABLE IF NOT EXISTS notification_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    connection.execute(
        "INSERT OR REPLACE INTO notification_meta(key, value) VALUES('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    connection.commit()
    return connection


def enqueue_if_changed(
    db_path: Path,
    *,
    event_id: str,
    event_type: str,
    payload: dict[str, Any],
    dedupe_key: str | None = None,
    artifact_hash: str | None = None,
    channel: str = "feishu",
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    now: int | None = None,
    force: bool = False,
) -> bool:
    """Atomically enqueue and persist the artifact fingerprint.

    Returns ``False`` when the dedupe key already points at the same artifact.
    """
    if not event_id.strip():
        raise ValueError("event_id 不能为空")
    if dedupe_key and not artifact_hash:
        raise ValueError("使用 dedupe_key 时必须提供 artifact_hash")
    if channel != "feishu":
        raise ValueError(f"暂不支持通知渠道：{channel}")
    now = int(time.time()) if now is None else int(now)
    encoded = canonical_json(payload)
    digest = payload_hash(payload)
    connection = connect(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if dedupe_key and not force:
            previous = connection.execute(
                "SELECT artifact_hash FROM notification_dedupe WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if previous and previous["artifact_hash"] == artifact_hash:
                connection.commit()
                return False

        existing = connection.execute(
            "SELECT payload_hash FROM notification_outbox WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing and existing["payload_hash"] != digest:
            raise ValueError(f"event_id 已存在但 payload 不同：{event_id}")

        inserted = False
        if not existing:
            connection.execute(
                """
                INSERT INTO notification_outbox(
                    event_id, event_type, channel, payload_json, payload_hash,
                    status, attempts, max_attempts, created_at, updated_at,
                    next_attempt_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    event_type,
                    channel,
                    encoded,
                    digest,
                    max(1, int(max_attempts)),
                    now,
                    now,
                    now,
                ),
            )
            inserted = True
        if dedupe_key and artifact_hash:
            connection.execute(
                """
                INSERT INTO notification_dedupe(dedupe_key, artifact_hash, event_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    artifact_hash=excluded.artifact_hash,
                    event_id=excluded.event_id,
                    updated_at=excluded.updated_at
                """,
                (dedupe_key, artifact_hash, event_id, now),
            )
        connection.commit()
        return inserted
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _business_code(body: dict[str, Any]) -> Any:
    for key in ("code", "StatusCode", "status_code"):
        if key in body:
            return body[key]
    return None


def _signed_payload(payload: dict[str, Any], secret: str, now: int) -> dict[str, Any]:
    signed = json.loads(json.dumps(payload, ensure_ascii=False))
    if secret:
        timestamp = str(now)
        string_to_sign = f"{timestamp}\n{secret}"
        signature = base64.b64encode(
            hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        signed["timestamp"] = timestamp
        signed["sign"] = signature
    return signed


def send_feishu(
    env: dict[str, str],
    payload: dict[str, Any],
    *,
    timeout: float = 15,
    opener: Callable[..., Any] = urllib.request.urlopen,
    now: int | None = None,
) -> tuple[bool, str | None, str]:
    """Send one Feishu webhook and validate its application-level code."""
    webhook = env.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        return False, None, "未配置 FEISHU_WEBHOOK"
    now = int(time.time()) if now is None else int(now)
    body = _signed_payload(payload, env.get("FEISHU_SECRET", ""), now)
    request = urllib.request.Request(
        webhook,
        data=canonical_json(body).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            raw = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        return False, None, f"HTTP {exc.code}"
    except (OSError, URLError) as exc:
        return False, None, f"网络错误：{type(exc).__name__}"
    if not 200 <= status < 300:
        return False, None, f"HTTP {status}"
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return False, None, "响应不是 JSON"
    if not isinstance(decoded, dict):
        return False, None, "响应 JSON 结构无效"
    code = _business_code(decoded)
    if code is None:
        return False, None, "响应缺少业务 code"
    if str(code) != "0":
        message = decoded.get("msg") or decoded.get("StatusMessage") or decoded.get("message") or "业务拒绝"
        return False, str(code), f"飞书业务错误 code={code}：{str(message)[:120]}"
    return True, str(code), "成功"


def _record_heartbeat(
    connection: sqlite3.Connection,
    *,
    component: str,
    attempted_at: int,
    success: bool,
    detail: str,
) -> None:
    current = connection.execute(
        "SELECT last_success_at FROM notification_heartbeat WHERE component = ?",
        (component,),
    ).fetchone()
    last_success = attempted_at if success else (current["last_success_at"] if current else None)
    connection.execute(
        """
        INSERT INTO notification_heartbeat(component, last_attempt_at, last_success_at, detail)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(component) DO UPDATE SET
            last_attempt_at=excluded.last_attempt_at,
            last_success_at=excluded.last_success_at,
            detail=excluded.detail
        """,
        (component, attempted_at, last_success, detail[:500]),
    )


def _claim_due(
    connection: sqlite3.Connection,
    *,
    now: int,
    limit: int,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> list[sqlite3.Row]:
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        """
        UPDATE notification_outbox
        SET status='dead', updated_at=?,
            last_error=COALESCE(last_error, '发送租约过期且已达到最大尝试次数')
        WHERE status='sending'
          AND next_attempt_at <= ?
          AND attempts >= max_attempts
        """,
        (now, now),
    )
    rows = connection.execute(
        """
        SELECT * FROM notification_outbox
        WHERE status IN ('pending', 'sending')
          AND next_attempt_at <= ?
          AND attempts < max_attempts
        ORDER BY created_at, event_id
        LIMIT ?
        """,
        (now, max(1, int(limit))),
    ).fetchall()
    for row in rows:
        connection.execute(
            """
            UPDATE notification_outbox
            SET status='sending', attempts=attempts+1, updated_at=?, next_attempt_at=?
            WHERE event_id=?
            """,
            (now, now + max(1, lease_seconds), row["event_id"]),
        )
    connection.commit()
    return [
        connection.execute(
            "SELECT * FROM notification_outbox WHERE event_id = ?",
            (row["event_id"],),
        ).fetchone()
        for row in rows
    ]


def _retry_delay(attempts: int) -> int:
    return min(3600, 15 * (2 ** max(0, attempts - 1)))


def send_due(
    db_path: Path,
    env: dict[str, str],
    *,
    now: int | None = None,
    limit: int = 20,
    timeout: float = 15,
    sender: Callable[..., tuple[bool, str | None, str]] = send_feishu,
) -> dict[str, int]:
    now = int(time.time()) if now is None else int(now)
    connection = connect(db_path)
    stats = {"claimed": 0, "acked": 0, "retried": 0, "dead": 0}
    failures: list[str] = []
    try:
        rows = _claim_due(connection, now=now, limit=limit)
        stats["claimed"] = len(rows)
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
                ok, code, detail = sender(env, payload, timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - outbox must persist unexpected sender failures
                ok, code, detail = False, None, f"发送器异常：{type(exc).__name__}"
            if ok:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET status='acked', acked_at=?, updated_at=?, business_code=?,
                        last_error=NULL
                    WHERE event_id=?
                    """,
                    (now, now, code, row["event_id"]),
                )
                stats["acked"] += 1
                continue

            attempts = int(row["attempts"])
            terminal = attempts >= int(row["max_attempts"])
            status = "dead" if terminal else "pending"
            next_attempt = now if terminal else now + _retry_delay(attempts)
            connection.execute(
                """
                UPDATE notification_outbox
                SET status=?, next_attempt_at=?, updated_at=?, business_code=?,
                    last_error=?
                WHERE event_id=?
                """,
                (status, next_attempt, now, code, detail[:500], row["event_id"]),
            )
            stats["dead" if terminal else "retried"] += 1
            failures.append(f"{row['event_id']}：{detail}")
        success = not failures
        _record_heartbeat(
            connection,
            component="outbox_sender",
            attempted_at=now,
            success=success,
            detail=canonical_json(stats),
        )
        connection.commit()
    finally:
        connection.close()
    for failure in failures:
        print(f"CRITICAL notification outbox：{failure}", file=sys.stderr)
    return stats


def heartbeat_status(
    db_path: Path,
    *,
    now: int | None = None,
    max_pending_age: int = 900,
    max_sender_age: int = 300,
) -> tuple[bool, dict[str, Any]]:
    now = int(time.time()) if now is None else int(now)
    connection = connect(db_path)
    try:
        heartbeat = connection.execute(
            "SELECT * FROM notification_heartbeat WHERE component='outbox_sender'"
        ).fetchone()
        pending = connection.execute(
            """
            SELECT COUNT(*) AS count, MIN(created_at) AS oldest
            FROM notification_outbox
            WHERE status IN ('pending', 'sending')
            """
        ).fetchone()
        dead = connection.execute(
            "SELECT COUNT(*) AS count FROM notification_outbox WHERE status='dead'"
        ).fetchone()
    finally:
        connection.close()
    reasons: list[str] = []
    sender_age = None
    if not heartbeat or heartbeat["last_success_at"] is None:
        reasons.append("outbox sender 从未成功运行")
    else:
        sender_age = now - int(heartbeat["last_success_at"])
        if sender_age > max_sender_age:
            reasons.append(f"outbox sender 心跳过期 {sender_age}s")
    pending_count = int(pending["count"] or 0)
    pending_age = now - int(pending["oldest"]) if pending_count and pending["oldest"] else 0
    if pending_age > max_pending_age:
        reasons.append(f"最旧待发事件已积压 {pending_age}s")
    dead_count = int(dead["count"] or 0)
    if dead_count:
        reasons.append(f"存在 {dead_count} 个 dead 事件")
    detail = {
        "ok": not reasons,
        "sender_age_seconds": sender_age,
        "pending_count": pending_count,
        "oldest_pending_age_seconds": pending_age,
        "dead_count": dead_count,
        "reasons": reasons,
    }
    return not reasons, detail


def default_skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    root = default_skill_root()
    parser = argparse.ArgumentParser(description="持久通知 outbox")
    subparsers = parser.add_subparsers(dest="command", required=True)

    send_parser = subparsers.add_parser("send", help="发送到期事件并校验飞书业务 code")
    send_parser.add_argument("--db", type=Path, default=root / "data" / "ops" / "notification_outbox.sqlite3")
    send_parser.add_argument("--env", type=Path, default=root / ".env")
    send_parser.add_argument("--limit", type=int, default=20)
    send_parser.add_argument("--timeout", type=float, default=15)

    heartbeat_parser = subparsers.add_parser("heartbeat", help="检查发送器心跳与积压")
    heartbeat_parser.add_argument("--db", type=Path, default=root / "data" / "ops" / "notification_outbox.sqlite3")
    heartbeat_parser.add_argument("--max-pending-age", type=int, default=900)
    heartbeat_parser.add_argument("--max-sender-age", type=int, default=300)

    args = parser.parse_args(argv)
    if args.command == "send":
        stats = send_due(args.db, load_env(args.env), limit=args.limit, timeout=args.timeout)
        print(canonical_json(stats))
        return 1 if stats["retried"] or stats["dead"] else 0

    ok, detail = heartbeat_status(
        args.db,
        max_pending_age=args.max_pending_age,
        max_sender_age=args.max_sender_age,
    )
    print(canonical_json(detail))
    if not ok:
        print("CRITICAL notification heartbeat：" + "；".join(detail["reasons"]), file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
