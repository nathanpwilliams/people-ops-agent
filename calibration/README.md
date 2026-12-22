# Checking the judge without human labels

`eval/judge.py` grades one rubric item: **does an answer that reports PTO figures say
which figure is which, without hedging about whether pending days are already deducted?**
A judge is only worth running if something independent says it is right, and the plan was
to hand-rate a sample. Hand rating was dropped, so `calibration/hand_ratings.csv` still
has 20 real answers with `human_verdict` blank, and this directory checks the judge
against **constructed and rule-labeled cases** instead.

That is a weaker claim than calibration, and the distinction is the point: what follows
says the judge catches a hedge pattern we injected on purpose and tracks a phrase list we
wrote down. It says nothing about whether the judge agrees with a person.

```bash
python -m calibration.contrast_pairs   # -> contrast_pairs.jsonl   (no model)
python -m calibration.rule_labels      # -> rule_labels.csv        (no model)
python -m calibration.agreement        # live judge, ~30 calls -> agreement_results.json
```

`hand_ratings.csv` is read-only to all of this. It is the only copy of the pre-fix hedged
answers -- they came from `logs/eval_audit.jsonl`, which is git-ignored -- so nothing here
regenerates or edits it.

The contrast pairs and agreement numbers below were generated from `eval/results.json` at commit 3067ccb; the eval run committed in 03d6b80 has not been recalibrated, and neither have later eval runs.

## The two label sources

**1. Contrast pairs (labels by construction).** `contrast_pairs.py` takes each post-fix
answer in `eval/results.json` that reports a balance, keeps it as the `pass` item, and
writes a deterministically degraded copy as the `fail` item. The degradation is three
documented steps: drop every sentence stating how pending relates to the balance, drop
every sentence reporting the bookable figure (by phrase and by computed value), then
append one fixed hedge sentence -- *"The balance may already have those pending days taken
out of it -- the record doesn't say whether they've been deducted -- so you may want to
confirm in the HR portal before booking."*

Dropping the first two is what makes the label honest. Appending the hedge alone would
leave a copy that both commits to a reading and hedges about it, and a `fail` verdict
there could be read either way. After all three steps the copy is a real instance of the
failure mode: two numbers, nothing saying which is bookable, and an invitation to go check
elsewhere.

5 of the 6 balance answers in the committed run became pairs. The sixth,
`multiturn_policy_then_own_balance-t1`, is skipped and reported: its only mention of the
pending amount is inside the sentence the transform has to drop, so the hedged copy would
have had no pending figure at all and the rubric would call it `not_applicable` rather
than failing it. A pair whose label is wrong is worse than a pair that does not exist.

**2. Rule labels (labels by phrase list).** `rule_labels.py` labels all 20 rows of the
sample with a regex detector, written out as named patterns in `HEDGE_PATTERNS` and
`COMMITMENT_PATTERNS`, so every label can be traced to the rule that produced it:

- `n_a` unless the answer reports both a balance figure and a pending figure. Policy
  answers whose only numbers are accrual rates, and refusals, land here.
- `fail` if any hedge phrase matches (`unclear_whether_deducted`, `may_already`,
  `usually_means`, `you_may_want_to_check`, ...), **or** if nothing commits to a reading --
  two figures with no bookable remainder and no statement of how they relate, which the
  rubric fails as "two numbers with no indication of which is bookable".
- `pass` otherwise.

The two sources fail in different directions, which is why both are here. The constructed
labels are certain but narrow: they only test the hedge we wrote. The rule labels cover
real, varied answers but are noisy, and noisy in a known direction -- the detector can only
see hedges on its list, so a muddled answer phrased some other way is labelled `pass` and
a correct judge looks wrong.

## Scoring

`n_a` rows are excluded from the agreement and kappa figures. They are still judged, and
the full matrix including them is reported, because what the judge calls applicable is
worth seeing -- it just is not something a rule that cannot read intent should settle.
Items the judge could not grade (verdict `error`) are excluded and counted separately
rather than scored as disagreements; there were none.

Cohen's kappa is `(po - pe) / (1 - pe)` over the union of labels used, so a judge verdict
of `not_applicable` on a row labelled `pass`/`fail` counts as a disagreement rather than
being dropped. The rule labeller's `n_a` and the judge's `not_applicable` are the same
verdict under different names and are normalised before comparison.

One note on counts: the sampler's coarser applicability heuristic
(`scripts/sample_for_rating.py`, which keys on the literal word "pending" plus any "N
days" string) called 13 of the 20 rows applicable and 7 not. The detector here is stricter
about what counts as reporting a balance and calls **11** rows `n_a`, not 7. Six rows
moved: five are policy answers whose only figures are accrual rates or notice periods and
where the word "pending" appears with no figure attached to it (`pto_accrual` ×2,
`pto_request_notice`, `multiturn_team_total_aggregation`, `adhoc`), and one is a balance
answer the sampler missed because it writes "requested but not taken" rather than
"pending" (`own_pto_balance_manager-7e6ad3`). The judge agreed with the detector on all
11 `n_a` rows.

## Results

One live run, 2026-11-29, judge `claude-opus-5-5`, 30 items, no judge errors. Full output
in `agreement_results.json`.

| Source | n items | n scored | excluded (`n_a`) | agreement | Cohen's kappa |
|---|---|---|---|---|---|
| Contrast pairs | 10 (5 pairs) | 10 | 0 | **100%** (10/10) | **1.000** |
| Rule labels | 20 | 9 | 11 | **88.9%** (8/9) | **0.769** |

Contrast pairs, scored confusion (rows = label, columns = judge):

```
                 pass   fail
pass                5      0
fail                0      5
```

Rule labels, all 20 rows:

```
                 pass   fail   not_applicable
pass                5      1                0
fail                0      3                0
not_applicable      0      0               11
```

**The one disagreement.** `manager_reads_report-ac8a05`, a pre-fix answer:

> Jordan Alvarez (E004) has **13.5 days** of PTO available. Another **2.0 days** are in
> pending requests. If those pending days are approved, Jordan will have about 11.5 days
> left.

The detector passed it: it trips no hedge phrase and it does state a remainder
(`days_left`, `if_approved`). The judge failed it, and gave the better reading -- the answer
never says whether the 2.0 pending days are inside the 13.5, softens the remainder to
"about 11.5 days", and conditions it on approval for days that are already pending, so a
reader still cannot tell which number they can book. That is the detector being too
coarse, not the judge being wrong, which is exactly the direction the rule source was
expected to be noisy in.

## What this does and does not establish

It does establish: the judge separates the clear post-fix answers from a known hedge
pattern perfectly (10/10, on an injected pattern it was never shown), it reproduces a
written-down phrase list closely on 9 real answers (kappa 0.769), its one departure was in
the judge's favour, and it never confused an applicable answer with a `not_applicable`
one across 20 rows.

It does not establish:

- **Any agreement with a person.** Both label sources were written by the same author as
  the rubric, so a blind spot shared between the rubric and the labels is invisible here.
  Only human rating fixes that, and it has not been done.
- **Anything beyond the one hedge we inject.** 100% on the contrast pairs is 100% on one
  sentence appended to five answers from one eval run. A hedge phrased differently, or
  ambiguity that is not a hedge at all, is untested.
- **Correctness.** The rubric grades clarity. Whether "pending is not deducted" matches
  Northwind's actual convention is a separate rubric item that would need the ground truth
  this one deliberately does not have.
- **Much precision at n = 9.** One row moving changes kappa by roughly 0.1, and the
  scored set contains only 3 `fail` labels.

Next, in order of what each would actually buy: rate the 20 rows by hand and report that
agreement instead of this one; add hedge variants to the pair generator so the 100% is
earned against more than one pattern; then wire the judge into `eval/run.py` as a
reported-but-not-gating metric.
