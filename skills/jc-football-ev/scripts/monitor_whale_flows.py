#!/usr/bin/env python3
"""Read-only Polymarket wallet monitoring with strict signal provenance.

``currentValue`` is snapshotted only as a valuation.  BUY/SELL direction is
emitted exclusively from official ``/activity`` trades or verified decoded
``OrderFilled`` logs.  Missing APIs and top-N dropouts never become fake exits
or sales.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from binance_common import get_json, load_policy, skill_root, snapshot_dir, translate_text
from notify import notify
from wallet_signal_integrity import (
    SCHEMA_VERSION,
    auxiliary_signal_metadata,
    build_wallet_registry,
    normalize_activity_trade,
    normalize_order_filled,
    normalize_wallet,
)

DATA_API = "https://data-api.polymarket.com"
LOW_ODDS_CUTOFF = 0.95


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_watchlist(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return [row for row in csv.DictReader(f) if row.get("wallet", "").strip()]


def fetch_positions(wallet: str, limit: int = 100) -> list[dict[str, Any]]:
    params = {"user": wallet, "limit": str(limit), "sortBy": "CURRENT", "sortDirection": "DESC"}
    data = get_json(f"{DATA_API}/positions?{urllib.parse.urlencode(params)}")
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    raise RuntimeError("positions API returned an unexpected payload")


def fetch_activity(wallet: str, limit: int = 100) -> list[dict[str, Any]]:
    """Fetch official trade activity; no authentication or trading capability."""

    params = {
        "user": wallet,
        "limit": str(limit),
        "type": "TRADE",
        "sortDirection": "DESC",
    }
    data = get_json(f"{DATA_API}/activity?{urllib.parse.urlencode(params)}")
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    raise RuntimeError("activity API returned an unexpected payload")


def _deaccent(s: str) -> str:
    """去音调归一，使 'Côte' 与去音调的 'Cote' 可互相匹配（Polymarket 标题保留音调）。"""
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def match_tokens(keyword: str) -> list[str]:
    return [_deaccent(t) for t in keyword.lower().split() if t]


def position_matches(position: dict[str, Any], tokens: list[str]) -> bool:
    blob = _deaccent(" ".join(str(position.get(k) or "") for k in ("title", "slug", "eventSlug", "outcome")).lower())
    return all(tok in blob for tok in tokens)


def is_safety(position: dict[str, Any]) -> bool:
    avg = parse_float(position.get("avgPrice"))
    cur = parse_float(position.get("curPrice"))
    return max(avg, cur) >= LOW_ODDS_CUTOFF


def _coerce_fetch_result(result: Any, *, limit: int, data_key: str) -> tuple[list[dict[str, Any]], str, bool, str | None]:
    """Return rows, status, complete, reason from live or fixture fetches."""

    if isinstance(result, list):
        return result, "ok", len(result) < limit, None
    if isinstance(result, dict):
        status = str(result.get("status") or "ok")
        rows = result.get(data_key, result.get("data", []))
        if not isinstance(rows, list):
            rows = []
        complete = bool(result.get("complete", status == "ok" and len(rows) < limit))
        return rows, status, complete, result.get("reason")
    return [], "unavailable", False, "unexpected_fetch_payload"


def build_snapshot(
    watchlist: list[dict[str, Any]],
    tokens: list[str],
    match: str,
    fetch_fn: Any,
    *,
    activity_fetch_fn: Any | None = None,
    order_fills: dict[str, list[dict[str, Any]]] | list[dict[str, Any]] | None = None,
    position_limit: int = 100,
    activity_limit: int = 100,
    now_ms: int | None = None,
    sleep_seconds: float = 0.0,
) -> dict[str, Any]:
    """Build an auditable valuation + execution snapshot.

    A successful empty positions response is a real empty state.  An exception
    is recorded as unavailable and cannot erase the previous state.
    """

    positions: dict[str, Any] = {}
    executions: dict[str, Any] = {}
    wallets: dict[str, Any] = {}
    fills_by_wallet = order_fills if isinstance(order_fills, dict) else {}
    shared_fills = order_fills if isinstance(order_fills, list) else []
    for entry in watchlist:
        wallet = normalize_wallet(entry.get("wallet"))
        if not wallet:
            continue
        provenance = entry.get("provenance") or [
            {
                "source": "fixed_watchlist",
                "label": entry.get("label", ""),
                "declared_type": entry.get("type", ""),
            }
        ]
        followable_raw = entry.get("is_followable", False)
        is_followable = followable_raw if isinstance(followable_raw, bool) else str(followable_raw).lower() == "true"
        wallet_state = {
            "wallet": wallet,
            "label": entry.get("label", ""),
            "type": entry.get("type", ""),
            "is_followable": is_followable,
            "weight": parse_float(entry.get("weight")),
            "provenance": provenance,
            "positions_status": "unavailable",
            "positions_complete": False,
            "activity_status": "not_requested",
            "activity_complete": False,
        }
        try:
            result = fetch_fn(wallet)
            rows, status, complete, reason = _coerce_fetch_result(
                result,
                limit=position_limit,
                data_key="positions",
            )
        except Exception as exc:  # noqa: BLE001 - state records failure explicitly
            print(f"warning: {entry.get('label', wallet)} 持仓抓取失败: {exc}", file=sys.stderr)
            rows, status, complete, reason = [], "unavailable", False, str(exc)
        wallet_state["positions_status"] = status
        wallet_state["positions_complete"] = complete
        wallet_state["positions_reason"] = reason
        wallet_state["positions_rows_seen"] = len(rows)
        if status == "ok":
            for pos in rows:
                if not position_matches(pos, tokens):
                    continue
                condition = str(pos.get("conditionId") or pos.get("slug") or "")
                outcome = str(pos.get("outcome") or "")
                key = f"{wallet}|{condition}|{outcome}"
                positions[key] = {
                    "wallet": wallet,
                    "label": entry.get("label", ""),
                    "type": entry.get("type", ""),
                    "is_followable": is_followable,
                    "weight": parse_float(entry.get("weight")),
                    "market_title": pos.get("title", ""),
                    "condition_id": condition,
                    "token_id": str(pos.get("asset") or pos.get("tokenId") or ""),
                    "outcome": outcome,
                    "shares": parse_float(pos.get("size") or pos.get("totalBought")),
                    "avg_price": parse_float(pos.get("avgPrice")),
                    "cur_price": parse_float(pos.get("curPrice")),
                    "current_value": parse_float(pos.get("currentValue")),
                    "valuation_source": "positions.currentValue",
                    "directional": False,
                    "safety": is_safety(pos),
                    "provenance": provenance,
                }

        if activity_fetch_fn is not None:
            try:
                result = activity_fetch_fn(wallet)
                activity_rows, activity_status, activity_complete, activity_reason = _coerce_fetch_result(
                    result,
                    limit=activity_limit,
                    data_key="activities",
                )
            except Exception as exc:  # noqa: BLE001
                print(f"warning: {entry.get('label', wallet)} 成交抓取失败: {exc}", file=sys.stderr)
                activity_rows, activity_status, activity_complete, activity_reason = [], "unavailable", False, str(exc)
            wallet_state["activity_status"] = activity_status
            wallet_state["activity_complete"] = activity_complete
            wallet_state["activity_reason"] = activity_reason
            wallet_state["activity_rows_seen"] = len(activity_rows)
            if activity_status == "ok":
                for row in activity_rows:
                    if not position_matches(row, tokens):
                        continue
                    execution = normalize_activity_trade(row, wallet)
                    if execution:
                        execution.update(
                            {
                                "label": entry.get("label", ""),
                                "type": entry.get("type", ""),
                                "is_followable": is_followable,
                                "wallet_provenance": provenance,
                            }
                        )
                        executions[execution["execution_id"]] = execution

        candidate_fills = [*shared_fills, *(fills_by_wallet.get(wallet, []) if fills_by_wallet else [])]
        for row in candidate_fills:
            if not position_matches(row, tokens):
                continue
            execution = normalize_order_filled(row, wallet)
            if execution:
                execution.update(
                    {
                        "label": entry.get("label", ""),
                        "type": entry.get("type", ""),
                        "is_followable": is_followable,
                        "wallet_provenance": provenance,
                    }
                )
                executions[execution["execution_id"]] = execution
        wallets[wallet] = wallet_state
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)
    statuses = {state["positions_status"] for state in wallets.values()}
    data_status = "complete" if statuses <= {"ok"} else ("unavailable" if statuses == {"unavailable"} else "partial")
    return {
        "schema_version": SCHEMA_VERSION,
        "ts": now_ms if now_ms is not None else int(time.time() * 1000),
        "match": match,
        "data_status": data_status,
        "wallets": wallets,
        "positions": positions,
        "executions": executions,
        "signal_metadata": auxiliary_signal_metadata(reason="monitoring_observation_only"),
    }


def latest_snapshot(directory: Path) -> dict[str, Any] | None:
    files = sorted(directory.glob("*.json"))
    if not files:
        return None
    try:
        return json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def diff_and_flag(prev: dict[str, Any] | None, cur: dict[str, Any], rules: dict[str, Any]) -> list[dict[str, Any]]:
    """Diff snapshots without deriving flow from mark-to-market changes."""

    events: list[dict[str, Any]] = []
    if not prev:
        return events
    trade_usd = parse_float(
        rules.get("whale_trade_flow_usd", rules.get("whale_position_delta_usd", 30000)),
        30000,
    )
    valuation_log_usd = parse_float(rules.get("valuation_change_log_usd", 1), 1)
    same_side_min = int(parse_float(rules.get("same_side_whale_count", 2)))
    prev_pos = prev.get("positions", {})
    cur_pos = cur.get("positions", {})
    prev_wallets = prev.get("wallets", {})
    cur_wallets = cur.get("wallets", {})

    for wallet, state in cur_wallets.items():
        if state.get("positions_status") != "ok":
            events.append(
                {
                    "event_type": "positions_data_unavailable",
                    "wallet": state.get("label") or wallet,
                    "wallet_address": wallet,
                    "type": state.get("type", ""),
                    "directional": False,
                    "reason": state.get("positions_reason") or state.get("positions_status"),
                    "provenance": state.get("provenance", []),
                }
            )

    for key in sorted(set(prev_pos) | set(cur_pos)):
        before = prev_pos.get(key)
        after = cur_pos.get(key)
        sample = after or before or {}
        wallet = normalize_wallet(sample.get("wallet"))
        current_state = cur_wallets.get(wallet, {})
        previous_state = prev_wallets.get(wallet, {})
        current_ok = current_state.get("positions_status", "ok") == "ok"
        previous_ok = previous_state.get("positions_status", "ok") == "ok"
        if before and after and current_ok and previous_ok:
            change = parse_float(after.get("current_value")) - parse_float(before.get("current_value"))
            if abs(change) >= valuation_log_usd:
                events.append(
                    {
                        "event_type": "valuation_change",
                        "wallet": after.get("label") or wallet,
                        "wallet_address": wallet,
                        "type": after.get("type", ""),
                        "market_title": after.get("market_title", ""),
                        "condition_id": after.get("condition_id", ""),
                        "outcome": after.get("outcome", ""),
                        "cur_price": after.get("cur_price"),
                        "valuation_delta_usd": round(change, 2),
                        "delta_usd": None,
                        "directional": False,
                        "flow_source": None,
                        "reason": "mark_to_market_or_position_value_change_not_trade_flow",
                    }
                )
        elif before and not after:
            if not current_ok:
                continue
            if not current_state.get("positions_complete", False):
                events.append(
                    {
                        "event_type": "position_unobserved_in_truncated_response",
                        "wallet": before.get("label") or wallet,
                        "wallet_address": wallet,
                        "market_title": before.get("market_title", ""),
                        "outcome": before.get("outcome", ""),
                        "directional": False,
                        "reason": "positions_page_incomplete_no_exit_inference",
                    }
                )
                continue
            events.append(
                {
                    "event_type": "position_exit_observed",
                    "wallet": before.get("label") or wallet,
                    "wallet_address": wallet,
                    "type": before.get("type", ""),
                    "market_title": before.get("market_title", ""),
                    "condition_id": before.get("condition_id", ""),
                    "outcome": before.get("outcome", ""),
                    "previous_value_usd": before.get("current_value", 0),
                    "directional": False,
                    "reason": "position_absent_from_complete_positions_response_sell_not_inferred",
                }
            )
        elif after and not before and current_ok:
            events.append(
                {
                    "event_type": "position_observed",
                    "wallet": after.get("label") or wallet,
                    "wallet_address": wallet,
                    "type": after.get("type", ""),
                    "market_title": after.get("market_title", ""),
                    "condition_id": after.get("condition_id", ""),
                    "outcome": after.get("outcome", ""),
                    "current_value_usd": after.get("current_value", 0),
                    "directional": False,
                    "reason": "new_position_observation_buy_not_inferred",
                }
            )

    previous_executions = prev.get("executions", {})
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for execution_id, execution in cur.get("executions", {}).items():
        if execution_id in previous_executions or not execution.get("directional"):
            continue
        if execution.get("verification") not in {
            "official_data_api_trade",
            "decoded_assets_and_participant",
        }:
            continue
        group_key = (
            normalize_wallet(execution.get("wallet")),
            str(execution.get("side") or ""),
            str(execution.get("condition_id") or execution.get("market_title") or ""),
            str(execution.get("outcome") or ""),
        )
        grouped.setdefault(group_key, []).append(execution)

    flow_events: list[dict[str, Any]] = []
    for (wallet, side, condition_id, outcome), executions in grouped.items():
        signed_flow = sum(parse_float(item.get("signed_flow_usd")) for item in executions)
        if abs(signed_flow) < trade_usd:
            continue
        first = executions[0]
        safety = any(parse_float(item.get("price")) >= LOW_ODDS_CUTOFF for item in executions)
        flow_event = {
            "event_type": "verified_trade_flow",
            "wallet": first.get("label") or wallet,
            "wallet_address": wallet,
            "type": first.get("type", ""),
            "market_title": first.get("market_title", ""),
            "condition_id": condition_id,
            "outcome": outcome,
            "cur_price": first.get("price"),
            "side": side,
            "flow_usd": round(signed_flow, 2),
            "delta_usd": round(signed_flow, 2),
            "execution_count": len(executions),
            "execution_ids": [item.get("execution_id") for item in executions],
            "flow_sources": sorted({item.get("source") for item in executions}),
            "verifications": sorted({item.get("verification") for item in executions}),
            "directional": True,
            "safety": safety,
            "followable": bool(first.get("is_followable")) and not safety,
            "wallet_provenance": first.get("wallet_provenance", []),
        }
        events.append(flow_event)
        flow_events.append(flow_event)

    side_followers: dict[tuple[str, str, str], dict[str, dict[str, Any]]] = {}
    for event in flow_events:
        if not event.get("followable"):
            continue
        key = (event.get("condition_id", ""), event.get("outcome", ""), event.get("side", ""))
        side_followers.setdefault(key, {})[event["wallet_address"]] = event
    for (condition_id, outcome, side), followers_by_wallet in side_followers.items():
        followers = list(followers_by_wallet.values())
        if len(followers) < same_side_min:
            continue
        total = sum(parse_float(item.get("flow_usd")) for item in followers)
        events.append(
            {
                "event_type": "same_side_verified_trade_cluster",
                "wallet": ",".join(str(item["wallet"]) for item in followers),
                "type": "same_side_cluster",
                "market_title": followers[0].get("market_title", ""),
                "condition_id": condition_id,
                "outcome": outcome,
                "side": side,
                "cur_price": "",
                "flow_usd": round(total, 2),
                "delta_usd": round(total, 2),
                "same_side_count": len(followers),
                "followable": True,
                "directional": True,
                "flow_sources": sorted(
                    {
                        source
                        for item in followers
                        for source in item.get("flow_sources", [])
                    }
                ),
            }
        )
    return events


def select_push_events(events: list[dict[str, Any]], rules: dict[str, Any]) -> list[dict[str, Any]]:
    threshold = parse_float(
        rules.get("whale_trade_flow_usd", rules.get("whale_position_delta_usd", 30000)),
        30000,
    )
    out: list[dict[str, Any]] = []
    for ev in events:
        if not ev.get("directional") or ev.get("safety"):
            continue
        if ev.get("same_side_count"):
            out.append(ev)
            continue
        if ev.get("followable") and abs(parse_float(ev.get("flow_usd"))) >= threshold * 2:
            out.append(ev)
    return out


def append_timeline(report_path: Path, match: str, events: list[dict[str, Any]]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if not report_path.exists():
        report_path.write_text(f"# 巨鲸资金流监控：{match}\n\n", encoding="utf-8")
    clock = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
    lines = []
    for ev in events:
        event_type = ev.get("event_type")
        if event_type == "valuation_change":
            outcome = translate_text(ev.get("outcome", ""))
            market = translate_text(ev.get("market_title", ""))
            change = parse_float(ev.get("valuation_delta_usd"))
            lines.append(f"{clock} 估值 {outcome}（{market[:24]}）{change:+,.0f}U [{ev.get('wallet')}; 非成交流]")
        elif event_type == "position_exit_observed":
            lines.append(
                f"{clock} 仓位完全退出观测 {translate_text(ev.get('outcome', ''))}"
                f" [{ev.get('wallet')}; 未推断 SELL]"
            )
        elif event_type in {"positions_data_unavailable", "position_unobserved_in_truncated_response"}:
            lines.append(f"{clock} 数据暂缺 [{ev.get('wallet')}; 保留前态，不推断退出]")
        elif ev.get("directional"):
            tag = f"x{ev['same_side_count']}同向" if ev.get("same_side_count") else ev.get("wallet", "")
            outcome = translate_text(ev.get("outcome", ""))
            market = translate_text(ev.get("market_title", ""))
            flow = parse_float(ev.get("flow_usd"))
            lines.append(
                f"{clock} {ev.get('side')} {outcome}（{market[:24]}）"
                f"{flow:+,.0f}U [{tag}; 已验证成交]"
            )
    if lines:
        with report_path.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor Polymarket whale fund flows for a match.")
    parser.add_argument("--match", required=True, help="e.g. 'Netherlands Morocco'")
    parser.add_argument("--watchlist", type=Path, default=skill_root() / "templates" / "whale_watchlist.csv")
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--interval", type=int, default=30, help="Seconds between cycles (min 15)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--input",
        type=Path,
        help="Offline fixture: legacy {wallet: positions} or {positions,activities,order_fills}",
    )
    parser.add_argument(
        "--holders-input",
        type=Path,
        help="Optional event JSON with dynamic top_holders; merged with fixed watchlist and provenance",
    )
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--report-dir", type=Path, default=skill_root() / "reports")
    args = parser.parse_args()

    fixed_watchlist = load_watchlist(args.watchlist)
    holder_event = json.loads(args.holders_input.read_text(encoding="utf-8")) if args.holders_input else None
    watchlist = build_wallet_registry(fixed_watchlist, holder_event)
    policy = load_policy(args.policy)
    rules = policy.get("abnormal_rules", {})
    tokens = match_tokens(args.match)
    interval = max(args.interval, 15)
    order_fills: dict[str, list[dict[str, Any]]] | list[dict[str, Any]] | None = None

    if args.input:
        saved = json.loads(args.input.read_text(encoding="utf-8"))
        structured = any(key in saved for key in ("positions", "activities", "order_fills"))
        saved_positions = saved.get("positions", {}) if structured else saved
        saved_activities = saved.get("activities", {}) if structured else {}
        order_fills = saved.get("order_fills", {}) if structured else {}

        def fetch_fn(wallet: str) -> Any:
            return saved_positions.get(wallet, saved_positions.get(wallet.lower(), []))

        def activity_fetch_fn(wallet: str) -> Any:
            return saved_activities.get(wallet, saved_activities.get(wallet.lower(), []))
    else:
        def fetch_fn(wallet: str) -> list[dict[str, Any]]:
            return fetch_positions(wallet)

        def activity_fetch_fn(wallet: str) -> list[dict[str, Any]]:
            return fetch_activity(wallet)

    def cycle() -> None:
        directory = snapshot_dir(args.data_dir, "whale_snapshots", args.match)
        prev = latest_snapshot(directory)
        cur = build_snapshot(
            watchlist,
            tokens,
            args.match,
            fetch_fn,
            activity_fetch_fn=activity_fetch_fn,
            order_fills=order_fills,
            sleep_seconds=0.0 if args.input else 0.3,
        )
        (directory / f"{cur['ts']}.json").write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        events = diff_and_flag(prev, cur, rules)
        report_path = args.report_dir / "live_monitor" / f"whale_{args.match.lower().replace(' ', '_')}.md"
        append_timeline(report_path, args.match, events)
        signal_dir = snapshot_dir(args.data_dir, "signal_snapshots", args.match)
        (signal_dir / f"whale_{cur['ts']}.json").write_text(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "ts": cur["ts"],
                    "match": args.match,
                    "source": "wallet_monitor",
                    "events": events,
                    "signal_metadata": auxiliary_signal_metadata(reason="wallet_factor_not_promoted"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        verified_count = sum(1 for event in events if event.get("directional"))
        print(
            f"{args.match}: {len(cur['positions'])} 个相关仓位，"
            f"观测 {len(events)} 条（已验证成交流 {verified_count}）"
        )
        push_lines = []
        for ev in select_push_events(events, rules):
            tag = f"x{ev['same_side_count']}同向" if ev.get("same_side_count") else ev["wallet"]
            outcome = translate_text(ev.get("outcome", ""))
            market = translate_text(ev.get("market_title", ""))
            line = (
                f"{ev.get('side')} {outcome}（{market[:24]}）"
                f"{parse_float(ev.get('flow_usd')):+,.0f}U [{tag}; 已验证成交]"
            )
            print(f"  ! {line}")
            push_lines.append(line)
        if push_lines:
            notify(
                f"[巨鲸已验证成交流] {args.match}",
                "\n".join(push_lines),
                "abnormal",
                card_summary="仅官方 trade/activity 或可验证 OrderFilled；估值变化不标 BUY/SELL",
                card_color="orange",
            )

    if args.once or args.input:
        cycle()
        return 0

    print(f"开始监控巨鲸资金流：{args.match}，每 {interval}s 一次。Ctrl-C 停止。")
    try:
        while True:
            cycle()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止监控。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
