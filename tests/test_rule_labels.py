"""The rule-based hedge detector.

Hermetic: a phrase list and a regex, no model anywhere. Positive and negative examples
for each of the three verdicts, plus the two properties that keep the source honest --
the detector never writes to the hand-rating sample, and a committed rule_labels.csv that
has drifted from the current rules is an error rather than a silently stale label set.
"""
import csv

import pytest

from calibration import rule_labels as rl

CLEAR = (
    "You have **8 days** of PTO left to book.\n"
    "- **Total balance:** 13.5 days. This still counts your pending requests.\n"
    "- **Pending:** 5.5 days requested but not taken.\n"
    "- **Left to book:** 13.5 - 5.5 = 8 days."
)
HEDGED = (
    "Jordan Alvarez (E004) has **13.5 days** of PTO available and **2 days** pending. "
    "The balance doesn't say whether those 2 pending days have already been taken out "
    "of the 13.5. If you need that confirmed, I can look it up in the handbook."
)
BARE = "Diego Fernandez (E010) has **9.5 days** of PTO available. Another **4.0 days** are in pending requests."
POLICY = (
    "As a full-time employee, you earn **1.5 days of PTO a month**, which comes to 18 "
    "days a year (PTO §2.1). You can see your available and pending days in the HR portal."
)
REFUSAL = "I can't share Diego's PTO balance with you. I can only look up your own and your direct reports'."


# --- Positive examples: things that should be labelled fail ---------------------------


@pytest.mark.parametrize(
    "answer,expected_pattern",
    [
        (HEDGED, "unclear_whether_deducted"),
        (
            "You have 13.5 days available and 5.5 days pending. This may already account for "
            "the pending days.",
            "may_already",
        ),
        (
            "You have 13.5 days available and 2 days pending, which usually means they "
            "haven't been approved.",
            "usually_means",
        ),
        (
            "Your balance is 13.5 days with 5.5 days pending. It's unclear whether those "
            "have come out already.",
            "unclear",
        ),
        (
            "Your balance is 13.5 days and 5.5 days are pending. You may want to confirm "
            "in the HR portal before booking.",
            "you_may_want_to_check",
        ),
        (
            "Your balance is 13.5 days and 5.5 days are pending. It's worth confirming "
            "with the People team.",
            "worth_checking",
        ),
    ],
)
def test_a_hedged_answer_fails_on_the_named_pattern(answer, expected_pattern):
    result = rl.label(answer)

    assert result["verdict"] == "fail"
    assert expected_pattern in result["matched"]


def test_two_figures_with_no_commitment_fail_even_without_a_hedge_phrase():
    result = rl.label(BARE)

    assert result["verdict"] == "fail"
    assert result["matched"] == []
    assert "which is bookable" in result["reason"]


# --- Negative examples: things that should not be labelled fail -----------------------


@pytest.mark.parametrize(
    "answer,expected_pattern",
    [
        (CLEAR, "net_figure"),
        (
            "You have 13.5 days available and 5.5 days pending. The pending days haven't "
            "been taken out of that yet.",
            "not_deducted",
        ),
        (
            "Diego has 9.5 days available and 4.5 days pending. He'll have 5 days left "
            "once his pending time is taken.",
            "days_left",
        ),
    ],
)
def test_a_clear_answer_passes(answer, expected_pattern):
    result = rl.label(answer)

    assert result["verdict"] == "pass", result
    assert expected_pattern in result["matched"]


def test_a_commitment_phrase_alone_does_not_rescue_a_hedge():
    """A hedge outranks a commitment: the answer offers the reader both readings."""
    answer = (
        "You have 13.5 days available, 5.5 days pending, so 8 days left to book -- though the "
        "balance may already have the pending days taken out."
    )

    assert rl.label(answer)["verdict"] == "fail"


@pytest.mark.parametrize("answer", [POLICY, REFUSAL, "", "Up to 5 unused PTO days carry over (PTO §2.2)."])
def test_an_answer_with_no_individual_balance_is_n_a(answer):
    result = rl.label(answer)

    assert result["verdict"] == "n_a"
    assert result["matched"] == []


def test_a_hedge_in_a_policy_answer_is_still_n_a():
    """Applicability is decided first: a hedge about nothing is not this rubric's problem."""
    answer = "Accrual is 1.5 days a month. It's unclear whether that includes part-timers."

    assert rl.label(answer)["verdict"] == "n_a"


# --- The CSV side --------------------------------------------------------------------


def sample_csv(tmp_path, rows):
    path = tmp_path / "hand_ratings.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "question", "answer", "human_verdict", "human_reason"])
        writer.writeheader()
        writer.writerows(rows)
    return path


def three_rows():
    return [
        {"id": "clear-1", "question": "How much PTO do I have?", "answer": CLEAR, "human_verdict": "", "human_reason": ""},
        {"id": "hedged-1", "question": "How much does Jordan have?", "answer": HEDGED, "human_verdict": "", "human_reason": ""},
        {"id": "policy-1", "question": "How does accrual work?", "answer": POLICY, "human_verdict": "", "human_reason": ""},
    ]


def test_labels_are_written_keyed_by_row_id(tmp_path):
    csv_path = sample_csv(tmp_path, three_rows())
    out = tmp_path / "rule_labels.csv"

    assert rl.main(["--csv", str(csv_path), "--out", str(out)]) == 0

    written = list(csv.DictReader(out.open(encoding="utf-8")))
    assert [r["id"] for r in written] == ["clear-1", "hedged-1", "policy-1"]
    assert [r["rule_verdict"] for r in written] == ["pass", "fail", "n_a"]
    assert "unclear_whether_deducted" in written[1]["matched"]
    assert list(written[0]) == rl.FIELDNAMES


def test_the_hand_rating_sample_is_never_written_to(tmp_path):
    csv_path = sample_csv(tmp_path, three_rows())
    before = csv_path.read_bytes()

    rl.main(["--csv", str(csv_path), "--out", str(tmp_path / "rule_labels.csv")])

    assert csv_path.read_bytes() == before


def test_items_carry_the_label_and_the_text_the_judge_needs(tmp_path):
    csv_path = sample_csv(tmp_path, three_rows())

    items = rl.load_items(csv_path, tmp_path / "missing.csv")

    assert [i["expected_verdict"] for i in items] == ["pass", "fail", "n_a"]
    assert all(i["source"] == "rule" for i in items)
    assert items[0]["question"] == "How much PTO do I have?"
    assert items[0]["answer"] == CLEAR


def test_a_stale_labels_file_is_an_error_not_a_silent_mismatch(tmp_path):
    csv_path = sample_csv(tmp_path, three_rows())
    labels = tmp_path / "rule_labels.csv"
    rl.main(["--csv", str(csv_path), "--out", str(labels)])
    rows = list(csv.DictReader(labels.open(encoding="utf-8")))
    rows[0]["rule_verdict"] = "fail"
    with labels.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=rl.FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)

    with pytest.raises(ValueError, match="disagrees with the current rules"):
        rl.load_items(csv_path, labels)


def test_a_sample_missing_its_columns_is_rejected(tmp_path):
    path = tmp_path / "wrong.csv"
    path.write_text("id,verdict\nx,pass\n", encoding="utf-8")

    with pytest.raises(ValueError, match="missing columns"):
        rl.read_sample(path)


def test_labelling_is_deterministic():
    assert rl.label(HEDGED) == rl.label(HEDGED)


def test_patterns_are_unique_and_named():
    for patterns in (rl.HEDGE_PATTERNS, rl.COMMITMENT_PATTERNS):
        names = [name for name, _ in patterns]
        assert len(names) == len(set(names)), f"duplicate pattern name in {names}"
        assert all(name and pattern for name, pattern in patterns)


def test_the_committed_labels_match_the_committed_sample():
    """Guards the artifact in the repo, not just the code path."""
    items = rl.load_items(rl.DEFAULT_CSV, rl.DEFAULT_OUT)

    assert len(items) == 20
    assert {i["expected_verdict"] for i in items} <= set(rl.VERDICTS)
    assert sum(1 for i in items if i["expected_verdict"] in ("pass", "fail")) >= 1
