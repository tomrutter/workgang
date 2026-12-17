"""Contract test: every part of the Claude Agent SDK that Workgang relies on.

If an SDK upgrade renames or removes something here, this file fails with a precise message
instead of Workgang breaking at runtime. The weekly "SDK canary" CI job runs it against the newest
SDK release, so you hear about a breaking change before you upgrade the pin in pyproject.toml.
"""
import asyncio
import dataclasses
import inspect

import pytest

sdk = pytest.importorskip("claude_agent_sdk")


def fields(cls) -> set[str]:
    if dataclasses.is_dataclass(cls):
        return {f.name for f in dataclasses.fields(cls)}
    return set(getattr(cls, "__annotations__", {}))


def need(cls, *names):
    missing = set(names) - fields(cls)
    assert not missing, f"{cls.__name__} no longer has: {sorted(missing)}"


def test_exports():
    for name in ["ClaudeSDKClient", "ClaudeAgentOptions", "AssistantMessage", "UserMessage", "SystemMessage",
                 "ResultMessage", "RateLimitEvent", "TextBlock", "ThinkingBlock", "ToolUseBlock", "ToolResultBlock",
                 "PermissionResultAllow", "PermissionResultDeny", "HookMatcher", "tool", "create_sdk_mcp_server"]:
        assert hasattr(sdk, name), f"claude_agent_sdk no longer exports {name}"


def test_options():
    # every keyword ClaudeRunner passes to ClaudeAgentOptions
    need(sdk.ClaudeAgentOptions, "cwd", "resume", "mcp_servers", "can_use_tool", "permission_mode", "system_prompt",
         "setting_sources", "hooks", "model", "cli_path", "max_budget_usd", "max_turns")
    opts = sdk.ClaudeAgentOptions(cwd=".", resume="x", permission_mode="default", setting_sources=["project"],
                                  system_prompt={"type": "preset", "preset": "claude_code", "append": "rules"},
                                  max_budget_usd=1.0, max_turns=2)
    assert opts.max_budget_usd == 1.0


def test_messages():
    need(sdk.ResultMessage, "subtype", "is_error", "num_turns", "session_id", "total_cost_usd", "result", "errors",
         "api_error_status")
    need(sdk.AssistantMessage, "content", "usage", "parent_tool_use_id")
    need(sdk.SystemMessage, "subtype", "data")
    need(sdk.RateLimitEvent, "rate_limit_info")
    need(sdk.ToolUseBlock, "id", "name", "input")
    need(sdk.ToolResultBlock, "tool_use_id", "content", "is_error")
    need(sdk.TextBlock, "text")
    info = fields(sdk.RateLimitInfo) if hasattr(sdk, "RateLimitInfo") else fields(sdk.types.RateLimitInfo)
    assert {"status", "resets_at"} <= info, "RateLimitInfo no longer has status/resets_at"


def test_budget_stop_subtype_is_documented():
    # Workgang treats ResultMessage.subtype == "error_max_budget_usd" as "stopped at its spending cap"
    src = inspect.getsource(sdk.types)
    assert "error_max_budget_usd" in src, "the budget-exceeded result subtype changed name"


def test_permission_results():
    allow = sdk.PermissionResultAllow(updated_input={"a": 1})
    deny = sdk.PermissionResultDeny(message="no", interrupt=True)
    assert allow.behavior == "allow" and allow.updated_input == {"a": 1}
    assert deny.behavior == "deny" and deny.interrupt is True


def test_client_methods():
    for m in ("query", "receive_response", "__aenter__", "__aexit__"):
        assert hasattr(sdk.ClaudeSDKClient, m), f"ClaudeSDKClient.{m} is gone"


def test_in_process_tools():
    @sdk.tool("echo", "Echo", {"type": "object", "properties": {"x": {"type": "string"}}})
    async def echo(args):
        return {"content": [{"type": "text", "text": args["x"]}]}

    server = sdk.create_sdk_mcp_server("workgang", tools=[echo])
    assert server is not None
    out = asyncio.run(echo.handler({"x": "hi"}))
    assert out["content"][0]["text"] == "hi"


def test_hook_matcher():
    async def noop(_i, _t, _c):
        return {"continue_": True}

    m = sdk.HookMatcher(matcher=None, hooks=[noop])
    assert m.hooks == [noop]


def test_workgang_builds_its_tools_and_options():
    from workgang.runner import Bridge
    from workgang.runner.claude import build_tools

    assert build_tools(Bridge()) is not None


def test_settings_allow_rules_skip_can_use_tool():
    """Why ClaudeRunner gates tools in a PreToolUse hook: the SDK documents that can_use_tool is not
    invoked for calls a settings `permissions.allow` rule permits, and that PreToolUse hooks see every
    call. If this wording goes away, re-check the precedence before relying on can_use_tool alone."""
    src = inspect.getsource(sdk.types)
    assert "``permissions.allow`` rules in settings" in src
    assert "To observe or gate *every* tool call regardless of permission rules, use a" in src
    assert {"hookEventName", "permissionDecision", "permissionDecisionReason"} <= \
        fields(sdk.types.PreToolUseHookSpecificOutput)
    assert {"continue_", "stopReason"} <= fields(sdk.types.SyncHookJSONOutput)
