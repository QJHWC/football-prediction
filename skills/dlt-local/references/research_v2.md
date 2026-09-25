# DLT v2 paper evidence and research branch

## Stable integration contract

```python
from dlt_research import research_paper, shadow_status, list_papers

research_paper(paper_id, out_dir=None, *, evidence_dir=None,
               allow_network=False, seed=0) -> dict
shadow_status(*, evidence_dir=None) -> dict
list_papers() -> list[str]
```

- Both main functions return JSON-safe dictionaries with `status` and `reasons`.
- Canonical IDs: `gao2022`, `cushing2024`, `furedi1996`, `gordon1995`,
  `li2002`, `liu2025`, `haigh1997`, `genest2002`, `coronel2008`.
  `official_rules_2026` (alias `rules`) checks the parent's rule file read-only.
  Capitalization, underscores and hyphens are accepted in the paper IDs.
- Default research is offline and read-only. `out_dir` adds one exclusively
  created `research_<paper_id>.json`; it never overwrites an existing result.
  The parent owns CLI routing, source freezing, history and evaluation.
- `evidence_dir` supplies a relocated copy of the exact pinned evidence bundle.
  It must contain `evidence_manifest.json` and the same relative source files.
  A missing/tampered artifact produces `EVIDENCE_UNAVAILABLE`, not a reproduction.
- `allow_network=True` requires `out_dir`. Only fresh public GET receipts are
  collected. Result status is `EVIDENCE_REVIEW_REQUIRED`; new content cannot
  automatically amend the frozen registry or promote a model.
- Invalid numeric limits/flags raise `ValueError`; an existing result raises
  `FileExistsError`; an unknown paper returns `UNKNOWN_PAPER` with valid IDs.
- No import-time network, third-party model dependency, purchase API, monetary
  settlement or prediction promotion. `shadow_status` is a deliberately closed
  state, not a model loader: `PAPER_SPEC_INCOMPLETE`, `available=False`, empty
  `tickets`, `predictions=None`, `model_artifact=None`, explicit missing fields.

The code is standard-library only. Optional acquisition-time PDF text extraction
uses the already installed `pdftotext`; it is not needed for offline runtime.
No dependencies were installed.

## Evidence bundle and receipts

Bundle: `reports/local_dlt/v2_paper_evidence_20260911T093927Z`, relative to the
project root. `papers_v2.json` pins its manifest hash and each raw full-text PDF.
The manifest covers 94 source, receipt, text-derivative, capture and transcription
artifacts. Each paper's result repeats the relevant verified artifact hashes and
retrieval receipts. Hashes protect integrity, not authenticity, publication
priority or proof that a historical prediction was frozen before its draw.

The official records are:

```text
sources/official_rules/body.html
sources/official_rules/receipt.json
sources/official_calculator/body.html
sources/official_calculator/receipt.json
```

Receipt fields include `source_id`, `requested_url`, `final_url`, `method=GET`,
`started_at_utc`, `completed_at_utc`, `http_status`, `status`, `body_path`,
`sha256`, `byte_count`, selected non-sensitive response headers, and false
`credentials_used`, `cookies_used`, `proxy_used`. A body path is relative to its
source directory. Failed GETs retain error receipts and, when returned, error
bodies. HTTP 200 alone is never treated as successful full-text acquisition.

`web_captures/*.json` freezes primary-source text available through web tooling
when direct GET is blocked. Its hash is a **tool-response hash, not a PDF hash**;
`original_pdf_sha256` remains null. These records do not certify full original
PDF acquisition. Cached-tool availability and direct HTTP availability differed
for Liu, Haigh and Li; both observations are retained, not silently reconciled.

## Rules review

[Official rules](https://m.lottery.gov.cn/ksjz/m/yxgz_dlt/) Articles 6 and 25-26
confirm 35 choose 5 plus 12 choose 2, seven tiers, and 13 mutually exclusive
highest-tier hit conditions. The current union is `h>=3 or b==2 or
(h>=2 and b>=1)`. The
[official calculator notice](https://m.lottery.gov.cn/mltsz/jsq/index.html)
specifies issue 26014, **sales starting 2026-01-31 21:10 China time**. This is
not an inferred draw timestamp. `references/rules_v2.json` is only read and
compared; it is not modified by this branch. Historical unverified rule periods
remain hit-count-only. No amounts, tax, promotions or prize pools are computed.

## Actual reproduction levels

`levels` separates `full_text_acquired`, `construction_verified`,
`algorithm_ported`, `formula_verified`, `experiment_reproduced`, and
`optimality_proved`. Each has its own status and scope. Source registration,
full-text access and successful execution are not interchangeable evidence.

| Paper | Material frozen | Actual local work | Not reproduced |
|---|---|---|---|
| Cushing 2024 | Publisher full 21-page PDF and Table 4, p.20 image | Published 27 tickets; exact coverage of all 45,057,474 UK 6/59 draws for at least two matches | CP/Prolog lower-bound campaign; minimality proof |
| Furedi 1996 | Author-hosted six-page published scan | Independent finite-plane construction of 100 tickets, exact 43,949,268-draw coverage; cited bound 498/5, ceiling 100 | New proof of the source theorem |
| Gordon 1995 | arXiv `math/9502238v1`, ten-page preprint | Section 2 greedy with lex/colex/LCG ordering on C(7,3,2), exhaustive check | Full parameter tables and multi-run campaign |
| Li 2002 | Publisher metadata and primary manuscript Section 3 excerpts | Greedy plus bounded backtrack; tiny L(7,3,3,2)=4, all 35 draws checked; 1-3 tickets excluded | Full PDF byte acquisition, full tables, annealing experiments |
| Liu 2025 | Author-PDF method/experiment/appendix excerpts | Algorithm 1 small-space port with every sampled candidate index and score frozen; partial published QP sample audit | Original randomized-greedy experiment, all 50 QP rows, solver runs, claimed improvements |
| Haigh 1997 | Publisher-PDF Section 2.1 and Table 1 excerpts | 49 published frequencies sum to 576; adjusted statistic 11345/258 rounds to the reported 43.97 | Raw 96-draw sequence, tests B-D, gambler-choice models |
| Genest 2002 | Author-hosted full 15-page published PDF | Exact ten-draw N=5,k=3 pair covariance and spectral trace identities | Canadian history experiment |
| Coronel-Brizio 2008 | arXiv `0806.4595v1`, ten-page PDF | Exact rank PMF/mean/covariance checks; published 6/51 and 5/90 inverse matrices multiply to identity | Mexican/Italian history experiments |
| Gao 2022 | Publisher abstract and failed-access receipts | Specification audit and closed shadow state only | Network model, training, predictions, advantage experiment |

### Exact construction certificates

Cushing Table 4 induces five complete pair-graph components of sizes
8, 9, 14, 14, 14. A losing six-number draw would be an independent six-set;
five cliques permit at most five independent vertices. The independent-set
generating polynomial has degree five, so the six-set losing count is exactly
zero. This avoids enumerating 45 million draws without replacing exactness by
simulation. Removing a block can yield a concrete losing draw and is tested.
[Source: Table 4 and Section 3.1](https://link.springer.com/article/10.1007/s10601-024-09368-5).

The Furedi construction uses groups 21+21+23+25 and respectively 21+21+28+30
blocks: two PG(2,4) planes, a 23-point extension, and AG(2,5). It has four
complete pair components. Theorem 1's finite partition minimum is independently
evaluated using integer dynamic programming: 498/5, with ceiling 100 matching
the construction. This is a **cited-theorem-assisted bound certificate**, not
an independent reproof of Erdos's theorem or the paper's Theorem 1.
[Source: Sections 1-3](https://users.renyi.hu/~furedi/PUBS3/furedi_152_szekely_zubor_lottery.pdf).

### Liu: algorithm versus original experiment

The implemented score is uncovered t-subset gain minus the base-W encoding of
the descending overlap vector, not a newly invented linear overlap heuristic.
The small default run uses n=9, k=3, t=2, m=5, s=20, W=11, seed=0; these are
explicit local toy parameters, not alleged original experimental settings.

Port choices: Python RNG; uniform candidate sampling without replacement within
an iteration; ties in frozen sample order. The printed B is retained, and a
duplicate choice reports a stall. The W=0 branch follows the experiment prose
and disables penalties; literal evaluation of the polynomial would leave a
0^0 term. These ambiguities are recorded rather than hidden.

The 52-page author manuscript is a **working paper**, not confirmed journal
publication. Its QP/MIP Table EC.1 says 50 tickets but the captured text has 48
rows; IDs 17 and 34 are missing. The partial numeric transcription is checked
without supplying missing numbers. It is not the randomized-greedy sample.
The heuristic figure does not supply a complete raw ticket/seed/candidate stream.
No UK reported improvement is asserted as a local result.
[Source: author upload](https://www.researchgate.net/publication/395917499_From_Coverage_to_Pairwise-Overlap_Lottery_Number_Selection_under_Budget_Constraints).

### Gao: operational specification remains incomplete

[Publisher record](https://wxdy.cbpt.cnki.net/portal/journal/portal/client/paper/c39900e2fa65f8f68169ca81e00431a8)
identifies Gao Kaicheng, 2022, 38(3):189-192. Only the seven-input/position-output
description and unspecified latest 100 draws are verified. Public reference-site
GETs now redirect to 404 pages; the public publisher PDF GET returns 404. An
alternative relation endpoint uses POST and was not called under GET-only scope.
No purchase, credentials, personal browser session or subscription was used.

Missing individually:

1. Exact draw IDs and dates of the training window.
2. Original CSV, cutoff, cleaning and data hash.
3. Lag length, stride, forecast horizon and target alignment.
4. Position ordering, encoding and preprocessing fitting scope.
5. Layer types/counts, units, activations and network connectivity.
6. Output-head dimensions, normalization and parameter sharing.
7. Loss functions and head weights.
8. Optimizer, learning rate and schedule.
9. Epochs, batch size, stopping and regularization.
10. Initialization and training/sampling seeds.
11. Temporal train/validation/test boundaries, shuffle and leakage controls.
12. Baseline definition and correct sorted-position comparison.
13. Legal joint 5+2 decoding, duplicate handling and ticket count.
14. Unseen per-draw predictions, metrics and denominators.
15. Keras/backend/Python versions and deterministic CPU settings.

These gaps prohibit a claimed architecture reproduction. No guessed network was
built. Sorted-position probabilities are not multiplied into a ticket-winning
probability. Complete method acquisition would require a new reviewed protocol;
any large dependency must be discussed first.

## Version and license notes

- Cushing: article CC BY 4.0; numeric construction attributed. Prolog repository
  was not copied or executed.
- All other implementations are independently written from methods; no
  affirmative source-code reuse license was verified, so no third-party code,
  repository, old model or solver was imported.
- Gordon: preprint pagination differs from journal pagination; pin v1 bytes.
- Coronel: arXiv submission is 2008, but this PDF internally prints June 2013.
  Both observations are retained; it is not called an identified publisher PDF.
- Haigh: print year 1997 differs from the publisher's online metadata date 2008.
- Liu: September 2025 author upload is not hash-equated with June 2025 SSRN.

## Offline validation and freeze ownership

Run `python3 -B -m unittest discover -s skills/dlt-local/tests -p
test_dlt_research.py -v` from the project root. Tests block network and use small
exhaustive oracles, temporary output directories, tamper checks and registered
real-source identities. No history evaluation is run by this branch.

For evidence relocation, copy the pinned manifest and source tree without
executing its contents. A newly acquired body is always unreviewed. Changing
the registry or method after a parent history run starts requires a new source
freeze; do not amend an active or completed full-run source bundle.
