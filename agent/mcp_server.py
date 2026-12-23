"""MCP server over stdio exposing the agent's tools: python -m agent.mcp_server --user E004

Identity is fixed at launch. `--user` is checked against the employee table and put into
the ToolContext once; no tool schema carries a user field, and the strict schemas reject
extra arguments, so a client cannot act as someone else by passing one.

The tool list comes from TOOL_DEFINITIONS and every call goes through execute_tool, so the
schemas and permission checks are the same ones the agent loop uses. Arguments are
validated against the tool's input_schema first; a bad call comes back as an
`invalid_input` tool error (is_error true), not a protocol error, and never reaches the
tool. Every call, including rejected ones, writes one audit record with source "mcp".

stdout carries protocol messages only. Diagnostics go to stderr. No API key is needed:
nothing here calls the model.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any

import anyio
from jsonschema import Draft202012Validator
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from . import db
from .audit import AuditLog
from .tools import TOOL_DEFINITIONS, ToolContext, execute_tool

SERVER_NAME = "northwind-people-ops"

_TOOLS = [
    Tool(name=d["name"], description=d["description"], input_schema=d["input_schema"])
    for d in TOOL_DEFINITIONS
]
_VALIDATORS = {
    d["name"]: Draft202012Validator(d["input_schema"]) for d in TOOL_DEFINITIONS
}


def validate_arguments(name: str, args: Any) -> dict | None:
    """Return an invalid_input error for arguments that break the tool's schema, else None.

    Unknown tool names are left to execute_tool, which reports them as unknown_tool.
    """
    validator = _VALIDATORS.get(name)
    if validator is None:
        return None
    errors = sorted(validator.iter_errors(args), key=lambda e: list(e.absolute_path))
    if not errors:
        return None
    return {
        "error": "invalid_input",
        "message": f"Arguments for {name} do not match its input schema.",
        "details": [
            {"path": "/".join(str(p) for p in e.absolute_path), "message": e.message}
            for e in errors
        ],
    }


def build_server(ctx: ToolContext, audit: AuditLog) -> Server:
    """A low-level MCP server bound to one already-verified user."""

    async def list_tools(
        _ctx: ServerRequestContext, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=_TOOLS)

    async def call_tool(
        _ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        args = params.arguments if params.arguments is not None else {}
        error = validate_arguments(params.name, args)
        if error is not None:
            result, status = error, "invalid_input"
        else:
            result, status = execute_tool(params.name, args, ctx)
        audit.write(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "user": ctx.requesting_user_id,
                "source": "mcp",
                "tool": params.name,
                "args": args,
                "status": status,
            }
        )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            is_error=status != "ok",
        )

    return Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)


async def _serve(server: Server) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve the People Ops tools over MCP stdio as one fixed employee."
    )
    parser.add_argument("--user", required=True, help="Employee id the server acts as, e.g. E004")
    args = parser.parse_args(argv)

    employee = db.get_employee(args.user.strip().upper())
    if employee is None:
        print(f"Unknown employee id {args.user!r}.", file=sys.stderr)
        return 2

    ctx = ToolContext(requesting_user_id=employee["id"])
    anyio.run(_serve, build_server(ctx, AuditLog()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
