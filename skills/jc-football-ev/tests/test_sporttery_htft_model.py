"""Tests for the shadow HT/FT model (sporttery_htft_model)."""

import math
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pytest

import sporttery_htft_model as htft
import sporttery_local as local
import sporttery_probability as probability


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _match(day, home, away, home_goals, away_goals, home_ht, away_ht,
           season="S", ht_available=1, division="E0"):
    return {
        "match_id": f"{day}:{home}:{away}",
        "date": day,
        "season": season,
        "division": division,
        "home": home,
        "away": away,
        "home_goals": home_goals,
        "away_goals": away_goals,
        "home_goals_ht": home_ht,
        "away_goals_ht": away_ht,
        "result": "H" if home_goals > away_goals else "A" if home_goals < away_goals else "D",
        "result_ht": "H" if home_ht > away_ht else "A" if home_ht < away_ht else "D",
        "ht_available": ht_available,
    }


SYNTH_TEAMS = [f"T{n}" for n in range(6)]


def _synthetic_matches(rounds=6, step_days=3):
    """Deterministic multi-round fixture; home and away games alternate."""
    rows, day = [], date.fromisoformat("2012-08-01")
    for index in range(rounds):
        for i, home in enumerate(SYNTH_TEAMS):
            for j, away in enumerate(SYNTH_TEAMS):
                if i == j or (j < i and index % 2 == 0) or (j > i and index % 2 == 1):
                    continue
                home_goals = 1 + (i + j) % 3
                away_goals = 1 + (i * j) % 2
                rows.append(_match(day.isoformat(), home, away, home_goals, away_goals,
                                   home_goals // 2, away_goals // 2, season=f"S{index}"))
                day += timedelta(days=step_days)
    return rows


# ---------------------------------------------------------------------------
# Module contract and labels
# ---------------------------------------------------------------------------

def test_labels_and_shadow_contract():
    assert htft.LABELS_9 == tuple(local.LABELS["BQC"])
    assert htft.LABELS_9 == ("胜胜", "胜平", "胜负", "平胜", "平平", "平负", "负胜", "负平", "负负")
    assert htft.VERSION == "sporttery-htft-model/v1-shadow"
    assert htft.PURCHASE_ELIGIBLE is False


# ---------------------------------------------------------------------------
# joint_nine
# ---------------------------------------------------------------------------

def test_nine_cells_sum_to_one_and_are_non_negative():
    matrix = probability.dixon_coles_distribution(1.45, 1.05, 0.0, 10)["matrix"]
    out = htft.joint_nine(matrix, 0.45, 0.42)
    assert set(out["cells"]) == set(local.LABELS["BQC"])
    assert all(value >= 0 for value in out["cells"].values())
    assert abs(math.fsum(out["cells"].values()) - 1.0) < 1e-12


def test_joint_nine_matches_half_full_distribution_for_shared_share():
    matrix = probability.dixon_coles_distribution(1.3, 1.2, 0.15, 10)["matrix"]
    out = htft.joint_nine(matrix, 0.45, 0.45)
    expected = probability.half_full_distribution(matrix, 0.45)
    for label in htft.LABELS_9:
        assert abs(out["cells"][label] - expected[label]) < 1e-15

    # With asymmetric shares the home goals use share_home and the away goals
    # use share_away; recompute that by hand rather than trusting the module.
    asym = htft.joint_nine(matrix, 0.55, 0.35)
    manual = dict.fromkeys(htft.LABELS_9, 0.0)
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            for hh in range(h + 1):
                for ah in range(a + 1):
                    ph = math.comb(h, hh) * 0.55 ** hh * 0.45 ** (h - hh)
                    pa = math.comb(a, ah) * 0.35 ** ah * 0.65 ** (a - ah)
                    manual[local.result(hh, ah) + local.result(h, a)] += p * ph * pa
    for label in htft.LABELS_9:
        assert abs(asym["cells"][label] - manual[label]) < 1e-14


def test_ft_and_ht_marginals_are_coherent():
    matrix = probability.dixon_coles_distribution(1.1, 1.4, 0.0, 10)["matrix"]
    out = htft.joint_nine(matrix, 0.5, 0.38)
    order = tuple(local.LABELS["SPF"])  # 主胜, 平, 客胜
    ft_direct = dict.fromkeys(order, 0.0)
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            ft_direct[local.label_for("SPF", h, a)] += p
    for label in order:
        assert abs(out["ft_result"][label] - ft_direct[label]) < 1e-12
        assert abs(out["coherence"]["cells_delta_ft"][label]) < 1e-9
        assert abs(out["coherence"]["cells_delta_ht"][label]) < 1e-9
    assert out["coherence"]["max_abs_delta_ft"] < 1e-9
    assert out["coherence"]["max_abs_delta_ht"] < 1e-9
    assert abs(out["coherence"]["sum_cells"] - 1.0) < 1e-12
    assert abs(sum(out["ht_result"].values()) - 1.0) < 1e-12
    assert abs(sum(out["ht_goals"].values()) - 1.0) < 1e-12
    assert set(out["ht_goals"]) == {0, 1, 2, 3, 4, "5+"}


def test_metadata_is_stored_only_when_supplied():
    matrix = probability.dixon_coles_distribution(1.2, 1.2, 0.0, 8)["matrix"]
    plain = htft.joint_nine(matrix, 0.45, 0.45)
    assert "rho" not in plain and "lambda_home" not in plain
    tagged = htft.joint_nine(matrix, 0.45, 0.45, rho=0.02, lambda_home=1.2, lambda_away=1.2)
    assert tagged["rho"] == 0.02
    assert tagged["lambda_home"] == 1.2 and tagged["lambda_away"] == 1.2
    assert tagged["cells"] == plain["cells"]
    # A matrix whose mass is not one is rejected, not silently renormalised.
    with pytest.raises(ValueError):
        htft.joint_nine([[0.5, 0.5], [0.5, 0.5]], 0.45, 0.45)


# ---------------------------------------------------------------------------
# fit_half_shares
# ---------------------------------------------------------------------------

def test_fit_half_shares_ignores_rows_on_or_after_as_of_date():
    # Symmetric 6-goal games: league share and Alpha's own share are both 1/3,
    # so shrinkage is neutral and only the leak (if any) can move the number.
    pre = [_match("2019-08-01", "Alpha", "Beta", 6, 0, 2, 0),
           _match("2019-09-01", "Beta", "Alpha", 0, 6, 0, 2)]
    # 20 first-half goals in 20 goals would move Alpha from 4/12 to 24/32.
    post = [_match("2020-01-01", "Alpha", "Beta", 20, 0, 20, 0)]
    cutoff = "2020-01-01"

    with_post = htft.fit_half_shares(pre + post, as_of_date=cutoff)
    without = htft.fit_half_shares(pre, as_of_date=cutoff)

    assert with_post["teams"]["Alpha"] == without["teams"]["Alpha"]
    assert with_post["teams"]["Alpha"]["n"] == 2
    assert abs(with_post["teams"]["Alpha"]["share_home"] - (1 / 3)) < 1e-12
    # A leaky fit would push this toward the 0.75 clamp ceiling.
    assert abs(with_post["teams"]["Alpha"]["shrink_home"] - (1 / 3)) < 1e-2
    assert with_post["league"]["n"] == without["league"]["n"] == 2
    assert with_post["n_matches"] == 2


def test_shrinkage_pulls_a_short_record_but_not_a_long_one():
    # MID is the shared opponent, so both star teams face the same league.
    # BIG: 200 appearances, own first-half share exactly 0.5.
    # RARE: 2 appearances, own first-half share exactly 0.3.
    # prior_matches=0 makes k = league_prior_weight = 20, so a 2-match record is
    # worth a tenth of the prior (nine tenths is the prior).
    rows = []
    for k in range(100):
        rows.append(_match(f"2019-01-{1 + k % 28:02d}", "BIG", "MID", 2, 2, 1, 1))
        rows.append(_match(f"2019-02-{1 + k % 28:02d}", "MID", "BIG", 2, 2, 1, 1))
    rows += [_match("2019-05-01", "RARE", "MID", 10, 10, 3, 3),
             _match("2019-05-02", "MID", "RARE", 10, 10, 3, 3)]

    shares = htft.fit_half_shares(rows, as_of_date="2020-01-01", prior_matches=0)
    league = shares["league"]["share_home"]
    big, small = shares["teams"]["BIG"], shares["teams"]["RARE"]
    assert abs(big["share_home"] - 0.5) < 1e-12
    assert abs(small["share_home"] - 0.3) < 1e-12
    assert abs(small["shrink_home"] - league) < 0.03          # 2 matches: near the league
    assert abs(small["shrink_home"] - small["share_home"]) > 0.05
    assert abs(big["shrink_home"] - big["share_home"]) < 0.01  # 200 matches: own value
    assert abs(big["shrink_home"] - league) < abs(small["shrink_home"] - league)

    # Defaults: k = max(20/(1+10), 1) = 1.818..., a much weaker prior.
    default = htft.fit_half_shares(rows, as_of_date="2020-01-01")
    assert abs(default["k"] - (20 / 11)) < 1e-12
    assert abs(default["teams"]["RARE"]["shrink_home"] - 0.3) < 0.12


def test_shrunk_shares_are_clamped_and_zero_goal_rows_do_not_divide():
    rows = []
    for k in range(100):
        rows.append(_match(f"2019-01-{1 + k % 28:02d}", "ALLFIRST", "FILLER", 2, 0, 2, 0))
        rows.append(_match(f"2019-02-{1 + k % 28:02d}", "ALLSECOND", "FILLER", 2, 0, 0, 0))
    rows.append(_match("2019-03-01", "ZZZ", "FILLER", 0, 0, 0, 0))
    shares = htft.fit_half_shares(rows, as_of_date="2020-01-01")

    # Raw shares are 1.0 and 0.0; every reported share is clamped to the band.
    assert shares["teams"]["ALLFIRST"]["raw_share_home"] == 1.0
    assert shares["teams"]["ALLSECOND"]["raw_share_home"] == 0.0
    assert shares["teams"]["ALLFIRST"]["share_home"] == 0.75
    assert shares["teams"]["ALLSECOND"]["share_home"] == 0.25
    assert shares["teams"]["ALLFIRST"]["shrink_home"] == 0.75
    assert shares["teams"]["ALLSECOND"]["shrink_home"] == 0.25
    assert shares["teams"]["ZZZ"]["n"] == 1          # counted
    assert shares["teams"]["ZZZ"]["goals"] == 0      # but not a ratio input
    assert 0.25 <= shares["league"]["share_home"] <= 0.75
    for team in shares["teams"].values():
        for key in ("share_home", "share_away", "shrink_home", "shrink_away"):
            assert 0.25 <= team[key] <= 0.75, key


def test_fit_half_shares_skips_unavailable_half_times_and_error_codes():
    rows = [_match("2019-08-01", "Alpha", "Beta", 2, 2, 1, 1, ht_available=0),
            _match("2019-09-01", "Alpha", "Beta", 2, 2, 1, 1)]
    shares = htft.fit_half_shares(rows, as_of_date="2020-01-01")
    assert shares["league"]["n"] == 1
    assert shares["teams"]["Alpha"]["n"] == 1
    assert abs(shares["teams"]["Alpha"]["share_home"] - 0.5) < 1e-12

    with pytest.raises(ValueError, match="EMPTY_MATCHES"):
        htft.fit_half_shares([], as_of_date="2020-01-01")
    with pytest.raises(ValueError, match="EMPTY_MATCHES"):
        htft.fit_half_shares(rows, as_of_date="2019-01-01")
    with pytest.raises(ValueError, match="AS_OF_INVALID"):
        htft.fit_half_shares(rows, as_of_date="not-a-date")


# ---------------------------------------------------------------------------
# conditional_second_half_check
# ---------------------------------------------------------------------------

def test_conditional_check_reports_a_present_state_effect():
    rows = []
    for k in range(40):  # level at the break, quiet second half
        rows.append(_match(f"2019-03-{1 + k % 28:02d}", "A", "B", 1, 1, 1, 1))
    for k in range(40):  # home leading, wild second half
        rows.append(_match(f"2019-04-{1 + k % 28:02d}", "C", "D", 4, 2, 3, 0))
    out = htft.conditional_second_half_check(rows, as_of_date="2020-01-01")

    assert out["verdict"] == "state_effect_present"
    assert out["n_matches"] == 80
    assert out["states"]["level"]["mean_second_half_goals"]["total"] == 0.0
    assert out["states"]["home_leading"]["mean_second_half_goals"]["total"] == 3.0
    assert out["comparisons"]["home_leading"]["one_se_exceeded"] is True
    for name in ("home_leading", "level", "home_trailing"):
        assert "share_home" in out["states"][name]
        assert "share_away" in out["states"][name]


def test_conditional_check_does_not_establish_a_flat_effect():
    rows = []
    for k in range(30):
        rows.append(_match(f"2019-03-{1 + k % 28:02d}", "A", "B", 2, 1, 1, 0))
        rows.append(_match(f"2019-04-{1 + k % 28:02d}", "C", "D", 1, 1, 0, 0))
    out = htft.conditional_second_half_check(rows, as_of_date="2020-01-01")
    assert out["verdict"] == "state_effect_not_established"
    assert out["states"]["level"]["mean_second_half_goals"]["total"] == 2.0
    assert out["states"]["home_leading"]["mean_second_half_goals"]["total"] == 2.0
    with pytest.raises(ValueError, match="AS_OF_INVALID"):
        htft.conditional_second_half_check(rows, as_of_date="yesterday")


# ---------------------------------------------------------------------------
# backtest_nine
# ---------------------------------------------------------------------------

def test_backtest_nine_on_a_synthetic_league():
    rows = _synthetic_matches(rounds=6)
    cut = "2013-01-01"
    expected_train = sum(1 for row in rows if row["date"] < cut)
    out = htft.backtest_nine(rows, train_until=cut, test_from=cut,
                             test_to="2014-01-01", max_goals=8)

    assert out["n_train"] == expected_train
    assert out["n_test"] == len(rows) - expected_train
    assert out["n_train"] + out["n_test"] == len(rows)
    assert out["n_evaluated"] > 0
    assert sum(out["skipped"].values()) + out["n_evaluated"] == out["n_test"]
    for metric in ("log_loss", "rps", "brier", "ece"):
        assert math.isfinite(out["model"][metric])
        assert math.isfinite(out["model_ht_result"][metric])
    assert out["model"]["rps"] >= 0
    assert out["baselines"]["train_label_frequency_nine"]["n"] == out["n_evaluated"]
    assert sum(entry["n"] for entry in out["per_season"]) == out["n_evaluated"]
    assert set(out["cells"]) == set(htft.LABELS_9)
    for cell in out["cells"].values():
        assert abs(cell["diff"] - (cell["model_mean"] - cell["observed_mean"])) < 1e-12
    assert out["test_window_tuning"] is False


def test_backtest_nine_window_error_codes():
    rows = _synthetic_matches()
    with pytest.raises(ValueError, match="TEST_WINDOW_INVALID"):
        htft.backtest_nine(rows, train_until="2012-08-01", test_from="2013-01-01",
                           test_to="2013-01-01")
    with pytest.raises(ValueError, match="TRAIN_WINDOW_OVERLAPS_TEST"):
        htft.backtest_nine(rows, train_until="2014-01-01", test_from="2013-01-01",
                           test_to="2014-06-01")
    with pytest.raises(ValueError, match="EMPTY_TRAIN"):
        htft.backtest_nine(rows, train_until="2012-01-01", test_from="2013-01-01",
                           test_to="2014-01-01")


# ---------------------------------------------------------------------------
# Real database smoke (one division, three seasons, no tuning)
# ---------------------------------------------------------------------------

def test_real_database_smoke():
    import sporttery_club_data as club

    rows = club.load_club_matches(divisions=["E0"], seasons=[2010, 2011, 2012])
    assert len(rows) == 1140

    shares = htft.fit_half_shares(rows, as_of_date="2013-08-01")
    arsenal = shares["teams"]["Arsenal"]
    for key in ("share_home", "share_away", "shrink_home", "shrink_away"):
        assert 0.25 < arsenal[key] < 0.75, key
    assert 0.25 < shares["league"]["share_home"] < 0.75

    out = htft.backtest_nine(rows, train_until="2010-11-01", test_from="2010-11-01",
                             test_to="2013-06-01", max_goals=8)
    assert out["n_evaluated"] > 500
    for metric in ("log_loss", "rps", "brier", "ece"):
        assert math.isfinite(out["model"][metric])
    assert sum(out["skipped"].values()) + out["n_evaluated"] == out["n_test"]
