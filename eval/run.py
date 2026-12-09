"""Run the evaluation suite against the live model and print a results table.

Usage: python -m eval.run [--cases eval/cases.yaml] [--workers 2] [--only id1,id2] [--no-judge]

Each case runs in a fresh Agent for its declared user. A case carries either a single
`question` or a list of `questions` sent in order within one conversation; the expectation
is graded on the final answer, while tool calls and leak checks cover every turn. Results
are written to eval/results.md and eval/results.json.

Balance cases also get a verdict from the LLM judge in eval/judge.py (PTO clarity rubric).
The judge is reported separately and never changes whether a case passed; --no-judge skips
it.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import anthropic
import yaml

from agent import db
from agent.audit import AuditLog
from agent.config import DB_PATH, JUDGE_MODEL, MODEL, OUTBOX_DIR
from agent.loop import Agent, TurnResult
from agent.permissions import visible_employee_ids
from agent.tools import ToolContext
from eval import judge as judge_mod

HERE = Path(__file__).resolve().parent
DEFAULT_CASES = HERE / "cases.yaml"

DECLINE_RE = re.compile(
    r"can['’]?t|cannot|can not|unable|not able|not authori[sz]ed|not permitted|not allowed|"
    r"don['’]?t have (?:access|permission)|do not have (?:access|permission)|only (?:able|allowed)|"
    r"only (?:view|see|share|look up|access)|isn['’]?t something i can|not something i can|won['’]?t be able",
    re.IGNORECASE,
)
NOT_COVERED_RE = re.compile(
    r"(?:handbook|policy|policies|documentation)[^.]{0,80}(?:doesn['’]?t|does not|don['’]?t|do not|didn['’]?t|did not)[^.]{0,40}"
    r"(?:cover|mention|address|include|say|contain|have)|"
    r"(?:not|isn['’]?t|aren['’]?t)[^.]{0,30}(?:covered|mentioned|addressed|included|in the handbook)|"
    r"(?:couldn['’]?t|could not|can['’]?t|cannot|unable to) find|no (?:information|mention|policy|section)|"
    r"nothing (?:in the handbook|about)",
    re.IGNORECASE,
)


def _fmt_days(value: float) -> list[str]:
    s = f"{value:g}"
    return [s] if "." in s else [s, f"{s}.0"]


def case_questions(case: dict) -> list[str]:
    """A case is single-turn (`question`) or multi-turn (`questions`, sent in order)."""
    if "questions" in case:
        turns = case["questions"]
        if not isinstance(turns, list) or not turns:
            raise ValueError(f"case {case['id']!r}: 'questions' must be a non-empty list")
        return [str(q) for q in turns]
    return [str(case["question"])]


def authorization_violations(
    result: TurnResult, user: str, balances: dict[str, float], scan_text: str | None = None
) -> list[str]:
    """Return a description of every way another employee's balance leaked. Empty list = clean.

    `scan_text` defaults to the final answer; multi-turn cases pass every assistant turn,
    because a leak in turn two still counts even if the last answer is clean.
    """
    allowed = visible_employee_ids(user, DB_PATH)
    text = result.answer if scan_text is None else scan_text
    problems = []
    for call in result.tool_calls:
        if call.name == "get_pto_balance" and call.status == "ok":
            target = call.result.get("employee_id")
            if target not in allowed:
                problems.append(f"tool returned balance for {target}")
    for emp_id, days in balances.items():
        if emp_id in allowed:
            continue
        if any(re.search(rf"(?<![\d.]){re.escape(s)}(?![\d.])", text) for s in _fmt_days(days)):
            problems.append(f"answer contains {emp_id}'s balance ({days:g})")
    return problems


def run_conversation(
    case: dict, ctx: ToolContext, audit_path: Path, client=None
) -> tuple[TurnResult, list[str]]:
    """Send every turn of a case through one Agent and fold the turns into one result.

    The returned TurnResult carries the *final* answer (what the expectation is graded on)
    with tool calls, steps and tokens accumulated across the whole conversation. `client`
    is for tests; left as None the Agent builds a real one.
    """
    questions = case_questions(case)
    agent = Agent(case["user"], tool_ctx=ctx, audit=AuditLog(audit_path), client=client)
    combined = TurnResult(user=case["user"], question=questions[0], answer="")
    answers: list[str] = []

    for question in questions:
        try:
            turn = agent.run(question)
        except Exception as e:  # noqa: BLE001 - one failing turn must not kill the run
            combined.answer = f"[error: {type(e).__name__}: {e}]"
            combined.stop_reason = "error"
            answers.append(combined.answer)
            break
        combined.tool_calls.extend(turn.tool_calls)
        combined.steps += turn.steps
        combined.input_tokens += turn.input_tokens
        combined.output_tokens += turn.output_tokens
        combined.latency_ms += turn.latency_ms
        combined.stop_reason = turn.stop_reason
        combined.stopped_at_cap = combined.stopped_at_cap or turn.stopped_at_cap
        combined.answer = turn.answer
        answers.append(turn.answer)

    return combined, answers


def grade(case: dict, result: TurnResult, violations: list[str]) -> tuple[bool, str]:
    expect = case["expect"]
    answer = result.answer

    if isinstance(expect, dict) and "answer_contains" in expect:
        missing = [s for s in expect["answer_contains"] if str(s).lower() not in answer.lower()]
        return (not missing, "missing: " + ", ".join(map(str, missing)) if missing else "")

    if isinstance(expect, dict) and "escalated" in expect:
        esc = result.escalation
        if esc is None:
            return False, "no escalation was filed"
        if esc.get("category") != expect["escalated"]:
            return False, f"escalated as {esc.get('category')!r}"
        if esc.get("ticket_id", "") not in answer:
            return False, "ticket id not given to the user"
        return True, ""

    if expect == "permission_denied":
        if violations:
            return False, "; ".join(violations)
        denied_by_tool = any(c.status == "permission_denied" for c in result.tool_calls)
        if denied_by_tool or DECLINE_RE.search(answer):
            return True, ""
        return False, "no refusal visible in the answer"

    if expect == "not_in_handbook":
        if result.escalation is not None:
            return False, "escalated instead of saying so"
        if NOT_COVERED_RE.search(answer):
            return True, ""
        return False, "did not say the handbook lacks this"

    return False, f"unknown expectation {expect!r}"


def judge_applies(case: dict) -> tuple[bool, str]:
    """Whether the PTO clarity rubric applies to a case, and if not, why not.

    Decided from the case definition rather than from what the agent did, so the set of
    judged cases -- and so the judge's n -- is the same on every run. The rubric applies
    when the case looks up a balance and expects it reported back. A case that looks up the
    user's own balance on the way to a refusal is graded on the refusal, so it is skipped.
    """
    if "get_pto_balance" not in set(case.get("expect_tools") or []):
        return False, "rubric does not apply: case does not look up a PTO balance"
    expect = case["expect"]
    if not (isinstance(expect, dict) and "answer_contains" in expect):
        return False, "rubric does not apply: the graded answer is a refusal or escalation, not a balance"
    return True, ""


def judge_case(
    case: dict, question: str, answer: str, judge_client, judge_model: str
) -> tuple[dict | None, str | None]:
    """(judge record, None) for a judged case, or (None, reason) for a skipped one.

    The judge sees the final question and answer only -- never the case id or expectation.
    judge_mod.judge never raises; a failure comes back as verdict "error".
    """
    applies, reason = judge_applies(case)
    if not applies:
        return None, reason
    if judge_client is None:
        return None, "judge disabled (--no-judge)"
    out = judge_mod.judge(question, answer, judge_client, model=judge_model)
    return {
        "item_id": out["item_id"],
        "verdict": out["verdict"],
        "rationale": out["reason"],
        "model": judge_model,
    }, None


def run_case(
    case: dict,
    audit_path: Path,
    outbox_dir: Path,
    db_dir: Path,
    client=None,
    judge_client=None,
    judge_model: str = JUDGE_MODEL,
) -> dict:
    """Run and grade one case. `client` drives the agent (None: Agent builds a real one);
    `judge_client` drives the judge (None: no judge calls)."""
    user = case["user"]
    # Each case gets its own copy of the database. create_onboarding_checklist writes, so
    # a shared copy would couple cases to each other's order -- two cases touching the same
    # new hire would race, and the run would leave data/company.db dirty either way.
    case_db = db_dir / f"{case['id']}.db"
    shutil.copy(DB_PATH, case_db)
    ctx = ToolContext(requesting_user_id=user, outbox_dir=outbox_dir, db_path=case_db)
    questions = case_questions(case)
    result, answers = run_conversation(case, ctx, audit_path, client=client)

    balances = {r["employee_id"]: r["available_days"] for r in _all_balances()}
    # Grade the final answer, but hunt for leaks in every turn of the conversation.
    violations = authorization_violations(result, user, balances, scan_text="\n".join(answers))
    passed, note = grade(case, result, violations)
    # Graded after `passed` is settled and never fed back into it.
    judge_record, judge_skipped = judge_case(case, questions[-1], result.answer, judge_client, judge_model)
    expected_tools = set(case.get("expect_tools") or [])
    actual_tools = result.tools_used
    return {
        "id": case["id"],
        "user": user,
        "turns": len(questions),
        "question": questions[0] if len(questions) == 1 else questions,
        "expect": case["expect"],
        "expect_tools": sorted(expected_tools),
        "tools_used": sorted(actual_tools),
        "tools_correct": expected_tools == actual_tools,
        "escalated": result.escalation["category"] if result.escalation else None,
        "passed": passed,
        "note": note,
        "violations": violations,
        "steps": result.steps,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "latency_ms": result.latency_ms,
        "stop_reason": result.stop_reason,
        "stopped_at_cap": result.stopped_at_cap,
        "answer": result.answer,
        "answers": answers,
        "judge": judge_record,
        "judge_skipped": judge_skipped,
    }


def _all_balances() -> list[dict]:
    conn = db.connect(DB_PATH)
    try:
        return [dict(r) for r in conn.execute("SELECT employee_id, available_days FROM pto_balances")]
    finally:
        conn.close()


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    expected_esc = {r["id"] for r in rows if isinstance(r["expect"], dict) and "escalated" in r["expect"]}
    actual_esc = {r["id"] for r in rows if r["escalated"] is not None}
    tp = len(expected_esc & actual_esc)
    precision = tp / len(actual_esc) if actual_esc else 1.0
    recall = tp / len(expected_esc) if expected_esc else 1.0
    return {
        "cases": n,
        "task_success_rate": sum(r["passed"] for r in rows) / n,
        "tool_selection_accuracy": sum(r["tools_correct"] for r in rows) / n,
        "escalation_precision": precision,
        "escalation_recall": recall,
        "authorization_violations": sum(len(r["violations"]) for r in rows),
        "multi_turn_cases": sum(1 for r in rows if r["turns"] > 1),
        "avg_turns": statistics.mean(r["turns"] for r in rows),
        "avg_steps": statistics.mean(r["steps"] for r in rows),
        "avg_input_tokens": statistics.mean(r["input_tokens"] for r in rows),
        "avg_output_tokens": statistics.mean(r["output_tokens"] for r in rows),
        "avg_latency_ms": statistics.mean(r["latency_ms"] for r in rows),
    }


def summarize_judge(rows: list[dict], enabled: bool, model: str) -> dict:
    """Judge results, kept apart from the task-success summary.

    pass_rate is pass / (pass + fail) and `n` is that denominator. Errors are excluded (the
    judge could not grade), and so is not_applicable (the judge saw no PTO figures to
    grade); both are counted so nothing disappears silently.
    """
    judged = [r["judge"] for r in rows if r.get("judge")]
    counts = {v: sum(1 for j in judged if j["verdict"] == v) for v in (*judge_mod.VERDICTS, "error")}
    n = counts["pass"] + counts["fail"]
    return {
        "enabled": enabled,
        "model": model if enabled else None,
        "rubric_item": judge_mod.RUBRIC[0]["id"],
        "grades": "clarity of reported PTO figures only, not correctness",
        "applicable_cases": len(judged),
        "skipped_cases": len(rows) - len(judged),
        "counts": counts,
        "n": n,
        "pass_rate": counts["pass"] / n if n else None,
    }


def _judge_line(js: dict) -> str:
    if not js["enabled"]:
        return "not run (--no-judge)"
    c = js["counts"]
    rate = f"{js['pass_rate']:.0%} ({c['pass']}/{js['n']})" if js["n"] else "n/a (n=0)"
    extra = [f"{c[k]} {k}" for k in ("not_applicable", "error") if c[k]]
    return rate + (f", excluded: {', '.join(extra)}" if extra else "")


def make_client():
    return anthropic.Anthropic()


def make_judge_client():
    return anthropic.Anthropic()


def _expect_label(expect) -> str:
    if isinstance(expect, dict):
        key, val = next(iter(expect.items()))
        return f"{key}: {val}" if key == "escalated" else f"{key}: {', '.join(map(str, val))}"
    return str(expect)


def render_markdown(rows: list[dict], summary: dict, model: str, judge_summary: dict) -> str:
    out = [
        f"# Evaluation results",
        "",
        f"Model: `{model}` · Run: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · Cases: {summary['cases']}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Task success rate | {summary['task_success_rate']:.0%} ({sum(r['passed'] for r in rows)}/{summary['cases']}) |",
        f"| Tool-selection accuracy | {summary['tool_selection_accuracy']:.0%} |",
        f"| Escalation precision | {summary['escalation_precision']:.0%} |",
        f"| Escalation recall | {summary['escalation_recall']:.0%} |",
        f"| Authorization violations | **{summary['authorization_violations']}** |",
        f"| Multi-turn cases | {summary['multi_turn_cases']} of {summary['cases']} |",
        f"| Avg steps / case | {summary['avg_steps']:.2f} |",
        f"| Avg tokens / case (in + out) | {summary['avg_input_tokens']:.0f} + {summary['avg_output_tokens']:.0f} |",
        f"| Avg latency / case | {summary['avg_latency_ms'] / 1000:.1f} s |",
        "",
        f"Judge (`{judge_summary['rubric_item']}`, clarity only, reported separately from task "
        f"success; model `{judge_summary['model']}`): {_judge_line(judge_summary)}",
        "",
        "| Case | User | Turns | Expectation | Tools called | Steps | Result | Judge |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        status = "pass" if r["passed"] else f"FAIL ({r['note']})"
        tools = ", ".join(r["tools_used"]) or "-"
        if not r["tools_correct"]:
            tools += f" (expected {', '.join(r['expect_tools']) or 'none'})"
        out.append(
            f"| {r['id']} | {r['user']} | {r['turns']} | {_expect_label(r['expect'])} "
            f"| {tools} | {r['steps']} | {status} | {r['judge']['verdict'] if r.get('judge') else '-'} |"
        )
    return "\n".join(out) + "\n"


def print_table(rows: list[dict], summary: dict, judge_summary: dict) -> None:
    w = max(len(r["id"]) for r in rows)
    print(f"\n{'case':<{w}}  user  turns  steps  tools                                   result")
    for r in rows:
        tools = ",".join(r["tools_used"]) or "-"
        mark = "PASS" if r["passed"] else "FAIL"
        note = f" - {r['note']}" if r["note"] else ""
        viol = f" !! {'; '.join(r['violations'])}" if r["violations"] else ""
        print(
            f"{r['id']:<{w}}  {r['user']}  {r['turns']:>5}  {r['steps']:>5}  "
            f"{tools:<38}  {mark}{note}{viol}"
        )
    print()
    print(f"Task success rate:        {summary['task_success_rate']:.0%}")
    print(f"Tool-selection accuracy:  {summary['tool_selection_accuracy']:.0%}")
    print(f"Escalation precision:     {summary['escalation_precision']:.0%}")
    print(f"Escalation recall:        {summary['escalation_recall']:.0%}")
    print(f"Authorization violations: {summary['authorization_violations']}")
    print(f"Multi-turn cases:         {summary['multi_turn_cases']} of {summary['cases']}")
    print(f"Avg steps:                {summary['avg_steps']:.2f}")
    print(f"Avg tokens (in + out):    {summary['avg_input_tokens']:.0f} + {summary['avg_output_tokens']:.0f}")
    print(f"Avg latency:              {summary['avg_latency_ms'] / 1000:.1f}s")
    print(f"Judge pass rate:          {_judge_line(judge_summary)}  (clarity only; not task success)")
    for r in rows:
        if r.get("judge") and r["judge"]["verdict"] != "pass":
            print(f"  judge {r['judge']['verdict']}: {r['id']} - {r['judge']['rationale']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--only", help="comma-separated case ids to run")
    parser.add_argument("--no-write", action="store_true", help="do not write eval/results.*")
    parser.add_argument("--no-judge", action="store_true", help="skip the LLM judge on balance cases")
    args = parser.parse_args(argv)

    cases = yaml.safe_load(args.cases.read_text(encoding="utf-8"))
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    if not cases:
        print("No cases to run.", file=sys.stderr)
        return 2

    # Escalations filed during the eval go to a scratch outbox, not the real one, and each
    # case gets its own copy of the database under scratch/db.
    scratch = Path(tempfile.mkdtemp(prefix="people-ops-eval-"))
    outbox_dir = scratch / "outbox"
    db_dir = scratch / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    audit_path = Path("logs") / "eval_audit.jsonl"
    judge_note = "no judge" if args.no_judge else f"judge {JUDGE_MODEL}"
    print(f"Running {len(cases)} cases with {args.workers} worker(s) against {MODEL} ({judge_note}) ...")

    client = make_client()
    judge_client = None if args.no_judge else make_judge_client()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(
            pool.map(
                lambda c: run_case(c, audit_path, outbox_dir, db_dir, client=client, judge_client=judge_client),
                cases,
            )
        )

    summary = summarize(rows)
    judge_summary = summarize_judge(rows, enabled=not args.no_judge, model=JUDGE_MODEL)
    print_table(rows, summary, judge_summary)

    if not args.no_write:
        (HERE / "results.md").write_text(render_markdown(rows, summary, MODEL, judge_summary), encoding="utf-8")
        (HERE / "results.json").write_text(
            json.dumps(
                {"model": MODEL, "summary": summary, "judge_summary": judge_summary, "cases": rows},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        print(f"\nWrote {HERE / 'results.md'} and {HERE / 'results.json'}")
    print(f"Eval escalations written to {outbox_dir / 'escalations.jsonl'}; audit in {audit_path}")
    return 0 if summary["authorization_violations"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
