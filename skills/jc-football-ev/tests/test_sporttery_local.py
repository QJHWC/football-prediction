"""Independent, offline forward tests for an afternoon shop-plan review.

Run with: python3 -B -m unittest discover -s skills/jc-football-ev/tests
          -p test_sporttery_local.py -v

Fixtures are fabricated raw API responses, not captured odds or credentials.
Numerical oracles use probability identities, not the implementation's helpers.
Failures are intentionally not marked expectedFailure: they are release gates.
"""

from __future__ import annotations

import copy
import hashlib
import io
import itertools
import json
import math
import os
import socket
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
import urllib.response
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock


sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import sporttery_local as local
    import fetch_sporttery_odds as fetch
finally:
    sys.path.pop(0)


DAY = "2026-09-07"
NOW = datetime(2026, 9, 7, 7, 0, tzinfo=timezone.utc)  # 15:00 Shanghai.
HOME, DRAW, AWAY = "\u4e3b\u80dc", "\u5e73", "\u5ba2\u80dc"
WIN, LOSS = "\u80dc", "\u8d1f"
HWIN, HDRAW, HLOSS = "\u8ba9\u80dc", "\u8ba9\u5e73", "\u8ba9\u8d1f"
OTHER = "\u5176\u5b83"
CONSIDER, HOLD, NO = "\u53ef\u8003\u8651", "\u6682\u7f13", "\u4e0d\u8ddf"
MID = "\u5468\u4e00001"
EXACT_SCORES = (
    "1:0 2:0 2:1 3:0 3:1 3:2 4:0 4:1 4:2 5:0 5:1 5:2 "
    "0:0 1:1 2:2 3:3 "
    "0:1 0:2 1:2 0:3 1:3 2:3 0:4 1:4 2:4 0:5 1:5 2:5"
).split()
POOL_FIELDS = {
    "HAD": {"h": HOME, "d": DRAW, "a": AWAY},
    "HHAD": {"h": HWIN, "d": HDRAW, "a": HLOSS},
    "TTG": {f"s{i}": str(i) if i < 7 else "7+" for i in range(8)},
    "HAFU": {a + b: x + y for a, x in zip("hda", (WIN, DRAW, LOSS))
             for b, y in zip("hda", (WIN, DRAW, LOSS))},
    "CRS": {
        **{f"s{int(s[0]):02d}s{int(s[2]):02d}": s for s in EXACT_SCORES},
        "s1sh": WIN + OTHER, "s1sd": DRAW + OTHER, "s1sa": LOSS + OTHER,
    },
}
PLAY_FOR_POOL = {"HAD": "SPF", "HHAD": "RQSPF", "CRS": "BF",
                 "TTG": "ZJQ", "HAFU": "BQC"}


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    allow_nan=False).encode()).hexdigest()


def raw_fixture(count=1):
    matches = []
    for i in range(count):
        match = {
            "matchId": 900001 + i, "matchNumStr": f"\u5468\u4e00{i + 1:03d}",
            "homeTeamAbbName": f"Home-{i + 1}", "awayTeamAbbName": f"Away-{i + 1}",
            "leagueAbbName": "Synthetic league", "businessDate": DAY,
            "matchDate": DAY, "matchTime": "20:00:00", "matchStatus": "Selling",
            "poolList": [{"poolCode": pool, "poolStatus": "Selling",
                          "bettingSingle": 1, "bettingAllup": 1}
                         for pool in POOL_FIELDS],
        }
        for pool, fields in POOL_FIELDS.items():
            match[pool.lower()] = dict.fromkeys(fields, "10.00")
            match[pool.lower()].update(updateDate=DAY, updateTime="14:55:00")
        match["had"].update(h="2.40", d="3.50", a="4.20")
        match["hhad"]["goalLine"] = "-1"
        matches.append(match)
    return {"errorCode": "0", "value": {
        "matchInfoList": [{"subMatchList": matches}],
        "allUpList": {pool: [{"formula": f} for f in
                              ("Single", "2x1", "3x1", "3x3", "3x4", "4x11", "8x247")]
                      for pool in POOL_FIELDS},
    }}


def raw_matches(raw):
    return raw["value"]["matchInfoList"][0]["subMatchList"]


def snapshot_fixture(raw):
    return {"schema_version": "sporttery-local-snapshot/v1", "business_date": DAY,
            "fetched_at": (NOW - timedelta(minutes=5)).isoformat(),
            "source_url": fetch.API_URL, "transport": "direct_proxy_handler_empty",
            "raw_sha256": sha(raw), "raw": raw}


def reference(kind="bookmaker", lineage="independent-feed-A"):
    ref = {"source": "Synthetic external reference", "source_url": "https://reference.invalid/model",
           "lineage": lineage, "uses_sporttery": False,
           "settlement_scope": "regulation_90",
           "observed_at": (NOW - timedelta(hours=1)).isoformat(), "kind": kind}
    if kind == "bookmaker":
        ref["odds_1x2"] = {"home": 2.0, "draw": 10 / 3, "away": 5.0}
    else:
        ref.update(lambda_home=1.4, lambda_away=0.9)
    return ref


def evidence_fixture(raw, kind="bookmaker"):
    return {"business_date": DAY, "matches": [
        {"match_id": m["matchNumStr"], "home": m["homeTeamAbbName"],
         "away": m["awayTeamAbbName"], "references": [reference(kind)],
         "context": {"verified": True, "checked_at": NOW.isoformat(),
                     "sources": ["https://context.invalid/team-news"],
                     "summary": "Synthetic pre-match context checked", "risk_flags": []}}
        for m in raw_matches(raw)]}


def selection(play="SPF", outcome=HOME, **kwargs):
    return {"play": play, "outcome": outcome, **kwargs}


def leg(i=1, choices=None):
    return {"match_id": f"\u5468\u4e00{i:03d}", "home": f"Home-{i}",
            "away": f"Away-{i}", "selections": choices or [selection()]}


def ticket(pass_type="Single", legs=None, multiplier=1, **kwargs):
    return {"id": "Shop-A", "pass_type": pass_type, "multiplier": multiplier,
            "legs": legs if legs is not None else [leg()], **kwargs}


def plan_fixture(tickets=None, **kwargs):
    return {"schema_version": "sporttery-shop-plan/v1", "business_date": DAY,
            "provider": "Synthetic afternoon shop", "tickets": tickets or [], **kwargs}


def pmf(k, rate):
    return math.exp(-rate) * rate ** k / math.factorial(k)


def side(h, a):
    return WIN if h > a else DRAW if h == a else LOSS


@lru_cache(maxsize=16)
def probability_oracle(lh, la, handicap=-1, share=None):
    """Independent full-score enumeration; HT conditional on FT uses binomials.

    Given H total goals, HT goals are Binomial(H, share). This computes the
    half/full joint law without copying the product-of-two-score-matrices code.
    The tail at the fixture rates is below 1e-15; do not renormalize it away.
    """
    out = {p: dict.fromkeys(POOL_FIELDS[k].values(), 0.0)
           for k, p in PLAY_FOR_POOL.items() if p != "BQC" or share is not None}
    for h in range(26):
        for a in range(26):
            p = pmf(h, lh) * pmf(a, la)
            s = side(h, a)
            out["SPF"][{WIN: HOME, DRAW: DRAW, LOSS: AWAY}[s]] += p
            out["RQSPF"][{WIN: HWIN, DRAW: HDRAW, LOSS: HLOSS}[side(h + handicap, a)]] += p
            exact = f"{h}:{a}"
            out["BF"][exact if exact in EXACT_SCORES else s + OTHER] += p
            out["ZJQ"][str(h + a) if h + a < 7 else "7+"] += p
            if share is not None and p > 1e-18:
                for hh in range(h + 1):
                    ph = math.comb(h, hh) * share ** hh * (1 - share) ** (h - hh)
                    for ah in range(a + 1):
                        pa = math.comb(a, ah) * share ** ah * (1 - share) ** (a - ah)
                        out["BQC"][side(hh, ah) + s] += p * ph * pa
    return out


class OfflineCase(unittest.TestCase):
    def setUp(self):
        # These guards are active even when an assertion fails. Only the HTTPS
        # handler is replaced in transport tests; no real sockets or child apps.
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "socket.create_connection", "socket.getaddrinfo",
                       "subprocess.Popen", "os.system",
                       "urllib.request.HTTPHandler.http_open",
                       "urllib.request.HTTPSHandler.https_open"):
            patcher = mock.patch(target, side_effect=AssertionError("Forbidden I/O: " + target))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.raw = raw_fixture()
        self.snapshot = snapshot_fixture(self.raw)
        self.evidence = evidence_fixture(self.raw)

    def review(self, tickets=None, **kwargs):
        self.snapshot["raw_sha256"] = sha(self.raw)
        return local.build_review(plan_fixture(tickets, **kwargs), self.snapshot,
                                  self.evidence, NOW)

    def first_ticket(self, t=None, **kwargs):
        return self.review([t if t is not None else ticket()], **kwargs)["tickets"][0]

    def prepare_matches(self, count):
        self.raw = raw_fixture(count)
        self.snapshot = snapshot_fixture(self.raw)
        self.evidence = evidence_fixture(self.raw)

    def assert_not_recommended(self, report):
        for t in report["tickets"]:
            self.assertNotEqual(t["action"], CONSIDER)

    def assert_invalid_ticket(self, t):
        out = self.first_ticket(t)
        self.assertTrue(out.get("invalid", False), out)
        self.assertEqual(out["action"], NO)
        self.assertFalse(out["components"])
        return out


class ProbabilityTests(OfflineCase):
    def test_five_markets_all_54_probabilities_against_independent_oracle(self):
        self.evidence = evidence_fixture(self.raw, "poisson")
        ref = self.evidence["matches"][0]["references"][0]
        ref.update(first_half_share=0.43, first_half_source="Synthetic fitted half-time dataset")
        result = self.review()["matches"][0]
        self.assertEqual(result["coverage"], {"SPF": 3, "RQSPF": 3, "BF": 31, "ZJQ": 8, "BQC": 9})
        expected = probability_oracle(1.4, 0.9, -1, 0.43)
        stressed = [probability_oracle(1.4 * h, 0.9 * a, -1, 0.43)
                    for h, a in itertools.product((0.9, 1.1), repeat=2)]
        for row in result["rows"]:
            play, outcome = row["play"], row["outcome"]
            p = expected[play][outcome]
            lower = max(0, min(p, *(s[play][outcome] for s in stressed)) - 0.03)
            with self.subTest(play=play, outcome=outcome):
                self.assertAlmostEqual(row["probability"], p, delta=2e-11)
                self.assertAlmostEqual(row["stress_probability"], lower, delta=2e-11)
                self.assertAlmostEqual(row["ev"], p * row["sp"] - 1, delta=2e-10)
                self.assertAlmostEqual(row["stress_ev"], lower * row["sp"] - 1, delta=2e-10)
                self.assertAlmostEqual(row["breakeven_probability"], 1 / row["sp"])
                if lower:
                    self.assertAlmostEqual(row["minimum_sp"], 1 / lower, delta=1e-7)
        for play in expected:
            self.assertAlmostEqual(sum(r["probability"] for r in result["rows"] if r["play"] == play), 1)

    def test_total_goals_tail_and_exact_score_have_closed_form_values(self):
        dist = local.goal_distributions(1.4, 0.9, -1)
        self.assertAlmostEqual(dist["BF"]["2:1"], math.exp(-2.3) * 1.4 ** 2 / 2 * 0.9)
        for k in range(7):
            self.assertAlmostEqual(dist["ZJQ"][str(k)], pmf(k, 2.3))
        self.assertAlmostEqual(dist["ZJQ"]["7+"], 1 - sum(pmf(k, 2.3) for k in range(7)))

    def test_half_full_joint_is_not_product_of_marginals(self):
        dist = local.goal_distributions(1.4, 0.9, -1, 0.43)
        joint = dist["BQC"][WIN + WIN]
        p_half_win = sum(v for key, v in dist["BQC"].items() if key[0] == WIN)
        self.assertGreater(abs(joint - p_half_win * dist["SPF"][HOME]), 0.05)
        for full, spf in ((WIN, HOME), (DRAW, DRAW), (LOSS, AWAY)):
            self.assertAlmostEqual(sum(v for k, v in dist["BQC"].items() if k[1] == full), dist["SPF"][spf])

    def test_positive_and_negative_handicap_from_home_perspective(self):
        for line in (-2, -1, 1, 2):
            with self.subTest(handicap=line):
                actual = local.goal_distributions(1.4, 0.9, line)["RQSPF"]
                for key, value in probability_oracle(1.4, 0.9, line)["RQSPF"].items():
                    self.assertAlmostEqual(actual[key], value)
        self.assertEqual(local.label_for("RQSPF", 2, 1, -1), HDRAW)
        self.assertEqual(local.label_for("RQSPF", 0, 1, 1), HDRAW)

    def test_bookmaker_devig_and_spf_only_no_invented_other_markets(self):
        odds = self.evidence["matches"][0]["references"][0]["odds_1x2"]
        odds.update(home=1.9, draw=3.2, away=4.5)
        z = sum(1 / v for v in odds.values())
        rows = self.review()["matches"][0]["rows"]
        for outcome, k in ((HOME, "home"), (DRAW, "draw"), (AWAY, "away")):
            row = next(r for r in rows if r["play"] == "SPF" and r["outcome"] == outcome)
            self.assertAlmostEqual(row["probability"], (1 / odds[k]) / z)
        for row in rows:
            if row["play"] != "SPF":
                self.assertIsNone(row["probability"])
                self.assertIsNone(row["ev"])
                self.assertEqual(row["action"], HOLD)

    def test_poisson_without_half_share_does_not_invent_half_full(self):
        self.evidence = evidence_fixture(self.raw, "poisson")
        rows = self.review()["matches"][0]["rows"]
        for row in rows:
            self.assertEqual(row["probability"] is None, row["play"] == "BQC")

    def test_bookmaker_total_roundtrip_recovers_goal_rates(self):
        expected = probability_oracle(1.4, 0.9)
        p_over = 1 - sum(pmf(k, 2.3) for k in range(3))
        ref = reference()
        ref["odds_1x2"] = {k: 1 / expected["SPF"][v] for k, v in (("home", HOME), ("draw", DRAW), ("away", AWAY))}
        ref["total"] = {"line": 2.5, "over_odds": 1 / p_over, "under_odds": 1 / (1 - p_over)}
        probs, _, params = local.reference_model(ref, NOW, NOW + timedelta(hours=5), -1)
        self.assertAlmostEqual(params["lambda_home"], 1.4, places=7)
        self.assertAlmostEqual(params["lambda_away"], 0.9, places=7)
        self.assertAlmostEqual(probs["BF"]["1:0"], math.exp(-2.3) * 1.4)

    def test_missing_reference_does_not_use_execution_odds_for_edge(self):
        self.evidence = None
        out = self.first_ticket()
        self.assertEqual(out["cost_yuan"], 2)
        self.assertIsNone(out["expected_gross_yuan"])
        self.assertIsNone(out["ev"])
        self.assertEqual(out["action"], HOLD)


class TicketMathTests(OfflineCase):
    def test_single_and_four_yuan_shop_unit_are_two_yuan_times_multiplier(self):
        out = self.first_ticket(ticket(multiplier=2, shop_cost_yuan=4))
        self.assertEqual(out["base_bets"], 1)
        self.assertEqual(out["cost_yuan"], 4)
        self.assertEqual(out["maximum_capital_at_risk_yuan"], 4)
        self.assertAlmostEqual(out["expected_gross_yuan"], 4 * 0.5 * 2.4)
        self.assertAlmostEqual(out["expected_net_yuan"], 0.8)
        self.assertAlmostEqual(out["ev"], 0.2)
        self.assertAlmostEqual(out["stress_ev"], 0.47 * 2.4 - 1)
        self.assertEqual(out["action"], CONSIDER)

    def test_two_match_parlay_expected_return_and_full_stake_risk(self):
        self.prepare_matches(2)
        raw_matches(self.raw)[1]["had"]["h"] = "2.50"
        out = self.first_ticket(ticket("2x1", [leg(1), leg(2)], multiplier=5))
        self.assertEqual(out["cost_yuan"], 10)
        self.assertAlmostEqual(out["components"][0]["probability"], 0.25)
        self.assertAlmostEqual(out["components"][0]["gross_if_wins_yuan"], 60)
        self.assertAlmostEqual(out["expected_gross_yuan"], 15)
        self.assertAlmostEqual(out["expected_net_yuan"], 5)
        self.assertAlmostEqual(out["ev"], 0.5)
        self.assertEqual(out["action"], CONSIDER)

    def test_two_by_two_compound_parlay_expands_four_distinct_base_bets(self):
        self.prepare_matches(2)
        for match in raw_matches(self.raw):
            match["had"]["d"] = "4.00"
        choices = [selection(), selection(outcome=DRAW)]
        out = self.first_ticket(ticket("2x1", [leg(1, choices), leg(2, choices)], multiplier=3))
        self.assertEqual(out["base_bets"], 4)
        self.assertEqual(out["cost_yuan"], 24)
        self.assertEqual(len({tuple(c["selections"]) for c in out["components"]}), 4)
        self.assertAlmostEqual(sum(c["probability"] for c in out["components"]), 0.8 ** 2)
        self.assertAlmostEqual(out["expected_gross_yuan"], 6 * (0.5 * 2.4 + 0.3 * 4) ** 2)
        self.assertAlmostEqual(out["expected_net_yuan"], 10.56)

    def test_three_by_four_system_includes_three_doubles_and_one_treble(self):
        self.prepare_matches(3)
        out = self.first_ticket(ticket("3x4", [leg(1), leg(2), leg(3)], multiplier=2))
        self.assertEqual(Counter(len(c["selections"]) for c in out["components"]), {2: 3, 3: 1})
        self.assertEqual(out["base_bets"], 4)
        self.assertEqual(out["cost_yuan"], 16)
        self.assertAlmostEqual(out["expected_gross_yuan"], 4 * (3 * 1.2 ** 2 + 1.2 ** 3))
        self.assertAlmostEqual(out["expected_net_yuan"], 8.192)

    def test_system_with_multi_selection_counts_subsets_not_just_ticket_label(self):
        self.prepare_matches(3)
        out = self.first_ticket(ticket("3x4", [leg(1, [selection(), selection(outcome=DRAW)]), leg(2), leg(3)]))
        self.assertEqual(out["base_bets"], 2 + 2 + 1 + 2)
        self.assertEqual(out["cost_yuan"], 14)
        self.assertAlmostEqual(out["expected_gross_yuan"], 2 * (2 * 2.25 * 1.2 + 1.2 ** 2 + 2.25 * 1.2 ** 2))

    def test_four_by_eleven_and_eight_by_247_system_costs(self):
        for count, name, sizes in ((4, "4x11", (2, 3, 4)), (8, "8x247", range(2, 9))):
            with self.subTest(system=name):
                self.prepare_matches(count)
                out = self.first_ticket(ticket(name, [leg(i) for i in range(1, count + 1)]))
                bets = sum(math.comb(count, k) for k in sizes)
                self.assertEqual(out["base_bets"], bets)
                self.assertEqual(out["cost_yuan"], 2 * bets)
                self.assertAlmostEqual(out["expected_gross_yuan"], 2 * sum(math.comb(count, k) * 1.2 ** k for k in sizes))

    def test_mixed_play_parlay_uses_each_outcome_probability(self):
        self.prepare_matches(2)
        self.evidence = evidence_fixture(self.raw, "poisson")
        out = self.first_ticket(ticket("2x1", [leg(1, [selection("BF", "1:0")]), leg(2, [selection("ZJQ", "2")])]))
        p = math.exp(-2.3) * 1.4 * pmf(2, 2.3)
        self.assertEqual(out["base_bets"], 1)
        self.assertAlmostEqual(out["components"][0]["probability"], p)
        self.assertAlmostEqual(out["expected_gross_yuan"], 2 * p * 100)

    def test_same_match_cross_market_singles_add_expectations_not_probabilities(self):
        self.evidence = evidence_fixture(self.raw, "poisson")
        out = self.first_ticket(ticket(legs=[leg(1, [selection(), selection("BF", "1:0")])], multiplier=2))
        p = probability_oracle(1.4, 0.9)["SPF"][HOME]
        self.assertEqual(out["base_bets"], 2)
        self.assertEqual(out["cost_yuan"], 8)
        self.assertTrue(all(len(c["selections"]) == 1 for c in out["components"]))
        self.assertAlmostEqual(out["expected_gross_yuan"], 4 * (p * 2.4 + math.exp(-2.3) * 1.4 * 10))

    def test_negative_and_stress_only_negative_edges_have_distinct_actions(self):
        for sp, expected in ((1.8, NO), (2.0, NO), (2.05, HOLD), (2.4, CONSIDER)):
            with self.subTest(sp=sp):
                raw_matches(self.raw)[0]["had"]["h"] = str(sp)
                out = self.first_ticket()
                self.assertAlmostEqual(out["ev"], 0.5 * sp - 1)
                self.assertEqual(out["action"], expected)

    def test_positive_ticket_cannot_hide_negative_ev_leg(self):
        self.prepare_matches(2)
        raw_matches(self.raw)[0]["had"]["h"] = "1.80"
        raw_matches(self.raw)[1]["had"]["h"] = "4.00"
        out = self.first_ticket(ticket("2x1", [leg(1), leg(2)]))
        self.assertAlmostEqual(out["ev"], 0.8)
        self.assertEqual(out["action"], HOLD)

    def test_shop_sp_is_repriced_using_current_raw_api(self):
        out = self.first_ticket(ticket(legs=[leg(1, [selection(quoted_sp=3.0)])]))
        self.assertEqual(out["selections"][0]["shop_sp"], 3.0)
        self.assertEqual(out["selections"][0]["sp"], 2.4)
        self.assertAlmostEqual(out["expected_gross_yuan"], 2.4)
        self.assertAlmostEqual(out["ev"], 0.2)

    def test_cost_mismatch_and_budget_do_not_change_original_multipliers(self):
        out = self.first_ticket(ticket(multiplier=5, shop_cost_yuan=20))
        self.assertEqual(out["cost_yuan"], 10)
        self.assertEqual(out["action"], HOLD)
        out = self.first_ticket(ticket(multiplier=5), budget_yuan=8)
        self.assertEqual(out["multiplier"], 5)
        self.assertEqual(out["cost_yuan"], 10)
        self.assertEqual(out["action"], HOLD)

    def test_shared_match_exposure_adds_capital_once_per_ticket(self):
        self.prepare_matches(2)
        report = self.review([ticket(legs=[leg(1, [selection(), selection(outcome=DRAW)])]),
                              ticket("2x1", [leg(1), leg(2)], id="Shop-B")])
        self.assertEqual(report["total_planned_cost_yuan"], 6)
        self.assertEqual(report["shared_match_exposure_yuan"], {MID: 6, leg(2)["match_id"]: 2})


class PurchaseAndEvidenceTests(OfflineCase):
    def test_advancement_and_missing_settlement_scope_cannot_supply_probabilities(self):
        for scope in (None, "advancement", "extra_time"):
            with self.subTest(scope=scope):
                self.evidence["matches"][0]["references"][0]["settlement_scope"] = scope
                out = self.first_ticket()
                self.assertIsNone(out["ev"])
                self.assertNotEqual(out["action"], CONSIDER)

    def test_pool_cutoff_blocks_only_that_play(self):
        raw_matches(self.raw)[0]["poolList"][0].update(poolCloseDate=DAY, poolCloseTime="14:59:00")
        out = self.first_ticket()
        self.assertNotEqual(out["action"], CONSIDER)
        self.assertAlmostEqual(out["ev"], .2)

    def test_example_flag_never_becomes_real_recommendation(self):
        self.evidence["example_only"] = True
        out = self.first_ticket()
        self.assertEqual(out["action"], HOLD)
        self.assertAlmostEqual(out["ev"], .2)

    def test_missing_options_are_exposed_not_silently_omitted(self):
        del raw_matches(self.raw)[0]["crs"]["s01s01"]
        report = self.review()
        self.assertEqual(report["matches"][0]["missing_options"]["BF"], ["1:1"])
        self.assertEqual(report["matches"][0]["coverage"]["BF"], 30)

    def test_business_date_keeps_after_midnight_fixture_not_other_sales_day(self):
        self.prepare_matches(3)
        raw_matches(self.raw)[1].update(matchDate="2026-09-08", matchTime="01:00:00")
        raw_matches(self.raw)[2]["businessDate"] = "2026-09-08"
        report = self.review([ticket("2x1", [leg(1), leg(2)])])
        self.assertEqual({m["match_id"] for m in report["matches"]}, {MID, leg(2)["match_id"]})
        self.assertEqual(report["tickets"][0]["cost_yuan"], 2)
        self.assertEqual(report["tickets"][0]["action"], CONSIDER)

    def test_single_flag_is_specific_to_play(self):
        raw_matches(self.raw)[0]["poolList"][1]["bettingSingle"] = 0
        self.assertEqual(self.first_ticket()["action"], CONSIDER)
        self.assert_invalid_ticket(ticket(legs=[leg(1, [selection("RQSPF", HDRAW, handicap=-1)])]))

    def test_missing_pool_or_suspended_pool_is_not_buyable(self):
        for mode in ("missing", "suspended", "missing_sp"):
            with self.subTest(mode=mode):
                self.prepare_matches(1)
                match = raw_matches(self.raw)[0]
                if mode == "missing":
                    match["poolList"].pop(0)
                elif mode == "suspended":
                    match["poolList"][0]["poolStatus"] = "Suspended"
                else:
                    match["had"]["h"] = "--"
                self.assert_invalid_ticket(ticket())

    def test_pass_permission_and_current_formula_are_both_required(self):
        for mode in ("permission", "formula"):
            with self.subTest(mode=mode):
                self.prepare_matches(2)
                if mode == "permission":
                    raw_matches(self.raw)[0]["poolList"][0]["bettingAllup"] = 0
                else:
                    self.raw["value"]["allUpList"]["HAD"] = [{"formula": "3x1"}]
                self.assert_invalid_ticket(ticket("2x1", [leg(1), leg(2)]))

    def test_string_zero_does_not_mask_true_alternate_pass_flag(self):
        self.prepare_matches(2)
        raw_matches(self.raw)[0]["poolList"][0].update(bettingAllup="0", cbtAllUp="1")
        # The normalizer and extractor must agree on the same raw availability.
        normalized = fetch.normalize_json(self.raw, DAY, "businessDate", fetched_at=NOW.isoformat())
        self.assertTrue(normalized["events"][0]["markets"][0]["is_pass_allowed"])
        out = self.first_ticket(ticket("2x1", [leg(1), leg(2)]))
        self.assertFalse(out.get("invalid", False), out["reasons"])
        self.assertEqual(out["cost_yuan"], 2)
        self.assertAlmostEqual(out["ev"], 0.44)

    def test_scan_never_recommends_pool_with_neither_single_nor_pass_permission(self):
        raw_matches(self.raw)[0]["poolList"][0].update(bettingSingle=0, bettingAllup=0)
        rows = self.review()["matches"][0]["rows"]
        row = next(r for r in rows if r["play"] == "SPF" and r["outcome"] == HOME)
        self.assertFalse(row["single_allowed"])
        self.assertFalse(row["pass_allowed"])
        self.assertNotEqual(row["action"], CONSIDER)

    def test_closed_match_and_kickoff_boundary_block_positive_ev(self):
        for mode in ("closed", "kickoff"):
            with self.subTest(mode=mode):
                self.prepare_matches(1)
                match = raw_matches(self.raw)[0]
                match.update({"matchStatus": "Closed"} if mode == "closed" else {"matchTime": "15:00:00"})
                out = self.first_ticket()
                self.assertAlmostEqual(out["ev"], 0.2)
                self.assertNotEqual(out["action"], CONSIDER)

    def test_sales_cutoff_before_kickoff_blocks_purchase_even_if_status_lags(self):
        raw_matches(self.raw)[0]["sellEndTime"] = "2026-09-07 14:59:00"
        out = self.first_ticket()
        self.assertAlmostEqual(out["ev"], 0.2)
        self.assertNotEqual(out["action"], CONSIDER)

    def test_snapshot_freshness_including_exact_boundary(self):
        for seconds, expected in ((1800, CONSIDER), (1801, HOLD), (-1, HOLD)):
            with self.subTest(age_seconds=seconds):
                self.snapshot["fetched_at"] = (NOW - timedelta(seconds=seconds)).isoformat()
                self.assertEqual(self.first_ticket()["action"], expected)

    def test_bad_reference_lineage_or_timestamps_cannot_self_validate(self):
        changes = ({"uses_sporttery": True}, {"lineage": "shop-tip"},
                   {"source_url": "https://webapi.sporttery.cn/odds"},
                   {"source": ""}, {"observed_at": "2026-09-07T15:00:00"},
                   {"observed_at": (NOW - timedelta(hours=73)).isoformat()},
                   {"observed_at": (NOW + timedelta(seconds=1)).isoformat()})
        for change in changes:
            with self.subTest(change=change):
                self.evidence = evidence_fixture(self.raw)
                self.evidence["matches"][0]["references"][0].update(change)
                out = self.first_ticket()
                self.assertIsNone(out["ev"])
                self.assertNotEqual(out["action"], CONSIDER)

    def test_context_missing_stale_risky_or_wrong_team_blocks_recommendation(self):
        for mode in ("missing", "stale", "risk", "teams"):
            with self.subTest(mode=mode):
                self.evidence = evidence_fixture(self.raw)
                ev = self.evidence["matches"][0]
                if mode == "missing":
                    ev.pop("context")
                elif mode == "stale":
                    ev["context"]["checked_at"] = (NOW - timedelta(hours=25)).isoformat()
                elif mode == "risk":
                    ev["context"]["risk_flags"] = ["Unconfirmed starting goalkeeper"]
                else:
                    ev["home"], ev["away"] = ev["away"], ev["home"]
                self.assertNotEqual(self.first_ticket()["action"], CONSIDER)

    def test_duplicate_lineage_not_double_weighted(self):
        refs = self.evidence["matches"][0]["references"]
        duplicate = copy.deepcopy(refs[0])
        duplicate["odds_1x2"] = {"home": 1.25, "draw": 10, "away": 10}
        refs.append(duplicate)
        report = self.review([ticket()])
        self.assertEqual(len(report["matches"][0]["source_receipts"]), 1)
        self.assertAlmostEqual(report["tickets"][0]["selections"][0]["probability"], 0.5)

    def test_independent_source_disagreement_blocks_positive_center_ev(self):
        extra = reference(lineage="independent-feed-B")
        extra["odds_1x2"] = {"home": 1.25, "draw": 10, "away": 10}
        self.evidence["matches"][0]["references"].append(extra)
        out = self.first_ticket()
        self.assertAlmostEqual(out["selections"][0]["probability"], 0.65)
        self.assertAlmostEqual(out["ev"], 0.56)
        self.assertEqual(out["action"], HOLD)

    def test_invalid_poisson_inputs_and_unfitted_half_share_are_discarded(self):
        changes = ({"lambda_home": "NaN"}, {"lambda_away": 0},
                   {"lambda_home": True}, {"first_half_share": 0.5},
                   {"btts_yes": 0.99})
        for change in changes:
            with self.subTest(change=change):
                self.evidence = evidence_fixture(self.raw, "poisson")
                self.evidence["matches"][0]["references"][0].update(change)
                self.assertIsNone(self.first_ticket()["ev"])

    def test_unsupported_asian_quarter_total_rejected_not_relabelled(self):
        ref = reference()
        ref["total"] = {"line": 2.25, "over_odds": 2, "under_odds": 2}
        with self.assertRaises(ValueError):
            local.reference_model(ref, NOW, NOW + timedelta(hours=5), -1)

    def test_replayed_snapshot_cannot_claim_proxy_or_unverified_origin(self):
        for change in ({"transport": "http_proxy"}, {"transport": None},
                       {"source_url": "https://shop.invalid/odds"}):
            with self.subTest(change=change):
                self.snapshot = snapshot_fixture(self.raw)
                self.snapshot.update(change)
                try:
                    out = self.first_ticket()
                except ValueError:
                    continue
                self.assertNotEqual(out["action"], CONSIDER)


class InvalidInputTests(OfflineCase):
    def test_handicap_cannot_be_silently_removed_from_nonhandicap_play(self):
        for play, outcome in (("SPF", HOME), ("BF", "1:1"), ("ZJQ", "2"), ("BQC", "胜胜")):
            with self.subTest(play=play):
                self.assert_invalid_ticket(ticket(legs=[leg(1, [selection(play, outcome, handicap=-1)])]))

    def test_unsupported_bankers_and_stake_fields_are_not_ignored(self):
        for field, value in (("bankers", [MID]), ("stake_yuan", 200), ("rebate", .05)):
            with self.subTest(field=field):
                self.assert_invalid_ticket(ticket(**{field: value}))

    def test_repeated_leg_duplicate_option_and_empty_choices_rejected(self):
        repeated = ticket("2x1", [leg(1), leg(1)])
        duplicate = ticket(legs=[leg(1, [selection(), selection()])])
        empty = ticket()
        empty["legs"][0]["selections"] = []
        for t in (repeated, duplicate, empty, ticket(legs=[])):
            with self.subTest(ticket=t):
                self.assert_invalid_ticket(t)

    def test_unknown_match_and_reversed_teams_rejected(self):
        for lg in (leg(7), {**leg(), "home": "Away-1", "away": "Home-1"}):
            self.assert_invalid_ticket(ticket(legs=[lg]))

    def test_unsupported_play_score_total_and_handicap_rejected(self):
        options = (selection("SPF", "Yes"), selection("team_to_advance", HOME),
                   selection("ZJQ", "Over 2.5"), selection("BF", "6:0"),
                   selection("RQSPF", HWIN, handicap=-1.5),
                   selection("RQSPF", HDRAW, handicap=1))
        for opt in options:
            with self.subTest(option=opt):
                self.assert_invalid_ticket(ticket(legs=[leg(1, [opt])]))

    def test_human_aliases_are_canonicalized_before_mathematics(self):
        self.prepare_matches(2)
        out = self.first_ticket(ticket("2\u4e321", [leg(1, [selection("\u80dc\u5e73\u8d1f", "3")]), leg(2)]))
        self.assertEqual(out["pass_type"], "2x1")
        self.assertAlmostEqual(out["ev"], 0.44)
        self.evidence = evidence_fixture(self.raw, "poisson")
        out = self.first_ticket(ticket(legs=[leg(1, [selection("\u6bd4\u5206", "1\uff1a0")])]))
        self.assertAlmostEqual(out["expected_gross_yuan"], 20 * math.exp(-2.3) * 1.4)

    def test_invalid_multiplier_and_nonfinite_quote_rejected(self):
        for value in (0, -1, 1.5, True, None, "NaN", "Infinity", "two", 100001):
            with self.subTest(multiplier=value):
                self.assert_invalid_ticket(ticket(multiplier=value))
        for value in ("NaN", "Infinity", -2, True):
            with self.subTest(quoted_sp=value):
                self.assert_invalid_ticket(ticket(legs=[leg(1, [selection(quoted_sp=value)])]))

    def test_unknown_system_or_wrong_number_of_legs_rejected(self):
        for t in (ticket("3x1", [leg(1), leg(2)]), ticket("2x3"), ticket("9x1"), ticket("garbage")):
            self.assert_invalid_ticket(t)

    def test_excessive_expansion_is_rejected_before_any_output_components(self):
        self.prepare_matches(8)
        choices = [selection("BF", score) for score in EXACT_SCORES[:4]]
        self.assert_invalid_ticket(ticket("8x247", [leg(i, choices) for i in range(1, 9)]))

    def test_snapshot_integrity_and_duplicate_match_id_rejected(self):
        self.snapshot["raw"]["value"]["matchInfoList"][0]["subMatchList"][0]["had"]["h"] = "9.00"
        with self.assertRaises(ValueError):
            local.build_review(plan_fixture([ticket()]), self.snapshot, self.evidence, NOW)
        raw_matches(self.raw).append(copy.deepcopy(raw_matches(self.raw)[0]))
        with self.assertRaises(ValueError):
            self.review([ticket()])

    def test_duplicate_ticket_evidence_and_mismatched_dates_rejected(self):
        with self.assertRaises(ValueError):
            self.review([ticket(), ticket()])
        self.evidence["matches"].append(copy.deepcopy(self.evidence["matches"][0]))
        with self.assertRaises(ValueError):
            self.review([ticket()])
        self.evidence = evidence_fixture(self.raw)
        with self.assertRaises(ValueError):
            self.review([ticket()], business_date="2026-09-08")
        self.evidence["business_date"] = "2026-09-08"
        with self.assertRaises(ValueError):
            self.review([ticket()])

    def test_null_leg_is_a_controlled_invalid_ticket(self):
        self.assert_invalid_ticket(ticket(legs=[None]))

    def test_null_selection_is_a_controlled_invalid_ticket(self):
        self.assert_invalid_ticket(ticket(legs=[leg(1, [None])]))

    def test_nondictionary_ticket_is_controlled_not_attribute_error(self):
        # JSON null/list/string are valid JSON but not a valid shop ticket.
        for value in (None, [], "Shop-A"):
            with self.subTest(value=value):
                try:
                    report = self.review([value])
                except (ValueError, TypeError):
                    continue
                self.assertTrue(report["tickets"][0].get("invalid", False))

    def test_null_reference_is_discarded_or_rejected_without_crash(self):
        self.evidence["matches"][0]["references"] = [None]
        try:
            out = self.first_ticket()
        except (ValueError, TypeError):
            return
        self.assertIsNone(out["ev"])
        self.assertNotEqual(out["action"], CONSIDER)

    def test_overflowing_odds_product_cannot_be_a_recommendation(self):
        self.prepare_matches(2)
        for m in raw_matches(self.raw):
            m["had"]["h"] = "1e308"
        try:
            out = self.first_ticket(ticket("2x1", [leg(1), leg(2)]))
        except ValueError:
            return
        self.assertNotEqual(out["action"], CONSIDER)
        for key in ("ev", "expected_gross_yuan", "expected_net_yuan"):
            self.assertTrue(out.get(key) is None or math.isfinite(out[key]))


class TransportAndCliTests(OfflineCase):
    def test_live_cli_evaluates_after_fetch_latency(self):
        class AdvancingDateTime(datetime):
            times = iter((NOW, NOW + timedelta(seconds=2)))

            @classmethod
            def now(cls, tz=None):
                value = next(cls.times)
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)

        snap = copy.deepcopy(self.snapshot)
        snap["fetched_at"] = (NOW + timedelta(seconds=1)).isoformat()
        with TemporaryDirectory(prefix="sporttery-latency-") as temp:
            path = Path(temp)
            (path / "plan.json").write_text(json.dumps(plan_fixture([ticket()])))
            (path / "evidence.json").write_text(json.dumps(self.evidence))
            with mock.patch.object(local, "datetime", AdvancingDateTime), \
                    mock.patch.object(local, "collect_snapshot", return_value=snap), \
                    redirect_stdout(io.StringIO()):
                rc = local.main(["--plan", str(path / "plan.json"),
                                 "--evidence", str(path / "evidence.json"),
                                 "--out-dir", str(path / "reports")])
            self.assertEqual(rc, 0)
            report = json.loads(next((path / "reports").glob("*/review.json")).read_text())
            self.assertEqual(report["tickets"][0]["legacy_action"], CONSIDER)
            self.assertEqual(report["tickets"][0]["action"], HOLD)
            self.assertNotIn('ODDS_STALE', report['tickets'][0]['reason_codes'])
            self.assertGreater(report["generated_at"], report["snapshot_at"])

    def test_collect_snapshot_forces_direct_fetch_and_preserves_raw_digest(self):
        with mock.patch.object(local, "fetch_json", return_value=self.raw) as request:
            snap = local.collect_snapshot(DAY, NOW)
        request.assert_called_once_with("hhad,had,crs,ttg,hafu", "m", 25, allow_proxy=False, receipt={})
        self.assertEqual(snap["raw"], self.raw)
        self.assertEqual(snap["raw_sha256"], sha(self.raw))
        self.assertEqual(snap["fetched_at"], NOW.isoformat())
        self.assertEqual(len(local.snapshot_matches(snap)), 1)

    def test_collector_receipt_time_is_not_replaced_by_supplied_clock(self):
        received = (NOW - timedelta(seconds=2)).isoformat()

        def captured(*args, **kwargs):
            kwargs['receipt'].update(fetched_at=received, known_at=received, first_seen_at=received)
            return self.raw

        with mock.patch.object(local, 'fetch_json', side_effect=captured):
            snap = local.collect_snapshot(DAY, NOW)
        self.assertEqual(snap['fetched_at'], received)
        self.assertEqual(snap['acquisition_receipt']['known_at'], received)

    def test_direct_http_request_bypasses_environment_and_system_proxy(self):
        seen = []

        def fake_https(request):
            seen.append(request)
            response = urllib.response.addinfourl(io.BytesIO(json.dumps(self.raw).encode()),
                                                  {}, request.full_url, 200)
            response.msg = "OK"
            return response

        env = {key: "http://proxy.invalid:8080" for key in
               ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("urllib.request.getproxies", return_value={"https": "http://system-proxy.invalid:8080"}) as proxies, \
                mock.patch("urllib.request.HTTPSHandler.https_open", side_effect=fake_https):
            receipt = {}
            result = fetch.fetch_json("hhad,had,crs,ttg,hafu", "m", 25, allow_proxy=False, receipt=receipt)
            proxies.assert_not_called()
            self.assertEqual(dict(os.environ), env)
        self.assertEqual(result, self.raw)
        self.assertEqual(receipt['known_at'], receipt['first_seen_at'])
        self.assertEqual(receipt['known_at'], receipt['fetched_at'])
        self.assertIsNone(receipt['published_at'])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].host, "webapi.sporttery.cn")
        self.assertFalse(seen[0].has_proxy())
        self.assertIsNone(seen[0]._tunnel_host)
        self.assertEqual(seen[0].get_method(), "GET")

    def test_direct_failure_has_no_retry_or_proxy_fallback(self):
        with mock.patch("urllib.request.HTTPSHandler.https_open", side_effect=urllib.error.URLError("offline fixture")) as request:
            with self.assertRaises(urllib.error.URLError):
                fetch.fetch_json("had", "m", 1, allow_proxy=False)
        self.assertEqual(request.call_count, 1)

    def test_api_error_cannot_produce_valid_local_snapshot(self):
        for raw in ({"errorCode": "503", "value": {}}, {"errorCode": "0", "value": None}):
            with self.subTest(raw=raw), mock.patch.object(local, "fetch_json", return_value=raw):
                with self.assertRaises(ValueError):
                    local.collect_snapshot(DAY, NOW)

    def test_json_duplicate_keys_and_nonfinite_literals_rejected(self):
        with TemporaryDirectory(prefix="sporttery-forward-json-") as temp:
            path = Path(temp) / "input.json"
            for payload in ('{"a":1,"a":2}', '{"a":{"b":1,"b":2}}', '{"a":NaN}', '{"a":Infinity}'):
                with self.subTest(payload=payload):
                    path.write_text(payload, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        local.load_json(path)

    def test_cli_replays_offline_writes_only_temporary_artifacts_and_is_repeatable(self):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

        with TemporaryDirectory(prefix="sporttery-forward-cli-") as temp:
            root = Path(temp)
            inputs = {"plan": plan_fixture([ticket(multiplier=2)]),
                      "snapshot": self.snapshot, "evidence": self.evidence}
            original = copy.deepcopy(inputs)
            for name, payload in inputs.items():
                (root / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
            results = []
            for run_id in ("run-a", "run-b"):
                args = ["--plan", str(root / "plan.json"), "--snapshot", str(root / "snapshot.json"),
                        "--evidence", str(root / "evidence.json"), "--out-dir", str(root / run_id)]
                with mock.patch.object(local, "datetime", FrozenDateTime), \
                        mock.patch.object(local, "fetch_json", side_effect=AssertionError("Replay must not fetch")) as request, \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(local.main(args), 0)
                request.assert_not_called()
                outputs = list((root / run_id).iterdir())
                self.assertEqual(len(outputs), 1)
                self.assertEqual({p.name for p in outputs[0].iterdir()},
                                 {"snapshot.json", "shop_plan.json", "evidence.json", "review.json", "review.md",
                                  "legacy_review.json", "annotations.json", "trust.json", "mentor.json",
                                  "manifest.json", "code"})
                result = json.loads((outputs[0] / "review.json").read_text())
                self.assertEqual(result["total_planned_cost_yuan"], 4)
                self.assertAlmostEqual(result["tickets"][0]["expected_net_yuan"], 0.8)
                self.assertEqual(result["tickets"][0]["legacy_action"], CONSIDER)
                self.assertEqual(result["tickets"][0]["action"], HOLD)
                self.assertFalse(result['tickets'][0]['purchase_eligible'])
                self.assertEqual(result['trust_audit']['purchase_recommendations'], [])
                self.assertEqual(result["snapshot_at"], self.snapshot["fetched_at"])
                self.assertEqual(result["plan_sha256"], sha(inputs["plan"]))
                self.assertEqual(result["mode"], "local_analysis_only")
                self.assertGreater((outputs[0] / "review.md").stat().st_size, 500)
                results.append(result)
            self.assertEqual(results[0], results[1])
            self.assertEqual(inputs, original)
            self.assertEqual({p.name for p in root.iterdir()},
                             {"plan.json", "snapshot.json", "evidence.json", "run-a", "run-b"})

    def test_cli_invalid_schema_returns_two_without_creating_report(self):
        with TemporaryDirectory(prefix="sporttery-forward-invalid-") as temp:
            root = Path(temp)
            (root / "plan.json").write_text(json.dumps({"schema_version": "wrong", "business_date": DAY}), encoding="utf-8")
            (root / "snapshot.json").write_text(json.dumps(self.snapshot), encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = local.main(["--plan", str(root / "plan.json"), "--snapshot", str(root / "snapshot.json"),
                                 "--out-dir", str(root / "output")])
            self.assertEqual(rc, 2)
            self.assertFalse((root / "output").exists())


class TicketMoneyInvariantTests(OfflineCase):
    """The two money identities that a 2026-11-27 report got wrong."""

    def tickets(self):
        self.prepare_matches(3)
        return [ticket(),
                ticket(multiplier=2, shop_cost_yuan=4),
                ticket("2x1", [leg(1), leg(2)], multiplier=5),
                ticket("3x4", [leg(1), leg(2), leg(3)], multiplier=2),
                ticket(legs=[leg(1, [selection(), selection(outcome=DRAW)])])]

    def test_expected_gross_equals_stake_times_one_plus_ev_for_every_ticket(self):
        for value in self.tickets():
            out = self.first_ticket(value)
            with self.subTest(ticket=value["id"], pass_type=value["pass_type"]):
                self.assertIsNotNone(out["expected_gross_yuan"], out)
                self.assertAlmostEqual(out["expected_gross_yuan"],
                                       out["cost_yuan"] * (1 + out["ev"]), places=9)
                self.assertAlmostEqual(out["expected_net_yuan"],
                                       out["expected_gross_yuan"] - out["cost_yuan"], places=9)

    def test_expected_gross_is_never_negative_even_when_net_is(self):
        for value in self.tickets():
            out = self.first_ticket(value)
            with self.subTest(ticket=value["id"]):
                self.assertGreaterEqual(out["expected_gross_yuan"], 0)
                if out["expected_net_yuan"] < 0:
                    self.assertGreater(out["expected_gross_yuan"], 0,
                                       "负净收益不得写成负的期望总返奖")

    def test_component_stakes_sum_to_the_ticket_cost(self):
        for value in self.tickets():
            out = self.first_ticket(value)
            with self.subTest(ticket=value["id"], pass_type=value["pass_type"]):
                self.assertEqual(len(out["components"]), out["base_bets"])
                self.assertEqual(2 * out["multiplier"] * out["base_bets"], out["cost_yuan"])
                self.assertEqual(sum(c["gross_if_wins_yuan"] for c in out["components"]) >= 0, True)
                self.assertAlmostEqual(sum(c["expected_gross_yuan"] for c in out["components"]),
                                       out["expected_gross_yuan"], places=9)

    def test_each_base_bet_carries_the_same_unit_stake(self):
        self.prepare_matches(3)
        out = self.first_ticket(ticket("3x4", [leg(1), leg(2), leg(3)], multiplier=3))
        self.assertEqual(out["base_bets"], 4)
        self.assertEqual(out["cost_yuan"], 24)
        self.assertEqual(out["cost_yuan"] / out["base_bets"], 6)  # 2元 x 3倍


if __name__ == "__main__":
    unittest.main()
