"""Tests for the Gemini-compatible schema sanitization and tool table."""

from __future__ import annotations

import json

from gwb.server.app import TOOLS
from gwb.server.schema import sanitize

# The 12-tool contract (task brief §2.2): parameter names (exact casing)
# and the required list per tool.  toolSummary, code, yield_time_ms and
# execution_id are lower-case, every other parameter is PascalCase.
EXPECTED: dict[str, tuple[list[str], list[str]]] = {
    "read_file": (["Path", "StartLine", "EndLine", "ByteOffset"], ["Path"]),
    "write_file": (
        ["Path", "Content", "Overwrite", "Append", "Confirm", "ArtifactMetadata"],
        ["Path", "Content"],
    ),
    "edit_file": (
        ["Path", "Target", "Replacement", "ReplaceAll", "Confirm", "ArtifactMetadata"],
        ["Path", "Target", "Replacement"],
    ),
    "list_dir": (["Path"], ["Path"]),
    "grep_search": (["Path", "Query", "CaseInsensitive", "IsRegex"], ["Path", "Query"]),
    "find_by_name": (["Path", "Pattern"], ["Path", "Pattern"]),
    "run_command": (
        ["CommandLine", "toolSummary", "WaitMsBeforeAsync", "IsDaemon", "Confirm"],
        ["CommandLine", "toolSummary"],
    ),
    "manage_task": (["Action", "TaskId", "Input"], ["Action"]),
    "execute": (["code", "yield_time_ms"], ["code"]),
    "poll_execution": (["execution_id", "yield_time_ms"], ["execution_id"]),
    "cancel_execution": (["execution_id"], ["execution_id"]),
    "server_info": ([], []),
    "read_files": (["Paths"], ["Paths"]),
    "project_summary": (
        ["Path", "MaxDepth", "MaxEntries", "IncludeOutline", "IncludeMemory"],
        ["Path"],
    ),
    "code_outline": (["Path"], ["Path"]),
    "apply_patch": (["Patches", "Confirm"], ["Patches"]),
    "memory_read": (["Workspace", "Query", "SearchScope", "Limit"], []),
    "memory_update": (["Workspace", "Section", "Content", "ChangedFiles"], ["Section", "Content"]),
    "desktop_snapshot": (["MaxWidth", "Quality", "IncludeWindows"], []),
    "desktop_act": (
        ["Action", "X", "Y", "Text", "Keys", "WindowTitle", "Delta", "Clear", "PressEnter", "WaitMs", "CaptureAfter", "Steps"],
        [],
    ),
    "browser_inspect": (["SpaceName", "CdpUrl", "TabIndex", "Url", "Screenshot", "LaunchEdge", "IncludeConsole", "IncludeNetwork", "IncludeStorage", "ListenMs"], []),
    "browser_act": (
        ["SpaceName", "CdpUrl", "TabIndex", "LaunchEdge", "CaptureAfter", "Action", "Url", "Selector", "Text", "Placeholder", "Label", "FilePaths", "Keys", "X", "Y", "Clear", "PressEnter", "WaitMs", "Steps"],
        [],
    ),
    "schedule_task": (
        ["Action", "Name", "Command", "Schedule", "StartTime", "Modifier", "Prompt", "ContextCommand", "Files", "ReportDir", "SpaceName", "CdpUrl", "LaunchEdge"],
        ["Action"],
    ),
    "rules_skills": (["Action", "Kind", "Name"], ["Action"]),
    "mcp_bridge": (["Action", "Server", "Tool", "Arguments", "TimeoutSec"], ["Action"]),
    "web_fetch": (["Url", "Method", "Body", "BypassProxy", "SaveTo", "MaxChars", "TimeoutSec"], ["Url"]),
    "notify_user": (["Title", "Body", "Channel", "Url"], ["Title", "Body"]),
    "gemini_web_agents": (
        [
            "Action",
            "ParentSession",
            "Tasks",
            "ChatId",
            "Url",
            "NewChat",
            "TabIndex",
            "Prompt",
            "Files",
            "TimeoutSec",
            "CloseAfter",
            "CleanupExtraTabs",
            "AutoRename",
            "DeleteAfter",
            "CloseExtraTabs",
            "DeleteChats",
            "OnlyRegistered",
            "MatchSuffix",
            "ChatIds",
            "EnableMcp",
            "DelaySec",
            "SpaceName",
            "CdpUrl",
            "LaunchEdge",
        ],
        ["Action"],
    ),
    "git_worktree": (
        ["Action", "RepoPath", "Name", "BaseRef", "AutoCommit", "CommitMessage"],
        ["Action", "RepoPath"],
    ),
    "autopilot_run": (
        ["Action", "Steps", "Workdir", "StopOnError", "Background", "NotifyOnDone", "RunId"],
        ["Action"],
    ),
    "dual_pipeline": (
        ["Action", "RepoPath", "TaskName", "Goal", "ExecutorMode", "InitialSteps", "VerifyCommand", "MaxRounds", "MinIntervalSec", "ReviewWithNewTab", "Background", "PipelineId", "CommitMessage", "SpaceName", "CdpUrl", "LaunchEdge"],
        ["Action"],
    ),
    "goal_loop": (
        ["Action", "Name", "Goal", "Workdir", "CheckCommand", "SuccessPattern", "TargetChatId", "ContinuePrompt", "CooldownSec", "MaxRounds", "RefreshEveryRounds", "StagnationLimit", "DeleteOldOnRefresh", "NotifyOnDone", "Background", "GoalId", "EnableMcp", "SpaceName", "CdpUrl", "LaunchEdge"],
        ["Action"],
    ),
    "task_watcher": (
        ["Action", "Name", "TargetType", "TargetId", "CallbackMode", "MainChatId", "NextInstruction", "CheckCommand", "Workdir", "WatchPath", "HealthUrl", "Host", "Port", "FailThreshold", "PollIntervalSec", "TimeoutSec", "Background", "WatcherId", "SpaceName", "CdpUrl", "LaunchEdge"],
        ["Action"],
    ),
    "swarm_board": (
        ["Action", "SwarmId", "Goal", "WorkDir", "Members", "Sender", "Message", "MinIntervalSec", "MaxTurns", "MainChatId", "EnableMcp", "Background", "Limit", "CloseExtraTabs", "DeleteChats", "SpaceName", "CdpUrl", "LaunchEdge"],
        ["Action"],
    ),
    "workspace_checkpoint": (
        ["Action", "Path", "Name", "MaxFileMB"],
        ["Action", "Path"],
    ),
}


def test_drops_metadata_keys():
    node = {
        "type": "string",
        "title": "Path",
        "format": "uri",
        "examples": ["a"],
        "x-foo": 1,
    }
    assert sanitize(node) == {"type": "string"}


def test_collapses_null_union():
    node = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert sanitize(node) == {"type": "string"}


def test_null_union_prunes_required():
    node = {
        "type": "object",
        "properties": {"a": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
        "required": ["a"],
    }
    out = sanitize(node)
    assert out["properties"]["a"] == {"type": "integer"}
    assert out["required"] == []


def test_multi_branch_union_is_kept():
    node = {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    assert sanitize(node) == {"anyOf": [{"type": "string"}, {"type": "integer"}]}


def test_inlines_defs_and_refs():
    node = {
        "$defs": {"M": {"type": "object"}},
        "properties": {"m": {"$ref": "#/$defs/M"}},
    }
    out = sanitize(node)
    assert out["properties"]["m"] == {"type": "object"}
    dumped = json.dumps(out)
    assert "$defs" not in dumped
    assert "$ref" not in dumped


def test_tools_are_gemini_clean():
    assert [tool["name"] for tool in TOOLS] == list(EXPECTED)
    for tool in TOOLS:
        schema = sanitize(tool["input_schema"])
        dumped = json.dumps(schema)
        banned_keys = ("anyOf", "oneOf", "$ref", "title", "format", "additionalProperties")
        for banned in banned_keys:
            assert f'"{banned}"' not in dumped, (tool["name"], banned)
        params, required = EXPECTED[tool["name"]]
        assert sorted(schema["properties"]) == sorted(params), tool["name"]
        assert schema["required"] == required, tool["name"]


def test_artifact_metadata_collapses_and_stays_optional():
    for name in ("write_file", "edit_file"):
        tool = next(t for t in TOOLS if t["name"] == name)
        assert "anyOf" in json.dumps(tool["input_schema"]), name
        schema = sanitize(tool["input_schema"])
        assert schema["properties"]["ArtifactMetadata"] == {"type": "object"}, name
        assert "ArtifactMetadata" not in schema["required"], name


def test_orchestration_tool_descriptions_document_ego_default_and_cdp_fallback():
    by_name = {t["name"]: t for t in TOOLS}
    for name in (
        "gemini_web_agents",
        "swarm_board",
        "dual_pipeline",
        "goal_loop",
        "task_watcher",
        "schedule_task",
    ):
        desc = by_name[name]["description"]
        assert "ego-browser" in desc, name
        assert "CdpUrl" in desc, name
        assert "SpaceName" in by_name[name]["input_schema"]["properties"], name
