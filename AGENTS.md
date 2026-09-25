# Project routing

For Sporttery/体彩 shop recommendations, use the current local skill at
`skills/jc-football-ev/SKILL.md` and its local-shop reference. The default is
pre-match analysis only: direct/no-proxy Sporttery fetching, sourced probability
estimation, ticket validation, and local reports. Do not invoke legacy cloud,
notification, order, buy/sell, credential, or World Cup execution workflows for
these requests. Preserve legacy code and unrelated user changes.

The user supplies screenshots/text in chat; the assistant transcribes and
verifies the shop plan. Do not require the user to author JSON. Ask if match,
handicap, selection, date, or stake is ambiguous. Never invent missing evidence
or promise stable profit. Do not create scheduled tasks unless requested.

For 大乐透 / DLT requests, use `skills/dlt-local/SKILL.md` instead.
This independent local tool compares uniform random and historical-frequency
sampling. Historical weights are selection preferences, not improved winning
probabilities. Do not route DLT requests through football or trading modules.
