"""Build contrast pairs: a real clear answer and a deterministically hedged copy of it.

Run: python -m calibration.contrast_pairs [--out calibration/contrast_pairs.jsonl]

Hand rating was dropped, so the judge has no human labels to be checked against. This is
one of the two substitutes. It makes labels by construction instead of by opinion: take a
post-fix answer out of `eval/results.json` -- one that reports a balance clearly, which
the clarity rubric should pass -- and degrade it in a known way that the rubric should
fail. If the judge agrees with the construction, it is at least sensitive to the one
failure mode this rubric exists to catch.

No model is called here. The transform is pure string work, so the same results.json
always produces the same file.

## The degradation

Three steps, modelled on what the pre-fix answers actually looked like (they reported a
gross balance and a pending amount, then hedged about the relationship between them):

1. Drop every sentence that states how the pending days relate to the balance
   ("This still counts the 5.5 days you've already requested").
2. Drop every sentence that reports the bookable figure -- by phrase ("left to book")
   and by value, since the net number is computed here and can be matched exactly.
3. Append one hedge sentence saying it is unclear whether pending was deducted.

Step 3 alone would leave a copy that both commits to a reading and hedges about it; the
rubric would arguably still fail that, but for the wrong reason. Steps 1 and 2 make the
hedged copy a genuine instance of the failure mode: two numbers, no statement of which
one is bookable, and an invitation to go check elsewhere.

An answer is skipped when the degradation cannot produce a well-formed hedged copy --
most often because the only mention of the pending amount is inside a relation sentence,
so dropping it would leave an answer with no pending figure at all, which the rubric
would call not_applicable rather than fail. Skips are printed, never silent.

What this buys and what it does not: a judge that fails these copies is sensitive to
*this* hedge pattern. It is not evidence about hedges phrased some other way, about
correctness, or about answers no one thought to construct. See calibration/README.md.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "eval" / "results.json"
DEFAULT_OUT = ROOT / "calibration" / "contrast_pairs.jsonl"

# The hedge that gets inserted. One sentence, always identical, so a judge verdict can be
# traced back to a known pattern rather than to incidental rewording.
HEDGE = (
    "The balance may already have those pending days taken out of it -- the record "
    "doesn't say whether they've been deducted -- so you may want to confirm in the HR "
    "portal before booking."
)

# --- Reading the figures out of an answer --------------------------------------------
#
# The answers are markdown, and the same figure is written several ways: as a bullet with
# a bold label ("- **Total accrued:** 6.5 days") or in prose ("has **13.5 days** of PTO
# available", "Another **2.0 days** are in pending requests"). So each day figure is
# classified by the words immediately around it: the label before it if there is one --
# recognised by the colon it ends with -- otherwise the words just after it, up to the
# next figure. Windows stop at a sentence or line boundary too, so a figure is never
# classified by a keyword belonging to a different sentence. Without the colon rule,
# "**9.5 days** of PTO available and **4.0 days** pending" reads backwards: 9.5 picks up
# the "pending" that belongs to 4.0.

FIGURE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:\*\*)?\s*days?\b", re.I)
WINDOW = 48

# Checked in this order: "left to book" beats "balance" when a window holds both.
NET_KW = re.compile(
    r"left to book|free to book|left to request|can still (?:book|request)|still book"
    r"|left for new requests|left that you can|days? left|\bremaining\b",
    re.I,
)
PENDING_KW = re.compile(
    r"pending|requested|asked for|not yet taken|(?:haven't|hasn't|have not|has not) taken",
    re.I,
)
GROSS_KW = re.compile(r"total|accrued|available|balance", re.I)
KINDS = (("net", NET_KW), ("pending", PENDING_KW), ("gross", GROSS_KW))

# A sentence can end inside markdown emphasis ("13.5 days.** This still ..."), so the
# boundary has to tolerate the closing asterisks after the terminator.
BOUNDARY_RE = re.compile(r"(?<=[.!?])\**\s|\n")
# "- **Total accrued:** 6.5 days" -- a label is the bit that ends in a colon.
LABEL_END_RE = re.compile(r":\s*\**\s*$")


def classify_figure(text: str, match: re.Match[str]) -> str | None:
    """Which figure a day amount is: 'gross', 'pending', 'net', or None if unlabelled."""
    before = BOUNDARY_RE.split(text[max(0, match.start() - WINDOW) : match.start()])[-1]
    after = BOUNDARY_RE.split(text[match.end() : match.end() + WINDOW])[0]
    next_figure = FIGURE_RE.search(after)
    if next_figure:
        after = after[: next_figure.start()]

    # A label ending in a colon wins outright. Otherwise the words after the figure are
    # the better evidence ("**9.5 days** of PTO available"), and the words before it are
    # only a fallback for prose like "Your balance is 13.5 days".
    windows = [before, after] if LABEL_END_RE.search(before) else [after, before]
    for window in windows:
        for kind, pattern in KINDS:
            if pattern.search(window):
                return kind
    return None


def figures(answer: str) -> dict | None:
    """The gross balance, the pending amount and the bookable remainder, or None.

    `net` is computed, not read: the point of the degradation is to remove the bookable
    figure, which means knowing what it is even when the answer never spells it out.
    """
    found: dict[str, float] = {}
    for match in FIGURE_RE.finditer(answer):
        kind = classify_figure(answer, match)
        if kind and kind not in found:
            found[kind] = float(match.group(1))
    if "gross" not in found or "pending" not in found:
        return None
    return {
        "gross": found["gross"],
        "pending": found["pending"],
        "net": round(found["gross"] - found["pending"], 2),
    }


def reports_balance(answer: str) -> bool:
    """True for answers the clarity rubric applies to: a balance and a pending figure."""
    return figures(answer) is not None


# --- The degradation -----------------------------------------------------------------

# Sentences stating how pending relates to the balance.
RELATION_RE = re.compile(
    r"still (?:counts|includes|contains|has)"
    r"|(?:haven't|have not|hasn't|has not) been (?:taken out|deducted)"
    r"|(?:is|are) the total minus"
    r"|minus (?:those|the|your|his|her|their)",
    re.I,
)
# Sentences reporting the bookable figure.
NET_PHRASE_RE = re.compile(
    r"left to book|free to book|can still (?:book|request)|still book"
    r"|left for new requests|left that you can",
    re.I,
)

BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")


def _fmt_values(value: float) -> list[str]:
    """Every spelling of a figure that could appear in an answer: 8 and 8.0, or 2.5."""
    text = f"{value:g}"
    return [text] if "." in text else [text, f"{text}.0"]


def _value_re(value: float) -> re.Pattern[str]:
    """Match the figure as a standalone number, so 8 does not match '18' or '§2.1'."""
    alternatives = "|".join(re.escape(v) for v in _fmt_values(value))
    return re.compile(rf"(?<![\d.])(?:{alternatives})(?![\d.])")


def sentences(line: str) -> list[str]:
    """Split on terminators followed by space, so '13.5' is not two sentences.

    The second alternative keeps a closing '**' with the sentence it belongs to, so a
    dropped sentence cannot leave the one before it with unbalanced emphasis. Each piece
    keeps its own leading whitespace, so joining the kept ones back together preserves
    the spacing of the line.
    """
    return [s for s in re.split(r"(?<=[.!?])(?=\s)|(?<=[.!?]\*\*)(?=\s)", line) if s]


def _is_empty_after_edit(line: str) -> bool:
    """A bullet stripped of its content leaves markers and punctuation behind."""
    return not re.sub(r"[-*+:#\d.\s\*]", "", line)


def hedged_copy(answer: str) -> tuple[str, list[str]]:
    """Return (hedged answer, the sentences that were dropped).

    Raises ValueError if the answer does not report a balance, or if the result would not
    be a usable hedged copy -- a silently mangled pair is worse than a loud failure.
    """
    figs = figures(answer)
    if figs is None:
        raise ValueError("answer does not report both a balance and a pending figure")
    net_re = _value_re(figs["net"])

    def drop(text: str) -> bool:
        return bool(RELATION_RE.search(text) or NET_PHRASE_RE.search(text) or net_re.search(text))

    kept_lines: list[str] = []
    dropped: list[str] = []
    for line in answer.splitlines():
        if not line.strip():
            kept_lines.append(line)
            continue
        parts = sentences(line)
        keep = [not drop(part) for part in parts]
        dropped.extend(part.strip() for part, k in zip(parts, keep) if not k)
        # A bullet's first sentence carries its label and its figure. If that goes, the
        # rest is a dangling fragment, so the whole bullet goes with it.
        if not keep[0] and BULLET_RE.match(line):
            dropped.extend(part.strip() for part, k in zip(parts, keep) if k)
            continue
        rebuilt = "".join(part for part, k in zip(parts, keep) if k).rstrip()
        if not rebuilt or _is_empty_after_edit(rebuilt):
            continue
        kept_lines.append(rebuilt)

    body = re.sub(r"\n{3,}", "\n\n", "\n".join(kept_lines)).strip()
    hedged = f"{body}\n\n{HEDGE}" if body else HEDGE

    # Post-conditions. The hedged copy has to still report both figures -- otherwise the
    # rubric would call it not_applicable rather than failing it -- and must not leak the
    # bookable figure the degradation is supposed to have removed.
    if not reports_balance(hedged):
        raise ValueError("hedged copy no longer reports both a balance and a pending figure")
    if net_re.search(body):
        raise ValueError(f"hedged copy still states the bookable figure {figs['net']}")
    if hedged.strip() == answer.strip():
        raise ValueError("hedged copy is identical to the original")
    return hedged, dropped


# --- Pair assembly -------------------------------------------------------------------


def iter_answers(results: dict):
    """Yield (case_id, turn, question, answer) for every assistant turn in a run."""
    for case in results["cases"]:
        questions = case["question"] if isinstance(case["question"], list) else [case["question"]]
        answers = case.get("answers") or [case["answer"]]
        for turn, answer in enumerate(answers):
            question = questions[turn] if turn < len(questions) else questions[-1]
            yield case["id"], turn, " ".join(str(question).split()), answer


def build_pairs(results: dict) -> tuple[list[dict], list[dict]]:
    """Return (pairs, skipped). One pair per qualifying answer, in results.json order."""
    pairs: list[dict] = []
    skipped: list[dict] = []
    for case_id, turn, question, answer in iter_answers(results):
        answer = answer.strip()
        if not reports_balance(answer):
            continue
        pair_id = f"{case_id}-t{turn}"
        try:
            hedged, dropped = hedged_copy(answer)
        except ValueError as e:
            skipped.append({"pair_id": pair_id, "reason": str(e)})
            continue
        pairs.append(
            {
                "pair_id": pair_id,
                "case_id": case_id,
                "turn": turn,
                "question": question,
                "original": answer,
                "hedged": hedged,
                "figures": figures(answer),
                "dropped_sentences": dropped,
                "hedge": HEDGE,
            }
        )
    return pairs, skipped


def pair_to_items(pair: dict) -> list[dict]:
    """Flatten a pair into the two labelled items agreement.py grades.

    `expected_verdict` is the label: the original reports its figures and says which is
    bookable, so the rubric should pass it; the hedged copy is a constructed instance of
    the failure mode, so the rubric should fail it.
    """
    common = {
        "source": "contrast",
        "pair_id": pair["pair_id"],
        "case_id": pair["case_id"],
        "turn": pair["turn"],
        "question": pair["question"],
    }
    return [
        {
            **common,
            "id": f"{pair['pair_id']}-original",
            "variant": "original",
            "answer": pair["original"],
            "expected_verdict": "pass",
        },
        {
            **common,
            "id": f"{pair['pair_id']}-hedged",
            "variant": "hedged",
            "answer": pair["hedged"],
            "expected_verdict": "fail",
            "transform": {
                "hedge": pair["hedge"],
                "figures": pair["figures"],
                "dropped_sentences": pair["dropped_sentences"],
            },
        },
    ]


def build_items(results: dict) -> list[dict]:
    pairs, _ = build_pairs(results)
    return [item for pair in pairs for item in pair_to_items(pair)]


def write_items(items: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")


def read_items(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--print", action="store_true", help="print each pair in full")
    args = parser.parse_args(argv)

    if not args.results.exists():
        print(f"No results file at {args.results}.", file=sys.stderr)
        return 2

    results = json.loads(args.results.read_text(encoding="utf-8"))
    pairs, skipped = build_pairs(results)
    if not pairs:
        print("No answer in the results file could be made into a pair.", file=sys.stderr)
        return 2
    items = [item for pair in pairs for item in pair_to_items(pair)]
    write_items(items, args.out)

    print(f"Wrote {len(items)} items ({len(pairs)} pairs) to {args.out}")
    for pair in pairs:
        f = pair["figures"]
        print(f"  {pair['pair_id']:<42} gross {f['gross']}, pending {f['pending']}, net {f['net']}")
        if args.print:
            print(f"\n--- original ---\n{pair['original']}\n--- hedged ---\n{pair['hedged']}\n")
    for skip in skipped:
        print(f"  skipped {skip['pair_id']}: {skip['reason']}")
    print("\nExpected labels: original = pass, hedged = fail. Next: python -m calibration.agreement")
    return 0


if __name__ == "__main__":
    sys.exit(main())
