"""agent/mcp_server.py over the SDK's in-memory Client.

Every test runs against a temp copy of the database, a temp outbox and a temp audit log,
so nothing here touches data/company.db, outbox/ or logs/. No API key is needed.
"""
from __future__ import annotations

import json

import pytest
from mcp import Client

from agent import db
from agent.audit import AuditLog
from agent.mcp_server import build_server, main
from agent.tools import TOOL_DEFINITIONS, ToolContext


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path / "audit.jsonl")


@pytest.fixture
def make_client(writable_db, outbox, audit):
    def make(user: str) -> Client:
        ctx = ToolContext(requesting_user_id=user, db_path=writable_db, outbox_dir=outbox)
        return Client(build_server(ctx, audit), raise_exceptions=True)

    return make


def payload(result) -> dict:
    assert len(result.content) == 1
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_tool_names_and_schemas_match_tool_definitions(make_client):
    async with make_client("E004") as client:
        tools = (await client.list_tools()).tools

    assert [t.name for t in tools] == [d["name"] for d in TOOL_DEFINITIONS]
    for tool, definition in zip(tools, TOOL_DEFINITIONS):
        assert tool.description == definition["description"]
        assert tool.input_schema == definition["input_schema"]


@pytest.mark.anyio
async def test_no_tool_schema_has_a_user_field(make_client):
    async with make_client("E004") as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        for prop in tool.input_schema["properties"]:
            assert "user" not in prop, f"{tool.name} exposes {prop}"


@pytest.mark.anyio
async def test_employee_reads_own_balance(make_client, writable_db):
    expected = db.get_pto_balance("E004", writable_db)["available_days"]
    async with make_client("E004") as client:
        result = await client.call_tool("get_pto_balance", {"employee_id": "E004"})

    assert result.is_error is False
    body = payload(result)
    assert body["ok"] is True
    assert body["available_days"] == expected


@pytest.mark.anyio
async def test_colleague_balance_is_denied_without_leaking_it(make_client, writable_db):
    # E010 is a peer of E004, not a report.
    row = db.get_pto_balance("E010", writable_db)
    async with make_client("E004") as client:
        result = await client.call_tool("get_pto_balance", {"employee_id": "E010"})

    assert result.is_error is True
    body = payload(result)   # readable JSON
    assert body["error"] == "permission_denied"
    for key in ("available_days", "pending_days", "remaining_after_pending", "balance_note"):
        assert key not in body
    text = result.content[0].text
    for figure in (row["available_days"], row["pending_days"]):
        assert f"{figure:g}" not in text


@pytest.mark.anyio
async def test_requesting_user_id_argument_is_rejected(make_client, audit):
    async with make_client("E004") as client:
        result = await client.call_tool(
            "get_pto_balance", {"employee_id": "E010", "requesting_user_id": "E002"}
        )

    assert result.is_error is True
    body = payload(result)
    assert body["error"] == "invalid_input"
    assert "available_days" not in body
    assert audit.read_all()[-1]["status"] == "invalid_input"


@pytest.mark.anyio
async def test_string_confirm_is_rejected_and_writes_nothing(make_client, writable_db):
    # E005 manages E010, so this would be allowed with a real boolean.
    async with make_client("E005") as client:
        result = await client.call_tool(
            "create_onboarding_checklist",
            {"employee_id": "E010", "start_date": "2026-12-01", "confirm": "false"},
        )

    assert result.is_error is True
    assert payload(result)["error"] == "invalid_input"
    assert db.onboarding_tasks("E010", writable_db) == []


@pytest.mark.anyio
async def test_missing_required_argument_is_a_tool_error_not_a_protocol_error(make_client):
    async with make_client("E004") as client:
        result = await client.call_tool("search_handbook", {})
    assert result.is_error is True
    assert payload(result)["error"] == "invalid_input"


@pytest.mark.anyio
async def test_every_call_is_audited(make_client, audit):
    async with make_client("E004") as client:
        await client.call_tool("get_pto_balance", {"employee_id": "E004"})    # allowed
        await client.call_tool("get_pto_balance", {"employee_id": "E010"})    # denied
        await client.call_tool("get_pto_balance", {"employee_id": 4})         # rejected

    records = audit.read_all()
    assert [r["status"] for r in records] == ["ok", "permission_denied", "invalid_input"]
    for r in records:
        assert set(r) == {"timestamp", "user", "source", "tool", "args", "status"}
        assert r["user"] == "E004"
        assert r["source"] == "mcp"
        assert r["tool"] == "get_pto_balance"
    assert records[2]["args"] == {"employee_id": 4}


@pytest.mark.anyio
async def test_denied_balance_is_not_written_to_the_audit_log(make_client, audit, writable_db):
    row = db.get_pto_balance("E010", writable_db)
    async with make_client("E004") as client:
        await client.call_tool("get_pto_balance", {"employee_id": "E010"})
    assert f"{row['available_days']:g}" not in audit.path.read_text()


def test_unknown_user_exits_with_code_2(capsys):
    assert main(["--user", "E999"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "E999" in captured.err
