# 竞彩足球 EV 工作流

## Source policy

- For source expansion and GitHub/model references, read `data_sources.md` when the user asks to improve accuracy, use more data, analyze score/total-goals, or review why previous recommendations failed.
- Fetch live China Sporttery odds with the local direct/no-proxy script before final analysis:
  `python3 skills/jc-football-ev/scripts/run_daily_sporttery.py --budget 200 --risk-budget 100`
  - Default target is tomorrow in Asia/Shanghai, using `matchDate`.
  - Default pools are `hhad,had,crs,ttg,hafu`, covering 让球胜平负, 胜平负, 比分, 总进球数, 半全场.
  - Mixed pass is generated from rows where `is_pass_allowed=true`; do not treat it as a separate probability market.
  - The CSV must include `single_marker_source`, an audit field for the API fields that correspond to the visible blue `单` marker.
  - The script bypasses system proxies by default. Keep this behavior for Sporttery because the mobile site/API may block foreign IPs.
  - For diagnostics, `fetch_sporttery_odds.py` also checks the five mobile calculator pages: SPF/RQSPF, 比分, 总进球数, 半全场, 混合过关.
- Use Signana predictions directly: https://www.signana.com/worldcup/predictions
- When analyzing after 20:00 Asia/Shanghai, force-refresh Signana and use the visible future-prediction cards as the latest model signal. Signana distributes a fixed $10000 stake by model probability, so do not treat the largest visible button or the draw button as the only pick. Capture all visible outcomes, model stakes, and posted odds; convert `stake / 10000` to a model probability. This correction was added after the 2026-06-21 review.
- If Signana data is manually copied into CSV form, convert it with `python3 skills/jc-football-ev/scripts/signana_stakes_to_probs.py <signana_stakes.csv>` and then paste `signana_prob` into the daily slate. The stake amount is not a recommended China Sporttery stake.
- Use Polymarket World Cup games as market consensus: https://polymarket.com/sports/world-cup/games
  - For programmatic access, read `polymarket_api.md` first.
  - Use Gamma/CLOB public endpoints for read-only probability data.
  - Check `https://polymarket.com/api/geoblock` before any Polymarket trading path; if blocked or close-only, use data only and do not output Polymarket order instructions.
- Use Polymarket account watchlist only after reading `polymarket_accounts.md`.
  - Fetch with `scripts/fetch_polymarket_accounts.py`.
  - Enrich the slate with `scripts/enrich_with_account_signals.py`.
  - Account signals are weak directional inputs; 0.95+ safety trades, exact-score No, and market-maker noise are filtered out.
- Public discussion can be used as qualitative context, not as a primary probability source. Useful signals include concrete injury/lineup reports, credible local beat-writer notes, repeated sharp-money/line-movement discussion, and tactical arguments that explain why a market may be mispriced. Discard anonymous "lock", "sure win", revenge/chasing narratives, and comments without checkable reasoning.
- Use Sporttery calculator pages for visible China Sporttery odds:
  - SPF/RQSPF: https://www.sporttery.cn/jc/jsq/zqspf/
  - Score: https://www.sporttery.cn/jc/jsq/zqbf/
  - Total goals: https://www.sporttery.cn/jc/jsq/zqzjq/
  - Half/full-time: https://www.sporttery.cn/jc/jsq/zqbqc/
  - Mixed pass: https://www.sporttery.cn/jc/jsq/zqhhgg/
- Use the China Sporttery football rules mirror for rule details: https://sports.sina.com.cn/l/rule/jczq/

## China Sporttery rules to preserve

- Results are settled by 90 minutes plus stoppage time, excluding extra time and penalties.
- SPF and RQSPF are from the home-team perspective.
- RQSPF handicap remains fixed after it is published; interpret `[-1]` as home team gives 1 goal and `[+1]` as home team receives 1 goal.
- Score has 31 outcomes: specific home wins, draws, away wins, plus win/draw/loss other.
- Total goals has 8 outcomes: `0`, `1`, `2`, `3`, `4`, `5`, `6`, `7+`.
- Half/full-time has 9 outcomes: 胜胜, 胜平, 胜负, 平胜, 平平, 平负, 负胜, 负平, 负负.
- SPF and total goals support 2x1 through 6x1; score and half/full-time support 2x1 and 3x1.
- A mixed pass should combine different matches. Do not combine several mutually dependent play types from the same match as if independent.
- Static pass-rule notes are only defaults. If the live Sporttery page/API shows different `allowed_pass_types`, trust the live purchasability and recalculate from the current selectable pass options.

## Daily analysis steps

1. Define the target date as tomorrow's `matchDate` unless the user explicitly gives another date.
2. Run the direct Sporttery fetch script and verify the CSV contains all available play types for the target date.
3. Use screenshots to resolve discrepancies only after the live fetch: if the page UI differs from the API, trust the current purchasable UI and record the difference.
4. Record live purchasability: `is_single_allowed`, `single_marker_source`, `is_pass_allowed`, and any visible allowed pass type. Do not infer single availability from odds alone. The blue `单` marker applies to the exact visible play/handicap only.
5. For each 1X2 row, add Signana probabilities and Polymarket raw prices. Use all three outcomes when normalizing Polymarket; if only one derived row is present, keep the row's probability as a derived estimate instead of normalizing it to 100%.
   If using Polymarket API, record whether the value came from Gamma `outcomePrices`, CLOB `price/book`, or a partial/derived market.
6. After 20:00, refresh Signana once again before finalizing. If Signana gives draw or underdog probability materially above Polymarket or common market expectation, test whether the corresponding Sporttery draw, handicap draw/loss, or total-goals line offers a better China-lottery translation than plain 1X2.
7. If using account signals, fetch current watchlist positions and translate them:
   - moneyline -> SPF or narrow-score cluster,
   - spread -> RQSPF,
   - totals -> ZJQ/BF,
   - exact score Yes -> BF only,
   - exact score No and 0.95+ safety trades -> ignored.
8. Search public discussion only for evidence, not picks:
   - credible injury and lineup notes,
   - tactical matchup explanations,
   - weather, pitch, travel, and motivation,
   - market movement or price-disagreement explanations.
   When the user provides another person's prediction screenshots or tickets, extract only reusable factors:
   three-market linkage, line movement, probability grade, score cluster, and explicit no-buy rationale. Do not copy the ticket directly.
   When the user provides another full prediction report, compare report versions before absorbing it:
   snapshot time, SP changes, probability changes, injury/lineup changes, and stake changes. A later report does not automatically override an earlier report.
9. For RQSPF/score/total-goals/half-full-time, use one of:
   - direct market probability if available,
   - derived probability from score/model if available,
   - manual review if no credible probability exists.
10. For narrow score and total-goals picks, require a goal-distribution source such as Poisson/xG/Elo-to-goals or mark as entertainment-only. Do not convert 1X2 opinions directly into exact-score confidence.
   If both teams lack enough recent or comparable samples, downgrade score and exact total-goals picks to observation even when the calculated EV is positive.
11. Search current team context before finalizing:
   - injuries and suspensions,
   - confirmed or probable lineups,
   - coach changes and tactical shifts,
   - tournament motivation and qualification pressure,
   - rotation risk,
   - weather, pitch, travel, and rest.
12. Apply a conservative `news_adjustment` only when evidence is concrete. Typical range is `-0.03` to `+0.03`; avoid going beyond `+/-0.08`.
13. Run `scripts/validate_slate.py <slate.csv> --require-plays SPF,RQSPF,BF,ZJQ,BQC` before `scripts/jc_ev.py`; if CSV columns are misaligned or a live play type is missing, fix the slate before analysis.
14. Run `scripts/jc_ev.py`, then turn its markdown into the final user-facing order. Use `--budget 200 --risk-budget 100` for the default 300-yuan barbell framework.
15. Final output must contain two sections:
    - Stable investment plan: use only the best positive-EV stable/control options; if none, output "稳定方案：空仓".
    - Risk try plan: in strict mode, use only justified high-variance positive-EV options. In risk-tolerant mode, if strict EV has no buy, still output the best buyable ranking by probability, EV, odds, and football thesis; label it as negative-EV risk tolerance when applicable.
    Do not force either bucket to spend money.

## Bankroll and settlement tracking

- When the user reports a ticket result, append a record to a bankroll ledger before producing the next recommendation.
- Keep system recommendations and user self-selected entertainment tickets separate:
  - `category=system` for tickets recommended by this skill.
  - `category=entertainment` for tickets the user bought independently for fun.
  - `include_in_ev_review=false` for entertainment tickets unless the user explicitly asks to study them as a separate betting-style sample.
- Entertainment-ticket losses must not loosen risk rules, increase the next budget, or trigger loss-chasing.
- If the user asks for "current funds" but the starting bankroll or actual system-ticket settlement is unknown, record the known delta and clearly mark the total bankroll as unconfirmed.
- Before a new daily recommendation, state the latest confirmed P/L split:
  - system-recommended P/L,
  - user-entertainment P/L,
  - pending/unsettled,
  - unknown items requiring user confirmation.

## Decision heuristics

- Negative EV favorites are no-buy in strict EV mode even if they look "稳".
- Practical execution doctrine:
  - 单关为主，其它为辅。
  - 能打单关就先打单关。
  - 不能单关再找同逻辑 2x1。
  - 不为追高赔强行加弱腿。
  - 低赔可以做锚点，但必须由概率和市场共识支持。
  - 命中率优先于漂亮赔率；赔率只是收益放大器，不是胜率来源。
- In risk-tolerant mode, negative EV does not end the analysis. Still provide a ranked actionable recommendation:
  - probability-first: highest adjusted probability among currently buyable outcomes;
  - EV/odds-first: best EV among buyable outcomes with payout worth the risk;
  - thesis-first: draw, handicap, score, total goals, or half/full-time only when the football/news reason and probability estimate are explicit.
  Mark these as "风险容忍可买", not as positive expectation.
- Single-source positive EV is not enough for a main recommendation. It must stay in manual review or attack-only unless at least two independent sources agree.
- For exact score, total goals, and half/full-time, no goal-distribution estimate means no system recommendation.
- Positive EV draws or handicap outcomes can enter attack layer, but need a football reason.
- First-day full-hit tickets should be treated as a correlated win, not proof of a stable edge. When several tickets share the same underlying outcomes, one correct anchor can make many tickets win together, and one wrong anchor can make many tickets lose together.
- A "stable" layer with positive EV usually has low expected daily profit. For example, a 200 yuan stake with +5% EV is only 10 yuan expected profit; higher income must come from variance, not from calling low-odds favorites stable.
- Do not call a single-match win/draw/loss full cover "保本" unless the Dutching formula proves it. Required condition: all three outcomes are single-buyable and `sum(1 / SP_i) <= 1`. If the sum is greater than 1, any equal-payout allocation has locked negative ROI.
- For a 300 yuan daily framework, default to two buckets:
  - 200 yuan stable/control bucket: follow the 2026-06-19 winning-ticket pattern, but cap concentration. Use 1-2 strong anchors, then limited 2x1 amplification with one or two value legs. Singles and 2x1 are preferred; one outcome exposure should usually stay below 90 yuan.
  - 100 yuan risk bucket: only justified higher-variance ideas. Examples: handicap draw/loss, draw, total goals, score, or 2x1/3x1 based on the same football thesis. Stakes can be 20, 40, 60, or 100 yuan depending on edge; there is no mandatory tiny-stake lottery ticket.
  - Risk-bucket payout target is flexible: 20 yuan returning a few hundred is acceptable; a four-digit payout is only recommended when odds and adjusted probability still clear breakeven. Do not chase payout size by adding weak legs.
  - If no good risk-bucket opportunity exists, move the 100 yuan into the stable/control bucket only if more stable EV capacity exists. Otherwise leave it unbet.
  - If the slate has no stable/control edge, do not spend the 200 yuan just to satisfy the framework. Do not chase losses by filling the budget.
- Use a principal/profit split by default: the daily principal budget is for main-layer or strong growth-layer ideas only; yesterday's realized profit is the maximum attack bank.
- If the attack bank loses, do not refill it from principal. Rebuild the attack bank only from future realized profit.
- Verify what the Sporttery page actually allows after selections. If single is unavailable, do not output single tickets. If 2x1 is unavailable, do not output 2x1. If only a higher pass is available, lower the stake and clearly label it as attack-only.
- Large single-match stakes must pass a separate gate: blue `单` marker present, at least two probability sources, positive EV after discount, and exposure within the daily budget cap. High favorite probability alone is not enough.
- When the user wants to add more after a ticket is selected, perform a tilt check:
  - Calculate the current pass EV and approximate hit probability.
  - Explain that extra stake keeps the same EV but increases loss size.
  - Allow only a pre-set increase from unused profit bank, usually no more than 25%-30% of the profit bank on one pass ticket.
  - Do not add weaker legs just to create a larger payout.
- If the only high EV is caused by huge Signana/Polymarket disagreement, classify it as manual review, not automatic buy.
- Prefer 2x1 over larger pass combinations. Use 3x1+ only when the user explicitly wants larger variance and every leg has strong evidence.
- Do not chase high payout by increasing stake on the weakest leg. Increase upside through small attack tickets, not through main-layer concentration.
- External prediction labels such as `A/B/C`, `EV-B`, `EV-C`, `EV-保护`, or `EV-删除边缘` are not accepted as EV proof. Map them to review status only:
  - `A/B + positive model EV`: candidate can enter stable/growth layer.
  - `B/C + near-fair EV`: risk layer or protection only.
  - `EV-保护`: small coverage only when it protects an existing thesis.
  - `EV-删除边缘` or `空仓`: no-buy unless live data has changed.
- Three-market linkage can raise or lower confidence, but it cannot override negative modeled EV.
- Polymarket account signals can raise or lower confidence, but they cannot override Sporttery purchasability, missing goal-distribution evidence, or a clear negative-EV favorite in strict mode.
- 稳定层推荐必须先看命中概率和多源一致性，再看 EV 大小。高 EV 低概率结果，例如冷门胜、准确比分、精确总进球，只能进入风险层或观察。
- 负 EV 保护票只能在保护清晰主线时使用。默认 2-4 元；如果没有主线需要保护，直接跳过。
- Before changing a recommendation because of a newer external report, run a version-diff check: identify the exact SP/probability/news change. If the only change is larger stake or a different protection pick, do not automatically follow it.
- For heavy favorites, do not blindly apply small-score shutdown logic. If motivation, goal difference, opponent collapse risk, or market movement supports a tail event, keep 4/5/6+ goal and wide-margin outcomes in the risk review pool.

## Single-match script portfolio rules

Use these rules when the user wants a large single-match position across SPF, score, and total-goals.

- Name one core script before assigning money. Examples: "客队小胜", "热门不穿盘", "低比分平局", "强队大胜".
- Keep most money on the core script, not on generic insurance. A protection row is useful only if it covers a concrete failure branch.
- Explain exact protection coverage:
  - `总进球0` protects only `0:0`, not all draws.
  - `比分1:1` protects only `1:1`.
  - SPF `平` protects every draw but usually costs more expected value than a narrow score hedge.
  - `总进球2` helps `0:2`, `1:1`, and `2:0`; it does not protect `0:0` or `0:1`.
- Keep score and total-goal picks internally consistent:
  - If the market/trader thesis is under 2.5 goals, primary scores should be `0:1`, `0:2`, `1:0`, `2:0`, `1:1`, or `0:0` depending on side.
  - A 3-goal score such as `1:2` is allowed only as a small tail supplement, or it must be paired with small `总进球3`.
  - Do not simultaneously call `1:2` a core score and say the thesis is "最多2球" without noting the conflict.
- Always produce a scenario net table before finalizing a single-match script portfolio:
  - main score 1,
  - main score 2,
  - optional tail score,
  - protected draw such as `0:0` or `1:1`,
  - unprotected draw,
  - same-side win by other score,
  - opposite-side win.
- The best balance point is chosen by target losses, not by spreading money evenly:
  - main scorelines should produce the desired upside;
  - protected draws should be near break-even or controlled loss;
  - unlikely branches may remain uncovered if covering them would destroy the main script.
- For late supplements, calculate the stake needed to bring a target scoreline to break-even or target profit:

```text
needed_stake = ceil_to_unit((target_net - current_net_if_score) / (SP - 1), unit=2)
new_net_if_score = current_net_if_score + needed_stake * (SP - 1)
```

If the supplement is an exact score, remember it increases the total stake and reduces all other scenarios by the supplement amount.

## 2026-06-21 settlement lesson

- Verified winning tickets:
  - 周日038 比利时[-1]让负 3.02 × 周日039 乌拉圭[-1]让负 2.95，10元返89.10。
  - 周日038 比利时平 4.76 × 周日039 乌拉圭平 4.20，10元返199.90。
- The successful structure was not a single-match hedge. It was a two-match anti-favorite cluster:
  - medium-risk translation: favorite fails to cover the handicap;
  - high-risk translation: both matches draw.
- When singles are unavailable but two related candidates remain, prefer this paired 2x1 structure over forcing 3x1 or adding unrelated weak legs.
- The script's "同逻辑2x1候选" section is a review queue for this exact case. It is not automatic permission to buy; confirm current page selection and pass type first.
- Deep favorite reverse-handicap ideas such as `[-2]让负/让平` must be capped as attack-only. Do not allow one favorite's non-blowout thesis to dominate the stable bucket.
- Accurate score is a micro supplement only. It should not be used to repair a weak handicap thesis or to consume main budget.

## Final wording

Keep the answer direct and operational:

- "照着点" order first when there is a valid plan.
- Every ticket leg must use the fixed order `玩法 + 盘口 + 选项`:
  - `玩法：胜平负；盘口：[0]；选项：客胜/负/日本胜`.
  - `玩法：让球胜平负；盘口：[-1]；选项：让负`.
  - `玩法：比分；盘口：无让球；选项：0:2`.
  - `玩法：总进球数；盘口：无让球；选项：1球`.
  - `玩法：半全场；盘口：无让球；选项：平胜`.
  Do not write only "客胜" or "日本胜" without stating whether it is `[0]` or a handicap market.
- Clearly say "今天不适合重仓" if main-layer edge is absent.
- Explain no-buy decisions by EV and probability threshold, not by vague confidence.
