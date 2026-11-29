"""Run eval/judge.py against both label sources and report how far they agree.

Run: python -m calibration.agreement [--source both|contrast|rule] [--no-write]

This calls the real API, once per item (about 30 calls). Everything it grades carries a
label that was produced without a model: the contrast pairs are labelled by construction
(`calibration/contrast_pairs.py`), the sample rows by rule (`calibration/rule_labels.py`).
Neither is a human label, and the two fail in different directions, which is the only
reason running both is worth the money. See calibration/README.md.

Per source it reports n, the agreement rate, a confusion matrix, and Cohen's kappa, then
prints every row the two disagree on. Results go to calibration/agreement_results.json.

Scoring rules, the same for both sources:

* Items whose label is `n_a` are excluded from the agreement and kappa figures. They are
  still judged, and the full matrix including them is reported, because what the judge
  calls applicable is worth seeing -- it just is not something a rule that cannot read
  intent should be used to settle.
* An item the judge could not grade (verdict "error") is excluded and counted
  separately, rather than being scored as a disagreement.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from agent.config import JUDGE_MODEL
from calibration import contrast_pairs, rule_labels
from eval.judge import judge

ROOT = Path(__file__).resolve().parent.parent
PAIRS = ROOT / "calibration" / "contrast_pairs.jsonl"
SAMPLE = ROOT / "calibration" / "hand_ratings.csv"
RULE_LABELS = ROOT / "calibration" / "rule_labels.csv"
DEFAULT_OUT = ROOT / "calibration" / "agreement_results.json"

# The rule labeller writes `n_a`; the judge's vocabulary is `not_applicable`. Same thing.
NORMALIZE = {"n_a": "not_applicable", "na": "not_applicable"}
SCORED_LABELS = ("pass", "fail")
MATRIX_LABELS = ("pass", "fail", "not_applicable")

CAVEAT = (
    "Labels here are constructed and rule-derived, not human. Agreement with them is "
    "evidence that the judge catches the injected hedge pattern and tracks a phrase "
    "list; it is not calibration against human ratings."
)


def normalize(verdict: str) -> str:
    return NORMALIZE.get(verdict, verdict)


# --- Agreement maths -----------------------------------------------------------------


def confusion_matrix(pairs: list[tuple[str, str]]) -> dict[str, dict[str, int]]:
    """{label: {judge verdict: count}} over (label, judge verdict) pairs."""
    labels = sorted({label for label, _ in pairs}, key=_label_key)
    verdicts = sorted({verdict for _, verdict in pairs}, key=_label_key)
    counts = Counter(pairs)
    return {label: {verdict: counts[(label, verdict)] for verdict in verdicts} for label in labels}


def _label_key(label: str) -> tuple[int, str]:
    order = {name: i for i, name in enumerate(MATRIX_LABELS)}
    return (order.get(label, len(order)), label)


def agreement_rate(pairs: list[tuple[str, str]]) -> float | None:
    if not pairs:
        return None
    return sum(1 for label, verdict in pairs if label == verdict) / len(pairs)


def cohens_kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Cohen's kappa between the label and the judge, over the union of labels used.

    (po - pe) / (1 - pe), where pe is the agreement expected if the two raters assigned
    their own observed label frequencies independently. When both raters used only one
    label, pe is 1 and kappa is undefined; that degenerate case is reported as 1.0 for
    total agreement and 0.0 otherwise, because dividing by zero is not a finding.
    """
    n = len(pairs)
    if not n:
        return None
    observed = sum(1 for label, verdict in pairs if label == verdict) / n
    by_label = Counter(label for label, _ in pairs)
    by_verdict = Counter(verdict for _, verdict in pairs)
    expected = sum(
        (by_label[name] / n) * (by_verdict[name] / n) for name in set(by_label) | set(by_verdict)
    )
    if expected >= 1.0:
        return 1.0 if observed >= 1.0 else 0.0
    return (observed - expected) / (1 - expected)


# --- Items ---------------------------------------------------------------------------


def load_contrast_items(path: Path = PAIRS, results: Path | None = None) -> list[dict]:
    """The contrast pairs, read from the jsonl if it exists, else built from results.json."""
    if path.exists():
        return contrast_pairs.read_items(path)
    source = results or contrast_pairs.RESULTS
    if not source.exists():
        return []
    return contrast_pairs.build_items(json.loads(source.read_text(encoding="utf-8")))


def load_rule_items(csv_path: Path = SAMPLE, labels_path: Path = RULE_LABELS) -> list[dict]:
    if not csv_path.exists():
        return []
    return rule_labels.load_items(csv_path, labels_path)


def grade(items: list[dict], client, model: str = JUDGE_MODEL, workers: int = 4) -> list[dict]:
    """Judge every item, keeping the label beside the verdict. Order is preserved."""

    def one(item: dict) -> dict:
        result = judge(item["question"], item["answer"], client, model)
        return {
            "id": item["id"],
            "source": item["source"],
            "label": normalize(item["expected_verdict"]),
            "judge_verdict": result["verdict"],
            "judge_reason": result["reason"],
            "question": item["question"],
            "answer": item["answer"],
            **({"variant": item["variant"]} if "variant" in item else {}),
            **({"rule_reason": item["rule_reason"]} if "rule_reason" in item else {}),
            **({"matched": item["matched"]} if "matched" in item else {}),
        }

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(one, items))


def summarize(graded: list[dict]) -> dict:
    """Agreement figures for one source's graded items."""
    errors = [g for g in graded if g["judge_verdict"] == "error"]
    gradable = [g for g in graded if g["judge_verdict"] != "error"]
    excluded = [g for g in gradable if g["label"] not in SCORED_LABELS]
    scored = [g for g in gradable if g["label"] in SCORED_LABELS]
    pairs = [(g["label"], g["judge_verdict"]) for g in scored]
    all_pairs = [(g["label"], g["judge_verdict"]) for g in gradable]
    return {
        "n_items": len(graded),
        "n_scored": len(scored),
        "n_excluded_not_applicable_label": len(excluded),
        "n_judge_error": len(errors),
        "label_counts": dict(Counter(g["label"] for g in graded)),
        "judge_counts": dict(Counter(g["judge_verdict"] for g in graded)),
        "agreement": agreement_rate(pairs),
        "cohens_kappa": cohens_kappa(pairs),
        "confusion": confusion_matrix(pairs),
        "confusion_including_excluded": confusion_matrix(all_pairs),
        "disagreements": [
            {
                "id": g["id"],
                "label": g["label"],
                "judge_verdict": g["judge_verdict"],
                "judge_reason": g["judge_reason"],
            }
            for g in scored
            if g["label"] != g["judge_verdict"]
        ],
        "judge_errors": [{"id": g["id"], "reason": g["judge_reason"]} for g in errors],
    }


# --- Reporting -----------------------------------------------------------------------


def print_matrix(matrix: dict[str, dict[str, int]], title: str) -> None:
    if not matrix:
        print(f"  {title}: nothing to show")
        return
    verdicts = list(next(iter(matrix.values())))
    width = max((len(label) for label in matrix), default=5)
    print(f"  {title} (rows = label, columns = judge)")
    print("    " + " " * width + "  " + "  ".join(f"{v:>14}" for v in verdicts))
    for label, row in matrix.items():
        print(f"    {label:<{width}}  " + "  ".join(f"{row[v]:>14}" for v in verdicts))


def print_report(name: str, stats: dict, graded: list[dict]) -> None:
    print()
    print(f"=== {name} ===")
    print(f"  n items {stats['n_items']}, scored {stats['n_scored']}, "
          f"excluded (label n_a) {stats['n_excluded_not_applicable_label']}, "
          f"judge errors {stats['n_judge_error']}")
    print(f"  labels: {stats['label_counts']}")
    print(f"  judge:  {stats['judge_counts']}")
    if stats["agreement"] is None:
        print("  no scored items, so no agreement figure")
        return
    print(f"  agreement  {stats['agreement']:.2%}  ({round(stats['agreement'] * stats['n_scored'])}/{stats['n_scored']})")
    print(f"  Cohen's kappa  {stats['cohens_kappa']:.3f}")
    print_matrix(stats["confusion"], "scored confusion")
    if stats["n_excluded_not_applicable_label"]:
        print_matrix(stats["confusion_including_excluded"], "all items, including n_a labels")
    by_id = {g["id"]: g for g in graded}
    if stats["disagreements"]:
        print(f"\n  {len(stats['disagreements'])} disagreement(s):")
        for d in stats["disagreements"]:
            item = by_id[d["id"]]
            print(f"\n    {d['id']}: label {d['label']}, judge {d['judge_verdict']}")
            print(f"      judge: {d['judge_reason']}")
            if item.get("rule_reason"):
                print(f"      rule:  {item['rule_reason']}" + (f" [{','.join(item['matched'])}]" if item.get("matched") else ""))
            print(f"      answer: {' '.join(item['answer'].split())[:220]}")
    else:
        print("\n  no disagreements on the scored items")
    for err in stats["judge_errors"]:
        print(f"    judge error on {err['id']}: {err['reason']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--source", choices=("both", "contrast", "rule"), default="both")
    parser.add_argument("--model", default=JUDGE_MODEL, help="the judge model")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, help="grade at most this many items per source")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--no-write", action="store_true", help="do not write the results json")
    args = parser.parse_args(argv)

    import anthropic

    sources: dict[str, list[dict]] = {}
    if args.source in ("both", "contrast"):
        sources["contrast pairs (labels by construction)"] = load_contrast_items()
    if args.source in ("both", "rule"):
        sources["rule labels (labels by phrase list)"] = load_rule_items()
    sources = {name: (items[: args.limit] if args.limit else items) for name, items in sources.items()}

    if not any(sources.values()):
        print(
            "Nothing to grade. Run python -m calibration.contrast_pairs and "
            "python -m calibration.rule_labels first.",
            file=sys.stderr,
        )
        return 2

    client = anthropic.Anthropic()
    total = sum(len(items) for items in sources.values())
    print(f"Judging {total} items with {args.model} ({args.workers} worker(s)) ...")

    payload = {
        "judge_model": args.model,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "caveat": CAVEAT,
        "sources": {},
        "items": [],
    }
    for name, items in sources.items():
        if not items:
            print(f"\n=== {name} ===\n  no items found", file=sys.stderr)
            continue
        graded = grade(items, client, args.model, args.workers)
        stats = summarize(graded)
        print_report(name, stats, graded)
        payload["sources"][items[0]["source"]] = {"name": name, **stats}
        payload["items"].extend(
            {k: v for k, v in g.items() if k not in ("question", "answer")} for g in graded
        )

    if not args.no_write:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\nWrote {args.out}")
    print(f"\n{CAVEAT}")
    return 0 if payload["sources"] else 1


if __name__ == "__main__":
    sys.exit(main())
