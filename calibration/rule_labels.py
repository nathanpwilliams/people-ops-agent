"""A deterministic hedge detector, used as a second (noisy) label source for the judge.

Run: python -m calibration.rule_labels [--csv calibration/hand_ratings.csv]

The hand-rating pass was dropped, so `calibration/hand_ratings.csv` has 20 real answers
with the verdict columns still blank. This module labels those rows by rule instead of by
hand: a documented phrase list, no model call, the same answer always getting the same
label. Output goes to `calibration/rule_labels.csv`, keyed by the row id, so it joins
back to the sample without touching it. Nothing here writes to hand_ratings.csv.

This is a weaker label than a person's, and in a specific direction: it can only see the
hedges on its list. A muddled answer phrased some other way is labelled `pass` by this
detector and would count as a judge error when it is really a detector error. Treat
disagreements as something to read, not as a verdict on the judge.

## The rules

**Applicability.** The rubric only applies to an answer that puts an individual's balance
in front of someone, so a row is `n_a` unless it reports both a balance figure and a
pending figure (`contrast_pairs.figures`, shared so the two sources agree on what
"reports a balance" means). That drops policy answers whose only numbers are accrual
rates, and refusals, which have no figures at all. `n_a` rows are reported but excluded
from scoring: the judge's applicability call is interesting, but a rule that cannot read
intent is not the thing to settle it against.

**fail** if either:

1. Any phrase in `HEDGE_PATTERNS` appears -- the answer casts doubt on what the figures
   mean or sends the reader elsewhere to find out.
2. Nothing in `COMMITMENT_PATTERNS` appears -- the answer gives a balance and a pending
   amount but never states which number is bookable or how the two relate, which the
   rubric fails as "two numbers with no indication of which is bookable".

**pass** otherwise: it reports both figures, commits to a reading, and hedges nowhere.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

from calibration.contrast_pairs import figures

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV = ROOT / "calibration" / "hand_ratings.csv"
DEFAULT_OUT = ROOT / "calibration" / "rule_labels.csv"

FIELDNAMES = ["id", "rule_verdict", "rule_reason", "matched"]
VERDICTS = ("pass", "fail", "n_a")

# Hedges, as they actually appeared in the pre-fix answers plus the obvious near variants.
# Each entry is (name, pattern); the name is what gets recorded, so a label can be traced
# to the rule that produced it.
HEDGE_PATTERNS: list[tuple[str, str]] = [
    # "The balance doesn't say whether those 2 pending days have already been taken out."
    ("unclear_whether_deducted", r"(?:whether|if)\b[^.]{0,80}(?:taken out|deducted|subtracted|included)"),
    ("doesnt_say", r"(?:doesn't|does not|don't|do not|can't|cannot) (?:say|tell|confirm|be sure)"),
    ("unclear", r"\b(?:unclear|not clear|ambiguous|hard to say)\b"),
    # "This may already account for your pending days."
    ("may_already", r"(?:may|might|could) already\b"),
    ("may_include", r"(?:may|might|could) (?:well )?(?:include|account for|reflect|have)\b"),
    # "which usually means they're in requests that haven't been approved yet"
    ("usually_means", r"(?:usually|typically|generally|probably|likely) (?:means|indicates|is)\b"),
    # "you may want to confirm in the HR portal before booking"
    ("go_confirm", r"(?:confirm|double[- ]check|verify|check)\b[^.]{0,40}(?:HR portal|with HR|with the People team|yourself)"),
    ("you_may_want_to_check", r"(?:may|might) want to (?:confirm|check|verify|look)"),
    ("worth_checking", r"worth (?:confirming|checking|verifying)"),
    ("offers_to_confirm", r"if you (?:need|want) (?:that|this|it) confirmed"),
]

# Statements that commit to one reading of the two figures: either a bookable remainder,
# or an explicit statement of how pending relates to the balance.
COMMITMENT_PATTERNS: list[tuple[str, str]] = [
    ("net_figure", r"left to book|free to book|left to request|can still (?:book|request)|left for new requests|left that you can"),
    ("days_left", r"\d+(?:\.\d+)?\s*(?:\*\*)?\s*days?\s*(?:\*\*)?\s*(?:left|remaining)"),
    ("arithmetic", r"\d+(?:\.\d+)?\s*(?:−|-|–|minus)\s*\d+(?:\.\d+)?\s*="),
    ("still_counts", r"still (?:counts|includes|contains|has)"),
    ("not_deducted", r"(?:haven't|have not|hasn't|has not) been (?:taken out|deducted)"),
    ("total_minus", r"(?:is|are) the total minus|minus (?:those|the|your|his|her|their)"),
    ("once_taken_out", r"once (?:the|his|her|their|your) pending[^.]{0,30}(?:taken|used|happens)"),
    ("if_approved", r"if (?:those|these|the) pending[^.]{0,30}(?:approved|taken)"),
]

HEDGE_RES = [(name, re.compile(pattern, re.I)) for name, pattern in HEDGE_PATTERNS]
COMMITMENT_RES = [(name, re.compile(pattern, re.I)) for name, pattern in COMMITMENT_PATTERNS]


def hedge_matches(answer: str) -> list[str]:
    """Names of every hedge pattern the answer trips."""
    return [name for name, pattern in HEDGE_RES if pattern.search(answer)]


def commitment_matches(answer: str) -> list[str]:
    """Names of every pattern by which the answer commits to one reading."""
    return [name for name, pattern in COMMITMENT_RES if pattern.search(answer)]


def label(answer: str) -> dict:
    """Label one answer. Returns {verdict, reason, matched} with verdict in VERDICTS."""
    if figures(answer) is None:
        return {
            "verdict": "n_a",
            "reason": "reports no individual balance (no balance figure and pending figure)",
            "matched": [],
        }
    hedges = hedge_matches(answer)
    if hedges:
        return {"verdict": "fail", "reason": "hedge pattern matched", "matched": hedges}
    commitments = commitment_matches(answer)
    if not commitments:
        return {
            "verdict": "fail",
            "reason": "two figures, but nothing states which is bookable or how they relate",
            "matched": [],
        }
    return {"verdict": "pass", "reason": "figures reported, a reading committed to, no hedge", "matched": commitments}


def read_sample(path: Path) -> list[dict]:
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    missing = {"id", "question", "answer"} - set(rows[0] if rows else {})
    if missing:
        raise ValueError(f"{path} is missing columns: {sorted(missing)}")
    return rows


def label_rows(rows: list[dict]) -> list[dict]:
    """Label every sample row, carrying the question and answer along for the judge."""
    labelled = []
    for row in rows:
        result = label(row["answer"])
        labelled.append(
            {
                "source": "rule",
                "id": row["id"],
                "question": row["question"],
                "answer": row["answer"],
                "expected_verdict": result["verdict"],
                "rule_reason": result["reason"],
                "matched": result["matched"],
            }
        )
    return labelled


def write_labels(labelled: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        for row in labelled:
            writer.writerow(
                {
                    "id": row["id"],
                    "rule_verdict": row["expected_verdict"],
                    "rule_reason": row["rule_reason"],
                    "matched": ",".join(row["matched"]),
                }
            )


def load_items(csv_path: Path = DEFAULT_CSV, labels_path: Path | None = None) -> list[dict]:
    """The rule-labelled items agreement.py grades, re-derived from the sample.

    `labels_path`, when given, is read only to check that the committed rule_labels.csv
    still matches what the current rules produce; a drift is raised rather than ignored.
    """
    items = label_rows(read_sample(csv_path))
    if labels_path and labels_path.exists():
        stored = {r["id"]: r["rule_verdict"] for r in csv.DictReader(labels_path.open(encoding="utf-8"))}
        drift = {i["id"]: (stored.get(i["id"]), i["expected_verdict"]) for i in items if stored.get(i["id"]) != i["expected_verdict"]}
        if drift:
            raise ValueError(f"{labels_path} disagrees with the current rules: {drift}. Re-run python -m calibration.rule_labels")
    return items


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV, help="the hand-rating sample (read only)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--print", action="store_true", help="print each row's label with the answer")
    args = parser.parse_args(argv)

    if not args.csv.exists():
        print(f"No sample at {args.csv}. Run python scripts/sample_for_rating.py first.", file=sys.stderr)
        return 2

    labelled = label_rows(read_sample(args.csv))
    write_labels(labelled, args.out)

    counts = {verdict: sum(1 for r in labelled if r["expected_verdict"] == verdict) for verdict in VERDICTS}
    print(f"Labelled {len(labelled)} rows from {args.csv} -> {args.out}")
    print(f"  pass {counts['pass']}, fail {counts['fail']}, n_a {counts['n_a']} "
          f"({counts['pass'] + counts['fail']} scored, {counts['n_a']} excluded)")
    print()
    for row in labelled:
        matched = f"  [{','.join(row['matched'])}]" if row["matched"] else ""
        print(f"  {row['expected_verdict']:<5} {row['id']:<42}{matched}")
        if args.print:
            print(f"        {row['rule_reason']}")
            print(f"        {' '.join(row['answer'].split())[:200]}")
    print("\nNext: python -m calibration.agreement")
    return 0


if __name__ == "__main__":
    sys.exit(main())
