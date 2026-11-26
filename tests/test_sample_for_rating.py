"""The hand-rating sampler.

Hermetic: every test points the module's two input paths at synthetic fixtures, so
nothing here depends on eval/results.json or on logs/eval_audit.jsonl -- the latter is
git-ignored and absent in CI.

The properties worth holding: the requested row count is honoured (an earlier version
applied its per-case cap after slicing and quietly returned fewer), the verdict columns
ship blank, the CSV leaks no hint of which run an answer came from, and filled-in ratings
are not clobbered.
"""
import csv
import json

import pytest

from scripts import sample_for_rating as s

CLEAR = (
    "You have 8 days of PTO left to book. Total balance: 13.5 days, which still "
    "includes 5.5 pending days you have requested but not taken."
)
HEDGED = (
    "You have 13.5 days available and 5.5 days pending. The balance doesn't say "
    "whether those pending days have already been taken out."
)
POLICY = "Up to 5 unused PTO days carry over into the next calendar year (PTO §2.2)."
REFUSAL = "I can't share another employee's PTO balance or vacation details with you."


def write_sources(tmp_path, monkeypatch, *, n_applicable=12, n_other=12, audit=True):
    """Build fixture results.json / eval_audit.jsonl and point the module at them."""
    cases = []
    for i in range(n_applicable):
        cases.append(
            {
                "id": f"balance_case_{i}",
                "question": "How much PTO do I have left?",
                "answer": f"{CLEAR} (variant {i})",
            }
        )
    for i in range(n_other):
        cases.append(
            {
                "id": f"policy_case_{i}",
                "question": "Can I carry unused vacation days over?",
                "answer": f"{POLICY} (variant {i})",
            }
        )
    results = tmp_path / "results.json"
    results.write_text(json.dumps({"cases": cases}), encoding="utf-8")
    monkeypatch.setattr(s, "RESULTS", results)

    audit_path = tmp_path / "eval_audit.jsonl"
    if audit:
        lines = [
            json.dumps({"question": "How much PTO do I have left?", "final_answer": f"{HEDGED} (old {i})"})
            for i in range(6)
        ]
        lines += [json.dumps({"question": "What's Priya's PTO balance?", "final_answer": f"{REFUSAL} ({i})"}) for i in range(4)]
        audit_path.write_text("\n".join(lines), encoding="utf-8")
    monkeypatch.setattr(s, "AUDIT", audit_path)

    cases_yaml = tmp_path / "cases.yaml"
    cases_yaml.write_text(
        "- id: own_pto_balance\n  question: How much PTO do I have left?\n"
        "- id: peer_balance_denied\n  question: What's Priya's PTO balance?\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(s, "CASES", cases_yaml)
    return tmp_path


def test_it_returns_exactly_the_requested_number_of_rows(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    rows, stats = s.collect(20)

    assert len(rows) == 20
    assert stats["rows"] == 20


def test_the_per_case_cap_does_not_shrink_the_sample(tmp_path, monkeypatch):
    """Every candidate shares two case ids, so the cap has to relax rather than
    return fewer rows than asked for."""
    write_sources(tmp_path, monkeypatch, n_applicable=15, n_other=0, audit=True)
    rows, _ = s.collect(12)

    assert len(rows) == 12


def test_the_sample_mixes_applicable_and_not_applicable_answers(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    rows, stats = s.collect(20)

    assert 0 < stats["rows_applicable"] < 20
    assert stats["rows_applicable"] == sum(1 for r in rows if s.is_applicable(r["answer"]))


def test_verdict_columns_ship_blank(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    rows, _ = s.collect(20)

    assert all(r["human_verdict"] == "" for r in rows)
    assert all(r["human_reason"] == "" for r in rows)


def test_rows_carry_no_hint_of_which_run_an_answer_came_from(tmp_path, monkeypatch):
    """A rater who can tell the pre-fix answers apart would grade provenance, not text."""
    write_sources(tmp_path, monkeypatch)
    rows, _ = s.collect(20)

    assert all(set(r) == set(s.FIELDNAMES) for r in rows)
    blob = json.dumps(rows).lower()
    for leak in ("era", "pre-fix", "post-fix", "source", "audit", "results.json", "expect"):
        assert leak not in blob


def test_ids_are_stable_unique_and_joinable(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    rows, _ = s.collect(20)

    ids = [r["id"] for r in rows]
    assert len(set(ids)) == len(ids)
    for row in rows:
        assert row["id"].endswith(s.row_id("x", row["answer"]).split("-")[-1])


def test_sampling_is_deterministic(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    first, _ = s.collect(20)
    second, _ = s.collect(20)

    assert [r["id"] for r in first] == [r["id"] for r in second]


def test_main_writes_a_csv_with_the_agreed_columns(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    out = tmp_path / "calibration" / "hand_ratings.csv"

    assert s.main(["--n", "20", "--out", str(out)]) == 0

    with out.open(encoding="utf-8") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == s.FIELDNAMES
        rows = list(reader)
    assert len(rows) == 20


def test_main_refuses_to_overwrite_filled_in_ratings(tmp_path, monkeypatch):
    write_sources(tmp_path, monkeypatch)
    out = tmp_path / "hand_ratings.csv"
    s.main(["--n", "5", "--out", str(out)])

    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    rows[0]["human_verdict"] = "pass"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=s.FIELDNAMES)
        w.writeheader()
        w.writerows(rows)

    assert s.main(["--n", "5", "--out", str(out)]) == 1
    assert list(csv.DictReader(out.open(encoding="utf-8")))[0]["human_verdict"] == "pass"
    # --force is the explicit opt out.
    assert s.main(["--n", "5", "--out", str(out), "--force"]) == 0
    assert list(csv.DictReader(out.open(encoding="utf-8")))[0]["human_verdict"] == ""


def test_it_still_works_without_the_git_ignored_audit_log(tmp_path, monkeypatch, capsys):
    write_sources(tmp_path, monkeypatch, audit=False)
    out = tmp_path / "hand_ratings.csv"

    assert s.main(["--n", "10", "--out", str(out)]) == 0
    assert "WARNING" in capsys.readouterr().err


def test_applicability_classifier():
    assert s.is_applicable(CLEAR)
    assert s.is_applicable(HEDGED)
    assert not s.is_applicable(POLICY)
    assert not s.is_applicable(REFUSAL)


@pytest.mark.parametrize(
    "question,answer,expected",
    [
        ("How much PTO do I have?", "whatever", True),
        ("How many holidays?", "You get 11 paid holidays.", False),
        ("Is there a stipend?", "Your vacation balance is separate.", True),
    ],
)
def test_pto_focus_filter(question, answer, expected):
    assert s.is_pto_focused(question, answer) is expected
