---
name: jc-football-ev
description: Calculate and explain China Sporttery football EV and Binance Prediction Markets live-trading workflows. Use when Codex needs to analyze uploaded 体彩足球胜平负/让球胜平负/比分/总进球/半全场/混合过关 screenshots or Binance 足球市场（晋级、胜平负 yes/no、比分、总分、BTTS、半场、让分、角球、率先进球）, combine market price, Signana, Polymarket, team news, lineup context, and produce a direct ranked order with stakes, pass type, risk tiers, and no-buy lists.
---

# 历史世界杯与双轨工作流（存档，不是当前默认规则）

本文件保留旧模式以便复盘。当前默认入口见上级 `SKILL.md`；店铺方案评估不得继承这里的自动交易、负EV强制推荐、明日世界杯日期或资金分桶规则。

## Core workflow

Use this skill when the user uploads 足球胜平负/竞彩足球 odds screenshots or asks for a China Sporttery EV plan.

1. Before manual OCR, fetch live Sporttery odds directly for tomorrow:

```bash
python3 skills/jc-football-ev/scripts/run_daily_sporttery.py --budget 200 --risk-budget 100
```

The daily runner calls the fetch script, validates all five play types, and writes `reports/sporttery_ev_<date>.md`. The fetch step must bypass system/Clash proxies by default. Do not use proxy for `m.sporttery.cn` or `webapi.sporttery.cn`; the site can block foreign IPs.
2. Analyze only tomorrow by calendar `matchDate` unless the user explicitly names another date. Do not mix today's late games, tomorrow's games, and later fixtures in one recommendation.
3. Include every Sporttery football play type in the candidate pool: 胜平负, 让球胜平负, 比分, 总进球数, 半全场, and mixed-pass combinations built from those rows. Mixed pass is not a separate outcome market; generate it from the live rows and current pass availability.
4. Extract or verify screenshot data when needed: match id, kickoff time, home/away teams, supported play types, handicap, Sporttery SP, single/pass availability, and visible odds movement. The blue `单` marker is play/handicap specific: `[0]` SPF being single-buyable does not imply `[-1]` RQSPF is single-buyable.
5. Use Signana results as the model source; do not deploy `playmobil/worldcup-forecast` locally unless the user explicitly asks for model debugging.
6. If local time is after 20:00 Asia/Shanghai, refresh Signana before final output. Signana shows a $10000 stake distribution by model probability, not a single exclusive pick. Record all visible outcomes, stake amounts, and posted odds for each future match; convert stake to probability with `stake / 10000`. If the page is stale or unavailable, say so and downgrade confidence.
7. Cross-check Polymarket prices for 1X2 market consensus. Read `references/polymarket_api.md` before using the API programmatically. Use Polymarket as a no-auth market-data source by default; run the geoblock check before any trading discussion. Normalize raw Polymarket prices only when all compared outcomes from the same market are present; when a row uses a derived candidate probability, keep it as-is and label the derivation in notes.
8. When the user asks to include platform experts, robots, or wallet-following signals, read `references/polymarket_accounts.md`, fetch the watchlist positions, and enrich the slate:

```bash
python3 skills/jc-football-ev/scripts/fetch_polymarket_accounts.py --date <YYYY-MM-DD>
python3 skills/jc-football-ev/scripts/enrich_with_account_signals.py --slate <daily_slate.csv> --accounts data/polymarket_accounts_<YYYY-MM-DD>.csv --out <daily_slate_accounts.csv>
```

Treat account positions as directional signals only. Do not copy their stake size, do not follow 0.95+ safety positions, and do not let a robot/market-maker wallet override Sporttery purchasability.
For a one-command skeleton refresh with account signals, use `python3 skills/jc-football-ev/scripts/run_daily_sporttery.py --with-accounts --budget 200 --risk-budget 100`; enrich Signana/Polymarket probabilities before treating the output as final.
9. Search current team context before final recommendations: injuries, suspensions, starting lineups, coach changes, rotation, qualification pressure, weather, travel, and pitch/stadium context.
10. Add public-discussion evidence only as a weak qualitative signal: relevant forum/betting comments, sharp-vs-public debate, line movement explanations, or lineup rumors. Ignore unsupported "必中", emotional picks, and posts that only repeat odds.
11. If the user reports actual purchasability differs from screenshots, rebuild the plan from the current allowed pass types. Prefer a two-match 2x1 over single-match hedges when singles are unavailable.
12. If the user reports settlement or current funds, update a bankroll ledger before making the next recommendation. Separate system-recommended tickets from user self-selected entertainment tickets.
13. For score, total-goals, half/full-time, and handicap translation, use the multi-source and goal-distribution workflow in `references/data_sources.md`; do not infer narrow score probabilities from 1X2 alone.
14. Fill or enrich a CSV in the `templates/daily_slate.csv` format, validate it, then run:

```bash
python3 skills/jc-football-ev/scripts/validate_slate.py <daily_slate.csv> --require-plays SPF,RQSPF,BF,ZJQ,BQC
python3 skills/jc-football-ev/scripts/jc_ev.py --slate <daily_slate.csv> --budget <stable_yuan> --risk-budget <risk_yuan>
```

If the live Sporttery CSV has no external/model probabilities yet, do not invent EV. Treat it as the odds skeleton, enrich probabilities first, then produce final buy/no-buy orders.
15. When the user provides formula screenshots, narrated math notes, recordings, or “经验型公式”, read `references/manual_factor_layer.md` first. Hard rule:
   - market/model/Poisson remain the main probability chain;
   - narrated math material can refine the method explanation only;
   - screenshot weight tables can become weak factors or risk flags only;
   - they must not generate standalone win/draw/loss probabilities, flip the main direction by themselves, or trigger real-money auto buy by themselves.
16. For daily scoreline work, prefer `scripts/daily_scoreline_evaluator.py`. It now auto-resolves:
   - date-specific picks such as `templates/daily_scoreline_picks_primary_<date>.csv`;
   - date-specific weak-factor files such as `templates/manual_factor_overrides_<date>.csv`;
   - public Polymarket daily JSON such as `data/polymarket_events/daily_<date>.json`.
   Hard rule before any scoreline/live recommendation: first run the whale precheck on the matching Polymarket event, covering **主胜 Yes/No、平局 Yes/No、客胜 Yes/No、BTTS Yes/No**. For every large holder, try to attach wallet profile, settled-sample win-rate Wilson lower bound, and reconstructed ROI; detect abnormal / mega accounts separately. Then use BTTS market price to lightly adjust scoreline ranking. The report order must begin with: **巨鲸前置检查 → 胜平负 → 总进球 → 比分 → 1:1 verdict**. If exact-score live price is unavailable, keep 1:1 at `watch` and state the max entry cap instead of pretending it is actionable.
17. For Binance live-match work, always scan these market families in this exact order and do not stop early just because one family is expensive or unattractive:
   1. `team_to_advance`（晋级球队）
   2. full-time `moneyline` six buttons（主胜/平/客胜，各自 `Yes/No`）
   3. `exact_score`（比分）
   4. `total` / over-under `x.5`（总分大于/小于 x.5）
   5. `btts`（双方皆得分）
   6. halftime `moneyline` six buttons（半场主胜/平/客胜，各自 `Yes/No`）
   7. `spread` / handicap（让分；默认先看 `-1.5`，再看更深盘口）
   8. `corners`（角球）
   9. `first_to_score`（率先进球）
   If one family is unavailable, overpriced, semantically unclear, or contradicted by the match script, continue to the next family and still return the best actionable ranked list.
   Use the user's confirmed Binance taxonomy as the default complete market map unless the live UI proves otherwise:
   - `team_to_advance`: home / away
   - full-time `moneyline`: home / draw / away, each with `Yes/No` (6 buttons)
   - `exact_score`: all scorelines from `0:0` to `3:3`, plus `other score`; every scoreline has `Yes/No`
   - `total`: all lines from `0.5` through `8.5`, each with `Over/Under`
   - `btts`: `Yes/No`
   - halftime `moneyline`: home / draw / away, each with `Yes/No` (6 buttons)
   - `spread`: handicap lines from `-1.5` through `-5.5`; each line scans both home and away sides
   - `corners`: only `8.5` with `Over/Under`
   - `first_to_score`: home / away / no goal
   If a live page omits one of these, mark it `未显示/未确认` instead of silently dropping it.
   Inside a scanned family, do not stop at the first remembered line. For `total`, compare every visible `x.5` line; for `spread`, compare every visible handicap; for `exact_score`, at least compare the score cluster that matches the current script instead of naming only one remembered score.
   When recommending a live total, separate **更稳线** (highest hit-rate / widest acceptable line) from **更优性价比线** (best current value line). If they differ, report both explicitly. Example: `小 3.5 = 更稳`, `小 2.5 = 更优性价比`.
   If the live recommendation changes inside the same match (for example from `小 3.5` to `小 2.5`), state the exact score/minute and the reason for the migration: remaining expected goals changed, the safer line became too expensive, or the tighter line became the best value line.
18. For every Binance live recommendation, a **full-stack audit is mandatory**. Do not answer from memory or from only one layer. The assistant must explicitly cover:
   - **巨鲸前置**：moneyline 三向 + BTTS 的 whale precheck
   - **强弱因子层**：market/model/Poisson main chain + structural/manual factor layer if available
   - **外部弱参考层**：the configured `templates/external_prediction_sources.csv` watchlist, summarized as weak support / weak contradiction / no useful signal
   - **全购买选项扫描**：all 9 Binance market families in order, and inside each family all visible relevant lines/outcomes
   - **确认边界**：what was actually confirmed from live UI/API versus what remains only taxonomy-level / inferred
   If one layer is missing, say that directly; do not silently skip it.

## Recommendation mode

- This workspace now runs in **stability-first** mode by default. The objective is not "which line can earn more if right", but "which line is more likely to produce repeatable, stable profit with cleaner exits".
- Always separate two concepts:
  - **Strict EV view**: positive-EV only. This protects bankroll quality and may output no strict ticket.
  - **Risk-tolerant recommendation**: when the user says they can accept risk and wants a recommendation, still output the best actionable picks even if EV is negative. Rank them by probability, EV, odds, and purchasability; clearly label them as risk-tolerant, not positive-EV.
- Default user-facing behavior is **stability-first after the strict EV audit**:
  1. show the strict EV result;
  2. if strict EV is empty, still provide a stability-first buy ranking before any thin high-payout ideas;
  3. for each ranked pick, show adjusted probability, breakeven probability, EV, SP, whether it is single-buyable, and why it is the more stable choice.
- When a **更稳线** and a **更优性价比线** differ, the user-facing default rank must put **更稳线 first**. The thinner / higher-payout line can appear only as an optional secondary choice.
- Do not upgrade a thinner line, exact score, or deeper handicap just because it pays more. A narrower market may outrank a wider one only if the wider one is clearly overpriced, unavailable, illiquid, or script-inconsistent.
- Do not replace EV with money-protection language. The goal is to answer "what is the best bet under the user's risk tolerance", not to force空仓.
- If all available bets are negative EV, choose the least-bad/most coherent actions:
  - probability-first pick: highest adjusted probability among buyable outcomes;
  - stability-first pick: widest / cleanest executable line among coherent outcomes;
  - EV/odds-first pick: best EV among buyable outcomes with meaningful payout, but only after the stability-first pick is shown first;
  - optional thesis pick: handicap/draw/score/total-goals only when a football reason and probability estimate exist.
- Keep warnings concise: say "负EV但风险容忍可买", not "不能买".

## Execution priority

- Treat EV as a diagnostic and filter, not the only output policy. World Cup slates rarely produce guaranteed stable profit; still produce the closest stable plan plus a risk plan when the user accepts risk.
- Use this final ordering for user-facing recommendations in this workspace: purchasability, multi-source probability, **stability / width of market / exit clarity**, Polymarket account signal, football/news thesis, liquidity, EV, then scenario loss if wrong.
- Before user-facing output, the whale rule is mandatory: check the three moneyline markets and BTTS first, inspect large-holder concentration, abnormal accounts, and trustworthy wallet win-rate/ROI, then decide whether a side is `follow_yes / follow_no / split_watch / watch`. If whale data cannot be loaded, say that clearly and downgrade confidence rather than silently skipping the step.
- Before user-facing output, the factor rule is also mandatory: report whether the recommendation is driven mainly by main probability chain (`market/model/Poisson`), weak structural factors, or external weak references. Weak factors and X sources may adjust but must not replace the main chain.
- For Binance live trading, market-family order is fixed by the user's scan order, not by EV alone. First scan all nine families in the mandatory order above; then only rank actionable picks inside that frame. Do not jump straight to a favorite market and ignore the rest.
- For Binance live trading, every recommendation must carry a short **scan receipt**: which market families were checked, which ones were rejected, and the first-line reason (`unavailable / too expensive / script mismatch / no edge / lower than chosen family`).
- When the user asks "有哪些购买方式/一共有多少选项", the answer must split into:
  - **已确认存在的 live 购买项**
  - **按 Binance taxonomy 应有、但本次未能现场确认的项**
  - **每个市场族的选项结构**（例如 moneyline 三向 × Yes/No = 6； halftime moneyline 三向 × Yes/No = 6； exact score 为多 outcome × Yes/No； total / spread / BTTS / first_to_score / corners 需列出每条可见 line/outcome）
  Do not compress this into a generic one-line summary.
- For Binance live trading, every **sell / reduce / exit** recommendation must also carry an **exit urgency label**:
  - `立即卖出`：do not hang for a better price; prioritize execution speed.
  - `可拖一点`：a short staged limit exit is allowed, but must include a time cap.
  Default rule in this workspace: thin markets (`exact_score`, thin `spread`, late `moneyline`) and positions with strong time decay are biased to `立即卖出`.
- In stability-first mode, prefer **wider markets before thinner markets** when the same script is being expressed: `team_to_advance / total / moneyline` > `spread` > `exact_score`. Do not replace a stable line with a thinner line solely because the thinner line has higher payout.
- Prefer singles first: if the strongest thesis is single-buyable, output it as a single before building a pass ticket.
- If a thesis is not single-buyable, prefer a coherent 2x1. Avoid 3x1+ unless the user explicitly wants higher variance and every leg has clear evidence.
- Do not chase extreme high odds for payout size alone. High odds need a specific football thesis, market disagreement, or goal-distribution support.
- Low odds can be valid anchors when hit probability and multi-source agreement are strong. The goal is not maximum odds; the goal is hit-rate-adjusted return.
- In user-facing output, label the stable plan as "最接近稳健", not guaranteed profit, unless Dutching proves true break-even.
- Do not "give up" after rejecting the first market family. If `team_to_advance` or full-time `moneyline` is not worth buying, continue through score / totals / BTTS / halftime / spread / corners / first-to-score and return the next clean opportunity.

## Probability and EV rules

- Use official 2 yuan per base bet internally. If the user says a shop uses 4 yuan per "注", treat it as 2倍: `money = base_unit * multiplier`.
- For rows with both Signana and Polymarket:
  - `p_poly_norm = raw_price / sum(raw_prices_in_same_market)`
  - `p_base = 0.45 * p_signana + 0.55 * p_poly_norm`
  - `p_adj = p_base - min(0.04, 0.35 * abs(p_signana - p_poly_norm)) + news_adjustment`
- Any manual factor extracted from screenshots/经验表 is second-order only:
  - it may weakly adjust `lambda`, `max_entry_price`, or confidence;
  - it may add `risk_flags` / `manual_review_required`;
  - it must never replace the main market/model/Poisson probability source.
- Single EV: `EV = p_adj * Sporttery_SP - 1`.
- 2x1 EV: `EV = p1 * p2 * SP1 * SP2 * correlation_discount - 1`; default correlation discount is `0.90`.
- If only one probability source is available, mark the row as lower confidence and apply a default uncertainty penalty.
- If fewer than two independent probability sources support a row, it cannot enter the main layer unless the user explicitly overrides after seeing the risk.
- Prefer rows with 3+ sources and low disagreement for main-layer recommendations. High-disagreement positive EV rows belong in manual review.
- If no probability source is available, do not invent EV; place it in the manual-review list.
- Record `is_single_allowed`, `single_marker_source`, and `is_pass_allowed` from the live Sporttery page/API. Treat `single_marker_source` as the audit trail for the blue `单` marker. The script must not output singles for rows where `is_single_allowed=false`; if only pass betting is allowed, use the same-thesis 2x1 candidate section before considering any 3x1.
- Account signal score is a small adjustment, not a probability source. `account_signal_score=1.0` can add at most `+0.04` to adjusted probability; negative scores can similarly downgrade a row.
- For any user request to cover all three 1X2 outcomes in one match, run the Dutching check first. Full-cover break-even requires `sum(1 / Sporttery_SP) <= 1` and all three outcomes must be single-buyable. If the sum is greater than 1, label it as locked negative return rather than "保本".

## Risk rules

- Default goal: protect the main stake from large loss while using a small attack layer for high-upside ideas.
- Stability-first hard rule: when multiple bets express the same script, the main stake goes to the **widest stable executable line**. Narrower, higher-payout translations are optional add-ons only.
- In risk-tolerant mode, negative EV does not automatically mean no recommendation. It means "not strict-EV"; still rank the best buyable picks and show the EV penalty.
- For single-match, multi-play "script" portfolios, first name the core match script, then map every bet to that script:
  - Example scripts: favorite narrow win, underdog not losing, anti-favorite handicap cover, low-goal draw.
  - Put most money on the core outcome and the 1-2 most likely score/total-goal translations.
  - Use small protection only for exact failure branches that the user explicitly wants to tolerate.
  - Do not call a protection bet "防平" unless it actually covers draws. `总进球0` only protects `0:0`; `比分1:1` only protects `1:1`; SPF `平` covers all draws but usually with lower capital efficiency.
  - Keep cross-market logic consistent. If the thesis is under 2.5 goals, `1:2` is a tail supplement, not a main-leg score. If `1:2` is added, either add a small `总进球3` hedge or label it as a deliberate exception.
  - Before finalizing, output a scenario net-profit table for the decisive scorelines: main score(s), protected draw(s), unprotected draw, other same-side win, and opposite-side win.
  - When adding a late exact-score supplement, calculate the break-even stake with `needed = ceil_unit((target_net - current_net_if_score) / (SP - 1))`; use this to answer "补多少钱合适".
- User self-selected entertainment tickets are a separate category. Record them in the bankroll ledger with `category=entertainment`, `source=user_self`, and `include_in_ev_review=false`. Do not use entertainment-ticket losses to change model confidence, chase losses, refill risk budget, or judge the system recommendation quality.
- When the user asks for a "300元/200稳+100攻" plan, use a two-bucket barbell bankroll by default:
  - Stable/control bucket: up to 200 yuan, modeled after the 2026-06-19 winning ticket structure: 1-2 strong low/mid-odds anchors plus limited 2x1 amplification, not scattered lottery picks. Every stable leg must remain positive EV after probability discount.
  - Risk bucket: up to 100 yuan, used only for justified higher-variance ideas such as handicap draw/loss, draw, total goals, score, or 2x1/3x1 translations of the same football thesis. It is not required to use tiny stakes; choose 20/40/60/100 yuan based on edge and payout.
  - Do not require a fixed "20元冲1000" ticket. For the risk bucket, acceptable targets include 20 yuan returning a few hundred, or a smaller number of tickets with potential four-digit payout, as long as adjusted probability is above breakeven and the reasoning is concrete.
  - If no good risk-bucket opportunity exists, reallocate the 100 yuan to the stable bucket only when additional stable EV capacity exists. Otherwise keep it unused; never fill it with no-edge longshots.
  - Do not force the full 300 yuan into play. Unused money is a risk-control decision, not a missed bet.
- Treat yesterday's net profit as the attack bank when available. Example: if 300 yuan stake returned 500 yuan, keep the 300 yuan principal protected and use at most the 200 yuan profit for high-upside attacks.
- Never move a failed attack ticket into the principal budget. If the profit bank is lost, stop attack-layer betting until new profit is earned.
- Main layer: only positive EV, low-disagreement, usually SPF/RQSPF, and not a pure "because it is popular" pick.
- Large single-match stakes such as 1500 yuan are only allowed after the row is single-buyable, has at least two independent probability sources, clears positive EV after discount, and passes the per-outcome exposure cap. Otherwise return a smaller positive-EV plan or空仓.
- Growth layer: 2x1 or mixed pass only when every leg has positive EV and the combination EV is clearly positive after correlation discount.
- Attack layer: use the profit bank, only for high-EV draw, handicap, total-goals, half/full-time, or score ideas with real football reasons.
- Default profit-bank attack ticket cap is 40 yuan per ticket unless the user explicitly raises it.
- When two matches share the same justified anti-favorite thesis, prefer the 2026-06-21 winning structure:
  - one medium-risk 2x1 using handicap loss/win that covers favorite not covering the spread;
  - optionally one smaller high-risk 2x1 using exact draws if Signana draw probability and Sporttery draw SP both support it.
  - Do not add a third weak leg only to raise payout.
- When the script lists "同逻辑2x1候选", treat that as the first place to look when singles are unavailable. Only convert a candidate to a direct order after confirming both legs remain selectable on the current page.
- Treat deep favorite reverse handicaps like `[-2] 让负/让平` as attack-only unless team news and market disagreement strongly support non-blowout. Never let one deep-handicap match consume the stable bucket by itself.
- Accurate-score bets are only micro supplements after the broader handicap/draw thesis is covered. They must never replace the stable line as the main recommendation merely because the payout is larger. Default cap is 10 yuan per score unless the user explicitly raises the risk budget.
- If the Sporttery page does not allow the planned single, 2x1, or pass type, discard that plan and recalculate only from the currently selectable pass options shown on the page. Do not force the original plan into a higher-risk pass type without lowering stake.
- Treat requests to "buy more" after a valid ticket is selected as a tilt check: increasing stake does not improve EV, it only scales variance. Raise stake only inside the remaining profit bank and only before placement; never chase after a loss or because the page interaction made the user anxious.
- Treat reports like "my entertainment tickets all missed" as settlement data, not as a reason to loosen risk rules. Record the realized loss, label it outside the system strategy, and wait for the next scheduled slate refresh.
- Do not buy "离谱冷门" without model edge plus team-context support.
- One outcome should not touch more than 35% of total budget. A single failed outcome should not create more than 30% budget loss in the recommended portfolio.

## Output contract

Always produce:

1. Data table: match, play, outcome, Sporttery SP, Signana probability, Polymarket normalized probability, news adjustment, adjusted probability, account signal score/notes, recommended play type, stable/attack label, EV, single marker, single-buyability, three-way cover break-even, and recommended action.
2. No-buy list: especially low-odds favorites with negative EV.
3. Manual-review list: handicap, score, total-goals, half/full-time, or missing-probability candidates.
4. Two direct-order sections every time:
   - Stable investment plan: main/control stake only; if no stable edge exists, say "不买/空仓".
   - Risk try plan: if strict EV has no justified edge but the user accepts risk, output risk-tolerant ranked picks instead of only "空仓".
5. Direct order details:
   - Singles: match, play, handicap, outcome, multiplier/money.
   - 2x1/mixed pass: every leg must include match, play, handicap, outcome, then pass type, multiplier/money, theoretical payout.
   - Attack tickets: reason, max loss, upside.
   - Single-match script portfolios: bet list plus scenario payout/net table, including what each hedge actually protects.
   - Use the fixed wording `玩法 + 盘口 + 选项` for every user-facing ticket. For SPF, always write `盘口：[0]`; for RQSPF, write the actual handicap such as `盘口：[-1]`; for score/total-goals/half-full-time, write `盘口：无让球`.
6. For live Binance calls, append a compact audit block:
   - `巨鲸结论`：follow_yes / follow_no / watch / split_watch
   - `因子层结论`：主链路 / 结构弱修正 / 风险标记 / 是否人工复核
   - `外部源结论`：支持 / 反对 / 无效弱参考
   - `已扫描市场族`：9 个市场族的检查结果（可简写）
   - `落选原因`：至少写出排在已选市场之前、但被放弃的市场族原因
   - `已确认购买项`：本次现场确认到的市场与选项
   - `未确认购买项`：因 UI/API 限制未能确认但理论存在的市场与选项
   - `更稳线 / 更优线`：若 `total` 或 `spread` 的最稳线与最优性价比线不同，必须同时写出
   - `推荐迁移说明`：若同一场比赛里推荐从 A 线切到 B 线，必须写分钟、比分和变化原因
   - `卖出紧迫度`：`立即卖出 / 可拖一点`
   - `挂单上限`：若允许拖，必须给最大拖延时间或允许挂价幅度；若不允许拖，写 `N/A`
7. One-sentence judgement: whether today is worth high-risk/high-return attempts.

When reporting bankroll state, explicitly separate:

- confirmed system-recommended P/L,
- confirmed user-entertainment P/L,
- pending/unsettled tickets,
- unknown balance items that require user confirmation.

For detailed rules and source URLs, read `references/workflow.md`.
For upgraded multi-source modeling and GitHub/data-source guidance, read `references/data_sources.md`.
For Polymarket API integration, rate limits, authentication boundaries, and geoblock handling, read `references/polymarket_api.md`.
For Polymarket wallet/watchlist filtering and account-signal translation, read `references/polymarket_accounts.md`.
For single-match score/total-goal portfolio balancing, use `scripts/scoreline_portfolio.py`.
For narrated math / screenshot-factor integration details, read `references/manual_factor_layer.md`.

## Whale monitor + Binance prediction trade (升级)

This skill also runs a whale-monitor / Binance Prediction Markets pipeline. The
hard rule: automatic buying ships last. Default `trade_mode=monitor_only`. Real
orders always require human confirmation until paper-trading is stable.

Before using the Binance trade scripts, read these references:

- `references/binance_prediction_api.md` — endpoints, SAPI HMAC signing, SAS, wei amounts, the `Get Quote -> Place Order` flow, and key-management rules.
- `references/whale_monitoring.md` — Polymarket wallet/bot/market-maker monitoring, snapshot diffing, and abnormal-flow rules.
- `references/auto_trade_policy.md` — the six-dimension signal score, A/B/C/D/X grades, four trade modes, and the 10-point pre-trade guard.

Configuration lives in `templates/`: `whale_watchlist.csv`, `binance_focus_markets.csv`, `auto_trade_policy.yaml`. Copy `templates/.env.example` to `skills/jc-football-ev/.env` (never committed) and fill Binance keys; only enable the Prediction Trading permission, no auto-transfer in phase 1.

Pipeline (run in this order; do not skip ahead to real/auto orders):

```bash
# Phase 1 — Binance market data (signed; use --input to parse a saved JSON offline)
python3 skills/jc-football-ev/scripts/fetch_binance_prediction_markets.py --keyword "Netherlands Morocco"
python3 skills/jc-football-ev/scripts/fetch_binance_market_detail.py --keyword "Netherlands Morocco"

# Phase 2 — monitoring + scoring
python3 skills/jc-football-ev/scripts/monitor_binance_market.py --focus skills/jc-football-ev/templates/binance_focus_markets.csv --interval 30
python3 skills/jc-football-ev/scripts/monitor_whale_flows.py --match "Netherlands Morocco" --interval 30
python3 skills/jc-football-ev/scripts/score_whale_signals.py --match "Netherlands Morocco"

# Phase 3 — trade plan
python3 skills/jc-football-ev/scripts/generate_trade_plan.py --match "Netherlands Morocco" --budget-usdt 100 --mode confirm

# Phase 4 — paper trade (no real API)
python3 skills/jc-football-ev/scripts/binance_place_order.py --plan skills/jc-football-ev/reports/trade_plans/latest.json --dry-run

# Phase 5 — human-confirmed real order (Get Quote -> show -> yes -> Place Order -> sync)
python3 skills/jc-football-ev/scripts/binance_place_order.py --plan skills/jc-football-ev/reports/trade_plans/latest.json --confirm
python3 skills/jc-football-ev/scripts/binance_position_sync.py

# Phase 6 — small guarded auto buy (whitelist + small only); validate first
python3 skills/jc-football-ev/scripts/auto_trade_guard.py --plan skills/jc-football-ev/reports/trade_plans/latest.json
```

Recommendation ordering is no longer EV-only: 是否能买 → 市场大方向 → 巨鲸是否同向 → 盘口突变 → 足球剧本 → 价格是否太贵 → EV → 仓位是否过重. Every user-facing ticket uses the fixed `玩法 + 盘口 + 选项` wording and the strategy output block in `references/auto_trade_policy.md`. Never chase prices ≥0.95 or late-stage extreme odds; prefer wider markets (晋级/大小球/胜平负) over exact scores when multiple markets agree.

For Binance live calls, always check and remember this market taxonomy before answering:

1. 晋级球队 `team_to_advance`
2. 全场胜平负六按钮 `moneyline`（主胜/平/客胜，各自 `Yes/No`）
3. 比分 `exact_score`
4. 总分 `total`（大于/小于 `x.5`）
5. 双方皆得分 `btts`
6. 半场胜平负六按钮 `halftime moneyline`
7. 让分 `spread`（默认从 `-1.5` 起看）
8. 角球 `corners`
9. 率先进球 `first_to_score`

Concrete option structure to assume and report unless the current UI disproves it:

- `team_to_advance`：主队晋级 / 客队晋级
- full-time `moneyline`：主胜 / 平 / 客胜，各自 `Yes/No`
- `exact_score`：`0:0` 到 `3:3` 全部比分 + `other score`，每个都有 `Yes/No`
- `total`：`0.5` 到 `8.5`，每条都有 `Over/Under`
- `btts`：`Yes/No`
- halftime `moneyline`：主胜 / 平 / 客胜，各自 `Yes/No`
- `spread`：`-1.5` 到 `-5.5`，每条扫描主队侧和客队侧
- `corners`：只有 `8.5 Over/Under`
- `first_to_score`：主队 / 客队 / 都不进球

Default live output must be a short ordered list only, not a dump of every market:

1. `玩法 + 盘口 + 选项 + 当前价 + 结论`
2. `为什么现在排这个位置`
3. `如果不买，上移到下一市场族`

If the first family has no clean edge, say so in one short line and move on. The answer must still return an ordered recommendation list instead of stopping at "先观望".

## 顶级持仓者动态发现 + 画像（2026-06-30 升级）

Dynamic top-holder discovery has replaced the fixed watchlist for daily World Cup matches. The Polymarket Gamma API enumerates `series_slug=soccer-fifwc` events per Asia/Shanghai day; for each market's `conditionId` we pull top-20 holders, profile every wallet via `/value` + `/positions`, classify into `smart_money / directional_whale / hft_bot / market_maker / safety_farmer / unknown`, and reweight directional USD. Read `references/whale_monitoring.md` for thresholds and the `holder_analysis` policy block.

每天滚动扫描入口：

```bash
# 默认扫"明天 Asia/SH"的所有主赛事 + 顶级持仓 + 画像
python3 skills/jc-football-ev/scripts/daily_world_cup_scan.py --with-profiles --push --write-matches-csv

# 单场深度分析（含画像）
python3 skills/jc-football-ev/scripts/analyze_match_whales.py --slug fifwc-eng-cdr-2026-07-01 --with-profiles

# 评分（接入聪明钱方向）
python3 skills/jc-football-ev/scripts/score_whale_signals.py --match "England Congo" \
  --analysis skills/jc-football-ev/data/polymarket_events/fifwc_eng_cdr_2026_07_01_analysis.json

# LLM 中文简报（与主链路解耦）
python3 skills/jc-football-ev/scripts/summarize_and_push.py --date 2026-07-02
```

服务器 systemd：`jc-whale-daily`（每 30 秒高频异动）、`jc-daily-scan.timer`（每 4 小时硬数据扫描+推送）、`jc-daily-analysis.timer`（每 12 小时全画像扫描+推送）、`jc-llm-summary.timer`（主扫描后 LLM 简报）。

## 币安实时 vs 体彩赛前：双轨工作流（2026-06-30）

**核心分工（不可混用）**：

```
币安 Prediction Markets = 赛中实时交易（可买可卖、追价/止盈/止损/对冲）
体彩竞彩足球           = 赛前固定票（90 分钟含伤停补时结算，不可赛中调整）
Polymarket             = 概率与巨鲸资金流参考源（不直接执行）
```

两个工作流面对的是**两种完全不同的执行物理**：

- **币安**第一原则是"交易赔率变化"，不是猜结果。先建立 4 个剧本（A 强队赢 / B 90 分钟平进加时 / C 弱队冷 / D 大球乱战），再让市场报价"进入/退出剧本"。`extra_time`、`penalty`、`team_to_advance`、`first_to_score` 是币安独有玩法。详见 `references/live_trading_workflow.md` —— 含赛前剧本化、赛中阶段化决策（0-10 / 10-25 / 25-45 / HT / 45-60 / 60-75 / 75+）、中场重新定价表、10 条赛中纪律、价格阶梯。
- **体彩**赛前必须把"所有可能情况"设计完整，因为出票之后无法调整。淘汰赛也只算 90 分钟，所以体彩**不能**直接买"晋级 / 加时 / 点球大战"——这些剧本要么映射回 SPF/RQSPF 的 90 分钟内可结算结果，要么留给币安。详见 `references/pre_match_sporttery_workflow.md` —— 含 T-24h / T-8h / T-2h / T-30min 阶段化时间表、玩法优先级、币安⇄体彩玩法对应表、出票闭环检查。

**赛中阶段化阈值**：`templates/live_trade_policy.yaml`。它**只补**赛中阶段独有字段（`opening_window_0_10` / `panic_confirm` / `phase_exposure` / `price_ladder` / `chase_cap` / `late_window_60_75` / `take_profit_ladder` / `stop_loss` / `reload_favorite` / `reverse_dabble` / `in_play_market_priority` / `max_same_script_exposure_pct` 等），不重复 `auto_trade_policy.yaml` 的 `auto_guard / abnormal_rules / signal_weights / grade_thresholds / holder_analysis`；任何冲突以 `auto_trade_policy.yaml` 为准（例如 `late_stage_price=0.95` 是全局不买线）。

**赛中实时引擎（事件驱动，2026-06-30 落地）**：比分优先 + 盘口确认 + 没恐慌就撤单。数据源与延迟见 `references/live_score_sources.md`（ESPN 主源 + FotMob 备源，进球→告警 5–40s）。

```bash
# 实时比分/进球事件（ESPN 主、FotMob 备，watch 模式比分变化即告警）
python3 skills/jc-football-ev/scripts/fetch_live_score.py --match "France Sweden" --watch

# 赛中深度统计（角球/射门/控球/点球；无 xG）
python3 skills/jc-football-ev/scripts/fetch_match_stats.py --match "Brazil Japan" --with-events

# 赛中"大脑"：进球武装→盘口恐慌确认→抄底强队/平 或 撤单（只产决策意图，不真实下单）
python3 skills/jc-football-ev/scripts/monitor_inplay.py --slug fifwc-fra-swe-2026-06-30 --watch

# 决策意图落盘后，真实执行仍走 binance_place_order（带 SAS + --allow-real-* 闸门）
# 卖出/止盈：--sell-token-id ... --sell-shares ...；撤单：--cancel-order-id ...
```

**回测门控（GO/NO-GO）**：上真钱前必须用 `backtest_inplay.py` 验证情绪反转 edge，结果落盘 `reports/backtest_inplay_*.md`。

```bash
python3 skills/jc-football-ev/scripts/backtest_inplay.py --report skills/jc-football-ev/reports/backtest_inplay_2026-06-30.md --json skills/jc-football-ev/reports/backtest_inplay_2026-06-30.json
```

> 2026-06-30 实测教训：荷兰 vs 摩洛哥（赛前荷兰仅 0.41，非强热门）摩洛哥进球后荷兰胜价**暴跌到 0.095**、最终平局，"抄底强队胜"那半几乎全损 → **该场 NO-GO**。说明 `reload_favorite` 抄底强队 moneyline 在非强热门 + 深度落后时危险；平局/留结算更稳。`monitor_inplay` 默认 `monitor_only`，必须 paper 验证有正 edge 后才允许 `auto_guarded` 小额。

**与战略路线图的关系**：CLV 审计 / Quarter Kelly / ClubElo / The Odds API devig / 20:30 timer / 温度校准 / 独立信号桶重组 仍以 `references/improvement_proposals_2026.md` 为单一来源，两份工作流文件不重复这些战略级提案。
