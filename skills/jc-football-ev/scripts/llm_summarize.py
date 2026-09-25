#!/usr/bin/env python3
"""LLM 摘要器：把硬数据 + FIFA 英文分析渲染成中文人话。

设计原则：
  - LLM 只做翻译/格式化，不允许编造数字、方向、买卖建议。
  - 失败时降级返回 None，调用方继续走纯代码兜底，绝不阻塞监控。
  - 单次调用，无重试，避免拖慢监控周期。

CLI 用法（测试）：
  python3 llm_summarize.py --slug fifwc-civ-nor-2026-06-30
  python3 llm_summarize.py --from-analysis ../data/polymarket_events/<slug>_analysis.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.error import URLError

from binance_common import skill_root
from notify import _env as load_env


DEFAULT_SYSTEM = (
    "你是世界杯巨鲸资金摘要助手。基于给定的硬数据和赛前分析生成不超过150字的中文摘要，"
    "只复述客观信息（资金方向/价格/24h变化/球队状态/伤停），不可虚构数字、不可加买卖建议、不可前言后语。"
    "数字保留原样，不要四舍五入或换算。"
)


def daily_model(env: dict[str, str]) -> str:
    """Resolve the model for scheduled daily summaries only."""
    return env.get("BAILU_DAILY_MODEL") or env.get("BAILU_MODEL") or "bailu-turing"


def call_llm(
    prompt: str,
    env: dict[str, str],
    system: str = DEFAULT_SYSTEM,
    timeout: int = 25,
    *,
    model_override: str | None = None,
) -> str | None:
    """单次 LLM 调用。失败返回 None。"""
    if env.get("LLM_ENABLED", "true").lower() not in {"true", "1", "yes"}:
        return None
    api_key = env.get("BAILU_API_KEY", "")
    if not api_key:
        return None
    base_url = env.get("BAILU_BASE_URL", "https://bailucode.com/openapi/v1").rstrip("/")
    model = model_override or env.get("BAILU_MODEL", "bailu-apex-25b")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 300,
        "stream": False,
    }
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "User-Agent": "jc-football-ev/2.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = json.load(response)
    except (OSError, URLError) as exc:
        print(f"llm warning: 请求失败 {exc}", file=sys.stderr)
        return None
    try:
        return payload["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, AttributeError):
        print(f"llm warning: 异常返回 {str(payload)[:200]}", file=sys.stderr)
        return None


def call_daily_llm(
    prompt: str,
    env: dict[str, str],
    system: str = DEFAULT_SYSTEM,
    timeout: int = 25,
) -> str | None:
    """Call the configured daily model without changing non-daily callers."""
    return call_llm(
        prompt,
        env,
        system=system,
        timeout=timeout,
        model_override=daily_model(env),
    )


def summarize_match(event: dict[str, Any], env: dict[str, str]) -> str | None:
    """给一场比赛的 analyze_event 输出（含 leans）生成中文摘要。"""
    leans = event.get("leans", [])[:3]
    if not leans:
        return None
    lines = [f"比赛: {event.get('title', '')}", f"开赛: {event.get('start_time', '')}"]
    if event.get("context_description"):
        lines.append(f"赛前分析(英文): {event['context_description'][:800]}")
    lines.append("\n硬数据（不要改动数字）:")
    for l in leans:
        lines.append(
            f"- {l['market_title']}: 倾向{l['outcome']}, 当前价格{l['price']}, "
            f"24h变化{l['one_day_price_change']:+.3f}, 顺向资金${l['directional_usd']:,.0f}, "
            f"逆向资金${l['opp_directional_usd']:,.0f}, 对冲资金${l['hedger_usd']:,.0f}"
        )
    prompt = "\n".join(lines)
    return call_daily_llm(prompt, env)


def main() -> int:
    parser = argparse.ArgumentParser(description="LLM 摘要器：把分析结果渲染成中文。")
    parser.add_argument("--from-analysis", type=Path, help="<slug>_analysis.json 路径")
    parser.add_argument("--text", help="直接传一段英文做翻译测试")
    args = parser.parse_args()

    env = load_env(skill_root() / ".env")
    if args.text:
        start = time.time()
        out = call_llm(args.text, env, system="把以下英文翻译成不超过100字的中文，删掉营销词，只保留事实。")
        elapsed = time.time() - start
        print(f"=== 翻译输出 ({elapsed:.1f}s) ===\n{out}")
        return 0 if out else 1
    if args.from_analysis:
        event = json.loads(args.from_analysis.read_text(encoding="utf-8"))
        start = time.time()
        out = summarize_match(event, env)
        elapsed = time.time() - start
        print(f"=== 摘要输出 ({elapsed:.1f}s) ===\n{out}")
        return 0 if out else 1
    print("提供 --text 或 --from-analysis")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
