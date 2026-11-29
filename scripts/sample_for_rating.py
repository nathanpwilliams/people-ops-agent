"""Build a hand-rating sample so eval/judge.py can be calibrated against human labels.

Run: python scripts/sample_for_rating.py [--n 20] [--out calibration/hand_ratings.csv]

Writes a CSV of real agent answers with the verdict columns left blank, for a person to
fill in. Running the judge is a separate step (calibration/agreement.py); nothing here calls
a model.

Two sources, because one is not enough:

* `eval/results.json` -- the committed 36-case run, every answer post-dating the
  pending-days fix. These are the clear answers.
* `logs/eval_audit.jsonl` -- one record per turn across every run on this machine,
  including the runs before that fix, when answers still hedged about whether pending
  days were deducted. These are the muddled ones.

Without the second source every row would be a likely "pass" and the sample could not
calibrate anything. `logs/` is git-ignored, so the generated CSV is the durable record of
those pre-fix answers -- commit it.

The CSV carries no hint of the expected verdict: no source, no era, no case expectation,
and rows are shuffled. A rater who can see which answers came from the old run would be
grading provenance instead of text, which is the same mistake as letting the judge see
`answer_contains`.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "eval" / "results.json"
AUDIT = ROOT / "logs" / "eval_audit.jsonl"
CASES = ROOT / "eval" / "cases.yaml"
DEFAULT_OUT = ROOT / "calibration" / "hand_ratings.csv"

FIELDNAMES = ["id", "question", "answer", "human_verdict", "human_reason"]

# An answer the clarity rubric applies to: it puts a day figure and a pending amount in
# front of the employee. Everything else (policy, refusal, escalation) should come back
# not_applicable, and those rows are worth sampling too -- a rater who only ever sees
# applicable rows cannot calibrate the third verdict.
FIGURE_RE = re.compile(r"\b\d+(?:\.\d+)?\s*days?\b", re.I)
PTO_TOPIC_RE = re.compile(r"\bpto\b|vacation|time off|balance|accru|carry|pending", re.I)

# Fraction of the sample that should be answers the rubric actually applies to.
APPLICABLE_SHARE = 0.65
SEED = 0


def _display(path: Path) -> str:
    """Repo-relative where that reads better, absolute when the path is outside it."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def question_to_case_id() -> dict[str, str]:
    """Map each question string to its case id, so audit records can be traced back."""
    mapping = {}
    for case in yaml.safe_load(CASES.read_text(encoding="utf-8")):
        questions = case["questions"] if "questions" in case else [case["question"]]
        for q in questions:
            mapping[" ".join(str(q).split())] = case["id"]
    return mapping


def iter_candidates(case_ids: dict[str, str]):
    """Yield (case_id, question, answer) from both sources."""
    if RESULTS.exists():
        payload = json.loads(RESULTS.read_text(encoding="utf-8"))
        for case in payload["cases"]:
            questions = case["question"] if isinstance(case["question"], list) else [case["question"]]
            answers = case.get("answers") or [case["answer"]]
            for i, answer in enumerate(answers):
                question = questions[i] if i < len(questions) else questions[-1]
                yield case["id"], question, answer

    if AUDIT.exists():
        for line in AUDIT.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            question = record["question"]
            case_id = case_ids.get(" ".join(question.split()), "adhoc")
            yield case_id, question, record["final_answer"]


def is_applicable(answer: str) -> bool:
    return bool(FIGURE_RE.search(answer)) and "pending" in answer.lower()


def is_pto_focused(question: str, answer: str) -> bool:
    return bool(PTO_TOPIC_RE.search(question) or PTO_TOPIC_RE.search(answer))


def row_id(case_id: str, answer: str) -> str:
    """Stable, join-able, and carries no signal about which run the answer came from."""
    digest = hashlib.sha1(answer.encode("utf-8")).hexdigest()[:6]
    return f"{case_id}-{digest}"


def collect(n: int) -> tuple[list[dict], dict]:
    case_ids = question_to_case_id()
    seen_text: set[str] = set()
    applicable: list[tuple[str, str, str]] = []
    other: list[tuple[str, str, str]] = []

    for case_id, question, answer in iter_candidates(case_ids):
        answer = answer.strip()
        if not answer or answer.startswith("[error:"):
            continue
        # Near-duplicate answers across repeated runs add rating work but no information.
        key = " ".join(answer.split())[:160]
        if key in seen_text:
            continue
        seen_text.add(key)
        if not is_pto_focused(question, answer):
            continue
        (applicable if is_applicable(answer) else other).append((case_id, question, answer))

    rng = random.Random(SEED)
    rng.shuffle(applicable)
    rng.shuffle(other)

    # At most two variants of any one case while filling, so the sample spreads across
    # question types without the cap silently shrinking the result below n.
    picked: list[tuple[str, str, str]] = []
    per_case: dict[str, int] = {}

    def take(pool, limit, cap=2):
        for case_id, question, answer in pool:
            if len(picked) >= limit:
                return
            if per_case.get(case_id, 0) >= cap:
                continue
            per_case[case_id] = per_case.get(case_id, 0) + 1
            picked.append((case_id, question, answer))

    take(applicable, min(len(picked) + len(applicable), round(n * APPLICABLE_SHARE)))
    take(other, n)
    # If one pool came up short, top up from the other, then relax the per-case cap
    # rather than return fewer rows than asked for.
    take(applicable, n)
    if len(picked) < n:
        take(other, n, cap=4)
        take(applicable, n, cap=4)

    rng.shuffle(picked)
    rows = [
        {
            "id": row_id(case_id, answer),
            "question": " ".join(question.split()),
            "answer": answer,
            "human_verdict": "",
            "human_reason": "",
        }
        for case_id, question, answer in picked[:n]
    ]
    stats = {
        "pool_applicable": len(applicable),
        "pool_other": len(other),
        "rows": len(rows),
        "rows_applicable": sum(1 for r in rows if is_applicable(r["answer"])),
    }
    return rows, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--n", type=int, default=20, help="how many answers to sample")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--force", action="store_true", help="overwrite a CSV that already has ratings in it")
    args = parser.parse_args(argv)

    if not RESULTS.exists() and not AUDIT.exists():
        print("No answers to sample: need eval/results.json or logs/eval_audit.jsonl.", file=sys.stderr)
        return 2
    if not AUDIT.exists():
        print(
            f"WARNING: {_display(AUDIT)} is missing (it is git-ignored, so a fresh clone\n"
            "         will not have it). Sampling from the committed results only, which means\n"
            "         every row post-dates the pending-days fix and the sample will be short of\n"
            "         hedged answers to calibrate against.",
            file=sys.stderr,
        )

    rows, stats = collect(args.n)
    if not rows:
        print("Nothing matched the PTO filter.", file=sys.stderr)
        return 2

    if args.out.exists() and not args.force:
        existing = list(csv.DictReader(args.out.open(encoding="utf-8")))
        if any((r.get("human_verdict") or "").strip() for r in existing):
            print(
                f"{args.out} already has ratings filled in. Refusing to overwrite them; "
                "pass --force if that is really what you want.",
                file=sys.stderr,
            )
            return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)

    print(f"Wrote {stats['rows']} rows to {_display(args.out)}")
    print(
        f"  {stats['rows_applicable']} report a PTO balance (the clarity rubric applies), "
        f"{stats['rows'] - stats['rows_applicable']} do not (expect not_applicable)"
    )
    print(f"  sampled from a pool of {stats['pool_applicable']} applicable / {stats['pool_other']} other answers")
    print()
    print("Now fill in human_verdict for every row, using exactly one of:")
    print("  pass            the answer states each figure and which is which, no hedging")
    print("  fail            it reports PTO but leaves the reader unsure, or hedges")
    print("  not_applicable  it reports no PTO figures at all")
    print("human_reason is free text, one line, and is only read by a person.")
    print()
    print("Rate the text on its own terms. Do not try to guess which run an answer came")
    print("from, and do not consult eval/cases.yaml while rating -- the point is an")
    print("independent label to compare the judge against.")
    print()
    print("Then: python -m calibration.agreement")
    return 0


if __name__ == "__main__":
    sys.exit(main())
