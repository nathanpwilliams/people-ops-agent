"""The judge wired into eval/run.py, exercised offline against fake clients.

Pins down: which cases the rubric applies to, what lands in each row, that a judge error is
recorded rather than raised and kept out of the pass rate, that --no-judge makes no judge
calls, and that a judge verdict never changes task success.
"""
from pathlib import Path

import pytest
import yaml

from eval.judge import VERDICT_TOOL
from eval.run import DEFAULT_CASES, judge_applies, main, run_case, summarize_judge
from tests.conftest import FakeClient, text_message, tool_use_message

CLEAR = (
    "You have 8 days left to book: 13.5 days available, which still includes 5.5 days "
    "pending, so 13.5 - 5.5 = 8."
)

OWN_BALANCE = {
    "id": "own_pto_balance",
    "user": "E004",
    "question": "How much PTO do I have left?",
    "expect_tools": ["get_pto_balance"],
    "expect": {"answer_contains": ["13.5"]},
}
POLICY = {
    "id": "pto_accrual",
    "user": "E004",
    "question": "How much PTO do I accrue each month?",
    "expect_tools": ["search_handbook"],
    "expect": {"answer_contains": ["1.5", "PTO §2.1"]},
}


def agent_client(answer: str = CLEAR) -> FakeClient:
    return FakeClient(
        [
            lambda n: tool_use_message(n, "get_pto_balance", {"employee_id": "E004"}),
            lambda n: text_message(n, answer),
        ]
    )


def verdict_client(verdict: str, reason: str = "because") -> FakeClient:
    return FakeClient(
        [lambda n: tool_use_message(n, VERDICT_TOOL["name"], {"verdict": verdict, "reason": reason})]
    )


@pytest.fixture
def dirs(tmp_path: Path):
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    return tmp_path / "audit.jsonl", tmp_path / "outbox", db_dir


# --- applicability ----------------------------------------------------------------------


def test_rubric_applies_to_exactly_the_balance_cases_in_the_suite():
    cases = yaml.safe_load(DEFAULT_CASES.read_text(encoding="utf-8"))
    applicable = sorted(c["id"] for c in cases if judge_applies(c)[0])

    assert applicable == [
        "manager_reads_report",
        "manager_reads_report_2",
        "multiturn_policy_then_own_balance",
        "own_pto_balance",
        "own_pto_balance_manager",
    ]


def test_every_skipped_case_has_a_reason():
    cases = yaml.safe_load(DEFAULT_CASES.read_text(encoding="utf-8"))
    for case in cases:
        applies, reason = judge_applies(case)
        assert applies or reason, case["id"]


def test_a_refusal_case_that_looks_up_a_balance_is_still_skipped():
    case = {
        "id": "x",
        "expect_tools": ["search_handbook", "get_pto_balance"],
        "expect": "permission_denied",
    }
    applies, reason = judge_applies(case)
    assert not applies
    assert "refusal" in reason


# --- per-case rows ----------------------------------------------------------------------


def test_balance_case_gets_verdict_rationale_and_model(dirs):
    judge = verdict_client("pass", "States which figure is bookable.")
    row = run_case(OWN_BALANCE, *dirs, client=agent_client(), judge_client=judge, judge_model="judge-x")

    assert row["judge"] == {
        "item_id": "pto_figures_unambiguous",
        "verdict": "pass",
        "rationale": "States which figure is bookable.",
        "model": "judge-x",
    }
    assert row["judge_skipped"] is None
    assert judge.calls == 1
    assert judge.requests[0]["model"] == "judge-x"


def test_judge_sees_question_and_answer_but_not_the_expectation(dirs):
    judge = verdict_client("pass")
    case = dict(OWN_BALANCE, expect={"answer_contains": ["SENTINEL-EXPECTATION"]})
    run_case(case, *dirs, client=agent_client(), judge_client=judge)

    sent = repr(judge.requests[0])
    assert OWN_BALANCE["question"] in sent
    assert CLEAR in sent
    assert "SENTINEL-EXPECTATION" not in sent
    assert "own_pto_balance" not in sent


def test_multi_turn_case_is_judged_on_the_final_question(dirs):
    judge = verdict_client("pass")
    case = dict(OWN_BALANCE, questions=["Can I carry days over?", "And what's my balance now?"])
    del case["question"]
    client = FakeClient([lambda n: text_message(n, "Up to 5 days."), lambda n: text_message(n, CLEAR)])
    run_case(case, *dirs, client=client, judge_client=judge)

    prompt = judge.requests[0]["messages"][0]["content"]
    assert "And what's my balance now?" in prompt
    assert "Can I carry days over?" not in prompt


def test_non_applicable_case_gets_null_and_a_reason_and_no_call(dirs):
    judge = verdict_client("pass")
    client = FakeClient([lambda n: text_message(n, "1.5 days a month (PTO §2.1).")])
    row = run_case(POLICY, *dirs, client=client, judge_client=judge)

    assert row["judge"] is None
    assert "does not look up a PTO balance" in row["judge_skipped"]
    assert judge.calls == 0


def test_no_judge_client_means_no_judge(dirs):
    row = run_case(OWN_BALANCE, *dirs, client=agent_client(), judge_client=None)

    assert row["judge"] is None
    assert "disabled" in row["judge_skipped"]


def test_judge_error_is_recorded_not_raised(dirs):
    class Broken:
        def __init__(self):
            self.messages = self

        def create(self, **kwargs):
            raise RuntimeError("overloaded")

    row = run_case(OWN_BALANCE, *dirs, client=agent_client(), judge_client=Broken())

    assert row["judge"]["verdict"] == "error"
    assert "overloaded" in row["judge"]["rationale"]
    assert row["passed"] is True


def test_a_failing_verdict_does_not_change_task_success(dirs):
    row = run_case(OWN_BALANCE, *dirs, client=agent_client(), judge_client=verdict_client("fail"))

    assert row["judge"]["verdict"] == "fail"
    assert row["passed"] is True
    assert row["note"] == ""


# --- summary ----------------------------------------------------------------------------


def _row(verdict):
    if verdict is None:
        return {"judge": None, "judge_skipped": "n/a"}
    return {"judge": {"verdict": verdict, "rationale": "", "model": "m", "item_id": "i"}}


def test_summary_pass_rate_excludes_errors_and_not_applicable():
    rows = [_row(v) for v in ["pass", "pass", "fail", "error", "not_applicable", None, None]]
    s = summarize_judge(rows, enabled=True, model="m")

    assert s["applicable_cases"] == 5
    assert s["counts"] == {"pass": 2, "fail": 1, "not_applicable": 1, "error": 1}
    assert s["n"] == 3
    assert s["pass_rate"] == pytest.approx(2 / 3)
    assert s["skipped_cases"] == 2


def test_summary_with_nothing_scored_has_no_rate():
    s = summarize_judge([_row("error"), _row(None)], enabled=True, model="m")
    assert s["n"] == 0
    assert s["pass_rate"] is None


def test_summary_when_disabled():
    s = summarize_judge([_row(None)], enabled=False, model="m")
    assert s["enabled"] is False
    assert s["n"] == 0
    assert s["pass_rate"] is None


# --- --no-judge end to end --------------------------------------------------------------


def test_no_judge_flag_never_builds_a_judge_client(monkeypatch, tmp_path):
    import eval.run as run

    cases = tmp_path / "cases.yaml"
    cases.write_text(yaml.safe_dump([OWN_BALANCE]), encoding="utf-8")
    monkeypatch.setattr(run, "make_client", lambda: agent_client())

    def no_judge_client():
        raise AssertionError("--no-judge must not build a judge client")

    monkeypatch.setattr(run, "make_judge_client", no_judge_client)
    monkeypatch.chdir(tmp_path)

    assert main(["--cases", str(cases), "--no-judge", "--no-write", "--workers", "1"]) == 0
