"""Shadow half-time / full-time (BQC) research model over the club-match corpus.

This module is *research only*.  It never writes a business ledger, never
unlocks a purchase, never talks to a Sporttery endpoint, and never touches
``reports/local_sporttery/``.  ``PURCHASE_ELIGIBLE`` is a hard ``False``
constant so no caller can flip the flag by accident.

Four independent pieces:

* ``fit_half_shares`` - empirical-Bayes first-half goal shares per team,
  shrunk toward the league share and clamped, using only completed matches
  strictly before an as-of date.  No future row can influence a fit.
* ``joint_nine`` - turns an existing FT score matrix plus the two shares into
  the nine BQC cells, using exactly the production
  ``sporttery_probability.half_score_states`` allocation, and reports its own
  coherence residuals against the input matrix marginals.
* ``conditional_second_half_check`` / ``backtest_nine`` - the empirical and
  out-of-sample evidence, so the "trailing team pushes after the break" story
  is either measured or explicitly *not* established.

Leakage rule that every entry point repeats: rows with ``date >= as_of_date``
(or outside a backtest window) are dropped before any arithmetic.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime
from pathlib import Path

import sporttery_local as local
import sporttery_probability as probability

VERSION = 'sporttery-htft-model/v1-shadow'
PURCHASE_ELIGIBLE = False

# Production label order/strings; imported rather than hardcoded so the nine
# cells can never drift away from the settlement vocabulary.
LABELS_9 = tuple(local.LABELS['BQC'])
SIDE_LABELS = tuple(local.LABELS['SPF'])
SIDE_OF = {'胜': SIDE_LABELS[0], '平': SIDE_LABELS[1], '负': SIDE_LABELS[2]}

HT_GOALS_KEYS = (0, 1, 2, 3, 4, '5+')
COHERENCE_TOLERANCE = 1e-9
CLAMP = (0.25, 0.75)


# ---------------------------------------------------------------------------
# Row / date plumbing
# -------------------------------------------------------------------------

def _iso_day(value, code):
    """Normalise a date-like value to an ISO day string or raise ``code``."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip() if value is not None else ''
    if not text:
        raise ValueError(code)
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise ValueError(code) from exc


def _row_day(row):
    """ISO day for a match row, or ``None`` when the date is unusable."""
    raw = row.get('date')
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _score(row, name):
    value = row.get(name)
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or number != int(number):
        return None
    return int(number)


def _full_and_half(row):
    """(home, away, home_ht, away_ht) or ``None`` when any value is missing."""
    home_goals = _score(row, 'home_goals')
    away_goals = _score(row, 'away_goals')
    home_ht = _score(row, 'home_goals_ht')
    away_ht = _score(row, 'away_goals_ht')
    if None in (home_goals, away_goals, home_ht, away_ht):
        return None
    if home_ht > home_goals or away_ht > away_goals:
        return None
    return home_goals, away_goals, home_ht, away_ht


def _ht_available(row):
    value = row.get('ht_available')
    return value is True or value == 1


def _dated_rows(matches):
    """Validate the row container once and pair every usable row with its day."""
    if matches is None:
        raise ValueError('EMPTY_MATCHES')
    rows = list(matches)
    if not rows:
        raise ValueError('EMPTY_MATCHES')
    dated = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = _row_day(row)
        if day is None:
            continue
        dated.append((day, row))
    if not dated:
        raise ValueError('EMPTY_MATCHES')
    return dated


def _pre_cutoff(dated, cutoff_iso, *, need_ht=True):
    """Completed, usable rows strictly before the cutoff.  Nothing later leaks."""
    kept = []
    for day, row in dated:
        if day >= cutoff_iso:
            continue
        if need_ht and not _ht_available(row):
            continue
        if row.get('home') is None or row.get('away') is None:
            continue
        kept.append((day, row))
    if not kept:
        raise ValueError('EMPTY_MATCHES')
    return kept


# ---------------------------------------------------------------------------
# 1. First-half shares
# -------------------------------------------------------------------------

def _ratio(numerator, denominator, fallback):
    if denominator <= 0:
        return fallback
    return numerator / denominator


def fit_half_shares(matches, *, as_of_date, prior_matches=10, prior_weight=5.0,
                    league_prior_weight=20.0):
    """Per-team first-half goal share with empirical-Bayes shrinkage.

    ``share_*`` is the observed ratio (first-half goals scored)/(goals scored)
    over the team's home and away matches together, clamped to the band.
    ``shrink_*`` is the empirical-Bayes value
    ``(n*share + k*league_share)/(n + k)`` with
    ``k = max(league_prior_weight/(1 + prior_matches), 1)``, clamped the same
    way: that value is the model input every consumer must use.  A team's single
    scoring propensity feeds both roles; the FT matrix decides each role's goals.
    ``raw_share_*`` keeps the unclamped ratio for audit.

    ``prior_weight`` is accepted and echoed for completeness only: the specified
    shrinkage constant uses ``league_prior_weight`` and ``prior_matches`` alone.

    Rows with ``ht_available != 1`` and rows dated on/after ``as_of_date`` are
    ignored entirely.  A 0-0 match still counts in ``n`` but adds nothing to the
    ratio, so a team with no goals falls back to the league share instead of
    dividing by zero.
    """
    cutoff = _iso_day(as_of_date, 'AS_OF_INVALID')
    prior_matches = local.number(prior_matches, 'prior_matches', 0, 1e6)
    prior_weight = local.number(prior_weight, 'prior_weight', 0)
    league_prior_weight = local.number(league_prior_weight, 'league_prior_weight', 0)
    k = max(league_prior_weight / (1 + prior_matches), 1.0)

    dated = _pre_cutoff(_dated_rows(matches), cutoff, need_ht=True)

    league_n = 0
    league_goals_home = league_goals_away = 0
    league_ht_home = league_ht_away = 0
    teams = {}
    for _, row in dated:
        scores = _full_and_half(row)
        if scores is None:
            continue
        home_goals, away_goals, home_ht, away_ht = scores
        league_n += 1
        league_goals_home += home_goals
        league_goals_away += away_goals
        league_ht_home += home_ht
        league_ht_away += away_ht
        for team, total, first in ((row['home'], home_goals, home_ht),
                                   (row['away'], away_goals, away_ht)):
            if not isinstance(team, str):
                continue
            entry = teams.setdefault(team, {'goals': 0, 'ht_goals': 0, 'n': 0})
            entry['goals'] += total
            entry['ht_goals'] += first
            entry['n'] += 1

    league_share_home = _ratio(league_ht_home, league_goals_home, 0.5)
    league_share_away = _ratio(league_ht_away, league_goals_away, 0.5)
    league = {'share_home': float(league_share_home),
              'share_away': float(league_share_away),
              'n': int(league_n),
              'goals': int(league_goals_home + league_goals_away),
              'first_half_goals': int(league_ht_home + league_ht_away)}

    out_teams = {}
    for team in sorted(teams):
        entry = teams[team]
        n = entry['n']
        raw_home = _ratio(entry['ht_goals'], entry['goals'], league_share_home)
        # A team's single scoring propensity feeds both roles; only the FT
        # matrix decides how many goals each role actually gets.
        raw_away = raw_home
        shrink_home = (n * raw_home + k * league_share_home) / (n + k)
        shrink_away = (n * raw_away + k * league_share_away) / (n + k)
        out_teams[team] = {
            # Every reported share obeys the clamp; ``shrink_*`` is the
            # empirical-Bayes value that consumers must use.
            'share_home': min(max(raw_home, CLAMP[0]), CLAMP[1]),
            'share_away': min(max(raw_away, CLAMP[0]), CLAMP[1]),
            'shrink_home': min(max(shrink_home, CLAMP[0]), CLAMP[1]),
            'shrink_away': min(max(shrink_away, CLAMP[0]), CLAMP[1]),
            'raw_share_home': float(raw_home),
            'raw_share_away': float(raw_away),
            'n': int(n),
            'goals': int(entry['goals']),
            'first_half_goals': int(entry['ht_goals']),
        }

    # The league aggregate is a share too, so it obeys the same band.
    league['share_home'] = min(max(league['share_home'], CLAMP[0]), CLAMP[1])
    league['share_away'] = min(max(league['share_away'], CLAMP[0]), CLAMP[1])

    return {
        'version': VERSION,
        'purchase_eligible': PURCHASE_ELIGIBLE,
        'as_of_date': cutoff,
        'n_matches': int(league_n),
        'prior_matches': float(prior_matches),
        'prior_weight': float(prior_weight),
        'league_prior_weight': float(league_prior_weight),
        'k': float(k),
        'clamp': list(CLAMP),
        'league': league,
        'teams': out_teams,
    }


# ---------------------------------------------------------------------------
# 2. Nine cells from an existing FT matrix
# -------------------------------------------------------------------------

def _matrix_of(matrix):
    if isinstance(matrix, dict) and 'matrix' in matrix:
        return matrix['matrix']
    return matrix


def _binomial_row(n, share):
    return [math.comb(n, k) * share ** k * (1 - share) ** (n - k) for k in range(n + 1)]


def _ht_marginals(matrix, share_home, share_away):
    """Independent HT-result marginal (O(goals^2), not O(goals^4)).

    Computed from the same binomial law but through prefix sums, so comparing it
    with the nine-cell HT aggregation is a real check rather than a tautology.
    """
    bins_home = [_binomial_row(h, share_home) for h in range(len(matrix))]
    bins_away = [_binomial_row(a, share_away) for a in range(len(matrix))]
    outcome = dict.fromkeys(SIDE_LABELS, 0.0)
    for h, row in enumerate(matrix):
        ph = bins_home[h]
        for a, p in enumerate(row):
            if not p:
                continue
            pa = bins_away[a]
            prefix = [0.0]
            running = 0.0
            for value in pa:
                running += value
                prefix.append(running)
            win = draw = 0.0
            for hh, p_hh in enumerate(ph):
                if not p_hh:
                    continue
                if hh > a:
                    win += p_hh
                    continue
                if hh:
                    win += p_hh * prefix[hh]
                draw += p_hh * pa[hh]
            outcome[SIDE_LABELS[0]] += p * win
            outcome[SIDE_LABELS[1]] += p * draw
            outcome[SIDE_LABELS[2]] += p * (1.0 - win - draw)
    return outcome


def joint_nine(matrix, share_home, share_away, *, rho=None, lambda_home=None,
               lambda_away=None):
    """Nine BQC cells from a caller-supplied FT score matrix.

    The FT matrix is used exactly as given (never rebuilt); each FT score is
    split with ``sporttery_probability.half_score_states`` so the allocation is
    bit-identical to production.  ``coherence`` carries the residuals against
    the input matrix marginals.
    """
    matrix = _matrix_of(matrix)
    probability.validate_matrix(matrix)
    rh = local.number(share_home, 'share_home', 0.0, 1.0)
    ra = local.number(share_away, 'share_away', 0.0, 1.0)

    cells = dict.fromkeys(LABELS_9, 0.0)
    ht_goals = dict.fromkeys(HT_GOALS_KEYS, 0.0)
    for hh, ah, h, a, mass in probability.half_score_states(matrix, rh, ra):
        if not mass:
            continue
        cells[local.result(hh, ah) + local.result(h, a)] += mass
        total = hh + ah
        ht_goals[total if total < 5 else '5+'] += mass

    ft_result = dict.fromkeys(SIDE_LABELS, 0.0)
    cells_ft = dict.fromkeys(SIDE_LABELS, 0.0)
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            if p:
                ft_result[local.label_for('SPF', h, a)] += p
    for label, p in cells.items():
        cells_ft[SIDE_OF[label[1]]] += p

    ht_result = _ht_marginals(matrix, rh, ra)
    cells_ht = dict.fromkeys(SIDE_LABELS, 0.0)
    for label, p in cells.items():
        cells_ht[SIDE_OF[label[0]]] += p

    delta_ft = {label: cells_ft[label] - ft_result[label] for label in SIDE_LABELS}
    delta_ht = {label: cells_ht[label] - ht_result[label] for label in SIDE_LABELS}
    payload = {
        'version': VERSION,
        'purchase_eligible': PURCHASE_ELIGIBLE,
        'cells': {label: float(p) for label, p in cells.items()},
        'ht_result': {label: float(p) for label, p in ht_result.items()},
        'ft_result': {label: float(p) for label, p in ft_result.items()},
        'ht_goals': {key: float(p) for key, p in ht_goals.items()},
        'coherence': {
            'sum_cells': float(math.fsum(cells.values())),
            'sum_ft_marginals': float(math.fsum(ft_result.values())),
            'sum_ht_marginals': float(math.fsum(ht_result.values())),
            'cells_delta_ft': {label: float(v) for label, v in delta_ft.items()},
            'cells_delta_ht': {label: float(v) for label, v in delta_ht.items()},
            'max_abs_delta_ft': float(max(abs(v) for v in delta_ft.values())),
            'max_abs_delta_ht': float(max(abs(v) for v in delta_ht.values())),
            'sum_margins': {'ht': float(math.fsum(ht_result.values())),
                            'ft': float(math.fsum(ft_result.values()))},
            'tolerance': COHERENCE_TOLERANCE,
        },
    }
    if rho is not None:
        payload['rho'] = float(rho)
    if lambda_home is not None:
        payload['lambda_home'] = float(lambda_home)
    if lambda_away is not None:
        payload['lambda_away'] = float(lambda_away)
    return payload


# ---------------------------------------------------------------------------
# 3. Conditional second-half evidence
# -------------------------------------------------------------------------

STATE_NAMES = ('home_leading', 'level', 'home_trailing')


def _state_of(home_ht, away_ht):
    if home_ht > away_ht:
        return 'home_leading'
    if home_ht < away_ht:
        return 'home_trailing'
    return 'level'


def _histogram(values, bins):
    keys = list(range(bins - 1)) + [f'{bins - 1}+']
    counts = dict.fromkeys(keys, 0)
    for value in values:
        key = value if value < bins - 1 else f'{bins - 1}+'
        counts[key] += 1
    return counts


def _mean_sem(values):
    n = len(values)
    if n == 0:
        return None, None
    mean = math.fsum(values) / n
    if n < 2:
        return mean, None
    variance = math.fsum((v - mean) ** 2 for v in values) / (n - 1)
    return mean, math.sqrt(variance / n)


def conditional_second_half_check(matches, *, as_of_date, bins=3):
    """Empirical "trailing team pushes after the break" evidence.

    Grouped by half-time state, one pass over the pre-cutoff rows.  ``verdict``
    is ``state_effect_present`` only when a non-level state's mean second-half
    goal total differs from the level state's by more than one standard error of
    *that state's* mean; otherwise the effect is *not* established.  The
    standard error of the difference is also reported, for reference only.
    """
    cutoff = _iso_day(as_of_date, 'AS_OF_INVALID')
    try:
        bins = int(bins)
    except (TypeError, ValueError) as exc:
        raise ValueError('INVALID_BINS') from exc
    if isinstance(bins, bool) or bins < 1:
        raise ValueError('INVALID_BINS')

    dated = _pre_cutoff(_dated_rows(matches), cutoff, need_ht=True)
    groups = {name: {'totals': [], 'home_second': [], 'away_second': [],
                     'goals_home': 0, 'goals_away': 0,
                     'ht_home': 0, 'ht_away': 0} for name in STATE_NAMES}
    used = 0
    for _, row in dated:
        scores = _full_and_half(row)
        if scores is None:
            continue
        home_goals, away_goals, home_ht, away_ht = scores
        group = groups[_state_of(home_ht, away_ht)]
        second_home = home_goals - home_ht
        second_away = away_goals - away_ht
        group['home_second'].append(second_home)
        group['away_second'].append(second_away)
        group['totals'].append(second_home + second_away)
        group['goals_home'] += home_goals
        group['goals_away'] += away_goals
        group['ht_home'] += home_ht
        group['ht_away'] += away_ht
        used += 1

    states = {}
    for name, group in groups.items():
        n = len(group['totals'])
        mean_total, sem_total = _mean_sem(group['totals'])
        mean_home, sem_home = _mean_sem(group['home_second'])
        mean_away, sem_away = _mean_sem(group['away_second'])
        states[name] = {
            'n': n,
            'mean_second_half_goals': {
                'home': None if mean_home is None else float(mean_home),
                'away': None if mean_away is None else float(mean_away),
                'total': None if mean_total is None else float(mean_total),
            },
            'sem_second_half_goals': {
                'home': None if sem_home is None else float(sem_home),
                'away': None if sem_away is None else float(sem_away),
                'total': None if sem_total is None else float(sem_total),
            },
            # The share this group actually shows.  The model's clamped,
            # shrunk share is produced by ``fit_half_shares``, not here.
            'share_home': float(_ratio(group['ht_home'], group['goals_home'], 0.5)),
            'share_away': float(_ratio(group['ht_away'], group['goals_away'], 0.5)),
            'second_half_total_histogram': _histogram(group['totals'], bins),
        }

    level = states['level']
    comparisons = {}
    verdict = 'state_effect_not_established'
    for name in ('home_leading', 'home_trailing'):
        state = states[name]
        diff = se_state = se_diff = None
        exceeded = False
        if (state['n'] > 1 and level['n'] > 1
                and state['mean_second_half_goals']['total'] is not None
                and level['mean_second_half_goals']['total'] is not None):
            diff = (state['mean_second_half_goals']['total']
                    - level['mean_second_half_goals']['total'])
            se_state = state['sem_second_half_goals']['total']
            se_diff = math.hypot(se_state, level['sem_second_half_goals']['total'])
            # The stated bar: |diff| must beat one standard error of the mean.
            # A constant group has zero sampling error, so a non-zero
            # difference still counts.
            exceeded = abs(diff) > se_state if se_state > 0 else diff != 0
            if exceeded:
                verdict = 'state_effect_present'
        # Which side actually adds the extra second-half goals is the point of
        # the "trailing team pushes" claim, so report both legs separately.
        home_diff = away_diff = None
        if state['n'] and level['n']:
            home_diff = (state['mean_second_half_goals']['home']
                         - level['mean_second_half_goals']['home'])
            away_diff = (state['mean_second_half_goals']['away']
                         - level['mean_second_half_goals']['away'])
        comparisons[name] = {
            'diff_vs_level': None if diff is None else float(diff),
            'home_goals_diff_vs_level': None if home_diff is None else float(home_diff),
            'away_goals_diff_vs_level': None if away_diff is None else float(away_diff),
            'state_sem': None if se_state is None else float(se_state),
            'se_diff': None if se_diff is None else float(se_diff),
            'abs_diff_over_state_sem': (None if diff is None or not se_state
                                        else float(abs(diff) / se_state)),
            'one_se_exceeded': bool(exceeded),
        }

    return {
        'version': VERSION,
        'purchase_eligible': PURCHASE_ELIGIBLE,
        'as_of_date': cutoff,
        'bins': bins,
        'n_matches': used,
        'states': states,
        'share_basis': 'observed_group_ratio_first_half_goals_over_goals',
        'comparisons': comparisons,
        'verdict': verdict,
        'criterion': 'abs(diff_vs_level) > one standard error of that state\'s mean',
        'notes': ('one standard error is a weak bar, not a significance test; '
                  'the se_diff field is the standard error of the difference'),
    }


# ---------------------------------------------------------------------------
# 4. Backtest
# -------------------------------------------------------------------------

def _team_rates(dated_train, shrink_matches=6.0):
    """Simple shrunk attack/defence per match, plus the league goals-per-team."""
    scored, conceded, played = {}, {}, {}
    total_goals = 0
    n_matches = 0
    for _, row in dated_train:
        home_goals = _score(row, 'home_goals')
        away_goals = _score(row, 'away_goals')
        if home_goals is None or away_goals is None:
            continue
        home, away = row.get('home'), row.get('away')
        if not isinstance(home, str) or not isinstance(away, str):
            continue
        for team, own, against in ((home, home_goals, away_goals),
                                   (away, away_goals, home_goals)):
            scored[team] = scored.get(team, 0) + own
            conceded[team] = conceded.get(team, 0) + against
            played[team] = played.get(team, 0) + 1
        total_goals += home_goals + away_goals
        n_matches += 1
    if not n_matches:
        raise ValueError('EMPTY_TRAIN')
    league_gpm = total_goals / (2.0 * n_matches)
    league_gpm = max(league_gpm, 0.2)
    rates = {}
    for team in sorted(played):
        n = played[team]
        attack = (scored[team] / n) / league_gpm
        defence = (conceded[team] / n) / league_gpm
        attack = (n * attack + shrink_matches) / (n + shrink_matches)
        defence = (n * defence + shrink_matches) / (n + shrink_matches)
        rates[team] = {'attack': float(attack), 'defence': float(defence), 'n': int(n)}
    return league_gpm, rates


def _clamp_lambda(value):
    return min(max(float(value), 0.05), 5.5)


def _metrics(probs, labels):
    """Multiclass log loss, RPS, Brier and ECE from the shared calibration module."""
    import sporttery_calibration as calibration
    block = {
        'log_loss': float(calibration.log_loss(probs, labels)),
        'rps': float(calibration.ranked_probability_score(probs, labels)),
        'brier': float(calibration.brier_multiclass(probs, labels)),
        'ece': float(calibration.ece(probs, labels)['ece']),
        'n': int(len(labels)),
    }
    return block


def backtest_nine(matches, *, train_until, test_from, test_to, max_goals=10, rho=0.0):
    """Out-of-sample half-time evaluation; the test window never tunes anything."""
    train_iso = _iso_day(train_until, 'TRAIN_UNTIL_INVALID')
    from_iso = _iso_day(test_from, 'TEST_FROM_INVALID')
    to_iso = _iso_day(test_to, 'TEST_TO_INVALID')
    if from_iso >= to_iso:
        raise ValueError('TEST_WINDOW_INVALID')
    if train_iso > from_iso:
        raise ValueError('TRAIN_WINDOW_OVERLAPS_TEST')
    max_goals = local.integer(max_goals, 'max_goals', 1, 30)
    rho = local.number(rho, 'rho', -0.99, 0.99)

    dated = _dated_rows(matches)
    train_rows = [(day, row) for day, row in dated if day < train_iso]
    if not train_rows:
        raise ValueError('EMPTY_TRAIN')
    league_gpm, rates = _team_rates(train_rows)

    if any(_ht_available(row) for _, row in train_rows):
        shares = fit_half_shares([row for _, row in train_rows], as_of_date=train_iso)
    else:
        shares = {'league': {'share_home': 0.5, 'share_away': 0.5, 'n': 0}, 'teams': {}}
    team_shares = shares['teams']
    league_share_home = shares['league']['share_home']
    league_share_away = shares['league']['share_away']

    # Train-period label frequencies, for the only honest baseline at HT.
    nine_counts = dict.fromkeys(LABELS_9, 0)
    ht_counts = dict.fromkeys(SIDE_LABELS, 0)
    for _, row in train_rows:
        if not _ht_available(row):
            continue
        scores = _full_and_half(row)
        if scores is None:
            continue
        home_goals, away_goals, home_ht, away_ht = scores
        nine_counts[local.result(home_ht, away_ht) + local.result(home_goals, away_goals)] += 1
        ht_counts[local.label_for('SPF', home_ht, away_ht)] += 1
    nine_total = sum(nine_counts.values())
    ht_total = sum(ht_counts.values())
    nine_base = ([nine_counts[label] / nine_total for label in LABELS_9]
                 if nine_total else [1 / 9] * 9)
    ht_base = ([ht_counts[label] / ht_total for label in SIDE_LABELS]
               if ht_total else [1 / 3] * 3)

    label_index = {label: i for i, label in enumerate(LABELS_9)}
    side_index = {label: i for i, label in enumerate(SIDE_LABELS)}
    cell_counts = dict.fromkeys(LABELS_9, 0.0)
    cell_prob_sums = dict.fromkeys(LABELS_9, 0.0)

    probs_nine, labels_nine = [], []
    probs_ht, labels_ht = [], []
    season_rows = {}
    skipped = {'ht_unavailable': 0, 'score_missing': 0, 'team_unseen': 0}
    n_test = 0
    cells_cache = {}

    for day, row in dated:
        if day < from_iso or day >= to_iso:
            continue
        n_test += 1
        if not _ht_available(row):
            skipped['ht_unavailable'] += 1
            continue
        scores = _full_and_half(row)
        if scores is None:
            skipped['score_missing'] += 1
            continue
        home, away = row.get('home'), row.get('away')
        if home not in rates or away not in rates:
            skipped['team_unseen'] += 1
            continue

        pair = (home, away)
        if pair not in cells_cache:
            lambda_home = _clamp_lambda(
                league_gpm * rates[home]['attack'] * rates[away]['defence'])
            lambda_away = _clamp_lambda(
                league_gpm * rates[away]['attack'] * rates[home]['defence'])
            matrix = probability.dixon_coles_distribution(
                lambda_home, lambda_away, rho, max_goals)['matrix']
            home_share = team_shares.get(home, {}).get('shrink_home', league_share_home)
            away_share = team_shares.get(away, {}).get('shrink_away', league_share_away)
            cells_cache[pair] = joint_nine(matrix, home_share, away_share,
                                           rho=rho, lambda_home=lambda_home,
                                           lambda_away=lambda_away)
        nine = cells_cache[pair]
        home_goals, away_goals, home_ht, away_ht = scores
        observed = local.result(home_ht, away_ht) + local.result(home_goals, away_goals)
        ht_observed = local.label_for('SPF', home_ht, away_ht)

        row_probs = [nine['cells'][label] for label in LABELS_9]
        probs_nine.append(row_probs)
        labels_nine.append(label_index[observed])
        ht_probs = [nine['ht_result'][label] for label in SIDE_LABELS]
        probs_ht.append(ht_probs)
        labels_ht.append(side_index[ht_observed])
        for label in LABELS_9:
            cell_prob_sums[label] += nine['cells'][label]
            cell_counts[label] += 1.0 if observed == label else 0.0

        season = row.get('season') or 'unknown'
        entry = season_rows.setdefault(
            season, {'probs': [], 'labels': [], 'ht_probs': [], 'ht_labels': []})
        entry['probs'].append(row_probs)
        entry['labels'].append(label_index[observed])
        entry['ht_probs'].append(ht_probs)
        entry['ht_labels'].append(side_index[ht_observed])

    if not probs_nine:
        raise ValueError('EMPTY_TEST')

    model = _metrics(probs_nine, labels_nine)
    model_ht = _metrics(probs_ht, labels_ht)
    baselines = {
        'train_label_frequency_nine': _metrics([nine_base] * len(labels_nine), labels_nine),
        'train_label_frequency_ht': _metrics([ht_base] * len(labels_ht), labels_ht),
    }
    per_season = []
    for season in sorted(season_rows):
        entry = season_rows[season]
        season_nine = _metrics(entry['probs'], entry['labels'])
        season_ht = _metrics(entry['ht_probs'], entry['ht_labels'])
        per_season.append({
            'season': season,
            'n': int(len(entry['labels'])),
            'log_loss': season_nine['log_loss'],
            'rps': season_nine['rps'],
            'brier': season_nine['brier'],
            'ece': season_nine['ece'],
            'ht_log_loss': season_ht['log_loss'],
            'ht_rps': season_ht['rps'],
        })

    evaluated = len(labels_nine)
    cells = {}
    for label in LABELS_9:
        model_mean = cell_prob_sums[label] / evaluated
        observed_mean = cell_counts[label] / evaluated
        cells[label] = {'model_mean': float(model_mean),
                        'observed_mean': float(observed_mean),
                        'diff': float(model_mean - observed_mean)}

    return {
        'version': VERSION,
        'purchase_eligible': PURCHASE_ELIGIBLE,
        'train_until': train_iso,
        'test_from': from_iso,
        'test_to': to_iso,
        'rho': float(rho),
        'max_goals': int(max_goals),
        'shrink_matches': 6.0,
        'league_goals_per_team': float(league_gpm),
        'n_train': int(len(train_rows)),
        'n_train_with_ht': int(sum(_ht_available(row) for _, row in train_rows)),
        'n_test': int(n_test),
        'n_evaluated': int(evaluated),
        'skipped': {key: int(value) for key, value in skipped.items()},
        'n_teams_train': int(len(rates)),
        'model': model,
        'model_ht_result': model_ht,
        'baselines': baselines,
        'per_season': per_season,
        'cells': cells,
        'explanation': ('nine-cell metrics index the LABELS_9 vector '
                        '(胜胜,胜平,胜负,平胜,平平,平负,负胜,负平,负负); the RPS there is a '
                        'convention over that order, not a natural ordinal scale. '
                        'model_ht_result is the honest ordered (主胜,平,客胜) evaluation.'),
        'test_window_tuning': False,
    }


# ---------------------------------------------------------------------------
# CLI
# -------------------------------------------------------------------------

def _load_matches(args):
    import sporttery_club_data as club
    seasons = None
    if getattr(args, 'seasons', None):
        seasons = [int(part) for part in str(args.seasons).split(',') if part.strip()]
    divisions = None
    if getattr(args, 'divisions', None):
        divisions = [part.strip() for part in str(args.divisions).split(',') if part.strip()]
    return club.load_club_matches(db_path=Path(args.db) if args.db else None,
                                  seasons=seasons, divisions=divisions)


def _write(payload, out):
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                               allow_nan=False) + '\n', encoding='utf-8')
    print(path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Shadow HT/FT (BQC) research model; no purchase eligibility.')
    sub = parser.add_subparsers(dest='command', required=True)

    def common(p):
        p.add_argument('--out', required=True, help='JSON output path')
        p.add_argument('--db', default=None, help='SQLite path (default: research_v3 db)')
        p.add_argument('--seasons', default=None, help='comma-separated season_start values')
        p.add_argument('--divisions', default=None, help='comma-separated divisions')

    shares = sub.add_parser('shares', help='fitted first-half shares')
    shares.add_argument('--as-of', required=True)
    shares.add_argument('--prior-matches', type=float, default=10)
    shares.add_argument('--prior-weight', type=float, default=5.0)
    shares.add_argument('--league-prior-weight', type=float, default=20.0)
    common(shares)

    check = sub.add_parser('check', help='conditional second-half evidence')
    check.add_argument('--as-of', required=True)
    check.add_argument('--bins', type=int, default=3)
    common(check)

    backtest = sub.add_parser('backtest', help='out-of-sample nine-cell backtest')
    backtest.add_argument('--train-until', required=True)
    backtest.add_argument('--test-from', required=True)
    backtest.add_argument('--test-to', required=True)
    backtest.add_argument('--max-goals', type=int, default=10)
    backtest.add_argument('--rho', type=float, default=0.0)
    common(backtest)

    args = parser.parse_args(argv)
    matches = _load_matches(args)
    if args.command == 'shares':
        payload = fit_half_shares(matches, as_of_date=args.as_of,
                                  prior_matches=args.prior_matches,
                                  prior_weight=args.prior_weight,
                                  league_prior_weight=args.league_prior_weight)
    elif args.command == 'check':
        payload = conditional_second_half_check(matches, as_of_date=args.as_of,
                                                bins=args.bins)
    else:
        payload = backtest_nine(matches, train_until=args.train_until,
                                test_from=args.test_from, test_to=args.test_to,
                                max_goals=args.max_goals, rho=args.rho)
    _write(payload, args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
