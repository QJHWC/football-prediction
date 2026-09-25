#!/usr/bin/env python3
"""持仓者已结算足球历史反查（只读、按 event 去重）。

输入一批 Polymarket 钱包地址，调用公开免认证 Data API
`/closed-positions?user=<wallet>` 拉取已结算仓位，输出每个钱包的：

  - 一个足球 event 只贡献一个结算样本
  - event 级 win/loss、Wilson 95% 下界
  - 入场成本、结算重构 PnL/ROI 与加权入场价格
  - observation_multiplier（仅辅助观察，不改 fair probability）

为什么用 curPrice 而不是 realizedPnl 判定胜负（实测 2026-06-30）：
  `/closed-positions` 的 realizedPnl 只有在钱包"赎回/卖出"后才非零；
  持有到结算且未赎回的赢单 realizedPnl=0 但 curPrice=1。所以胜负看 curPrice。

陷阱（务必读）：
  - 该接口每页最多返回 50 条，按时间倒序；需 offset 翻页才看得到全历史。
  - 近窗胜率会被"近期运气 + 平局潮 regime + 幸存者偏差"严重抬高，
    实测某钱包买平局 YES 14/14 全中（淘汰赛平局潮），并非可持续 edge。
  - 单个钱包不可决策；必须聚合多个高质量钱包 + 满足样本量门槛。
  - 机器人/做市钱包会churn出虚高胜率，应整体剔除，不计入信号。

纯标准库；只读；不写任何项目数据目录；不接入下单/评分链路。

用法：
  python3 fetch_wallet_winrate.py --wallets 0xabc 0xdef --soccer-only
  python3 fetch_wallet_winrate.py --wallets-file wallets.txt --max-pages 6 --json out.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from wallet_signal_integrity import (
    history_multiplier,
    is_soccer_position,
    summarize_settled_soccer_history,
    wilson_lower_bound as _wilson_lower_bound,
)

DATA_API = "https://data-api.polymarket.com"
PAGE_SIZE = 50  # 实测：/closed-positions 单页上限 50
WIN_CUTOFF = 0.99  # curPrice >= 此值视为已结算且赢
LOSS_CUTOFF = 0.01  # curPrice <= 此值视为已结算且输


def parse_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def get_json(url: str, timeout: int = 30, retries: int = 2) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "fetch-wallet-winrate/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:  # noqa: PERF203
            last_err = exc
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"请求失败 {url}: {last_err}")


def fetch_closed_positions(wallet: str, max_pages: int, sleep: float) -> list[dict[str, Any]]:
    """翻页拉取已结算仓位（每页 50，倒序）。max_pages 限制成本。"""
    rows: list[dict[str, Any]] = []
    for page in range(max_pages):
        offset = page * PAGE_SIZE
        url = f"{DATA_API}/closed-positions?user={wallet}&limit={PAGE_SIZE}&offset={offset}"
        batch = get_json(url)
        if not isinstance(batch, list) or not batch:
            break
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        time.sleep(sleep)
    return rows


def fetch_value(wallet: str) -> float:
    try:
        data = get_json(f"{DATA_API}/value?user={wallet}")
        if isinstance(data, list) and data:
            return parse_float(data[0].get("value"))
    except RuntimeError:
        pass
    return 0.0


def wilson_lower_bound(wins: int, n: int, z: float = 1.96) -> float:
    """Compatibility wrapper around the shared event-level implementation."""

    return _wilson_lower_bound(wins, n, z)


def winrate_multiplier(win_lb: float, n_settled: int, min_sample: int) -> float:
    """Compatibility helper; positive boost is capped at 1.2."""

    return history_multiplier(
        {
            "soccer_settled_event_count": n_settled,
            "soccer_win_rate_wilson_lb": win_lb,
            "soccer_roi": 1.0,
            "historical_sample_sufficient": n_settled >= min_sample,
        },
        min_sample,
    )


def is_soccer(pos: dict[str, Any]) -> bool:
    return is_soccer_position(pos)


def summarize_wallet(
    wallet: str,
    rows: list[dict[str, Any]],
    soccer_only: bool,
    min_sample: int,
    *,
    history_complete: bool | None = None,
) -> dict[str, Any]:
    """Return soccer-only, event-deduplicated capability metrics.

    ``soccer_only`` remains in the signature for callers, but capability
    metrics are always soccer-only.  Mixing non-football history into a
    football wallet profile is intentionally no longer supported.
    """

    history = summarize_settled_soccer_history(
        rows,
        min_sample=min_sample,
        include_event_samples=True,
    )
    if history_complete is False:
        history["historical_sample_sufficient"] = False
        history["history_data_status"] = "truncated"
        history["history_quality_reason"] = "closed_positions_pagination_truncated"
    else:
        history["history_data_status"] = "complete" if history_complete is not None else "unknown"
    n = int(history["soccer_settled_event_count"])
    wins = int(history["soccer_win_event_count"])
    losses = int(history["soccer_loss_event_count"])
    trustworthy = bool(history["historical_sample_sufficient"] and history_complete is not False)
    multiplier = history_multiplier(history, min_sample) if trustworthy else 1.0
    return {
        "wallet": wallet,
        **history,
        # Compatibility aliases now explicitly refer to settled soccer events.
        "settled": n,
        "win": wins,
        "loss": losses,
        "open_or_sold": history["excluded_unsettled_rows"],
        "win_rate": history["soccer_win_rate"],
        "win_rate_wilson_lb": history["soccer_win_rate_wilson_lb"],
        "roi_reconstructed": history["soccer_roi"],
        "soccer_settled": n,
        "soccer_win": wins,
        "winrate_multiplier_design": multiplier,
        "trustworthy": trustworthy,
        "capability_scope": "settled_soccer_events_only",
        "soccer_only_requested": bool(soccer_only),
        "signal_role": "auxiliary_wallet_evidence",
        "recommended_action": "NO_BET",
        "affects_fair_probability": False,
    }


def render_table(results: list[dict[str, Any]]) -> str:
    header = (
        f"{'wallet':<14} {'settled':>7} {'win':>4} {'loss':>4} "
        f"{'win%':>6} {'wilsonLB':>8} {'PnL':>10} {'ROI':>7} {'entry':>6} {'mult':>5} {'trust':>5}"
    )
    lines = [header, "-" * len(header)]
    for r in results:
        lines.append(
            f"{r['wallet'][:12] + '..':<14} {r['settled']:>7} {r['win']:>4} {r['loss']:>4} "
            f"{r['win_rate'] * 100:>5.1f}% {r['win_rate_wilson_lb'] * 100:>7.1f}% "
            f"{r['soccer_pnl_usd']:>+10.0f} {r['roi_reconstructed'] * 100:>+6.0f}% "
            f"{r['soccer_entry_price_weighted']:>6.3f} {r['winrate_multiplier_design']:>5.2f} "
            f"{('Y' if r['trustworthy'] else 'n'):>5}"
        )
    return "\n".join(lines)


def aggregate_consensus(results: list[dict[str, Any]], min_sample: int) -> dict[str, Any]:
    """把"可信"钱包聚合成一个共识强度（仅可信样本参与）。"""
    trusted = [r for r in results if r["trustworthy"]]
    if not trusted:
        return {"trusted_wallets": 0, "note": "无钱包达到样本门槛，胜率信号不可用，仅供观察"}
    avg_lb = sum(r["win_rate_wilson_lb"] for r in trusted) / len(trusted)
    avg_mult = sum(r["winrate_multiplier_design"] for r in trusted) / len(trusted)
    return {
        "trusted_wallets": len(trusted),
        "avg_win_rate_wilson_lb": round(avg_lb, 4),
        "avg_winrate_multiplier": round(avg_mult, 3),
        "note": "仅作资金观察分的辅助元数据，不改 fair probability；默认 NO-BET",
    }


def load_wallets(args: argparse.Namespace) -> list[str]:
    wallets: list[str] = list(args.wallets or [])
    if args.wallets_file:
        with open(args.wallets_file, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                # 支持 "wallet" 或 "wallet,label" 形式，仅取地址
                wallets.append(line.split(",")[0].strip())
    seen: dict[str, None] = {}
    for w in wallets:
        wl = w.lower()
        if wl.startswith("0x") and len(wl) == 42:
            seen.setdefault(wl, None)
    return list(seen.keys())


def main() -> int:
    parser = argparse.ArgumentParser(description="持仓者历史胜率反查（只读原型，未接入主流程）")
    parser.add_argument("--wallets", nargs="*", default=[], help="钱包地址，空格分隔")
    parser.add_argument("--wallets-file", help="每行一个钱包（支持 wallet,label）")
    parser.add_argument("--soccer-only", action="store_true", help="只统计 fifwc/世界杯已结算仓位")
    parser.add_argument("--max-pages", type=int, default=6, help="每钱包最多翻几页（每页50，默认6=300条）")
    parser.add_argument("--min-sample", type=int, default=20, help="可信所需的最小已结算样本数")
    parser.add_argument("--sleep", type=float, default=0.3, help="翻页/钱包间隔秒数（对接口友好）")
    parser.add_argument("--with-value", action="store_true", help="附带查 /value 当前组合 USD")
    parser.add_argument("--json", dest="json_out", help="把结果写入该 JSON 文件")
    args = parser.parse_args()

    wallets = load_wallets(args)
    if not wallets:
        print("没有有效钱包。用 --wallets 或 --wallets-file 传入 0x 开头的 42 位地址。", file=sys.stderr)
        return 1

    print(f"反查 {len(wallets)} 个钱包（max_pages={args.max_pages}, soccer_only={args.soccer_only}）…", file=sys.stderr)
    results: list[dict[str, Any]] = []
    for i, w in enumerate(wallets, 1):
        try:
            rows = fetch_closed_positions(w, args.max_pages, args.sleep)
        except RuntimeError as exc:
            print(f"  [{i}/{len(wallets)}] {w} 抓取失败: {exc}", file=sys.stderr)
            continue
        history_complete = len(rows) < max(0, args.max_pages) * PAGE_SIZE
        summary = summarize_wallet(
            w,
            rows,
            args.soccer_only,
            args.min_sample,
            history_complete=history_complete,
        )
        if args.with_value:
            summary["value_usd"] = round(fetch_value(w), 2)
            time.sleep(args.sleep)
        results.append(summary)
        time.sleep(args.sleep)

    results.sort(key=lambda r: (r["trustworthy"], r["win_rate_wilson_lb"]), reverse=True)
    print()
    print(render_table(results))
    print()
    consensus = aggregate_consensus(results, args.min_sample)
    print("聚合共识：", json.dumps(consensus, ensure_ascii=False))
    print("\n提醒：仅统计按 event 去重的已结算足球样本；输出是辅助观察/NO-BET 元数据，不改 fair probability。")

    if args.json_out:
        payload = {"results": results, "consensus": consensus, "params": vars(args)}
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"已写入 {args.json_out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
