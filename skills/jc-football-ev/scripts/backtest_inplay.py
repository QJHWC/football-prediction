#!/usr/bin/env python3
"""In-play 过度反应回测（只读 Polymarket 公开接口，纯标准库）。

验证"弱队进球→市场过度反应→买打折的强队胜+平局吃反弹"是否有 edge。

做三件事：
  1. 拉每场比赛 3 路市场（主队胜 / 客队胜 / 平局）的分钟级价格历史。
  2. 检测进球跳变：识别赛前热门，找第一次"热门胜价格在数分钟内骤跌 >=阈值"
     的时刻（=弱队进球、热门落后），并量化跳变速度与之后 N 分钟的回撤
     （是否存在可吃的均值回归/过度反应）。
  3. 策略模拟：在该时刻按 (1-fav_split)/fav_split 比例买入"热门胜 + 平局"，
     持有到结算（按 regulation 结果 0/1），算每场与汇总盈亏。

刻意覆盖全部已结束比赛（含冷门保持、热门翻车的样本）以避免幸存者偏差。

只读：仅 GET gamma-api / clob / data-api，不触碰任何下单/写接口。

用法：
  python3 backtest_inplay.py                 # 自动拉全部已结束 fifwc 主盘
  python3 backtest_inplay.py --slugs a b c   # 指定比赛
  python3 backtest_inplay.py --json out.json # 同时导出明细
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from binance_common import BinanceError, get_json  # noqa: E402

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
SERIES_SLUG = "soccer-fifwc"
MAIN_SLUG_RE = re.compile(r"^fifwc-[a-z]{3}-[a-z]{3}-\d{4}-\d{2}-\d{2}$")


def fmt(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%m-%d %H:%M")


def list_finished_matches(limit: int = 400) -> list[dict[str, Any]]:
    """列出已结束的 fifwc 主盘（3 路 moneyline+draw）事件。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for off in range(0, limit, 100):
        params = {
            "series_slug": SERIES_SLUG,
            "limit": 100,
            "offset": off,
            "closed": "true",
            "order": "endDate",
            "ascending": "false",
        }
        try:
            data = get_json(f"{GAMMA}/events?{urllib.parse.urlencode(params)}")
        except BinanceError:
            break
        if not isinstance(data, list) or not data:
            break
        for ev in data:
            slug = ev.get("slug", "")
            if MAIN_SLUG_RE.fullmatch(slug) and slug not in seen:
                seen.add(slug)
                out.append(ev)
    return out


def fetch_event(slug: str) -> dict[str, Any] | None:
    data = get_json(f"{GAMMA}/events?slug={urllib.parse.quote(slug)}")
    return data[0] if isinstance(data, list) and data else None


def price_history(token: str, start_ts: int, end_ts: int, fidelity: int = 1) -> dict[int, float]:
    """分钟级价格，返回 {minute_unix: price}。"""
    url = f"{CLOB}/prices-history?market={token}&startTs={start_ts}&endTs={end_ts}&fidelity={fidelity}"
    try:
        data = get_json(url)
    except BinanceError:
        return {}
    hist = data.get("history", []) if isinstance(data, dict) else []
    mp: dict[int, float] = {}
    for p in hist:
        mp[int(p["t"]) // 60 * 60] = float(p["p"])
    return mp


def build_match(event: dict[str, Any]) -> dict[str, Any] | None:
    """返回 {'title','home','away','series':{'HOME':..,'AWAY':..,'DRAW':..}}。"""
    title = event.get("title", "")
    end = dt.datetime.fromisoformat(event["endDate"].replace("Z", "+00:00"))
    start_ts = int((end - dt.timedelta(minutes=30)).timestamp())
    end_ts = int((end + dt.timedelta(hours=3.5)).timestamp())
    teams = re.split(r"\s+vs\.?\s+", title)
    home_name = teams[0].strip() if teams else ""
    away_name = teams[1].strip() if len(teams) > 1 else ""
    series: dict[str, dict[int, float]] = {}
    for m in event.get("markets", []) or []:
        tokens = m.get("clobTokenIds")
        if not tokens:
            continue
        try:
            yes_token = json.loads(tokens)[0]
        except (json.JSONDecodeError, IndexError):
            continue
        q = m.get("question", "")
        if "draw" in q.lower():
            key = "DRAW"
        elif home_name and home_name.split()[0] in q:
            key = "HOME"
        elif away_name and away_name.split()[0] in q:
            key = "AWAY"
        else:
            key = q[:12]
        series[key] = price_history(yes_token, start_ts, end_ts)
        time.sleep(0.1)
    if not all(k in series and series[k] for k in ("HOME", "AWAY", "DRAW")):
        return None
    return {"title": title, "home": home_name, "away": away_name, "series": series}


def detect_concede(
    fav_series: dict[int, float], threshold: float = 0.12, window: int = 180
) -> int | None:
    """找第一次热门胜价格在 window 秒内骤跌 >=threshold 的分钟时间戳。"""
    ks = sorted(fav_series)
    for i in range(len(ks)):
        ti = ks[i]
        past = [fav_series[k] for k in ks if ti - window <= k < ti]
        if not past:
            continue
        if max(past) - fav_series[ti] >= threshold:
            return ti
    return None


def jump_retrace(series: dict[int, float], jump_ts: int, look: int = 600) -> dict[str, float]:
    """量化某跳变后 look 秒内的回撤比例（用于过度反应判断）。"""
    ks = sorted(series)
    idx = ks.index(jump_ts)
    if idx == 0:
        return {}
    base = series[ks[idx - 1]]
    new = series[jump_ts]
    jump = new - base
    future = [series[k] for k in ks if jump_ts < k <= jump_ts + look]
    if not future or jump == 0:
        return {"jump": jump, "retrace_pct": 0.0}
    if jump > 0:
        extreme = min(future)
    else:
        extreme = max(future)
    retrace = (new - extreme) / jump
    return {"jump": jump, "retrace_pct": retrace * 100.0, "settle_dir": future[-1]}


def settle(series: dict[int, float]) -> int:
    """结算值（0/1），取最后价格四舍五入。"""
    ks = sorted(series)
    return int(round(series[ks[-1]])) if ks else 0


def simulate_match(
    match: dict[str, Any], bank: float, fav_split: float, threshold: float, min_fav: float = 0.50
) -> dict[str, Any] | None:
    ser = match["series"]
    home_pre = ser["HOME"][min(ser["HOME"])]
    away_pre = ser["AWAY"][min(ser["AWAY"])]
    fav_key = "HOME" if home_pre >= away_pre else "AWAY"
    dog_key = "AWAY" if fav_key == "HOME" else "HOME"
    fav_pre = max(home_pre, away_pre)
    if fav_pre < min_fav:  # 没有达到"明显热门"阈值，不适用该策略（min_fav 可调）
        return {"title": match["title"], "skip": "no_clear_favorite", "fav_pre": fav_pre}
    fav_ser = ser[fav_key]
    entry_ts = detect_concede(fav_ser, threshold=threshold)
    if entry_ts is None:
        return {"title": match["title"], "skip": "favorite_never_conceded", "fav_pre": fav_pre}
    draw_ser = ser["DRAW"]
    fav_p = fav_ser[entry_ts]
    dk = min(draw_ser, key=lambda k: abs(k - entry_ts))
    draw_p = draw_ser[dk]
    if fav_p <= 0 or draw_p <= 0:
        return {"title": match["title"], "skip": "degenerate_price", "fav_pre": fav_pre}
    stake_fav = bank * fav_split
    stake_draw = bank * (1 - fav_split)
    shares_fav = stake_fav / fav_p
    shares_draw = stake_draw / draw_p
    fav_fin = settle(fav_ser)
    draw_fin = settle(draw_ser)
    dog_fin = settle(ser[dog_key])
    payout = shares_fav * fav_fin + shares_draw * draw_fin
    if fav_fin:
        result = "favorite_win"
    elif draw_fin:
        result = "draw"
    else:
        result = "underdog_win"
    retr = jump_retrace(fav_ser, entry_ts)
    return {
        "title": match["title"],
        "fav": match[fav_key.lower()],
        "fav_pre": round(fav_pre, 3),
        "entry": fmt(entry_ts),
        "fav_entry_p": round(fav_p, 3),
        "draw_entry_p": round(draw_p, 3),
        "fav_fin": fav_fin,
        "draw_fin": draw_fin,
        "result": result,
        "payout": round(payout, 2),
        "pnl": round(payout - bank, 2),
        "goal_jump": round(retr.get("jump", 0.0), 3),
        "retrace_pct": round(retr.get("retrace_pct", 0.0), 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="In-play 过度反应回测（只读）")
    ap.add_argument("--slugs", nargs="*", help="指定比赛 slug；缺省自动拉全部已结束 fifwc 主盘")
    ap.add_argument("--bank", type=float, default=100.0, help="每场投入（默认 100）")
    ap.add_argument("--fav-split", type=float, default=0.5, help="买热门胜的占比（其余买平局），默认 0.5")
    ap.add_argument("--threshold", type=float, default=0.12, help="判定进球的热门跌幅阈值")
    ap.add_argument("--min-fav", type=float, default=0.50, help="纳入回测的赛前热门最低价（默认 0.50；调低可纳入荷兰这类非强热门）")
    ap.add_argument("--json", type=Path, help="导出明细 JSON")
    ap.add_argument("--report", type=Path, help="落盘 Markdown 回测报告")
    args = ap.parse_args()

    if args.slugs:
        events = [e for e in (fetch_event(s) for s in args.slugs) if e]
    else:
        events = list_finished_matches()
    print(f"# 拉到 {len(events)} 场已结束比赛，开始回测…\n")

    rows: list[dict[str, Any]] = []
    for ev in events:
        try:
            match = build_match(ev)
        except Exception as exc:  # noqa: BLE001
            print(f"  跳过 {ev.get('slug')}: {exc}")
            continue
        if not match:
            continue
        res = simulate_match(match, args.bank, args.fav_split, args.threshold, args.min_fav)
        if res:
            rows.append(res)

    traded = [r for r in rows if "payout" in r]
    skipped = [r for r in rows if "skip" in r]

    print(f"{'比赛':24} {'热门':12} {'赛前':>5} {'入场跌':>6} {'回撤%':>6} {'热门价':>6} {'平价':>6} {'结果':>12} {'盈亏':>7}")
    for r in sorted(traded, key=lambda x: x["pnl"]):
        print(
            f"{r['title'][:24]:24} {str(r['fav'])[:12]:12} {r['fav_pre']:>5.2f} "
            f"{r['goal_jump']:>6.2f} {r['retrace_pct']:>6.0f} {r['fav_entry_p']:>6.3f} "
            f"{r['draw_entry_p']:>6.3f} {r['result']:>12} {r['pnl']:>+7.1f}"
        )

    if traded:
        n = len(traded)
        total_in = n * args.bank
        total_out = sum(r["payout"] for r in traded)
        wins = sum(1 for r in traded if r["pnl"] > 0)
        dog_wins = sum(1 for r in traded if r["result"] == "underdog_win")
        avg_retr = sum(r["retrace_pct"] for r in traded) / n
        print("\n# ===== 汇总 =====")
        print(f"触发交易场次: {n}（跳过 {len(skipped)}：无明显热门或热门未失球）")
        print(f"投入 ${total_in:.0f} -> 回收 ${total_out:.1f}  净 {total_out-total_in:+.1f}  ROI {(total_out/total_in-1)*100:+.1f}%")
        print(f"盈利场次: {wins}/{n}  ；其中弱队最终获胜(策略全损)的场次: {dog_wins}")
        print(f"进球后 10 分钟平均回撤: {avg_retr:.0f}% （越低=市场反应越粘、越无过度反应）")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n明细已导出: {args.json}")

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(_render_report(rows, args), encoding="utf-8")
        print(f"报告已落盘: {args.report}")
    return 0


def _render_report(rows: list[dict[str, Any]], args: argparse.Namespace) -> str:
    traded = [r for r in rows if "payout" in r]
    skipped = [r for r in rows if "skip" in r]
    lines = [
        f"# 赛中情绪反转回测报告（{dt.datetime.now(dt.UTC).strftime('%Y-%m-%d %H:%M')} UTC）",
        "",
        "> 策略：赛前热门失球（弱队进球）后，按比例买入打折的热门胜 + 平局，持有到结算。",
        f"> 参数：bank={args.bank} / fav_split={args.fav_split} / threshold={args.threshold} / min_fav={args.min_fav}",
        "> 数据：Polymarket 分钟级价格历史（只读）。仅供 GO/NO-GO 评估，不构成承诺。",
        "",
    ]
    if traded:
        n = len(traded)
        total_in = n * args.bank
        total_out = sum(r["payout"] for r in traded)
        wins = sum(1 for r in traded if r["pnl"] > 0)
        dog_wins = sum(1 for r in traded if r["result"] == "underdog_win")
        avg_retr = sum(r["retrace_pct"] for r in traded) / n
        roi = (total_out / total_in - 1) * 100 if total_in else 0.0
        verdict = "GO（边际为正，可进入 paper 验证）" if roi > 5 and dog_wins <= n * 0.25 else "NO-GO（边际不足或尾部风险偏高，暂不上真钱）"
        lines += [
            "## 汇总",
            "",
            f"- 触发交易场次：**{n}**（跳过 {len(skipped)}：无明显热门或热门未失球）",
            f"- 投入 ${total_in:.0f} → 回收 ${total_out:.1f}，净 **{total_out - total_in:+.1f}**，ROI **{roi:+.1f}%**",
            f"- 盈利场次：{wins}/{n}；弱队最终翻盘（策略全损）：{dog_wins}",
            f"- 进球后 10 分钟平均回撤：{avg_retr:.0f}%（越低=市场越粘、过度反应越弱）",
            f"- **结论：{verdict}**",
            "",
            "## 逐场明细",
            "",
            "| 比赛 | 热门 | 赛前 | 入场跌 | 回撤% | 热门价 | 平价 | 结果 | 盈亏 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |",
        ]
        for r in sorted(traded, key=lambda x: x["pnl"]):
            lines.append(
                f"| {r['title']} | {r['fav']} | {r['fav_pre']:.2f} | {r['goal_jump']:+.2f} | "
                f"{r['retrace_pct']:.0f} | {r['fav_entry_p']:.3f} | {r['draw_entry_p']:.3f} | {r['result']} | {r['pnl']:+.1f} |"
            )
    else:
        lines += ["## 汇总", "", "无触发场次（可调低 --min-fav 或 --threshold 再跑）。"]
    if skipped:
        lines += ["", "## 跳过场次（前 20）", ""]
        for r in skipped[:20]:
            lines.append(f"- {r['title']}：{r['skip']}（fav_pre={r.get('fav_pre', 0):.3f}）")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
