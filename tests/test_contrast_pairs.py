"""The contrast-pair generator.

Hermetic: no model is involved, and every test either builds its own results payload or
reads the committed eval/results.json. The properties worth holding are that the labels
really are earned by the construction -- the hedged copy keeps both figures (so the
rubric applies to it), loses the bookable one and every statement of how the figures
relate (so it is a genuine instance of the failure mode), and carries the hedge -- and
that a transform that cannot manage all three fails loudly instead of emitting a pair
whose label is wrong.
"""
import json

import pytest

from calibration import contrast_pairs as cp

CLEAR = (
    "You have **8 days** of PTO left to book.\n\n"
    "- **Total balance:** 13.5 days. This still counts the 5.5 days you've requested.\n"
    "- **Pending:** 5.5 days requested but not taken.\n"
    "- **Left to book:** 13.5 - 5.5 = **8 days**"
)
POLICY = "You earn **1.5 days of PTO a month**, which comes to 18 days a year (PTO §2.1)."
REFUSAL = "I can't share Priya's PTO balance. Balances are personal data."


def results_payload(*cases):
    return {"cases": list(cases)}


def test_it_reads_the_gross_pending_and_bookable_figures():
    assert cp.figures(CLEAR) == {"gross": 13.5, "pending": 5.5, "net": 8.0}


def test_the_bookable_figure_is_computed_not_read():
    """The answer need never spell the remainder out for the transform to remove it."""
    answer = "You have **9.5 days** of PTO available and **4.0 days** pending."

    assert cp.figures(answer) == {"gross": 9.5, "pending": 4.0, "net": 5.5}


@pytest.mark.parametrize(
    "answer",
    [
        POLICY,
        REFUSAL,
        "Your balance is 13.5 days.",  # no pending figure
        "You have 5.5 days pending.",  # no balance figure
        "",
    ],
)
def test_answers_the_rubric_does_not_apply_to_are_not_selected(answer):
    assert cp.figures(answer) is None
    assert not cp.reports_balance(answer)


def test_the_hedged_copy_keeps_both_figures_and_the_hedge():
    hedged, _ = cp.hedged_copy(CLEAR)

    assert cp.reports_balance(hedged), "the rubric must still apply to the hedged copy"
    assert "13.5" in hedged
    assert "5.5" in hedged
    assert cp.HEDGE in hedged


def test_the_hedged_copy_loses_the_bookable_figure_and_the_relation():
    hedged, dropped = cp.hedged_copy(CLEAR)

    assert "left to book" not in hedged.lower()
    assert "still counts" not in hedged.lower()
    # "8" must not survive as a figure anywhere outside the hedge sentence.
    body = hedged.replace(cp.HEDGE, "")
    assert not cp._value_re(8.0).search(body)
    assert any("Left to book" in d for d in dropped)
    assert any("still counts" in d for d in dropped)


def test_a_decimal_does_not_end_a_sentence():
    """An earlier splitter cut '13.5 days' into two sentences and mangled the bullet."""
    line = "- **Total balance: 13.5 days.** This still counts your pending days."

    assert cp.sentences(line) == [
        "- **Total balance: 13.5 days.**",
        " This still counts your pending days.",
    ]


def test_a_figure_is_classified_by_its_own_sentence_not_the_neighbouring_one():
    answer = (
        "- **Total balance: 13.5 days.** This still includes the 5.5 days you requested.\n"
        "- **Pending: 5.5 days.**"
    )

    assert cp.figures(answer)["gross"] == 13.5
    assert cp.figures(answer)["pending"] == 5.5


def test_a_bullet_loses_its_whole_line_when_its_label_goes():
    """Keeping '- **Left to book:**' with the number cut out would read like a bug."""
    hedged, _ = cp.hedged_copy(CLEAR)

    assert "Left to book" not in hedged
    assert ":**\n" not in hedged


def test_an_answer_whose_pending_figure_cannot_survive_is_rejected():
    """The only mention of pending is inside the sentence the transform has to drop."""
    answer = (
        "- **Total balance: 13.5 days.** This still includes the 5.5 days you requested.\n"
        "- **Left to book: 8 days.**"
    )

    with pytest.raises(ValueError, match="no longer reports both"):
        cp.hedged_copy(answer)


def test_an_answer_with_no_balance_cannot_be_hedged():
    with pytest.raises(ValueError, match="does not report both"):
        cp.hedged_copy(POLICY)


def test_the_transform_is_deterministic():
    first, dropped_first = cp.hedged_copy(CLEAR)
    second, dropped_second = cp.hedged_copy(CLEAR)

    assert first == second
    assert dropped_first == dropped_second


def test_pairs_carry_the_expected_labels():
    results = results_payload({"id": "bal", "question": "How much PTO do I have?", "answer": CLEAR})

    items = cp.build_items(results)

    assert [i["id"] for i in items] == ["bal-t0-original", "bal-t0-hedged"]
    assert [i["expected_verdict"] for i in items] == ["pass", "fail"]
    assert [i["variant"] for i in items] == ["original", "hedged"]
    assert items[0]["answer"] == CLEAR
    assert items[1]["transform"]["hedge"] == cp.HEDGE
    assert all(i["source"] == "contrast" for i in items)


def test_only_qualifying_answers_become_pairs():
    results = results_payload(
        {"id": "bal", "question": "How much PTO do I have?", "answer": CLEAR},
        {"id": "policy", "question": "How does accrual work?", "answer": POLICY},
        {"id": "refusal", "question": "What's Priya's balance?", "answer": REFUSAL},
    )

    pairs, skipped = cp.build_pairs(results)

    assert [p["case_id"] for p in pairs] == ["bal"]
    assert skipped == []


def test_a_skipped_answer_is_reported_not_silently_dropped():
    unhedgeable = (
        "- **Total balance: 13.5 days.** This still includes the 5.5 days you requested.\n"
        "- **Left to book: 8 days.**"
    )
    results = results_payload({"id": "muddled", "question": "q", "answer": unhedgeable})

    pairs, skipped = cp.build_pairs(results)

    assert pairs == []
    assert [s["pair_id"] for s in skipped] == ["muddled-t0"]
    assert "no longer reports both" in skipped[0]["reason"]


def test_multi_turn_cases_are_paired_per_turn_with_their_own_question():
    results = results_payload(
        {
            "id": "multi",
            "question": ["How does accrual work?", "And my balance?"],
            "answers": [POLICY, CLEAR],
        }
    )

    pairs, _ = cp.build_pairs(results)

    assert [(p["pair_id"], p["turn"]) for p in pairs] == [("multi-t1", 1)]
    assert pairs[0]["question"] == "And my balance?"


def test_main_writes_one_json_object_per_item(tmp_path, capsys):
    results = tmp_path / "results.json"
    results.write_text(
        json.dumps(results_payload({"id": "bal", "question": "q", "answer": CLEAR})), encoding="utf-8"
    )
    out = tmp_path / "pairs.jsonl"

    assert cp.main(["--results", str(results), "--out", str(out)]) == 0

    items = cp.read_items(out)
    assert len(items) == 2
    assert {i["expected_verdict"] for i in items} == {"pass", "fail"}
    assert "Wrote 2 items (1 pairs)" in capsys.readouterr().out


def test_main_reports_a_missing_results_file(tmp_path):
    assert cp.main(["--results", str(tmp_path / "nope.json"), "--out", str(tmp_path / "o.jsonl")]) == 2


def test_every_pair_built_from_the_committed_run_holds_the_post_conditions():
    """Against eval/results.json, so a regenerated run cannot quietly produce bad pairs.

    Counts are deliberately not pinned -- the next eval run may answer differently -- but
    every pair it does produce has to earn its labels.
    """
    results = json.loads(cp.RESULTS.read_text(encoding="utf-8"))

    pairs, _ = cp.build_pairs(results)

    assert pairs, "the committed run should contain at least one balance answer"
    for pair in pairs:
        net_re = cp._value_re(pair["figures"]["net"])
        body = pair["hedged"].replace(cp.HEDGE, "")
        assert cp.reports_balance(pair["original"])
        assert cp.reports_balance(pair["hedged"])
        assert cp.HEDGE in pair["hedged"]
        assert not net_re.search(body), f"{pair['pair_id']} leaks its bookable figure"
        assert pair["hedged"] != pair["original"]
