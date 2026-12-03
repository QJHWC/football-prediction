"""Money scenarios for a poster ticket whose real per-choice split is unknown.

Two hard rules, both from the 2026-11-28 review of the 11-27 report:

1. The per-base-bet amounts must sum exactly to the ticket's own total stake. A
   4元 two-choice ticket is 2元+2元, never 3.65元+4.00元 by accident of mixing
   an SP with a stake.
2. When the shop's real split is unknown, publish *named scenarios* — equal
   stake and equal return — each carrying an explicit assumption flag. Never
   present one of them as the ticket's true conditional payout, and never scale
   a 2元 unit scenario up to a 1000元 poster stake as if the split were known.

All money is carried in integer cents internally so 500+500 always makes 1000
and dutching can never lose a cent to rounding. Nothing here invents a
probability: the expected gross return stays 本金 × (1 + EV), never negative,
and a negative outcome is reported as a negative expected *net*, a separate field.
"""

from __future__ import annotations

import math

EQUAL_STAKE = "EQUAL_STAKE_ASSUMED"
EQUAL_RETURN = "EQUAL_RETURN_ASSUMED"
KNOWN_SPLIT = "SHOP_SPLIT_PROVIDED"
# 2026-12-02 the user confirmed the shop splits every multi-choice ticket evenly.
# That is no longer an assumption to be hedged — it is the stated buying method.
USER_CONFIRMED_EQUAL_STAKE = "USER_CONFIRMED_EQUAL_STAKE"

BASE_BET_YUAN = 2


def _cents(value, name):
    """Yuan in, integer cents out. Rejects bools, non-finite and sub-cent input."""
    if isinstance(value, bool):
        raise ValueError(f"{name}: boolean is not money")
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: invalid amount") from exc
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError(f"{name}: must be a positive finite amount")
    cents = round(amount * 100)
    if abs(amount * 100 - cents) > 1e-6:
        raise ValueError(f"{name}: money must resolve to whole cents")
    return int(cents)


def validate_split(components, total_yuan):
    """Per-base-bet amounts in yuan, or raise when they do not add up.

    `components` is either an int (number of equal base bets) or a list of
    amounts. A mismatch means the split is wrong; the total is never redefined.
    """
    total = _cents(total_yuan, "total_yuan")
    if isinstance(components, bool):
        raise ValueError("components must be a count or a list of amounts")
    if isinstance(components, int):
        if components < 1:
            raise ValueError("base bet count must be at least one")
        if total % components:
            raise ValueError("total stake is not divisible into equal base bets")
        cents = [total // components] * components
    elif isinstance(components, (list, tuple)):
        cents = [_cents(value, "base bet amount") for value in components]
        if not cents:
            raise ValueError("at least one base bet amount is required")
    else:
        raise ValueError("components must be a count or a list of amounts")
    if sum(cents) != total:
        raise ValueError("各基础注金额之和必须等于方案总本金")
    return [value / 100 for value in cents]


def _sp_products(components):
    values = []
    if not isinstance(components, (list, tuple)) or not components:
        raise ValueError("at least one base bet is required")
    for component in components:
        sp = float(component.get("sp_product", component.get("gross_multiple", 0)))
        if not math.isfinite(sp) or sp <= 0:
            raise ValueError("每个基础注都需要正的赔率乘积")
        values.append(sp)
    return values


def split_evenly(total_yuan, parts, base_yuan=BASE_BET_YUAN):
    """Split a stake into `parts` amounts that are each a multiple of `base_yuan`.

    A 1000-yuan three-way ticket cannot be 333.33/333.33/333.33: the venue sells
    in 2-yuan base bets, so the real split is 334/334/332. This returns the
    amounts plus the rounding story so a report can state it instead of
    pretending the thirds are exact.
    """
    if isinstance(parts, bool) or not isinstance(parts, int) or parts < 1:
        raise ValueError("parts must be a positive integer")
    total = _cents(total_yuan, "total_yuan")
    base = _cents(base_yuan, "base_yuan")
    if base <= 0 or total % base:
        raise ValueError(f"total stake is not a multiple of the {base_yuan:g}-yuan base bet")
    units = total // base
    share, remainder = divmod(units, parts)
    if share < 1:
        raise ValueError("total stake is too small to fund every base bet")
    cent_amounts = []
    for index in range(parts):
        extra = 1 if index < remainder else 0
        cent_amounts.append((share + extra) * base)
    return dict(total_cents=total, base_cents=base, parts=parts,
                cent_amounts=cent_amounts,
                yuan_amounts=[c / 100 for c in cent_amounts],
                exact=remainder == 0,
                remainder_base_bets=remainder,
                note=("等额可分" if remainder == 0 else
                      f"{parts} 注无法完全等分：{remainder} 注各多 1 个 {base_yuan:g} 元基础注"))


def equal_stake(components, total_yuan, *, user_confirmed=False):
    """Even split. Each winning base bet returns its own stake × SP.

    `user_confirmed=True` marks the split as the shop's stated method
    (`USER_CONFIRMED_EQUAL_STAKE`, 2026-12-02) rather than an assumption. The
    arithmetic is identical; only the provenance label changes, so a report can
    stop hedging without pretending the number became more precise.

    When the stake cannot divide into equal 2-yuan base bets (a 1000-yuan
    three-way ticket is the common case), the remainder is spread one base bet
    at a time and reported, never silently rounded away.
    """
    sps = _sp_products(components)
    split = split_evenly(total_yuan, len(sps))
    amounts = split["yuan_amounts"]
    rows = [dict(index=i, stake_yuan=amounts[i], sp_product=sps[i],
                 return_if_this_wins_yuan=round(amounts[i] * sps[i], 2))
            for i in range(len(amounts))]
    returns = [row["return_if_this_wins_yuan"] for row in rows]
    scenario = USER_CONFIRMED_EQUAL_STAKE if user_confirmed else EQUAL_STAKE
    note = ("用户已确认店铺按等额分配本金（2026-12-02）。"
            if user_confirmed else
            "假设店铺把本金等额分到每个基础注；这是情景，不是票面事实。")
    if not split["exact"]:
        note += f" {split['note']}。"
    return dict(
        scenario=scenario, assumption=scenario, split_known=False,
        assumption_note=note,
        total_yuan=round(sum(amounts), 2), base_bets=len(amounts), rows=rows,
        best_case_return_yuan=max(returns), worst_win_return_yuan=min(returns),
        loss_return_yuan=0.0, rounding=split)


def equal_return(components, total_yuan):
    """Dutch the ticket so every base bet pays the same gross amount.

    Only meaningful when at most one base bet can win (mutually exclusive
    choices inside one match). That is the caller's claim, not this function's:
    it returns the assumption flag and never verifies exclusivity. Rounding drift
    is absorbed by the largest stake so the parts still total the stake exactly.
    """
    sps = _sp_products(components)
    total = _cents(total_yuan, "total_yuan")
    weights = [1 / sp for sp in sps]
    unit_cents = total / sum(weights)
    cents = [int(round(unit_cents * weight)) for weight in weights]
    drift = total - sum(cents)
    cents[cents.index(max(cents))] += drift
    gross = round(unit_cents / 100, 2)
    rows = [dict(index=i, stake_yuan=cents[i] / 100, sp_product=sps[i],
                 return_if_this_wins_yuan=gross) for i in range(len(cents))]
    return dict(
        scenario=EQUAL_RETURN, assumption=EQUAL_RETURN, split_known=False,
        assumption_note="假设店铺按等返奖拆票；需要各基础注互斥才有意义，本函数不验证互斥。",
        total_yuan=sum(cents) / 100, base_bets=len(cents), rows=rows,
        best_case_return_yuan=gross, worst_win_return_yuan=gross,
        loss_return_yuan=0.0)


def unknown_split_scenarios(components, total_yuan):
    """Both disclosed scenarios side by side, never one presented as the truth."""
    return [equal_stake(components, total_yuan), equal_return(components, total_yuan)]


def expected_amounts(total_yuan, ev):
    """本金 × (1 + EV) for the gross field; the net may be negative and stays separate."""
    total = _cents(total_yuan, "total_yuan") / 100
    if isinstance(ev, bool) or not isinstance(ev, (int, float)) or not math.isfinite(ev):
        raise ValueError("EV must be a finite number")
    gross = total * (1 + float(ev))
    if gross < 0:
        raise ValueError("期望总返奖不得为负；负净收益只能写入预期净收益")
    return dict(total_yuan=total, ev=float(ev),
                expected_gross_yuan=round(gross, 2),
                expected_net_yuan=round(gross - total, 2))


def describe(scenarios):
    """Short Chinese lines for a report; no scenario is called the real payout."""
    lines = []
    for scenario in scenarios:
        if scenario["scenario"] == USER_CONFIRMED_EQUAL_STAKE:
            label = "等额分配（用户已确认）"
        elif scenario["scenario"] == EQUAL_STAKE:
            label = "等额情景"
        else:
            label = "等返奖情景"
        lines.append(f"{label}：本金 {scenario['total_yuan']:.2f}元 / {scenario['base_bets']}注；"
                     f"命中回收 {scenario['worst_win_return_yuan']:.2f}–"
                     f"{scenario['best_case_return_yuan']:.2f}元；{scenario['assumption_note']}")
    if not any(s["scenario"] == USER_CONFIRMED_EQUAL_STAKE for s in scenarios):
        lines.append("多选票实际分注未知时，以上两种情景都不是票面真实条件返奖。")
    return lines
