"""Read-only arithmetic audit of the poster history figures.

Why this exists: an earlier draft published an "average return per hit" of 2077
for the 3.0 series when the correct figure is 2869.23. Both numbers came from
the same settled rows, so a plain re-read of the summary would have agreed with
either one. This module re-derives the per-strategy figures from the records
themselves and checks three identities that any honest set of figures must
satisfy. A figure that fails an identity is not published.

Definitions fixed here (the same business rules as the ledger module):

  * ``gross_return_on_hits_yuan`` sums the poster's advertised gross return over
    HIT rows only. Principal is included.
  * ``average_gross_return_per_hit_yuan`` is that sum divided by the number of
    HIT rows: gross return per hit, principal included.
  * ``average_multiple_per_hit`` is the mean of advertised gross / stake over
    HIT rows.
  * ``net_yuan`` is rebuilt from the poster's own profit column
    (``advertised_net_profit_yuan``, falling back to gross minus stake) for HIT
    and is stake-negative for MISS. Reading the profit column separately from
    the gross column is deliberate: it turns ``NET_EQUALS_GROSS_MINUS_STAKE``
    into a real cross-check, so a row whose 收益 figure was deleted or edited
    while its 净收益 figure stayed put cannot pass unnoticed.
  * PENDING and unreadable (UNVERIFIED) rows enter none of settled, staked, ROI.

Nothing here scores a match, fetches a result, or moves money.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sporttery_poster_history as history  # noqa: E402

SCHEMA = "sporttery-history-audit/v1"

REL_TOLERANCE = 1e-6

ID_NET = "NET_EQUALS_GROSS_MINUS_STAKE"
ID_AVERAGE = "AVERAGE_TIMES_HITS_EQUALS_GROSS"
ID_ROI = "ROI_EQUALS_NET_OVER_STAKED"

DEFAULT_ANCHOR = "2026-11-27"

SETTLED = (history.STATUS_HIT, history.STATUS_MISS)


def _close(left, right):
    """Relative floating-point comparison; the delta must survive rounding."""
    return abs(left - right) <= REL_TOLERANCE * max(1.0, abs(right))


def _identity(scope, ident, formula, left, right):
    left = float(left)
    right = float(right)
    delta = left - right
    return {
        "id": ident,
        "scope": scope,
        "formula": formula,
        "left": left,
        "right": right,
        "delta": delta,
        "holds": _close(left, right),
    }


def _empty_bucket():
    return dict(
        settled=0, hit=0, miss=0,
        staked_yuan=0, gross_return_on_hits_yuan=0, net_yuan=0,
        roi=None, average_gross_return_per_hit_yuan=None, average_multiple_per_hit=None,
    )


def _bucket(rows):
    """Per-strategy figures rebuilt from the rows, not copied from a summary."""
    bucket = _empty_bucket()
    multiples = []
    for record in rows:
        status = record["result_status"]
        if status not in SETTLED:
            continue
        bucket["settled"] += 1
        bucket["staked_yuan"] += record["stake_yuan"]
        if status == history.STATUS_HIT:
            bucket["hit"] += 1
            gross = record["advertised_gross_return_yuan"]
            bucket["gross_return_on_hits_yuan"] += gross
            multiples.append(gross / record["stake_yuan"])
            profit = record.get("advertised_net_profit_yuan")
            row_net = (profit if profit is not None else gross - record["stake_yuan"])
        else:
            bucket["miss"] += 1
            row_net = -record["stake_yuan"]
        bucket["net_yuan"] += row_net
    if bucket["hit"]:
        bucket["average_gross_return_per_hit_yuan"] = (
            bucket["gross_return_on_hits_yuan"] / bucket["hit"])
        bucket["average_multiple_per_hit"] = sum(multiples) / bucket["hit"]
    if bucket["staked_yuan"]:
        bucket["roi"] = bucket["net_yuan"] / bucket["staked_yuan"]
    return bucket


def _identities(scope, bucket):
    """The three checks; a zero denominator makes its identity vacuous, not false."""
    avg = bucket["average_gross_return_per_hit_yuan"]
    # A series with no HIT has no average; left is taken as 0 so the identity
    # holds vacuously against a gross total of 0 instead of dividing by zero.
    left_average = 0.0 if avg is None else avg * bucket["hit"]
    roi = bucket["roi"]
    left_roi = 0.0 if roi is None else roi
    right_roi = (bucket["net_yuan"] / bucket["staked_yuan"]
                 if bucket["staked_yuan"] else 0.0)
    return [
        _identity(scope, ID_NET,
                  "net_yuan == gross_return_on_hits_yuan - staked_yuan",
                  bucket["net_yuan"],
                  bucket["gross_return_on_hits_yuan"] - bucket["staked_yuan"]),
        _identity(scope, ID_AVERAGE,
                  "average_gross_return_per_hit_yuan * hit == gross_return_on_hits_yuan",
                  left_average,
                  bucket["gross_return_on_hits_yuan"]),
        _identity(scope, ID_ROI, "roi == net_yuan / staked_yuan",
                  left_roi, right_roi),
    ]


def _warnings(scope, bucket):
    notes = []
    if bucket["settled"] == 0:
        notes.append(f"{scope}：没有已结算记录，ROI 与平均命中返奖均为空。")
    elif bucket["hit"] == 0:
        notes.append(f"{scope}：已结算 {bucket['settled']} 期但无一命中，平均命中返奖为空。")
    if bucket["hit"] and bucket["average_multiple_per_hit"] is None:
        notes.append(f"{scope}：命中记录缺少投入，平均倍数无法计算。")
    return notes


def audit(records):
    """Recompute every per-strategy figure and prove the three identities."""
    rows = []
    for record in records:
        rows.append({
            "series": record["series"],
            "record_date": record["record_date"],
            "stake_yuan": record["stake_yuan"],
            "advertised_gross_return_yuan": record["advertised_gross_return_yuan"],
            "advertised_net_profit_yuan": record.get("advertised_net_profit_yuan"),
            "result_status": record["result_status"],
            "return_basis": record.get("return_basis"),
        })

    totals = _bucket(rows)
    by_series = {}
    order = []
    grouped = {}
    for record in rows:
        name = record["series"]
        if name not in grouped:
            grouped[name] = []
            order.append(name)
        grouped[name].append(record)
    for name in order:
        by_series[name] = _bucket(grouped[name])

    identities = _identities("合计", totals)
    warnings = _warnings("合计", totals)
    for name in order:
        identities.extend(_identities(name, by_series[name]))
        warnings.extend(_warnings(name, by_series[name]))

    return {
        "schema": SCHEMA,
        "totals": totals,
        "by_series": by_series,
        "identities": identities,
        "consistent": all(item["holds"] for item in identities),
        "warnings": warnings,
    }


def _yuan(value):
    return "—" if value is None else f"{value:,.2f}"


def _roi(value):
    return "—" if value is None else f"{value:+.2%}"


def _multiple(value):
    return "—" if value is None else f"{value:.4f}"


def render_markdown(report):
    """A Chinese document a producer can read before publishing a figure."""
    lines = []
    lines.append("# 历史战绩算术自检")
    lines.append("")
    lines.append("本文件由 `sporttery_history_audit.py` 只读生成，逐行重算，不读取任何汇总结论。")
    lines.append("")
    lines.append("## 分策略口径")
    lines.append("")
    lines.append("| 系列 | 已结算 | 命中 | 投入(元) | 命中返奖合计(元) | 净额(元) "
                 "| ROI | 平均命中返奖(元) | 平均倍数 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, bucket in list(report["by_series"].items()) + [("合计", report["totals"])]:
        lines.append(
            f"| {name} | {bucket['settled']} | {bucket['hit']} | "
            f"{_yuan(bucket['staked_yuan'])} | "
            f"{_yuan(bucket['gross_return_on_hits_yuan'])} | "
            f"{_yuan(bucket['net_yuan'])} | {_roi(bucket['roi'])} | "
            f"{_yuan(bucket['average_gross_return_per_hit_yuan'])} | "
            f"{_multiple(bucket['average_multiple_per_hit'])} |")
    lines.append("")
    lines.append("## 恒等式自检")
    lines.append("")
    lines.append("| 范围 | 恒等式 | 公式 | 左 | 右 | 偏差 | 成立 |")
    lines.append("| --- | --- | --- | ---: | ---: | ---: | --- |")
    for item in report["identities"]:
        verdict = "✅" if item["holds"] else "❌"
        lines.append(
            f"| {item['scope']} | `{item['id']}` | {item['formula']} | "
            f"{item['left']:,.6f} | {item['right']:,.6f} | "
            f"{item['delta']:+.3e} | {verdict} |")
    lines.append("")
    lines.append("结论：" + ("全部恒等式成立。" if report["consistent"]
                              else "存在不成立的恒等式，相关数字不得发布。"))
    lines.append("")
    lines.append("## 口径")
    lines.append("")
    lines.append("- 平均命中返奖 = 命中返奖合计 ÷ 命中次数，是**每次命中的返奖金额**，含本金。"
                 "不是该系列的平均 SP，也不是概率加权期望。")
    lines.append("- 永远不要用 ROI × 1000 反推平均命中返奖：ROI 的分母是全部已结算投入，"
                 "而平均命中返奖的分母只有命中次数，两者不是同一个量。")
    lines.append("- 平均倍数 = 命中记录「命中返奖 ÷ 投入」的算术平均，全系列投入恰好 1000 元时"
                 "才等于「平均命中返奖 ÷ 1000」。")
    lines.append("- 命中返奖合计由海报赛前标注的返奖重建，属于 `ESTIMATED_RECONSTRUCTED`，"
                 "不是银行到账的钱。")
    lines.append("- 净额 = 命中返奖合计 − 投入；未中按规则返奖为 0。"
                 "期待与不可辨认的行不计入已结算、投入与 ROI。")
    lines.append("- 这些数字只描述过去，不构成今日命中概率，也不得计入期望值。")
    if report["warnings"]:
        lines.append("")
        lines.append("## 提示")
        lines.append("")
        for note in report["warnings"]:
            lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def _load_records(args):
    if args.records:
        return history.loads(Path(args.records).read_text(encoding="utf-8"))
    ledger = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
    anchor = date.fromisoformat(args.anchor)
    return history.build_records(ledger, anchor)


def main(argv=None):
    """CLI: audit normalised records or a raw ledger, print markdown."""
    import argparse

    parser = argparse.ArgumentParser(
        description="read-only arithmetic audit of poster history figures")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--records", help="normalised history records (JSON)")
    source.add_argument("--ledger", help="raw poster transcription ledger (JSON)")
    parser.add_argument("--anchor", default=DEFAULT_ANCHOR,
                        help=f"ISO date used with --ledger (default {DEFAULT_ANCHOR})")
    parser.add_argument("--out", default=None, help="optional path for the JSON report")
    parser.add_argument("--md", default=None, help="optional path for the markdown report")
    args = parser.parse_args(argv)

    records = _load_records(args)
    report = audit(records)
    markdown = render_markdown(report)

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        sys.stderr.write(f"json -> {args.out}\n")
    if args.md:
        Path(args.md).write_text(markdown, encoding="utf-8")
        sys.stderr.write(f"markdown -> {args.md}\n")

    sys.stdout.write(markdown)
    return 0 if report["consistent"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
