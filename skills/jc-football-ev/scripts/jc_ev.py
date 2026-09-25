#!/usr/bin/env python3
"""China Sporttery football EV calculator for daily J竞彩足球 slates."""

from __future__ import annotations

import argparse
import csv
import itertools
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


MAIN_PLAYS = {"SPF", "RQSPF", "胜平负", "让球胜平负"}
HIGH_VARIANCE_PLAYS = {"BF", "ZJQ", "BQC", "比分", "总进球", "半全场"}
DRAW_WORDS = ("平", "让平")
ADDITIONAL_PROB_FIELDS = (
    ("opta_prob", 0.20),
    ("elo_prob", 0.15),
    ("bookmaker_consensus_prob", 0.20),
    ("poisson_prob", 0.20),
    ("xg_model_prob", 0.20),
)


def parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw or raw in {"--", "-", "NA", "N/A"}:
        return None
    raw = raw.replace("%", "")
    try:
        num = float(raw)
    except ValueError:
        return None
    if "%" in value or num > 1:
        return num / 100 if num <= 100 else None
    return num


def parse_odds(value: str | None) -> float | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw or raw in {"--", "-", "NA", "N/A"}:
        return None
    try:
        odds = float(raw)
    except ValueError:
        return None
    return odds if odds > 1 else None


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    raw = value.strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "单", "可单关", "allow", "allowed"}


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def money_floor(amount: float, unit: int) -> int:
    if amount < unit:
        return 0
    return int(amount // unit) * unit


def pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.1%}"


def yuan(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def play_label(row: "Row") -> str:
    return row.play + (row.display_handicap if row.display_handicap else "")


def format_handicap(value: str) -> str:
    raw = value.strip()
    if not raw:
        return ""
    if raw.startswith("[") and raw.endswith("]"):
        return raw
    return f"[{raw}]"


@dataclass
class Row:
    raw: dict[str, str]
    index: int
    poly_norm: float | None = None
    base_prob: float | None = None
    adj_prob: float | None = None
    disagreement: float | None = None
    source_count: int = 0
    confidence: str = "low"
    uncertainty_penalty: float = 0.0
    base_ev: float | None = None
    ev: float | None = None
    breakeven: float | None = None
    decision: str = "复核"
    reason: str = ""

    @property
    def date(self) -> str:
        return self.raw.get("date", "").strip()

    @property
    def match_id(self) -> str:
        return self.raw.get("match_id", "").strip() or self.match

    @property
    def match(self) -> str:
        return self.raw.get("match", "").strip()

    @property
    def play(self) -> str:
        return self.raw.get("play", "").strip()

    @property
    def handicap(self) -> str:
        return self.raw.get("handicap", "").strip()

    @property
    def display_handicap(self) -> str:
        if self.handicap:
            return format_handicap(self.handicap)
        if self.play in MAIN_PLAYS:
            return "[0]"
        return ""

    @property
    def outcome(self) -> str:
        return self.raw.get("outcome", "").strip()

    @property
    def odds(self) -> float | None:
        return parse_odds(self.raw.get("sporttery_sp"))

    @property
    def signana_prob(self) -> float | None:
        return parse_float(self.raw.get("signana_prob"))

    @property
    def poly_raw(self) -> float | None:
        return parse_float(self.raw.get("polymarket_raw_prob"))

    @property
    def manual_prob(self) -> float | None:
        return parse_float(self.raw.get("manual_prob"))

    @property
    def additional_probs(self) -> list[tuple[str, float, float]]:
        values = []
        for field, weight in ADDITIONAL_PROB_FIELDS:
            prob = parse_float(self.raw.get(field))
            if prob is not None:
                values.append((field, prob, weight))
        return values

    @property
    def news_adjustment(self) -> float:
        return clamp(parse_float(self.raw.get("news_adjustment")) or 0.0, -0.08, 0.08)

    @property
    def lineup_adjustment(self) -> float:
        return clamp(parse_float(self.raw.get("lineup_adjustment")) or 0.0, -0.08, 0.08)

    @property
    def market_movement_adjustment(self) -> float:
        return clamp(parse_float(self.raw.get("market_movement_adjustment")) or 0.0, -0.05, 0.05)

    @property
    def account_signal_score(self) -> float:
        value = parse_float(self.raw.get("account_signal_score"))
        return clamp(value or 0.0, -1.0, 1.0)

    @property
    def account_signal_adjustment(self) -> float:
        # Wallet signals are directional nudges, not independent probabilities.
        return clamp(self.account_signal_score * 0.04, -0.04, 0.04)

    @property
    def account_signal_notes(self) -> str:
        return self.raw.get("account_signal_notes", "").strip()

    @property
    def recommended_play_type(self) -> str:
        return self.raw.get("recommended_play_type", "").strip() or play_label(self)

    @property
    def stable_or_attack(self) -> str:
        return self.raw.get("stable_or_attack", "").strip()

    @property
    def scenario_loss_if_wrong(self) -> str:
        return self.raw.get("scenario_loss_if_wrong", "").strip()

    @property
    def market_key(self) -> str:
        return "|".join([self.match_id, self.play, self.handicap])

    @property
    def leg_key(self) -> str:
        bits = [self.match_id, self.match, self.play]
        if self.display_handicap:
            bits.append(self.display_handicap)
        bits.append(self.outcome)
        return " ".join(bits)

    @property
    def is_draw_like(self) -> bool:
        return any(word == self.outcome or self.outcome.endswith(word) for word in DRAW_WORDS)

    @property
    def is_high_variance(self) -> bool:
        return self.play in HIGH_VARIANCE_PLAYS

    @property
    def is_main_play(self) -> bool:
        return self.play in MAIN_PLAYS

    @property
    def handicap_value(self) -> int | None:
        raw = self.handicap.replace("[", "").replace("]", "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    @property
    def is_deep_favorite_reverse(self) -> bool:
        handicap = self.handicap_value
        return self.play in MAIN_PLAYS and handicap is not None and handicap <= -2 and self.outcome in {"让负", "让平"}

    @property
    def is_single_allowed(self) -> bool:
        return parse_bool(self.raw.get("is_single_allowed"), default=False)

    @property
    def single_marker_source(self) -> str:
        return self.raw.get("single_marker_source", "").strip()

    @property
    def single_marker_label(self) -> str:
        source = self.single_marker_source
        if "blue_single_equivalent=true" in source:
            return "API蓝单=是"
        if "blue_single_equivalent=false" in source:
            return "API蓝单=否"
        if source:
            return source
        return "单" if self.is_single_allowed else "非单"

    @property
    def is_pass_allowed(self) -> bool:
        return parse_bool(self.raw.get("is_pass_allowed"), default=True)

    @property
    def is_handicap_antifavorite(self) -> bool:
        handicap = self.handicap_value
        if self.play not in MAIN_PLAYS or handicap is None:
            return False
        if handicap < 0 and self.outcome == "让负":
            return True
        if handicap > 0 and self.outcome == "让胜":
            return True
        return False

    @property
    def is_antifavorite_or_draw(self) -> bool:
        return self.is_draw_like or self.is_handicap_antifavorite


def load_rows(path: Path) -> list[Row]:
    with path.open(newline="", encoding="utf-8") as f:
        return [Row(raw=row, index=i + 1) for i, row in enumerate(csv.DictReader(f))]


def compute_probabilities(rows: list[Row]) -> None:
    poly_sums: dict[str, float] = defaultdict(float)
    poly_counts: dict[str, int] = defaultdict(int)
    for row in rows:
        if row.poly_raw is not None:
            poly_sums[row.market_key] += row.poly_raw
            poly_counts[row.market_key] += 1

    for row in rows:
        if row.poly_raw is not None and poly_sums[row.market_key] > 0:
            if poly_counts[row.market_key] > 1:
                row.poly_norm = row.poly_raw / poly_sums[row.market_key]
            else:
                # A single candidate row usually stores an already-derived market probability.
                row.poly_norm = row.poly_raw

        probs: list[tuple[str, float, float]] = []
        if row.manual_prob is not None:
            probs.append(("manual", row.manual_prob, 0.35))
        if row.signana_prob is not None:
            probs.append(("signana", row.signana_prob, 0.25))
        if row.poly_norm is not None:
            probs.append(("poly", row.poly_norm, 0.25))
        probs.extend(row.additional_probs)

        if row.manual_prob is not None and len(probs) == 1:
            row.base_prob = row.manual_prob
            row.uncertainty_penalty = 0.01
            row.source_count = 1
        elif row.signana_prob is not None and row.poly_norm is not None and len(probs) == 2:
            row.base_prob = 0.45 * row.signana_prob + 0.55 * row.poly_norm
            row.disagreement = abs(row.signana_prob - row.poly_norm)
            row.uncertainty_penalty = min(0.04, 0.35 * row.disagreement)
            row.source_count = 2
        elif probs:
            total_weight = sum(weight for _, _, weight in probs)
            row.base_prob = sum(prob * weight for _, prob, weight in probs) / total_weight
            raw_probs = [prob for _, prob, _ in probs]
            row.disagreement = max(raw_probs) - min(raw_probs) if len(raw_probs) > 1 else None
            row.source_count = len(probs)
            if len(probs) == 1:
                row.uncertainty_penalty = 0.04
            else:
                row.uncertainty_penalty = min(0.07, 0.25 * (row.disagreement or 0))

        if row.base_prob is not None:
            total_adjustment = (
                row.news_adjustment
                + row.lineup_adjustment
                + row.market_movement_adjustment
                + row.account_signal_adjustment
            )
            row.adj_prob = clamp(row.base_prob - row.uncertainty_penalty + total_adjustment, 0.001, 0.999)
            if row.source_count >= 4 and (row.disagreement or 0) <= 0.08:
                row.confidence = "high"
            elif row.source_count >= 2 and (row.disagreement or 0.0) <= 0.16:
                row.confidence = "medium"
            else:
                row.confidence = "low"

        if row.odds is not None:
            row.breakeven = 1 / row.odds
        if row.odds is not None and row.base_prob is not None:
            row.base_ev = row.base_prob * row.odds - 1
        if row.odds is not None and row.adj_prob is not None:
            row.ev = row.adj_prob * row.odds - 1


def classify_rows(rows: list[Row], main_min_ev: float, attack_min_ev: float) -> None:
    for row in rows:
        if row.odds is None:
            row.decision = "复核"
            row.reason = "缺少体彩SP"
            continue
        if row.adj_prob is None or row.ev is None:
            row.decision = "复核"
            row.reason = "缺少可信概率，需人工估算或补充市场/模型数据"
            continue
        if row.ev < 0 and row.base_ev is not None and row.base_ev >= 0:
            row.decision = "候选"
            row.reason = "基础EV为正但折后不够，需球队新闻确认"
            continue
        if row.ev < 0:
            if row.account_signal_score >= 0.35 and row.ev >= -0.12:
                row.decision = "候选"
                row.reason = "账户信号支持但折后EV为负，只能风险容忍复核"
                continue
            row.decision = "不买"
            row.reason = "折后概率低于盈亏平衡概率"
            continue

        if row.account_signal_score <= -0.35:
            row.decision = "候选"
            row.reason = "账户信号反向，正EV降级复核"
            continue

        if row.source_count < 2 and row.ev < max(attack_min_ev, 0.15):
            row.decision = "候选"
            row.reason = "单源概率且优势不够厚，不能进主仓"
            continue

        if row.is_deep_favorite_reverse and row.ev < max(attack_min_ev, 0.25):
            row.decision = "候选"
            row.reason = "深盘热门反向，赛后规则限制为小额攻击复核，不自动进主票"
            continue

        if row.is_high_variance:
            if row.ev >= attack_min_ev:
                row.decision = "攻击"
                row.reason = "高波动玩法正EV，只能小仓位"
            else:
                row.decision = "候选"
                row.reason = "高波动玩法，EV不足攻击阈值"
            continue

        if (
            row.is_main_play
            and 1.25 <= (row.odds or 0) <= 1.85
            and row.ev >= main_min_ev
            and row.confidence in {"medium", "high"}
            and not row.is_draw_like
        ):
            row.decision = "主仓"
            row.reason = "低到中赔率正EV，可作主仓候选"
        elif row.ev >= attack_min_ev:
            row.decision = "攻击"
            row.reason = "高EV但波动较大，适合攻击层"
        else:
            row.decision = "候选"
            row.reason = "轻微正EV，需结合球队新闻再决定"


@dataclass
class Ticket:
    ticket_id: str
    kind: str
    legs: list[Row]
    stake: int
    odds: float
    ev: float

    @property
    def payout(self) -> float:
        return self.stake * self.odds

    @property
    def desc(self) -> str:
        return " + ".join(row.leg_key for row in self.legs)


@dataclass
class DutchingMarket:
    key: str
    match_id: str
    match: str
    play: str
    handicap: str
    rows: list[Row]

    @property
    def odds_sum_inverse(self) -> float:
        return sum(1 / (row.odds or 1) for row in self.rows)

    @property
    def all_single_allowed(self) -> bool:
        return all(row.is_single_allowed for row in self.rows)

    @property
    def can_break_even(self) -> bool:
        return self.all_single_allowed and self.odds_sum_inverse <= 1

    def roi(self) -> float:
        inverse_sum = self.odds_sum_inverse
        if inverse_sum <= 0:
            return 0.0
        return (1 / inverse_sum) - 1

    def equal_payout(self, budget: int) -> float:
        inverse_sum = self.odds_sum_inverse
        return 0.0 if inverse_sum <= 0 else budget / inverse_sum

    def stake_plan(self, budget: int) -> list[tuple[str, float, float]]:
        payout = self.equal_payout(budget)
        return [(row.outcome, payout / (row.odds or 1), row.odds or 0.0) for row in self.rows]

    def status(self) -> str:
        if not self.all_single_allowed:
            return "不可执行：非全单"
        if self.can_break_even:
            return "理论可保本"
        return f"不可保本：理论锁亏{abs(self.roi()):.1%}"


def dutching_markets(rows: list[Row]) -> dict[str, DutchingMarket]:
    grouped: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        if row.play not in MAIN_PLAYS or row.odds is None:
            continue
        grouped[row.market_key].append(row)

    markets: dict[str, DutchingMarket] = {}
    for key, market_rows in grouped.items():
        outcomes = {row.outcome for row in market_rows}
        if len(outcomes) != 3:
            continue
        first = market_rows[0]
        markets[key] = DutchingMarket(
            key=key,
            match_id=first.match_id,
            match=first.match,
            play=first.play,
            handicap=first.handicap,
            rows=market_rows,
        )
    return markets


def dutching_status(row: Row, markets: dict[str, DutchingMarket]) -> str:
    market = markets.get(row.market_key)
    if market is None:
        return "-"
    return market.status()


def recommendation_action(row: Row) -> str:
    if row.decision == "不买":
        return "不买"
    if row.decision in {"复核", "候选"}:
        return "观察"
    if row.is_single_allowed:
        return "单关" if row.decision == "主仓" else "单关/攻击"
    if row.is_pass_allowed:
        return "2x1/过关" if row.decision == "主仓" else "2x1/攻击"
    return "观察"


def pick_singles(rows: list[Row], base_budget: int, profit_bank: int, min_ticket: int, max_attack_ticket: int) -> list[Ticket]:
    tickets: list[Ticket] = []
    main_rows = sorted([r for r in rows if r.decision == "主仓" and r.is_single_allowed], key=lambda r: r.ev or -1, reverse=True)[:3]
    attack_rows = sorted([r for r in rows if r.decision == "攻击" and r.is_single_allowed], key=lambda r: r.ev or -1, reverse=True)[:3]

    total_bank = base_budget + profit_bank
    per_outcome_cap = money_floor(total_bank * 0.35, min_ticket)

    def add_layer(layer_rows: list[Row], pool: float, kind: str, prefix: str, cap: int | None = None) -> None:
        if not layer_rows:
            return
        raw_stake = min(pool / len(layer_rows), per_outcome_cap)
        if cap is not None:
            raw_stake = min(raw_stake, cap)
        stake = money_floor(raw_stake, min_ticket)
        if stake < min_ticket:
            return
        for idx, row in enumerate(layer_rows, 1):
            row_stake = stake
            if row.play in {"BF", "比分", "BQC", "半全场"}:
                row_stake = money_floor(min(row_stake, 12), min_ticket)
            elif row.play in {"ZJQ", "总进球"}:
                row_stake = money_floor(min(row_stake, 20), min_ticket)
            if row_stake < min_ticket:
                continue
            odds = row.odds or 0.0
            ev = row.ev or 0.0
            tickets.append(Ticket(f"{prefix}{idx}", kind, [row], row_stake, odds, ev))

    add_layer(main_rows, base_budget * 0.60, "单关主仓", "S")
    add_layer(attack_rows, profit_bank, "利润仓攻击", "A", max_attack_ticket)
    return tickets


def generate_combos(
    rows: list[Row],
    growth_budget: int,
    min_ticket: int,
    max_combos: int,
    combo_min_ev: float,
    corr_discount: float,
) -> list[Ticket]:
    eligible = [
        r
        for r in rows
        if r.odds is not None
        and r.adj_prob is not None
        and r.ev is not None
        and r.ev >= 0.02
        and not (r.is_deep_favorite_reverse and r.ev < 0.25)
        and r.is_pass_allowed
        and r.decision in {"主仓", "攻击", "候选"}
        and r.play not in {"BF", "比分", "BQC", "半全场"}
    ]
    combos: list[Ticket] = []
    for left, right in itertools.combinations(eligible, 2):
        if left.match_id == right.match_id:
            continue
        odds = (left.odds or 0) * (right.odds or 0)
        hit_prob = (left.adj_prob or 0) * (right.adj_prob or 0) * corr_discount
        ev = hit_prob * odds - 1
        if ev >= combo_min_ev:
            combos.append(Ticket("C", "2x1增收", [left, right], 0, odds, ev))

    combos.sort(key=lambda t: t.ev, reverse=True)
    combos = combos[:max_combos]
    if not combos:
        return []
    stake = money_floor(growth_budget / len(combos), min_ticket)
    if stake < min_ticket:
        return []
    for idx, combo in enumerate(combos, 1):
        combo.ticket_id = f"C{idx}"
        combo.stake = stake
    return combos


def thematic_combo_candidates(rows: list[Row], corr_discount: float, limit: int = 5) -> list[Ticket]:
    eligible = [
        r
        for r in rows
        if r.odds is not None
        and r.adj_prob is not None
        and r.is_pass_allowed
        and r.is_antifavorite_or_draw
        and not (r.is_deep_favorite_reverse and (r.ev or 0) < 0.25)
        and r.decision in {"主仓", "攻击", "候选"}
    ]
    combos: list[Ticket] = []
    for left, right in itertools.combinations(eligible, 2):
        if left.match_id == right.match_id:
            continue
        # Prefer paired anti-favorite theses: two handicap-cover legs or two actual draws.
        same_thesis = (left.is_handicap_antifavorite and right.is_handicap_antifavorite) or (left.is_draw_like and right.is_draw_like)
        if not same_thesis:
            continue
        odds = (left.odds or 0) * (right.odds or 0)
        hit_prob = (left.adj_prob or 0) * (right.adj_prob or 0) * corr_discount
        ev = hit_prob * odds - 1
        combos.append(Ticket("T", "同逻辑2x1候选", [left, right], 0, odds, ev))
    combos.sort(key=lambda t: (t.ev, t.odds), reverse=True)
    return combos[:limit]


def risk_table(tickets: list[Ticket]) -> list[tuple[str, str, float, float, float]]:
    total_stake = sum(t.stake for t in tickets)
    total_payout = sum(t.payout for t in tickets)
    stake_by_leg: dict[str, float] = defaultdict(float)
    payout_by_leg: dict[str, float] = defaultdict(float)
    tickets_by_leg: dict[str, list[str]] = defaultdict(list)
    for ticket in tickets:
        for leg in ticket.legs:
            stake_by_leg[leg.leg_key] += ticket.stake
            payout_by_leg[leg.leg_key] += ticket.payout
            tickets_by_leg[leg.leg_key].append(ticket.ticket_id)

    rows = []
    for leg in sorted(payout_by_leg, key=payout_by_leg.get, reverse=True):
        net_if_miss = total_payout - payout_by_leg[leg] - total_stake
        rows.append((leg, "|".join(tickets_by_leg[leg]), stake_by_leg[leg], payout_by_leg[leg], net_if_miss))
    return rows


def is_risk_ticket(ticket: Ticket) -> bool:
    if "攻击" in ticket.kind or "风险" in ticket.kind or "容忍" in ticket.kind:
        return True
    return any(
        leg.is_high_variance
        or leg.decision == "攻击"
        or leg.is_draw_like
        or leg.is_deep_favorite_reverse
        for leg in ticket.legs
    )


def render_ticket_table(tickets: list[Ticket]) -> list[str]:
    if not tickets:
        return ["- 空仓。"]
    ticket_rows = []
    for ticket in tickets:
        multiplier = max(1, ticket.stake // 2)
        source = "风险/利润预算" if is_risk_ticket(ticket) else "本金/稳定预算"
        ticket_rows.append(
            [
                ticket.ticket_id,
                ticket.kind,
                ticket.desc,
                source,
                f"{multiplier}倍",
                f"{ticket.stake}元",
                yuan(ticket.payout),
                f"{ticket.ev:.1%}",
            ]
        )
    return md_table(["票", "类型", "内容", "资金来源", "倍数", "金额", "理论奖金", "组合EV"], ticket_rows)


def pick_risk_tolerant_tickets(
    rows: list[Row],
    risk_budget: int,
    min_ticket: int,
    max_picks: int = 1,
) -> list[Ticket]:
    """Return actionable picks even when the strict positive-EV gate has no ticket.

    This mode is intentionally not bankroll-protective. It ranks known-probability,
    single-buyable rows by two different user intents:
    1) highest hit probability;
    2) best EV among non-low-odds outcomes.
    """
    eligible = [
        row
        for row in rows
        if row.odds is not None
        and row.adj_prob is not None
        and row.ev is not None
        and row.is_single_allowed
        and row.source_count >= 2
    ]
    if not eligible:
        return []

    probability_pick = max(eligible, key=lambda row: (row.adj_prob or 0.0, row.ev or -9.0))

    value_pool = [row for row in eligible if (row.odds or 0.0) >= 2.0]
    if not value_pool:
        value_pool = eligible
    value_pick = max(value_pool, key=lambda row: (row.ev or -9.0, row.adj_prob or 0.0))

    # Default to one actual order. If the value/odds pick has a materially better
    # EV, choose it; otherwise choose the highest-probability pick.
    if ((value_pick.ev or -9.0) - (probability_pick.ev or -9.0)) >= 0.05:
        picks = [("风险容忍-EV/赔率优先", value_pick)]
    else:
        picks = [("风险容忍-概率优先", probability_pick)]
    picks = picks[:max_picks]
    stake_pool = risk_budget if risk_budget > 0 else min_ticket * len(picks)
    stake = money_floor(max(min_ticket, stake_pool / max(1, len(picks))), min_ticket)

    tickets = []
    for idx, (kind, row) in enumerate(picks, 1):
        tickets.append(Ticket(f"R{idx}", kind, [row], stake, row.odds or 0.0, row.ev or 0.0))
    return tickets


def md_table(headers: list[str], rows: Iterable[Iterable[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return lines


def render_report(
    rows: list[Row],
    tickets: list[Ticket],
    base_budget: int,
    risk_budget: int,
    growth_budget: int,
    corr_discount: float,
    dutching_budget: int = 1500,
    recommendation_mode: str = "risk_tolerant",
    strict_ticket_count: int = 0,
) -> str:
    lines: list[str] = []
    dutching_by_key = dutching_markets(rows)
    lines.append("# 竞彩足球 EV 报告")
    lines.append("")
    lines.append(f"- 本金主仓预算：{base_budget} 元")
    lines.append(f"- 风险/攻击仓预算：{risk_budget} 元")
    lines.append(f"- 增收 2x1 预算上限：{growth_budget} 元")
    lines.append(f"- 推荐模式：{recommendation_mode}")
    if recommendation_mode == "risk_tolerant" and tickets and strict_ticket_count == 0:
        lines.append("- 说明：以下下单方案是风险容忍排序，不代表正EV；用于“愿意承担风险也要给推荐”的场景。")
    lines.append("")

    lines.append("## 数据概览")
    match_count = len({row.match_id for row in rows})
    play_counts: dict[str, int] = defaultdict(int)
    for row in rows:
        play_counts[row.play] += 1
    lines.append(f"- 覆盖场次：{match_count} 场")
    lines.append("- 玩法行数：" + ", ".join(f"{play}={play_counts[play]}" for play in sorted(play_counts)))
    lines.append("")

    display_rows = [
        row
        for row in rows
        if row.decision in {"主仓", "攻击", "不买"} or row.ev is not None or row.source_count > 0
    ]
    if not display_rows:
        display_rows = [row for row in rows if row.play in MAIN_PLAYS][:30]

    data_rows = []
    for row in display_rows:
        data_rows.append(
            [
                row.match_id,
                row.match,
                play_label(row),
                row.outcome,
                "-" if row.odds is None else f"{row.odds:.2f}",
                pct(row.signana_prob),
                pct(row.poly_norm),
                pct(row.adj_prob),
                f"{row.account_signal_score:.2f}" if row.account_signal_score else "-",
                row.account_signal_notes or "-",
                str(row.source_count),
                row.confidence,
                "-" if row.ev is None else f"{row.ev:.1%}",
                row.recommended_play_type,
                row.stable_or_attack or row.decision,
                row.scenario_loss_if_wrong or "-",
                row.single_marker_label,
                "是" if row.is_single_allowed else "否",
                dutching_status(row, dutching_by_key),
                "是" if row.is_pass_allowed else "否",
                recommendation_action(row),
            ]
        )
    lines.extend(
        md_table(
            [
                "场次",
                "比赛",
                "玩法",
                "选项",
                "体彩SP",
                "Signana",
                "Poly归一",
                "折后概率",
                "账户信号",
                "账户说明",
                "源数",
                "置信",
                "EV",
                "建议玩法",
                "层级",
                "错判亏损",
                "单关标识",
                "是否可单买",
                "若全包三项是否可保本",
                "过关",
                "推荐动作",
            ],
            data_rows,
        )
    )
    if len(display_rows) < len(rows):
        lines.append(f"- 已省略 {len(rows) - len(display_rows)} 行无概率复核项；完整赔率见输入 CSV。")
    lines.append("")

    lines.append(f"## 单场三项覆盖检测（{dutching_budget}元）")
    dutching_rows = []
    for market in dutching_by_key.values():
        odds_text = " / ".join(f"{row.outcome}@{row.odds:.2f}" for row in market.rows if row.odds is not None)
        stake_text = " / ".join(f"{outcome}:{yuan(stake)}" for outcome, stake, _ in market.stake_plan(dutching_budget))
        payout = market.equal_payout(dutching_budget)
        dutching_rows.append(
            [
                market.match_id,
                market.match,
                market.play + (f"({market.handicap})" if market.handicap else ""),
                "全可单" if market.all_single_allowed else "非全单",
                odds_text,
                f"{market.odds_sum_inverse:.3f}",
                market.status(),
                stake_text,
                yuan(payout - dutching_budget),
            ]
        )
    if dutching_rows:
        lines.extend(
            md_table(
                ["场次", "比赛", "玩法", "单关执行", "三项SP", "倒数和", "保本判断", "等返分配", "全包净盈亏"],
                dutching_rows,
            )
        )
        lines.append("- 只有倒数和 <= 1 且三项均可单买时，三项全包才可能理论保本；否则属于锁定负收益或不可执行。")
    else:
        lines.append("- 无完整三项主玩法可检测。")
    lines.append("")

    no_buy = [r for r in rows if r.decision == "不买"]
    lines.append("## 严格EV不买清单")
    if no_buy:
        lines.extend(md_table(["比赛", "玩法", "选项", "理由"], [[r.match, r.play, r.outcome, r.reason] for r in no_buy]))
    else:
        lines.append("- 无。")
    lines.append("")

    review = [r for r in rows if r.decision in {"复核", "候选"} and (r.ev is not None or r.source_count > 0)]
    lines.append("## 候选/复核清单")
    if review:
        lines.extend(md_table(["比赛", "玩法", "选项", "EV", "理由"], [[r.match, r.play, r.outcome, "-" if r.ev is None else f"{r.ev:.1%}", r.reason] for r in review]))
    else:
        missing_count = sum(1 for r in rows if r.adj_prob is None)
        if missing_count:
            lines.append(f"- 当前有 {missing_count} 行缺少模型/市场概率，暂不进入买入候选。")
        else:
            lines.append("- 无。")
    lines.append("")

    thematic = thematic_combo_candidates(rows, corr_discount)
    lines.append("## 同逻辑2x1候选")
    if thematic:
        candidate_rows = []
        for ticket in thematic:
            candidate_rows.append([ticket.desc, f"{ticket.odds:.2f}", f"{ticket.ev:.1%}", yuan(ticket.odds * 20)])
        lines.extend(md_table(["组合", "组合SP", "折后EV", "20元理论奖金"], candidate_rows))
        lines.append("- 这些不是自动下单；用于页面不支持单关时优先复核，尤其是两场同为反热门不穿盘或两场同为平局。")
    else:
        lines.append("- 无。")
    lines.append("")

    lines.append("## 下单方案")
    stable_tickets = [ticket for ticket in tickets if not is_risk_ticket(ticket)]
    risk_tickets = [ticket for ticket in tickets if is_risk_ticket(ticket)]
    lines.append("")
    lines.append("### 稳定投资方案")
    lines.extend(render_ticket_table(stable_tickets))
    lines.append("")
    lines.append("### 风险搏一搏方案")
    lines.extend(render_ticket_table(risk_tickets))
    if not tickets:
        lines.append("")
        lines.append("- 无自动下单方案；只建议人工复核，不建议重仓。")
    elif recommendation_mode == "risk_tolerant" and strict_ticket_count == 0:
        lines.append("")
        lines.append("- 注意：这些是风险容忍下的最优排序，不是严格正EV票；买入逻辑是“承担已知负EV/不确定性，换取命中率或赔率”。")
    lines.append("")

    lines.append("## 单腿失误压力")
    if tickets:
        risk_rows = []
        for leg, ticket_ids, stake_touching, payout_lost, net_if_miss in risk_table(tickets):
            risk_rows.append([leg, ticket_ids, yuan(stake_touching), yuan(payout_lost), yuan(net_if_miss)])
        lines.extend(md_table(["单腿", "影响票", "触达金额", "损失理论奖金", "仅该腿错净收益"], risk_rows))
    else:
        lines.append("- 无推荐票，暂无组合压力。")
    lines.append("")

    total_stake = sum(t.stake for t in tickets)
    total_payout = sum(t.payout for t in tickets)
    main_count = len([ticket for ticket in tickets if not is_risk_ticket(ticket)])
    attack_count = len([ticket for ticket in tickets if is_risk_ticket(ticket)])
    if not tickets:
        judgement = "今天不适合重仓；如果要买，只能等补齐概率和球队新闻后小仓位攻击。"
    elif recommendation_mode == "risk_tolerant" and strict_ticket_count == 0:
        judgement = "严格EV没有买点；风险容忍模式给出可买排序，但不要理解为保本或正期望。"
    elif main_count == 0 and attack_count > 0:
        judgement = "今天不适合主仓保底，只适合小仓位攻击高收益方向。"
    elif attack_count > 0:
        judgement = "今天可以主仓少量参与，并用攻击层冲高收益，但不要加码低赔热门。"
    else:
        judgement = "今天只适合稳健参与，不适合强行冲高收益。"
    lines.append("## 一句话判断")
    lines.append(f"- {judgement}")
    lines.append(f"- 推荐投入 {total_stake} / 可用资金 {base_budget + risk_budget} 元；全中理论返奖 {yuan(total_payout)} 元。")
    if attack_count > 0:
        lines.append("- 攻击票只使用昨日利润仓；如果亏损，不追加动用本金主仓。")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Calculate Sporttery football EV and staking plan.")
    parser.add_argument("--slate", type=Path, required=True, help="CSV in templates/daily_slate.csv format")
    parser.add_argument("--budget", type=int, default=300, help="Base principal budget in CNY")
    parser.add_argument("--risk-budget", type=int, default=None, help="Risk/attack budget in CNY")
    parser.add_argument("--profit-bank", type=int, default=0, help="Backward-compatible alias for risk budget")
    parser.add_argument("--growth-budget", type=int, default=None, help="Optional 2x1 growth budget; default is 25%% of base budget")
    parser.add_argument("--max-attack-ticket", type=int, default=40, help="Maximum stake per profit-bank attack ticket")
    parser.add_argument("--min-ticket", type=int, default=4, help="Minimum practical ticket amount; 4 means official 2 yuan x 2")
    parser.add_argument("--main-min-ev", type=float, default=0.03)
    parser.add_argument("--attack-min-ev", type=float, default=0.12)
    parser.add_argument("--combo-min-ev", type=float, default=0.08)
    parser.add_argument("--corr-discount", type=float, default=0.90)
    parser.add_argument("--max-combos", type=int, default=4)
    parser.add_argument("--dutch-budget", type=int, default=1500, help="Budget used for single-match three-way dutching checks")
    parser.add_argument(
        "--recommendation-mode",
        choices=["strict", "risk_tolerant"],
        default="risk_tolerant",
        help="strict outputs only positive-EV tickets; risk_tolerant also ranks best actionable picks when strict mode is empty",
    )
    args = parser.parse_args()

    rows = load_rows(args.slate)
    compute_probabilities(rows)
    classify_rows(rows, args.main_min_ev, args.attack_min_ev)
    growth_budget = args.growth_budget if args.growth_budget is not None else money_floor(args.budget * 0.25, args.min_ticket)
    risk_budget = args.risk_budget if args.risk_budget is not None else args.profit_bank
    tickets = pick_singles(rows, args.budget, risk_budget, args.min_ticket, args.max_attack_ticket)
    tickets.extend(generate_combos(rows, growth_budget, args.min_ticket, args.max_combos, args.combo_min_ev, args.corr_discount))
    strict_ticket_count = len(tickets)
    if args.recommendation_mode == "risk_tolerant" and not tickets:
        tickets.extend(pick_risk_tolerant_tickets(rows, risk_budget, args.min_ticket))
    print(
        render_report(
            rows,
            tickets,
            args.budget,
            risk_budget,
            growth_budget,
            args.corr_discount,
            args.dutch_budget,
            args.recommendation_mode,
            strict_ticket_count,
        )
    )


if __name__ == "__main__":
    main()
