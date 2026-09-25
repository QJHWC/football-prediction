#!/usr/bin/env python3
"""独立 LLM 摘要+飞书卡片推送，与主扫描解耦。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from binance_common import skill_root, translate_match_title, translate_text
from notify import notify, _env as load_env
from llm_summarize import call_daily_llm


SYSTEM_PROMPT = (
    "你是世界杯巨鲸资金摘要助手。基于硬数据生成不超过120字的纯文本中文摘要。"
    "硬要求：(1) 数字保留原样，不四舍五入。(2) 不可加买卖建议。(3) 输出纯文本，"
    "禁止使用任何 Markdown 符号，包括星号(*)、井号(#)、连字符开头列表(-)、反引号(\\`)、"
    "下划线(_)，也不要分段空行。(4) 一段话写完所有内容。"
)


def fmt_money(n: float) -> str:
    n = float(n or 0)
    if abs(n) >= 1_000_000:
        return f"${n / 1_000_000:.2f}M"
    if abs(n) >= 1_000:
        return f"${n / 1_000:.1f}k"
    return f"${n:.0f}"


def strip_markdown(text: str) -> str:
    """删掉 LLM 偶尔输出的残留 Markdown 符号。"""
    text = re.sub(r"\*+", "", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"`+", "", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def color_for_score(score: float) -> str:
    """根据 lean_score 选 header 颜色。"""
    if score >= 0.65:
        return "red"  # 强信号
    if score >= 0.55:
        return "orange"
    return "blue"


def build_fields(leans: list[dict]) -> list[tuple[str, str]]:
    """把 top 3 lean 渲染成飞书卡片网格字段。"""
    fields = []
    for i, l in enumerate(leans[:3], 1):
        market = translate_text(l.get("market_title") or "")[:24]
        outcome = translate_text(l.get("outcome", ""))
        price = l.get("price", "")
        change = l.get("one_day_price_change", 0)
        dir_usd = fmt_money(l.get("directional_usd", 0))
        opp_usd = fmt_money(l.get("opp_directional_usd", 0))
        score = l.get("lean_score", 0)
        fields.append((
            f"{i}. {market}",
            f"倾向 {outcome}\n价 {price}  24h {change:+.3f}\n顺 {dir_usd}  逆 {opp_usd}\nscore {score:.3f}",
        ))
    return fields


def push_match(event: dict, env: dict, dry_run: bool) -> bool:
    leans = event.get("leans", [])
    if not leans:
        return False
    # 1) 构建 LLM prompt（硬数据 + 赛前分析）
    lines = []
    if event.get("context_description"):
        lines.append(f"赛前分析(英文): {event['context_description'][:800]}")
    lines.append("\n硬数据（数字保留原样，不要改）:")
    for l in leans[:3]:
        lines.append(
            f"- {translate_text(l['market_title'])}: 倾向{translate_text(l['outcome'])}, 当前价格{l['price']}, "
            f"24h变化{l['one_day_price_change']:+.3f}, 顺向资金{fmt_money(l['directional_usd'])}, "
            f"逆向资金{fmt_money(l['opp_directional_usd'])}"
        )
    prompt = "\n".join(lines)

    start = time.time()
    summary = call_daily_llm(prompt, env, system=SYSTEM_PROMPT, timeout=20)
    elapsed = time.time() - start
    if summary:
        summary = strip_markdown(summary)
    print(f"  + {event.get('title', '')[:36]} ({elapsed:.1f}s)")

    title = f"[赛前简报] {translate_match_title(event.get('title', ''))}"
    fields = build_fields(leans)
    header_color = color_for_score(leans[0].get("lean_score", 0))

    text_top = f"**开赛** {event.get('start_time', '')}"
    if event.get("liquidity"):
        text_top += f"  ·  **流动性** {fmt_money(event['liquidity'])}"
    if event.get("volume24hr"):
        text_top += f"  ·  **24h成交** {fmt_money(event['volume24hr'])}"

    if dry_run:
        print(f"    [dry] {title}")
        print(f"    [dry] {text_top}")
        for label, value in fields:
            print(f"    [dry] {label}: {value}".replace("\n", " | "))
        if summary:
            print(f"    [dry] 摘要: {summary[:200]}")
        return True

    notify(
        title=title,
        text=text_top,
        event_type="plan",
        env=env,
        card_fields=fields,
        card_summary=summary or "(LLM 摘要不可用，仅硬数据)",
        card_color=header_color,
    )
    return True


def main() -> int:
    tomorrow_sh = (datetime.now(timezone(timedelta(hours=8))) + timedelta(days=1)).date().isoformat()
    parser = argparse.ArgumentParser(description="独立 LLM 摘要+飞书卡片推送")
    parser.add_argument("--date", default=tomorrow_sh)
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    daily_path = args.data_dir / "polymarket_events" / f"daily_{args.date}.json"
    if not daily_path.exists():
        print(f"未找到 {daily_path}", file=sys.stderr)
        return 1

    env = load_env(skill_root() / ".env")
    if env.get("LLM_ENABLED", "true").lower() not in {"true", "1", "yes"}:
        print("LLM_ENABLED 关闭，跳过。")
        return 0

    data = json.loads(daily_path.read_text(encoding="utf-8"))
    results = data.get("results", [])
    print(f"{args.date}: {len(results)} 场比赛")
    s = f = 0
    for r in results:
        event = r.get("event", {})
        event["leans"] = r.get("leans", [])
        try:
            ok = push_match(event, env, args.dry_run)
            if ok:
                s += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {event.get('title', '')}: {exc}", file=sys.stderr)
            f += 1
        time.sleep(0.5)
    print(f"\n成功 {s}，失败 {f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
