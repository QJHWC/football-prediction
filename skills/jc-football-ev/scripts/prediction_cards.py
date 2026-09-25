#!/usr/bin/env python3
"""Render unified manual prediction artifacts into lossless Feishu card pages."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class CardPage:
    payload: dict[str, Any]
    match_id: str | None
    outcome_ids: tuple[str, ...]
    page_index: int
    page_total: int
    page_kind: str


def load_current_report(report_dir: Path, trade_day: str) -> dict[str, Any] | None:
    path = report_dir / "prediction_reports" / trade_day / "current_report.json"
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema_version") != "jc-manual-prediction-report/v1":
        raise ValueError("unsupported prediction report schema")
    policy = payload.get("execution_policy") or {}
    if policy.get("non_executable") is not True or policy.get("real_money_enabled") is not False:
        raise ValueError("prediction report is not safely manual-only")
    return payload


def _hash(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _div(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _card(title: str, elements: list[dict[str, Any]], color: str = "blue") -> dict[str, Any]:
    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": color,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }


def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _short(value: Any, length: int = 18) -> str:
    text = str(value or "—")
    return text if len(text) <= length else f"{text[:length]}…"


def deterministic_summary(match: dict[str, Any]) -> str:
    top = match.get("top_recommendations") or []
    if top:
        names = "、".join(str(row.get("name_zh") or "未命名") for row in top)
        return f"当前可手动核查的优先项为{names}。所有金额仅供手动参考，仍须核对现场盘口与结算规则。"
    return "当前没有通过数据新鲜度、流动性、独立模型和正期望联合门槛的手动候选，建议仅观察。"


def validate_llm_summary(source_text: str, output: str) -> bool:
    """LLM is allowed to add one Chinese prose paragraph, never structured facts."""
    if not output or len(output) > 500 or "\n" in output:
        return False
    if re.search(r"[A-Za-z`*_#<>{}\[\]]", output):
        return False
    if any(term in output for term in ("稳赚", "必胜", "保本", "直接下单", "自动买入")):
        return False
    source_numbers = set(re.findall(r"\d+(?:\.\d+)?", source_text))
    output_numbers = set(re.findall(r"\d+(?:\.\d+)?", output))
    return output_numbers.issubset(source_numbers)


def _outcome_text(row: dict[str, Any]) -> str:
    reasons = ",".join(row.get("reason_for_not_buyable") or []) or "无"
    identity = f"{_short(row.get('market_id'))}/{_short(row.get('token_id'))}"
    return (
        f"**{row['name_zh']}**｜{row['venue']}｜{row['market_type']}\n"
        f"状态 {row['availability']}｜等级 {row['recommendation_level']}｜可手动 {str(row['manual_actionable']).lower()}\n"
        f"line {_fmt(row.get('line'))}｜价格 {_fmt(row.get('real_price'))}｜市场概率 {_fmt(row.get('market_probability'))}"
        f"｜公平概率 {_fmt(row.get('fair_probability'))}｜edge {_fmt(row.get('edge'))}｜EV {_fmt(row.get('ev'))}\n"
        f"流动性 {_fmt(row.get('liquidity'), 1)}｜时间 {_short(row.get('price_timestamp'), 25)}｜ID {identity}\n"
        f"不可买原因 {reasons}"
    )


def _top_text(rows: Iterable[dict[str, Any]]) -> str:
    items = list(rows)
    if not items:
        return "Top 3：无；没有候选通过全部门槛。"
    lines = ["Top 3："]
    for index, row in enumerate(items[:3], 1):
        lines.append(
            f"{index}. {row['name_zh']}｜{row['venue']}｜等级 {row['recommendation_level']}"
            f"｜edge {_fmt(row.get('edge'))}｜手动参考 {row['manual_stake_reference']['suggested_amount']}"
            f" {row['manual_stake_reference']['currency']}"
        )
    return "\n".join(lines)


def _chunks(rows: list[dict[str, Any]], size: int) -> Iterable[list[dict[str, Any]]]:
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def render_match_pages(
    report: dict[str, Any],
    match: dict[str, Any],
    *,
    items_per_page: int = 6,
    llm_summary: str | None = None,
) -> list[CardPage]:
    if items_per_page < 1:
        raise ValueError("items_per_page must be positive")
    source_summary = deterministic_summary(match)
    summary = llm_summary if llm_summary and validate_llm_summary(source_summary, llm_summary) else source_summary
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    family_order = [row["market_type"] for row in match.get("coverage") or []]
    for family in family_order:
        rows = [row for row in match["market_matrix"] if row["market_type"] == family]
        for chunk in _chunks(rows, items_per_page):
            groups.append((family, chunk))
    extra = [
        row for row in match["market_matrix"]
        if row["market_type"] not in set(family_order)
    ]
    for chunk in _chunks(extra, items_per_page):
        groups.append(("unmapped_actual", chunk))
    page_total = 1 + len(groups)
    coverage_ok = match["integrity"]["coverage_complete"]
    overview = _card(
        f"每场预测｜{match['title']}",
        [
            _div(
                f"比赛状态：{match['status']}\n数据时间：{match['data_as_of']}\n"
                f"工件：{_short(report['artifact_hash'], 28)}\n"
                f"完整性：{'通过' if coverage_ok else '失败'}｜矩阵 {match['integrity']['outcome_count']} 项"
            ),
            _div(_top_text(match.get("top_recommendations") or [])),
            _div("主要风险：\n" + "\n".join(f"• {item}" for item in match.get("major_risks") or ["无"])),
            _div(f"中文摘要：{summary}"),
            _div(f"第 1/{page_total} 页｜item count 0｜总项数 {match['integrity']['outcome_count']}｜integrity {_short(match['integrity']['matrix_hash'], 28)}"),
        ],
        "green" if match.get("top_recommendations") else "orange",
    )
    pages = [CardPage(overview, match["match_id"], (), 1, page_total, "overview")]
    for page_index, (family, rows) in enumerate(groups, 2):
        elements = [_div(_outcome_text(row)) for row in rows]
        page_hash = _hash([row["outcome_id"] for row in rows])
        elements.append(_div(
            f"第 {page_index}/{page_total} 页｜market family {family}｜item count {len(rows)}"
            f"｜总项数 {match['integrity']['outcome_count']}\n"
            f"page integrity {_short(page_hash, 28)}｜matrix integrity {_short(match['integrity']['matrix_hash'], 28)}"
        ))
        pages.append(CardPage(
            _card(f"全市场矩阵｜{match['title']}｜{family}", elements),
            match["match_id"],
            tuple(row["outcome_id"] for row in rows),
            page_index,
            page_total,
            "matrix",
        ))
    verify_match_pages(match, pages)
    return pages


def verify_match_pages(match: dict[str, Any], pages: list[CardPage]) -> None:
    expected = [row["outcome_id"] for row in match["market_matrix"]]
    rendered = [outcome_id for page in pages for outcome_id in page.outcome_ids]
    if len(rendered) != len(set(rendered)):
        raise ValueError(f"{match['match_id']}: duplicate outcome in card pages")
    if set(rendered) != set(expected) or len(rendered) != len(expected):
        missing = sorted(set(expected) - set(rendered))
        extra = sorted(set(rendered) - set(expected))
        raise ValueError(f"{match['match_id']}: card pagination loss missing={missing} extra={extra}")
    if [page.page_index for page in pages] != list(range(1, len(pages) + 1)):
        raise ValueError(f"{match['match_id']}: non-contiguous page index")


def render_daily_overview(report: dict[str, Any]) -> CardPage:
    matches = report.get("matches") or []
    elements = [_div(
        f"数据时间：{report['as_of']}\n比赛数：{len(matches)}｜全市场项数：{report['integrity']['outcome_count']}\n"
        f"完整性：{'通过' if report['integrity']['coverage_complete'] else '失败'}\n"
        f"工件：{_short(report['artifact_hash'], 32)}"
    )]
    for match in matches:
        elements.append(_div(
            f"**{match['title']}**｜{match['status']}｜Top {len(match.get('top_recommendations') or [])}"
            f"｜矩阵 {match['integrity']['outcome_count']} 项"
        ))
    if not matches:
        elements.append(_div("没有可生成逐场矩阵的比赛输入；未伪造任何比赛或赔率。"))
    return CardPage(_card("世界杯每日预测总览", elements, "blue"), None, (), 1, 1, "daily_overview")


def render_report_pages(
    report: dict[str, Any],
    *,
    include_daily_overview: bool,
    items_per_page: int = 6,
    llm_summaries: dict[str, str] | None = None,
) -> list[CardPage]:
    llm_summaries = llm_summaries or {}
    pages = [render_daily_overview(report)] if include_daily_overview else []
    for match in report.get("matches") or []:
        pages.extend(render_match_pages(
            report,
            match,
            items_per_page=items_per_page,
            llm_summary=llm_summaries.get(str(match["match_id"])),
        ))
    return pages
