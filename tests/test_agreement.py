"""The agreement report.

Hermetic: the judge is driven by the fake client from tests/conftest.py, so no test needs
an API key. The arithmetic is pinned against cases worked out by hand -- a kappa that is
quietly wrong would make a weak judge look validated, which is the whole failure this
step exists to avoid.
"""
import json

import pytest

from calibration import agreement as ag
from eval.judge import VERDICT_TOOL
from tests.conftest import FakeClient, text_message, tool_use_message

CLEAR = (
    "You have **8 days** of PTO left to book.\n"
    "- **Total balance:** 13.5 days. This still counts your pending requests.\n"
    "- **Pending:** 5.5 days requested but not taken.\n"
    "- **Left to book:** 13.5 - 5.5 = 8 days."
)


def judge_client(verdicts: list[str]) -> FakeClient:
    """A fake judge that returns the given verdicts in order, repeating the last."""
    script = [
        (lambda n, v=v: tool_use_message(n, VERDICT_TOOL["name"], {"verdict": v, "reason": f"because {v}"}))
        for v in verdicts
    ]
    return FakeClient(script)


def items(*labels: str) -> list[dict]:
    return [
        {
            "source": "rule",
            "id": f"row-{i}",
            "question": "How much PTO do I have left?",
            "answer": CLEAR,
            "expected_verdict": label,
        }
        for i, label in enumerate(labels)
    ]


# --- Cohen's kappa, hand-computed ----------------------------------------------------


def test_kappa_matches_a_hand_computed_case():
    """n=4. Label: pass pass fail fail. Judge: pass fail fail fail.

    po = 3/4 = 0.75.
    Label marginals: pass 2/4, fail 2/4. Judge marginals: pass 1/4, fail 3/4.
    pe = (2/4)(1/4) + (2/4)(3/4) = 0.125 + 0.375 = 0.5.
    kappa = (0.75 - 0.5) / (1 - 0.5) = 0.5.
    """
    pairs = [("pass", "pass"), ("pass", "fail"), ("fail", "fail"), ("fail", "fail")]

    assert ag.agreement_rate(pairs) == pytest.approx(0.75)
    assert ag.cohens_kappa(pairs) == pytest.approx(0.5)


def test_kappa_of_a_second_hand_computed_case():
    """n=10, 7 agreements. Label: 5 pass / 5 fail. Judge: 6 pass / 4 fail.

    po = 0.7; pe = (5/10)(6/10) + (5/10)(4/10) = 0.30 + 0.20 = 0.5;
    kappa = (0.7 - 0.5) / 0.5 = 0.4.
    """
    pairs = (
        [("pass", "pass")] * 4
        + [("pass", "fail")]
        + [("fail", "fail")] * 3
        + [("fail", "pass")] * 2
    )

    assert len(pairs) == 10
    assert ag.agreement_rate(pairs) == pytest.approx(0.7)
    assert ag.cohens_kappa(pairs) == pytest.approx(0.4)


def test_perfect_agreement_on_two_labels_is_kappa_one():
    pairs = [("pass", "pass"), ("pass", "pass"), ("fail", "fail")]

    assert ag.cohens_kappa(pairs) == pytest.approx(1.0)


def test_chance_level_agreement_is_kappa_zero():
    """Label 2 pass / 2 fail, judge 2 pass / 2 fail, half right: po = pe = 0.5."""
    pairs = [("pass", "pass"), ("pass", "fail"), ("fail", "pass"), ("fail", "fail")]

    assert ag.agreement_rate(pairs) == pytest.approx(0.5)
    assert ag.cohens_kappa(pairs) == pytest.approx(0.0)


def test_total_disagreement_is_negative_kappa():
    pairs = [("pass", "fail"), ("fail", "pass")]

    assert ag.cohens_kappa(pairs) == pytest.approx(-1.0)


def test_one_label_everywhere_is_reported_not_divided_by_zero():
    """pe = 1 makes kappa undefined; agreement is still the honest number to show."""
    assert ag.cohens_kappa([("pass", "pass")] * 5) == 1.0
    assert ag.cohens_kappa([("pass", "fail")] * 5) == 0.0
    assert ag.cohens_kappa([]) is None
    assert ag.agreement_rate([]) is None


def test_a_third_label_is_counted_as_a_disagreement_not_dropped():
    pairs = [("pass", "pass"), ("fail", "not_applicable")]

    assert ag.agreement_rate(pairs) == pytest.approx(0.5)
    assert "not_applicable" in ag.confusion_matrix(pairs)["pass"]


def test_the_confusion_matrix_counts_every_cell():
    pairs = [("pass", "pass"), ("pass", "fail"), ("fail", "fail"), ("fail", "fail")]

    matrix = ag.confusion_matrix(pairs)

    assert matrix == {"pass": {"pass": 1, "fail": 1}, "fail": {"pass": 0, "fail": 2}}
    assert list(matrix) == ["pass", "fail"], "rows read pass, fail, not_applicable"


# --- Grading and summarising ---------------------------------------------------------


def test_grading_keeps_the_label_beside_the_verdict():
    graded = ag.grade(items("pass", "fail"), judge_client(["pass", "fail"]), workers=1)

    assert [(g["label"], g["judge_verdict"]) for g in graded] == [("pass", "pass"), ("fail", "fail")]
    assert all(g["source"] == "rule" for g in graded)


def test_the_judge_only_sees_the_question_and_the_answer():
    client = judge_client(["pass"])
    item = items("pass")[0]
    item["rule_reason"] = "SENTINEL_RULE_REASON"
    item["matched"] = ["net_figure"]

    ag.grade([item], client, workers=1)

    sent = json.dumps(client.requests[0], default=str)
    assert "SENTINEL_RULE_REASON" not in sent
    assert "net_figure" not in sent
    assert "row-0" not in sent
    assert "How much PTO do I have left?" in sent


def test_n_a_labels_are_excluded_from_scoring_but_still_reported():
    graded = ag.grade(items("pass", "n_a", "n_a"), judge_client(["pass", "not_applicable", "fail"]), workers=1)

    stats = ag.summarize(graded)

    assert stats["n_items"] == 3
    assert stats["n_scored"] == 1
    assert stats["n_excluded_not_applicable_label"] == 2
    assert stats["agreement"] == pytest.approx(1.0)
    # The excluded rows are visible in the wider matrix, and nowhere in the scored one.
    assert stats["confusion"] == {"pass": {"pass": 1}}
    assert stats["confusion_including_excluded"]["not_applicable"] == {"pass": 0, "fail": 1, "not_applicable": 1}


def test_a_judge_error_is_excluded_and_counted_not_scored_as_a_disagreement():
    client = FakeClient(
        [
            lambda n: tool_use_message(n, VERDICT_TOOL["name"], {"verdict": "pass", "reason": "fine"}),
            lambda n: text_message(n, "I'd rather not"),
        ]
    )

    stats = ag.summarize(ag.grade(items("pass", "fail"), client, workers=1))

    assert stats["n_judge_error"] == 1
    assert stats["n_scored"] == 1
    assert stats["agreement"] == pytest.approx(1.0)
    assert stats["disagreements"] == []
    assert stats["judge_errors"][0]["id"] == "row-1"


def test_disagreements_carry_the_judge_reason():
    stats = ag.summarize(ag.grade(items("fail"), judge_client(["pass"]), workers=1))

    assert stats["n_scored"] == 1
    assert stats["agreement"] == pytest.approx(0.0)
    assert stats["disagreements"] == [
        {"id": "row-0", "label": "fail", "judge_verdict": "pass", "judge_reason": "because pass"}
    ]


def test_the_rule_vocabulary_is_normalized_to_the_judges():
    """The labeller writes n_a, the judge says not_applicable; they must compare equal."""
    graded = ag.grade(items("n_a"), judge_client(["not_applicable"]), workers=1)

    assert graded[0]["label"] == "not_applicable"
    assert ag.normalize("pass") == "pass"


# --- Loading both sources ------------------------------------------------------------


def test_contrast_items_are_built_from_results_when_the_jsonl_is_absent(tmp_path):
    results = tmp_path / "results.json"
    results.write_text(json.dumps({"cases": [{"id": "bal", "question": "q", "answer": CLEAR}]}), encoding="utf-8")

    loaded = ag.load_contrast_items(tmp_path / "absent.jsonl", results)

    assert [i["expected_verdict"] for i in loaded] == ["pass", "fail"]


def test_missing_sources_load_as_empty_rather_than_raising(tmp_path):
    assert ag.load_contrast_items(tmp_path / "a.jsonl", tmp_path / "b.json") == []
    assert ag.load_rule_items(tmp_path / "c.csv", tmp_path / "d.csv") == []


def test_the_committed_sources_both_load_and_are_labelled():
    contrast = ag.load_contrast_items()
    rule = ag.load_rule_items()

    assert len(contrast) == 2 * (len(contrast) // 2), "contrast items come in pairs"
    assert {i["expected_verdict"] for i in contrast} == {"pass", "fail"}
    assert len(rule) == 20
    assert {ag.normalize(i["expected_verdict"]) for i in rule} <= set(ag.MATRIX_LABELS)


def test_the_report_prints_the_numbers_and_the_disagreeing_rows(capsys):
    graded = ag.grade(items("pass", "fail"), judge_client(["pass", "pass"]), workers=1)

    ag.print_report("rule labels", ag.summarize(graded), graded)

    out = capsys.readouterr().out
    assert "agreement  50.00%" in out
    assert "Cohen's kappa" in out
    assert "row-1: label fail, judge pass" in out
