#!/usr/bin/env python3
"""Build daily/prematch prediction cards from stable artifacts.

This module is read-only with respect to analysis and plan artifacts.  Its only
writes are the dedicated notification outbox/dedupe database.  It never imports
or invokes an order execution component.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from binance_common import translate_match_title, translate_text
from llm_summarize import call_daily_llm
from notification_outbox import canonical_json, enqueue_if_changed, load_env
from prediction_cards import load_current_report, render_report_pages
from prediction_registry import binance_expected_families


SHANGHAI = ZoneInfo("Asia/Shanghai")
EXPECTED_FAMILIES: tuple[tuple[str, str, int], ...] = binance_expected_families()
FAMILY_CN = {family: label for family, label, _ in EXPECTED_FAMILIES}
SMART_CLASSES = {"smart_money"}
PLAN_LIST_FIELDS = ("orders", "recommendations", "picks")
EVALUATION_LIST_FIELDS = ("evaluations", "candidates", "scored")


@dataclass
class Artifact:
    path: Path | None
    payload: dict[str, Any] | None
    digest: str | None

    @property
    def available(self) -> bool:
        return self.path is not None and self.payload is not None


def _sha256(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _file_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _load_artifact(path: Path | None) -> Artifact:
    if path is None or not path.exists() or not path.is_file():
        return Artifact(None, None, None)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Artifact(path, None, None)
    if not isinstance(payload, dict):
        return Artifact(path, None, None)
    try:
        digest = _file_digest(path)
    except OSError:
        digest = _sha256(payload)
    return Artifact(path, payload, digest)


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value: Any) -> float:
    number = _number(value)
    if number is not None:
        return number / 1000.0 if number > 10_000_000_000 else number
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def parse_datetime(value: Any) -> datetime | None:
    timestamp = _timestamp(value)
    if timestamp:
        try:
            return datetime.fromtimestamp(timestamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def shanghai_day(now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(SHANGHAI).date()


def _date_from_name(path: Path, prefix: str) -> date | None:
    match = re.search(rf"{re.escape(prefix)}(\d{{4}}-\d{{2}}-\d{{2}})", path.stem)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def select_dated_artifact(
    directory: Path,
    prefix: str,
    trade_day: date,
    *,
    max_lookback_days: int = 2,
) -> Artifact:
    """Prefer the exact Shanghai trade day, then the nearest prior artifact."""
    candidates: list[tuple[date, float, Path]] = []
    for path in directory.glob(f"{prefix}*.json"):
        artifact_day = _date_from_name(path, prefix)
        if artifact_day is None or artifact_day > trade_day:
            continue
        age = (trade_day - artifact_day).days
        if age > max_lookback_days:
            continue
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0.0
        candidates.append((artifact_day, modified, path))
    for _, _, path in sorted(candidates, reverse=True):
        artifact = _load_artifact(path)
        if artifact.payload is not None:
            return artifact
    return Artifact(None, None, None)


def _is_unified_plan(path: Path, payload: dict[str, Any]) -> bool:
    if "daily_scoreline_" in path.name:
        return False
    if str(payload.get("mode") or "").lower() == "sell_only":
        return False
    schema = str(payload.get("schema_version") or "")
    return (
        schema.startswith("jc-prematch-plan/")
        or any(isinstance(payload.get(key), list) for key in PLAN_LIST_FIELDS + EVALUATION_LIST_FIELDS)
        or isinstance(payload.get("plans"), list)
        or isinstance(payload.get("matches"), list)
        or isinstance(payload.get("plan"), dict)
    )


def select_plan_artifact(report_dir: Path, trade_day: date) -> Artifact:
    root = report_dir / "trade_plans"
    ranked: list[tuple[int, float, Path]] = []
    if not root.exists():
        return Artifact(None, None, None)
    for path in root.glob("*.json"):
        artifact = _load_artifact(path)
        if not artifact.payload or not _is_unified_plan(path, artifact.payload):
            continue
        payload = artifact.payload
        score = 0
        if path.name == "latest.json":
            score += 100
        if str(payload.get("schema_version") or "").startswith("jc-prematch-plan/"):
            score += 80
        if trade_day.isoformat() in path.name or str(payload.get("date") or payload.get("plan_date")) == trade_day.isoformat():
            score += 30
        if path.stem.startswith("auto_"):
            score += 10
        generated = max(
            _timestamp(payload.get("generated_at")),
            _timestamp(payload.get("created_at")),
            path.stat().st_mtime,
        )
        ranked.append((score, generated, path))
    return _load_artifact(max(ranked)[2]) if ranked else Artifact(None, None, None)


def select_model_artifact(data_dir: Path, trade_day: date) -> Artifact:
    root = data_dir / "model_snapshots"
    if not root.exists():
        return Artifact(None, None, None)
    ranked: list[tuple[int, float, Path]] = []
    for path in root.glob("*.json"):
        artifact = _load_artifact(path)
        if not artifact.payload:
            continue
        embedded_day = str(artifact.payload.get("date") or artifact.payload.get("prediction_date") or "")
        score = 20 if embedded_day == trade_day.isoformat() or trade_day.isoformat() in path.name else 0
        ranked.append((score, max(_timestamp(artifact.payload.get("generated_at")), path.stat().st_mtime), path))
    return _load_artifact(max(ranked)[2]) if ranked else Artifact(None, None, None)


def normalize_match(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(character for character in text if not unicodedata.combining(character))
    text = re.sub(r"\b(?:vs|v)\b\.?", " ", text, flags=re.IGNORECASE)
    return re.sub(r"[^a-zA-Z0-9]+", " ", text).lower().strip()


def match_equal(left: str, right: str) -> bool:
    return bool(normalize_match(left) and normalize_match(left) == normalize_match(right))


def _payload_match(payload: dict[str, Any]) -> str:
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    return str(payload.get("match") or payload.get("title") or event.get("title") or "")


def select_analysis_artifact(data_dir: Path, event: dict[str, Any]) -> Artifact:
    root = data_dir / "polymarket_events"
    slug = str(event.get("slug") or "")
    preferred = root / f"{slug.replace('-', '_')}_analysis.json" if slug else None
    artifact = _load_artifact(preferred)
    if artifact.payload is not None:
        return artifact
    title = str(event.get("title") or "")
    ranked: list[tuple[float, Path]] = []
    for path in root.glob("*_analysis.json"):
        candidate = _load_artifact(path)
        if candidate.payload and match_equal(_payload_match(candidate.payload), title):
            ranked.append((path.stat().st_mtime, path))
    return _load_artifact(max(ranked)[1]) if ranked else Artifact(None, None, None)


def select_snapshot_artifact(data_dir: Path, match_title: str) -> Artifact:
    paths = list((data_dir / "signal_snapshots").glob("**/binance_*.json"))
    paths.extend((data_dir / "binance_market_snapshots").glob("**/*.json"))
    ranked: list[tuple[float, Path]] = []
    target = normalize_match(match_title)
    for path in paths:
        parent_match = normalize_match(path.parent.name.replace("_", " "))
        if parent_match != target:
            candidate = _load_artifact(path)
            if not candidate.payload or not match_equal(str(candidate.payload.get("match") or ""), match_title):
                continue
            payload = candidate.payload
        else:
            payload = _load_artifact(path).payload
        if not payload:
            continue
        ranked.append((max(_timestamp(payload.get("ts")), path.stat().st_mtime), path))
    return _load_artifact(max(ranked)[1]) if ranked else Artifact(None, None, None)


def _event_from_record(record: dict[str, Any]) -> dict[str, Any]:
    event = record.get("event")
    return dict(event) if isinstance(event, dict) else dict(record)


def extract_daily_records(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not payload:
        return []
    rows = payload.get("results")
    if not isinstance(rows, list):
        rows = payload.get("events") or payload.get("matches") or []
    records: list[dict[str, Any]] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        event = _event_from_record(raw)
        if not (event.get("title") or event.get("match")):
            continue
        copied = dict(raw)
        copied["event"] = event
        if "leans" not in copied and isinstance(event.get("leans"), list):
            copied["leans"] = event["leans"]
        records.append(copied)
    return records


def event_kickoff(event: dict[str, Any]) -> datetime | None:
    return parse_datetime(event.get("start_time") or event.get("startTime") or event.get("kickoff"))


def upcoming_records(
    records: Iterable[dict[str, Any]],
    now: datetime,
    *,
    horizon_hours: float,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for record in records:
        kickoff = event_kickoff(_event_from_record(record))
        if kickoff is None:
            selected.append(record)
            continue
        hours = (kickoff - now.astimezone(timezone.utc)).total_seconds() / 3600.0
        if -0.25 <= hours <= horizon_hours:
            selected.append(record)
    return sorted(
        selected,
        key=lambda row: event_kickoff(_event_from_record(row)) or datetime.max.replace(tzinfo=timezone.utc),
    )


def prematch_records(
    records: Iterable[dict[str, Any]],
    now: datetime,
    *,
    minimum_minutes: float = 45,
    maximum_minutes: float = 90,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for record in records:
        kickoff = event_kickoff(_event_from_record(record))
        if kickoff is None:
            continue
        minutes = (kickoff - now.astimezone(timezone.utc)).total_seconds() / 60.0
        if minimum_minutes <= minutes <= maximum_minutes:
            selected.append(record)
    return sorted(selected, key=lambda row: event_kickoff(_event_from_record(row)) or now)


def _nested_plan_containers(payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    roots = [payload]
    for key in ("plan", "artifact", "prediction_plan"):
        if isinstance(payload.get(key), dict):
            roots.append(payload[key])
    containers: list[tuple[str, dict[str, Any]]] = []
    for root in roots:
        root_match = str(root.get("match") or payload.get("match") or "")
        containers.append((root_match, root))
        for key in ("plans", "matches"):
            for item in root.get(key) or []:
                if isinstance(item, dict):
                    containers.append((str(item.get("match") or item.get("title") or root_match), item))
    return containers


def _rows_for_match(
    payload: dict[str, Any] | None,
    fields: Iterable[str],
    match_title: str,
) -> list[dict[str, Any]]:
    if not payload:
        return []
    rows: list[dict[str, Any]] = []
    for container_match, container in _nested_plan_containers(payload):
        for field in fields:
            value = container.get(field)
            if isinstance(value, dict):
                nested = [
                    value[key]
                    for key in ("primary", "secondary", "main", "alternate")
                    if isinstance(value.get(key), dict)
                ]
                value = nested or [value]
            if not isinstance(value, list):
                continue
            for row in value:
                if not isinstance(row, dict):
                    continue
                row_match = str(row.get("match") or row.get("title") or container_match)
                if row_match in {"", "AUTO_MULTI_MATCH"} or match_equal(row_match, match_title):
                    rows.append(dict(row))
    return rows


def plan_view(payload: dict[str, Any] | None, match_title: str, now: datetime) -> dict[str, Any]:
    recommendations = _rows_for_match(payload, PLAN_LIST_FIELDS, match_title)
    recommendations = [
        row
        for row in recommendations
        if str(row.get("decision") or row.get("action") or "bet").lower()
        not in {"observe", "watch", "no_buy", "skip"}
    ]
    recommendations.sort(
        key=lambda row: (
            -int(_number(row.get("rank")) or 999),
            _number(row.get("signal_score")) or 0,
            _number(row.get("edge")) or -999,
        ),
        reverse=True,
    )
    evaluations = _rows_for_match(payload, EVALUATION_LIST_FIELDS, match_title)
    no_buy = _rows_for_match(payload, ("no_buy", "no_buys", "rejections"), match_title)
    wrapped = (payload or {}).get("plan") if isinstance((payload or {}).get("plan"), dict) else {}
    expires_at = parse_datetime((payload or {}).get("expires_at") or wrapped.get("expires_at"))
    stale = bool(expires_at and expires_at < now.astimezone(timezone.utc))
    completeness: list[dict[str, Any]] = []
    for _, container in _nested_plan_containers(payload or {}):
        direct = container.get("completeness_receipt")
        if isinstance(direct, dict):
            completeness.append(direct)
        completeness.extend(
            row
            for row in (container.get("completeness_receipts") or [])
            if isinstance(row, dict)
        )
    return {
        "recommendations": [] if stale else recommendations,
        "evaluations": evaluations,
        "no_buy": no_buy,
        "stale": stale,
        "schema_version": (payload or {}).get("schema_version") or wrapped.get("schema_version"),
        "analysis_claim": (
            (payload or {}).get("analysis_claim")
            or (payload or {}).get("analysis_status")
            or wrapped.get("analysis_claim")
            or wrapped.get("analysis_status")
        ),
        "completeness_receipts": completeness,
    }


def _find_model_row(payload: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any] | None:
    if not payload:
        return None
    home = normalize_match(str(event.get("home") or ""))
    away = normalize_match(str(event.get("away") or ""))
    title = str(event.get("title") or "")
    rows = payload.get("match_predictions") or payload.get("predictions") or payload.get("matches") or []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if match_equal(str(row.get("match") or row.get("title") or ""), title):
            return dict(row)
        row_home = normalize_match(str(row.get("home") or row.get("team_a") or ""))
        row_away = normalize_match(str(row.get("away") or row.get("team_b") or ""))
        if home and away and {(row_home, row_away), (row_away, row_home)} & {(home, away), (away, home)}:
            return dict(row)
    return None


def _find_scoreline_row(payload: dict[str, Any] | None, match_title: str) -> dict[str, Any] | None:
    if not payload:
        return None
    for row in payload.get("matches") or payload.get("evaluations") or []:
        if isinstance(row, dict) and match_equal(str(row.get("match") or row.get("title") or ""), match_title):
            return dict(row)
    return None


def _outcomes(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not snapshot:
        return []
    raw = snapshot.get("outcomes") or snapshot.get("markets") or []
    if isinstance(raw, dict):
        return [
            {"token_id": token, **value}
            for token, value in raw.items()
            if isinstance(value, dict)
        ]
    return [dict(value) for value in raw if isinstance(value, dict)]


def _family(row: dict[str, Any]) -> str:
    raw = str(
        row.get("semantic_market_type")
        or row.get("market_family")
        or row.get("market_type")
        or row.get("type")
        or ""
    ).lower()
    context = " ".join(
        str(row.get(key) or "")
        for key in ("topic_title", "topic_question", "market_title", "question", "period")
    ).lower()
    if raw in {"moneyline", "1x2"} and any(term in context for term in ("halftime", "half time", "半场")):
        return "halftime_moneyline"
    aliases = {
        "advance": "team_to_advance",
        "to_advance": "team_to_advance",
        "score": "exact_score",
        "scoreline": "exact_score",
        "over_under": "total",
        "both_teams_to_score": "btts",
        "halftime": "halftime_moneyline",
        "handicap": "spread",
        "corner": "corners",
        "first_goal": "first_to_score",
    }
    if raw in FAMILY_CN:
        return raw
    if raw in aliases:
        return aliases[raw]
    if "advance" in context or "晋级" in context:
        return "team_to_advance"
    if "exact score" in context or "比分" in context:
        return "exact_score"
    if "both teams" in context or "btts" in context or "双方" in context:
        return "btts"
    if "corner" in context or "角球" in context:
        return "corners"
    if "first to score" in context or "率先进球" in context:
        return "first_to_score"
    if "spread" in context or "handicap" in context or "让球" in context:
        return "spread"
    if "over" in context or "under" in context or "总进球" in context:
        return "total"
    return raw or "unknown"


def completeness_receipt(
    snapshot: dict[str, Any] | None,
    upstream_receipts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    buttons = _outcomes(snapshot)
    for receipt in upstream_receipts or []:
        if not isinstance(receipt, dict):
            continue
        for button in receipt.get("actual_buttons") or []:
            if isinstance(button, dict):
                buttons.append(dict(button))
    deduped: dict[str, dict[str, Any]] = {}
    for index, button in enumerate(buttons):
        key = str(
            button.get("token_id")
            or button.get("tokenId")
            or "|".join(
                str(button.get(field) or "")
                for field in ("market_id", "market_title", "outcome")
            )
            or index
        )
        deduped[key] = button
    family_rows: list[dict[str, Any]] = []
    for family, label, expected in EXPECTED_FAMILIES:
        rows = [row for row in deduped.values() if _family(row) == family]
        priced = [
            row
            for row in rows
            if _number(row.get("live_price", row.get("price"))) is not None
            and _number(row.get("liquidity")) is not None
        ]
        missing: list[str] = []
        if len(rows) < expected:
            missing.append(f"缺少{expected - len(rows)}项")
        if len(priced) < len(rows):
            missing.append(f"{len(rows) - len(priced)}项缺实时价或流动性")
        family_rows.append(
            {
                "family": family,
                "label": label,
                "expected": expected,
                "actual": len(rows),
                "priced": len(priced),
                "complete": len(rows) >= expected and len(priced) == len(rows),
                "missing_reason": "；".join(missing) if missing else None,
            }
        )
    complete = all(row["complete"] for row in family_rows)
    return {
        "called": snapshot is not None or bool(upstream_receipts),
        "families": family_rows,
        "expected_button_count": sum(expected for _, _, expected in EXPECTED_FAMILIES),
        "actual_button_count": len(deduped),
        "priced_button_count": sum(
            1
            for row in deduped.values()
            if _number(row.get("live_price", row.get("price"))) is not None
            and _number(row.get("liquidity")) is not None
        ),
        "complete": complete,
        "claim": "完整分析" if complete else "部分分析，不得称完整分析",
    }


def _money(value: Any) -> str:
    amount = _number(value) or 0.0
    if abs(amount) >= 1_000_000:
        return f"${amount / 1_000_000:.2f} 百万"
    if abs(amount) >= 1_000:
        return f"${amount / 1_000:.1f} 千"
    return f"${amount:.0f}"


def _all_holders(event: dict[str, Any]) -> list[dict[str, Any]]:
    holders: list[dict[str, Any]] = []
    for market in event.get("markets") or []:
        if not isinstance(market, dict):
            continue
        for outcome in market.get("outcomes") or []:
            if not isinstance(outcome, dict):
                continue
            for holder in outcome.get("top_holders") or []:
                if isinstance(holder, dict):
                    copied = dict(holder)
                    copied["_market"] = market.get("group_item") or market.get("question")
                    copied["_outcome"] = outcome.get("name")
                    holders.append(copied)
    return holders


def _masked_wallet(value: Any) -> str:
    wallet = str(value or "")
    return f"{wallet[:6]}…{wallet[-4:]}" if len(wallet) > 12 else wallet or "未知地址"


def whale_summary(event: dict[str, Any], leans: list[dict[str, Any]]) -> str:
    holders = _all_holders(event)
    smart = [
        holder
        for holder in holders
        if str(holder.get("profile_class") or "").strip().lower() in SMART_CLASSES
    ]
    unknown = [
        holder
        for holder in holders
        if str(holder.get("profile_class") or "unknown").strip().lower() == "unknown"
    ]
    directional = [
        holder
        for holder in holders
        if str(holder.get("profile_class") or "").strip().lower() == "directional_whale"
    ]
    parts: list[str] = []
    if leans:
        top = max(leans, key=lambda row: _number(row.get("lean_score")) or 0)
        smart_usd = _number(top.get("smart_money_usd")) or 0
        prefix = "已验证聪明钱倾向" if smart_usd > 0 and smart else "大额持仓倾向"
        parts.append(
            f"{prefix}：{translate_text(top.get('market_title') or '')} "
            f"{translate_text(top.get('outcome') or '')}，顺向 {_money(top.get('directional_usd'))}，"
            f"逆向 {_money(top.get('opp_directional_usd'))}"
        )
    if smart:
        unique: dict[str, dict[str, Any]] = {}
        for holder in smart:
            unique[str(holder.get("wallet") or holder.get("proxyWallet") or id(holder))] = holder
        examples = []
        for holder in sorted(unique.values(), key=lambda row: _number(row.get("usd")) or 0, reverse=True)[:2]:
            win_lb = _number(
                holder.get("winrate_wilson_lower")
                or holder.get("wilson_lower_bound")
                or holder.get("win_rate_lower_bound")
            )
            roi = _number(holder.get("roi") or holder.get("reconstructed_roi"))
            metrics = []
            if win_lb is not None:
                metrics.append(f"胜率下界 {win_lb:.1%}")
            if roi is not None:
                metrics.append(f"重建回报率 {roi:.1%}")
            examples.append(
                f"{_masked_wallet(holder.get('wallet') or holder.get('proxyWallet'))}"
                + (f"（{'，'.join(metrics)}）" if metrics else "（画像已确认，指标未齐）")
            )
        parts.append(f"可信钱包：{len(unique)} 个；" + "、".join(examples))
    else:
        parts.append("可信钱包：未发现画像已确认的聪明钱")
    if directional:
        parts.append(f"方向型巨鲸 {len(directional)} 条持仓，合计 {_money(sum(_number(row.get('usd')) or 0 for row in directional))}")
    if unknown:
        parts.append(
            f"unknown 钱包 {len(unknown)} 条，合计 {_money(sum(_number(row.get('usd')) or 0 for row in unknown))}，"
            "仅记为未分类持仓，不称聪明钱"
        )
    if not holders and not leans:
        return "巨鲸与钱包画像缺失，不能据此判断方向。"
    return "；".join(parts) + "。"


def _percent(value: Any) -> str:
    number = _number(value)
    return "缺失" if number is None else f"{number:.1%}"


def _uncertainty(value: Any) -> str:
    if not isinstance(value, dict):
        return "未量化（降级）"
    interval = value.get("confidence_interval") or value.get("prediction_interval")
    stddev = _number(value.get("probability_stddev") or value.get("stddev"))
    if isinstance(interval, (list, tuple)) and len(interval) >= 2:
        return f"区间 {_percent(interval[0])}–{_percent(interval[1])}"
    if stddev is not None:
        return f"标准差 {stddev:.1%}"
    reasons = value.get("reasons") or []
    return "未量化（" + ("；".join(_reason_cn(reason) for reason in reasons[:2]) or "上游未提供") + "）"


def _reason_cn(value: Any) -> str:
    raw = str(value or "").strip()
    mapping = {
        "analysis_unavailable": "巨鲸分析缺失",
        "model_missing": "模型缺失",
        "model_artifact_not_called": "模型 artifact 未调用",
        "model_source_did_not_report_uncertainty": "模型源未报告不确定度",
        "market_family_not_returned": "市场族未返回",
        "market_snapshot_not_called": "盘口快照未调用",
        "live_price_missing": "实时价缺失",
        "liquidity_missing": "流动性缺失",
        "wallet_profile_unknown": "钱包画像未知",
        "smart_money_usd_zero": "已验证聪明钱金额为零",
        "side_not_found": "未找到同市场同方向证据",
    }
    if raw in mapping:
        return mapping[raw]
    localized = translate_text(raw.replace("_", " "))
    if re.search(r"[A-Za-z]{4,}", localized):
        return f"上游原因代码 {raw}"
    return localized or "未说明"


def _market_cn(value: Any) -> str:
    raw = str(value or "")
    return FAMILY_CN.get(raw, translate_text(raw) or "未标注玩法")


def pick_text(row: dict[str, Any]) -> str:
    market = _market_cn(row.get("semantic_market_type") or row.get("market_type"))
    line = row.get("line")
    handicap = row.get("market_title") or (f"{line:g}" if isinstance(line, (int, float)) else line) or "无让球"
    outcome = translate_text(row.get("outcome") or row.get("side") or "未标注")
    fair = row.get("risk_adjusted_fair_probability", row.get("fair_probability"))
    breakeven = row.get("breakeven", row.get("market_breakeven_probability", row.get("price")))
    edge = row.get("net_probability_edge")
    edge_label = "净概率 edge"
    if edge is None:
        edge = row.get("edge")
        edge_label = "净 edge"
    return (
        f"玩法：{market}｜盘口：{translate_text(handicap)}｜选项：{outcome}；"
        f"当前价 {_percent(row.get('price'))}，模型公允价 {_percent(fair)}，"
        f"盈亏平衡 {_percent(breakeven)}，{edge_label} {_percent(edge)}，"
        f"不确定度 {_uncertainty(row.get('uncertainty'))}"
    )


def model_summary(
    view: dict[str, Any],
    model_row: dict[str, Any] | None,
    scoreline_row: dict[str, Any] | None,
) -> str:
    rows = view["recommendations"] + view["evaluations"]
    row = next((candidate for candidate in rows if _number(candidate.get("fair_probability")) is not None), None)
    if row:
        return (
            f"模型公允概率 {_percent(row.get('fair_probability'))}；"
            f"市场/含成本盈亏平衡 {_percent(row.get('breakeven', row.get('price')))}；"
            f"edge {_percent(row.get('net_probability_edge', row.get('edge')))}；"
            f"不确定度 {_uncertainty(row.get('uncertainty'))}。"
        )
    if model_row:
        home = model_row.get("p_home", model_row.get("p_a_win"))
        draw = model_row.get("p_draw")
        away = model_row.get("p_away", model_row.get("p_b_win"))
        if any(_number(value) is not None for value in (home, draw, away)):
            return (
                f"独立模型胜/平/负：{_percent(home)} / {_percent(draw)} / {_percent(away)}；"
                f"edge 需结合逐项实时价计算；不确定度 {_uncertainty(model_row)}。"
            )
    if scoreline_row:
        final_pick = scoreline_row.get("final_pick_score") or scoreline_row.get("predicted_scores")
        if final_pick:
            return f"比分评估首选 {translate_text(final_pick)}；未取得可核验公允概率/edge，不作为下注依据。"
    return "模型公允价、概率、edge 均缺失；不确定度未量化，降级观望。"


def receipt_text(receipt: dict[str, Any]) -> str:
    family_parts = [
        f"{row['label']} {row['priced']}/{row['expected']}"
        for row in receipt["families"]
    ]
    return (
        f"{receipt['claim']}；逐项实时报价+流动性 "
        f"{receipt['priced_button_count']}/{receipt['expected_button_count']}；"
        + "、".join(family_parts)
        + "。"
    )


def _no_buy_text(view: dict[str, Any], receipt: dict[str, Any]) -> str:
    reasons = []
    for row in view["no_buy"][:3]:
        reason = row.get("reason") or row.get("decision_reason") or row.get("decision_reasons")
        if isinstance(reason, list):
            reason = "；".join(_reason_cn(item) for item in reason)
        reasons.append(f"{translate_text(row.get('outcome') or row.get('market_title') or '该项')}：{_reason_cn(reason)}")
    if view["stale"]:
        reasons.insert(0, "统一计划已过期，不沿用旧推荐")
    if not receipt["complete"]:
        reasons.append("未逐项取得全部报价与流动性，不得宣称完整分析")
    if not reasons:
        reasons.append("未提供明确不买清单；保持人工复核")
    return "；".join(reasons[:4]) + "。"


def _source_line(name: str, artifact: Artifact, root: Path) -> str:
    if not artifact.available:
        return f"{name}：缺失"
    try:
        path = artifact.path.relative_to(root) if artifact.path else None
    except ValueError:
        path = artifact.path
    digest = (artifact.digest or "").split(":", 1)[-1][:10]
    return f"{name}：{path}（{digest}）"


def _event_title_cn(event: dict[str, Any]) -> str:
    title = str(event.get("title") or event.get("match") or "未命名比赛")
    return translate_match_title(title).replace(" vs. ", " 对阵 ").replace(" vs ", " 对阵 ")


def _kickoff_cn(event: dict[str, Any]) -> str:
    kickoff = event_kickoff(event)
    if not kickoff:
        return "开赛时间缺失"
    return kickoff.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M（北京时间）")


def build_match_summary(
    record: dict[str, Any],
    *,
    data_dir: Path,
    report_dir: Path,
    daily_artifact: Artifact,
    plan_artifact: Artifact,
    model_artifact: Artifact,
    scoreline_artifact: Artifact,
    now: datetime,
    skill_root: Path,
) -> dict[str, Any]:
    event = _event_from_record(record)
    title = str(event.get("title") or event.get("match") or "")
    analysis_artifact = select_analysis_artifact(data_dir, event)
    snapshot_artifact = select_snapshot_artifact(data_dir, title)
    analysis_event = analysis_artifact.payload or event
    if isinstance(analysis_event.get("event"), dict):
        analysis_event = analysis_event["event"]
    leans = [
        dict(row)
        for row in (record.get("leans") or analysis_event.get("leans") or [])
        if isinstance(row, dict)
    ]
    view = plan_view(plan_artifact.payload, title, now)
    model_row = _find_model_row(model_artifact.payload, event)
    scoreline_row = _find_scoreline_row(scoreline_artifact.payload, title)
    receipt = completeness_receipt(
        snapshot_artifact.payload,
        [row for row in view["completeness_receipts"] if isinstance(row, dict)],
    )
    recommendations = view["recommendations"]
    primary = pick_text(recommendations[0]) if recommendations else "观望：统一计划没有当前有效的主推荐。"
    secondary = pick_text(recommendations[1]) if len(recommendations) > 1 else "观望：没有满足证据门槛的次推荐。"
    sources = [
        _source_line("每日 Polymarket", daily_artifact, skill_root),
        _source_line("巨鲸分析", analysis_artifact, skill_root),
        _source_line("Binance 快照", snapshot_artifact, skill_root),
        _source_line("统一计划", plan_artifact, skill_root),
        _source_line("独立模型", model_artifact, skill_root),
        _source_line("比分评估", scoreline_artifact, skill_root),
    ]
    structured = {
        "match": title,
        "event": event,
        "leans": leans,
        "analysis": analysis_event,
        "snapshot": snapshot_artifact.payload,
        "plan_view": view,
        "model_row": model_row,
        "scoreline_row": scoreline_row,
        "receipt": receipt,
    }
    return {
        "key": str(event.get("slug") or normalize_match(title).replace(" ", "-")),
        "title": _event_title_cn(event),
        "kickoff": _kickoff_cn(event),
        "kickoff_dt": event_kickoff(event),
        "whale": whale_summary(analysis_event, leans),
        "model": model_summary(view, model_row, scoreline_row),
        "receipt": receipt_text(receipt),
        "primary": primary,
        "secondary": secondary,
        "no_buy": _no_buy_text(view, receipt),
        "sources": "；".join(sources),
        "fingerprint": _sha256(structured),
        "complete": receipt["complete"],
    }


def _match_element(summary: dict[str, Any], index: int) -> dict[str, Any]:
    content = "\n".join(
        [
            f"**{index}. {summary['title']}**",
            f"开赛：{summary['kickoff']}",
            f"**巨鲸/可信钱包**：{summary['whale']}",
            f"**模型、公允价与不确定度**：{summary['model']}",
            f"**完整市场 receipt**：{summary['receipt']}",
            f"**主推荐**：{summary['primary']}",
            f"**次推荐**：{summary['secondary']}",
            f"**不买理由**：{summary['no_buy']}",
            "**执行边界**：仅预测/观望，非自动下单。",
            f"**来源 receipt**：{summary['sources']}",
        ]
    )
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def build_card(
    *,
    title: str,
    trade_day: date,
    now: datetime,
    summaries: list[dict[str, Any]],
    event_id: str,
    llm_summary: str | None = None,
    insufficient_reason: str | None = None,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"北京时间 {now.astimezone(SHANGHAI).strftime('%Y-%m-%d %H:%M')}｜"
                    f"交易日 {trade_day.isoformat()}｜**仅预测/观望，非自动下单**"
                ),
            },
        }
    ]
    if llm_summary:
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**白鹿每日摘要**：{llm_summary}"},
            }
        )
    if insufficient_reason:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**数据不足/观望**：{insufficient_reason}。"
                        "未虚构概率、edge、钱包画像或市场报价。"
                    ),
                },
            }
        )
    for index, summary in enumerate(summaries, 1):
        elements.append({"tag": "hr"})
        elements.append(_match_element(summary, index))
    elements.extend(
        [
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"事件 ID：{event_id}｜成功回执前由持久 outbox 重试。",
                    }
                ],
            },
        ]
    )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": "blue" if summaries and all(summary["complete"] for summary in summaries) else "orange",
                "title": {"tag": "plain_text", "content": title[:100]},
            },
            "elements": elements,
        },
    }


DAILY_LLM_SYSTEM = (
    "你是世界杯每日预测摘要器。只根据输入的结构化硬数据，用简体中文写不超过120字的一段摘要。"
    "不得新增数字、不得补全缺失概率、不得把 unknown 钱包称为聪明钱、不得新增下注建议。"
    "若证据不足必须写观望。只输出正文，不要 Markdown。"
)


def daily_llm_summary(summaries: list[dict[str, Any]], env: dict[str, str]) -> str | None:
    if not summaries:
        return None
    prompt = "\n".join(
        f"{summary['title']}；{summary['model']}；主推荐 {summary['primary']}；完整性 {summary['receipt']}"
        for summary in summaries
    )
    result = call_daily_llm(prompt, env, system=DAILY_LLM_SYSTEM, timeout=20)
    if not result:
        return None
    cleaned = re.sub(r"[*#`]+", "", result).strip()
    source_numbers = set(re.findall(r"[-+]?\d+(?:\.\d+)?%?", prompt))
    output_numbers = set(re.findall(r"[-+]?\d+(?:\.\d+)?%?", cleaned))
    forbidden_claims = ("必胜", "稳赚", "保证盈利", "自动下单", "立即下注", "加仓")
    if not output_numbers.issubset(source_numbers) or any(claim in cleaned for claim in forbidden_claims):
        print("白鹿每日摘要未通过硬数据校验，已降级为结构化内容。", file=sys.stderr)
        return None
    return cleaned[:500] if cleaned else None


def maybe_run_read_only_scan(
    skill_root: Path,
    trade_day: date,
    *,
    data_dir: Path,
    report_dir: Path,
    timeout: int,
) -> bool:
    """Refresh public analysis artifacts without push or execution flags."""
    command = [
        sys.executable,
        str(skill_root / "scripts" / "daily_world_cup_scan.py"),
        "--date",
        trade_day.isoformat(),
        "--days",
        "2",
        "--limit",
        "20",
        "--with-profiles",
        "--data-dir",
        str(data_dir),
        "--report-dir",
        str(report_dir),
    ]
    print("每日 artifact 缺失，触发只读数据扫描（不推送、不下单）。")
    try:
        completed = subprocess.run(
            command,
            cwd=skill_root / "scripts",
            check=False,
            capture_output=True,
            text=True,
            timeout=max(30, timeout),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"只读扫描失败：{type(exc).__name__}", file=sys.stderr)
        return False
    if completed.returncode != 0:
        print(f"只读扫描失败，退出码 {completed.returncode}", file=sys.stderr)
        return False
    print("只读扫描完成。")
    return True


def _scoreline_artifact(report_dir: Path, trade_day: date) -> Artifact:
    return select_dated_artifact(
        report_dir / "trade_plans",
        "daily_scoreline_",
        trade_day,
        max_lookback_days=2,
    )


def _parse_now(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(timezone.utc)


def _empty_fingerprint(trade_day: date, daily: Artifact) -> str:
    return _sha256(
        {
            "trade_day": trade_day.isoformat(),
            "daily_digest": daily.digest,
            "status": "数据不足/观望",
        }
    )


def _unified_refresh_report(
    report: dict[str, Any],
    now: datetime,
    minimum_minutes: float,
    maximum_minutes: float,
) -> dict[str, Any]:
    selected = []
    for match in report.get("matches") or []:
        kickoff = parse_datetime(match.get("kickoff_at"))
        if kickoff is None:
            continue
        minutes = (kickoff - now).total_seconds() / 60.0
        if minimum_minutes <= minutes <= maximum_minutes:
            selected.append(match)
    filtered = dict(report)
    filtered["matches"] = selected
    return filtered


def run_unified_artifact(
    args: argparse.Namespace,
    *,
    report_dir: Path,
    outbox: Path,
    trade_day: date,
    now: datetime,
) -> int | None:
    """Queue every deterministic page from the manual-only prediction artifact."""
    report = load_current_report(report_dir, trade_day.isoformat())
    if report is None:
        return None
    selected_report = (
        report
        if args.mode == "daily"
        else _unified_refresh_report(
            report,
            now,
            args.refresh_min_minutes,
            args.refresh_max_minutes,
        )
    )
    if args.mode == "refresh" and not selected_report.get("matches"):
        print("统一 prediction artifact 中没有距离开赛窗口内的比赛；不推送。")
        return 0
    pages = render_report_pages(
        selected_report,
        include_daily_overview=args.mode == "daily",
        items_per_page=args.items_per_card,
    )
    if args.dry_run:
        print(json.dumps(
            [{"msg_type": "interactive", "card": page.payload} for page in pages],
            ensure_ascii=False,
            indent=2,
        ))
        return 0
    queued_count = 0
    for page in pages:
        match_key = page.match_id or "daily"
        page_key = f"{page.page_kind}-{page.page_index}"
        artifact_hash = _sha256({
            "report": report["artifact_hash"],
            "match_id": page.match_id,
            "page_kind": page.page_kind,
            "page_index": page.page_index,
            "outcome_ids": page.outcome_ids,
            "payload": page.payload,
        })
        event_id = (
            f"prediction:{args.mode}:{trade_day.isoformat()}:{match_key}:"
            f"{page_key}:{artifact_hash[-16:]}"
        )
        payload = {"msg_type": "interactive", "card": page.payload}
        queued = enqueue_if_changed(
            outbox,
            event_id=event_id,
            event_type="daily_prediction" if args.mode == "daily" else "prematch_refresh",
            payload=payload,
            dedupe_key=(
                f"prediction:{args.mode}:{trade_day.isoformat()}:"
                f"{match_key}:{page_key}"
            ),
            artifact_hash=artifact_hash,
            force=args.force,
        )
        queued_count += int(queued)
    print(
        f"统一预测卡片：共 {len(pages)} 页，新增 {queued_count} 页；"
        "未变化页面已按页去重。"
    )
    return 0


def run(args: argparse.Namespace) -> int:
    skill_root = args.skill_root.resolve()
    data_dir = (args.data_dir or skill_root / "data").resolve()
    report_dir = (args.report_dir or skill_root / "reports").resolve()
    outbox = (args.outbox or data_dir / "ops" / "notification_outbox.sqlite3").resolve()
    env_path = (args.env or skill_root / ".env").resolve()
    env = load_env(env_path)
    now = _parse_now(args.now)
    trade_day = date.fromisoformat(args.date) if args.date else shanghai_day(now)
    unified_result = run_unified_artifact(
        args,
        report_dir=report_dir,
        outbox=outbox,
        trade_day=trade_day,
        now=now,
    )
    if unified_result is not None:
        return unified_result
    if not args.legacy_artifacts:
        print(
            "未找到统一 manual-only prediction artifact；不读取旧 trade plan，"
            "不推送可能漂移的降级卡片。"
        )
        return 0

    daily = select_dated_artifact(
        data_dir / "polymarket_events",
        "daily_",
        trade_day,
        max_lookback_days=args.max_lookback_days,
    )
    records = extract_daily_records(daily.payload)
    if args.scan_if_missing and not records:
        maybe_run_read_only_scan(
            skill_root,
            trade_day,
            data_dir=data_dir,
            report_dir=report_dir,
            timeout=args.scan_timeout,
        )
        daily = select_dated_artifact(
            data_dir / "polymarket_events",
            "daily_",
            trade_day,
            max_lookback_days=args.max_lookback_days,
        )
        records = extract_daily_records(daily.payload)

    plan = select_plan_artifact(report_dir, trade_day)
    model = select_model_artifact(data_dir, trade_day)
    scoreline = _scoreline_artifact(report_dir, trade_day)
    selected = (
        upcoming_records(records, now, horizon_hours=args.horizon_hours)
        if args.mode == "daily"
        else prematch_records(
            records,
            now,
            minimum_minutes=args.refresh_min_minutes,
            maximum_minutes=args.refresh_max_minutes,
        )
    )

    if args.mode == "refresh" and not selected:
        print("当前没有距离开赛 45–90 分钟的比赛；不推送。")
        if not records:
            print("数据不足/观望：未找到可用 daily artifact。")
        return 0

    summaries = [
        build_match_summary(
            record,
            data_dir=data_dir,
            report_dir=report_dir,
            daily_artifact=daily,
            plan_artifact=plan,
            model_artifact=model,
            scoreline_artifact=scoreline,
            now=now,
            skill_root=skill_root,
        )
        for record in selected
    ]
    if args.mode == "daily":
        fingerprint = _sha256(
            {
                "trade_day": trade_day.isoformat(),
                "summaries": [summary["fingerprint"] for summary in summaries],
                "status": "ok" if summaries else "数据不足/观望",
            }
        )
        event_id = f"daily-prediction:{trade_day.isoformat()}:{fingerprint[-16:]}"
        llm = None if args.no_llm else daily_llm_summary(summaries, env)
        card = build_card(
            title=f"世界杯每日预测总览｜{trade_day.isoformat()}",
            trade_day=trade_day,
            now=now,
            summaries=summaries,
            event_id=event_id,
            llm_summary=llm,
            insufficient_reason=None if summaries else "没有找到交易日内可核验的近期比赛 artifact",
        )
        if args.dry_run:
            print(json.dumps(card, ensure_ascii=False, indent=2))
            return 0
        queued = enqueue_if_changed(
            outbox,
            event_id=event_id,
            event_type="daily_prediction",
            payload=card,
            dedupe_key=f"daily-prediction:{trade_day.isoformat()}",
            artifact_hash=fingerprint if summaries else _empty_fingerprint(trade_day, daily),
            force=args.force,
        )
        print(f"每日预测：{'已写入 outbox' if queued else 'artifact 未变化，已去重'}（{event_id}）")
        return 0

    queued_count = 0
    for summary in summaries:
        fingerprint = summary["fingerprint"]
        event_id = f"prematch-refresh:{summary['key']}:{fingerprint[-16:]}"
        card = build_card(
            title=f"赛前预测刷新｜{summary['title']}",
            trade_day=trade_day,
            now=now,
            summaries=[summary],
            event_id=event_id,
        )
        if args.dry_run:
            print(json.dumps(card, ensure_ascii=False, indent=2))
            continue
        queued = enqueue_if_changed(
            outbox,
            event_id=event_id,
            event_type="prematch_refresh",
            payload=card,
            dedupe_key=f"prematch-refresh:{summary['key']}",
            artifact_hash=fingerprint,
            force=args.force,
        )
        if queued:
            queued_count += 1
            print(f"{summary['title']}：artifact 已变化，写入 outbox。")
        else:
            print(f"{summary['title']}：artifact 未变化，跳过推送。")
    if args.dry_run:
        return 0
    print(f"赛前刷新：新增 {queued_count} 个事件。")
    return 0


def default_skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    root = default_skill_root()
    parser = argparse.ArgumentParser(description="每日预测/赛前刷新卡片编排（仅预测，不下单）")
    parser.add_argument("--mode", choices=["daily", "refresh"], default="daily")
    parser.add_argument("--date", help="Asia/Shanghai 交易日 YYYY-MM-DD")
    parser.add_argument("--now", help="测试/回放时间；ISO-8601，缺省为当前时间")
    parser.add_argument("--skill-root", type=Path, default=root)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--report-dir", type=Path)
    parser.add_argument("--outbox", type=Path)
    parser.add_argument("--env", type=Path)
    parser.add_argument("--max-lookback-days", type=int, default=2)
    parser.add_argument("--horizon-hours", type=float, default=36)
    parser.add_argument("--refresh-min-minutes", type=float, default=45)
    parser.add_argument("--refresh-max-minutes", type=float, default=90)
    parser.add_argument("--scan-if-missing", action="store_true")
    parser.add_argument("--scan-timeout", type=int, default=240)
    parser.add_argument("--no-llm", action="store_true", help="关闭每日白鹿摘要，仅保留确定性硬数据")
    parser.add_argument("--items-per-card", type=int, default=6, help="统一矩阵每张卡的最大 outcome 数")
    parser.add_argument(
        "--legacy-artifacts",
        action="store_true",
        help="仅人工兼容排障；统一 artifact 缺失时才允许旧卡片路径",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="忽略 dedupe；仅人工排障使用")
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
