"""MCP application assembly: tool table, instructions and server wiring.

Everything transport-independent lives here: the Gemini-compatible tool
definitions (``TOOLS``), the localized instruction templates
(``INSTRUCTIONS``) and the adapters that connect the SDK's low-level
:class:`~mcp.server.lowlevel.server.Server` to the dispatcher.  The HTTP
and stdio transports (Task 24) both start from :func:`build_server`, so
the two entrances behave identically.

The low-level ``Server`` is used deliberately (SDK 2.3 signature:
``Server(name, *, version=..., instructions=..., on_list_tools=...,
on_call_tool=...)``, result fields ``is_error``/``input_schema`` in
snake_case).  The high-level ``MCPServer``/``add_tool`` would wrap flat
arguments in ``{"args": {...}}``, which does not match the flat Gemini
parameter model, so it is not used.
"""

from __future__ import annotations

import importlib.metadata
from typing import Any

from mcp.server.lowlevel.server import Server
from mcp.types import (
    CallToolResult,
    ImageContent,
    ListToolsResult,
    TextContent,
    Tool,
    ToolAnnotations,
)

from gwb import __version__
from gwb.codemode.manager import ExecutionManager
from gwb.constants import (
    APP_NAME,
    FIND_MAX_HITS,
    GREP_MAX_HITS,
    INSTRUCTIONS_VERSION,
    LIST_DIR_MAX,
    PACKAGE,
    WAIT_MS_MAX,
    WAIT_MS_MIN,
)
from gwb.context import AppContext
from gwb.server.schema import sanitize
from gwb.tools import codemode_tools
from gwb.tools.dispatcher import Dispatcher, HANDLERS

SERVER_NAME = APP_NAME

#: Fallback when no installed distribution metadata can be found
#: (a frozen build, for instance).
_FALLBACK_VERSION = __version__


def version() -> str:
    """The server version from the installed distribution metadata.

    Both spellings are tried — the import name ``gwb`` and the
    distribution name ``gemini-win-bridge`` (what hatchling registers);
    a build without metadata falls back to the packaged constant.
    """
    for dist in (PACKAGE, APP_NAME):
        try:
            return importlib.metadata.version(dist)
        except importlib.metadata.PackageNotFoundError:
            continue
    return _FALLBACK_VERSION


# Tool parameter names, required flags and casing follow the published
# Gemini-compatible contract exactly (task brief §2.2): ``toolSummary``,
# ``code``, ``yield_time_ms`` and ``execution_id`` are lower-case, every
# other parameter is PascalCase.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": (
            "Read one file. Lines come back numbered ('<line>\\t<text>'); when a "
            "limit cuts the output short, the tail explains how to continue "
            "with StartLine/EndLine/ByteOffset. Small images are inlined as "
            "image content. For multiple files, use read_files or batch in 1 execute."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {
                    "type": "string",
                    "description": "Absolute Windows path of the file.",
                },
                "StartLine": {
                    "type": "integer",
                    "description": "First line to read (1-based).",
                },
                "EndLine": {
                    "type": "integer",
                    "description": "Last line to read (inclusive).",
                },
                "ByteOffset": {
                    "type": "integer",
                    "description": "Bytes to skip before reading (binary continuation).",
                },
            },
            "required": ["Path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write or append a file (Overwrite=true replaces existing).",
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {"type": "string"},
                "Content": {"type": "string"},
                "Overwrite": {"type": "boolean"},
                "Append": {"type": "boolean"},
                "Confirm": {"type": "boolean"},
                "ArtifactMetadata": {"anyOf": [{"type": "object"}, {"type": "null"}]},
            },
            "required": ["Path", "Content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace exact Target text in a file with Replacement. For multiple edits/files, use apply_patch or batch in 1 execute.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {"type": "string"},
                "Target": {"type": "string"},
                "Replacement": {"type": "string"},
                "ReplaceAll": {"type": "boolean"},
                "Confirm": {"type": "boolean"},
                "ArtifactMetadata": {"anyOf": [{"type": "object"}, {"type": "null"}]},
            },
            "required": ["Path", "Target", "Replacement"],
        },
    },
    {
        "name": "list_dir",
        "description": (
            "List one directory. Entry names carry a trailing '/' for "
            f"directories; at most {LIST_DIR_MAX} entries are returned."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {
                    "type": "string",
                    "description": "Absolute Windows path of the directory.",
                },
            },
            "required": ["Path"],
        },
    },
    {
        "name": "grep_search",
        "description": (
            "Search file contents under a path. Hits come back as "
            f"'file:line:text', at most {GREP_MAX_HITS} of them."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {
                    "type": "string",
                    "description": "Absolute Windows path where the search starts.",
                },
                "Query": {
                    "type": "string",
                    "description": "Text to find (or pattern with IsRegex).",
                },
                "CaseInsensitive": {
                    "type": "boolean",
                    "description": "Ignore letter case.",
                },
                "IsRegex": {
                    "type": "boolean",
                    "description": "Treat Query as a regular expression.",
                },
            },
            "required": ["Path", "Query"],
        },
    },
    {
        "name": "find_by_name",
        "description": (
            "Find files and directories by glob pattern under a path, "
            f"at most {FIND_MAX_HITS} hits."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {
                    "type": "string",
                    "description": "Absolute Windows path where the search starts.",
                },
                "Pattern": {
                    "type": "string",
                    "description": "Glob pattern such as '*.py'.",
                },
            },
            "required": ["Path", "Pattern"],
        },
    },
    {
        "name": "run_command",
        "description": f"Run a shell command (WaitMsBeforeAsync {WAIT_MS_MIN}-{WAIT_MS_MAX}ms; follow up with manage_task).",
        "input_schema": {
            "type": "object",
            "properties": {
                "CommandLine": {"type": "string"},
                "toolSummary": {"type": "string", "description": "Short command summary."},
                "WaitMsBeforeAsync": {"type": "integer"},
                "IsDaemon": {"type": "boolean"},
                "Confirm": {"type": "boolean"},
            },
            "required": ["CommandLine", "toolSummary"],
        },
    },
    {
        "name": "manage_task",
        "description": (
            "Follow up on tasks started by run_command: list them, check "
            "status, send input or kill."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {
                    "type": "string",
                    "enum": ["list", "status", "send_input", "kill"],
                    "description": "What to do with the task.",
                },
                "TaskId": {
                    "type": "string",
                    "description": "The task to act on (required except for list).",
                },
                "Input": {
                    "type": "string",
                    "description": "Text to send to the task's input.",
                },
            },
            "required": ["Action"],
        },
    },
    {
        "name": "execute",
        "description": (
            "Run a restricted async Code Mode orchestration snippet. Pre-injected globals: "
            "tools, json (loads/dumps), print. FORBIDDEN syntax: import/from, def/class/lambda, "
            "with, and attribute/subscript assignment (d[k]=v). Call 'await tools.<name>({...})' "
            "and finish with 'return ...'. For full Python scripts using imports, use autopilot_run "
            "(write_file + run_command) or run_command instead."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Restricted Code Mode snippet (no import, no def/class/lambda/with, no d[k]=v; use tools/json/print only).",
                },
                "yield_time_ms": {
                    "type": "integer",
                    "description": (
                        "Milliseconds to wait before the execution becomes asynchronous."
                    ),
                },
            },
            "required": ["code"],
        },
    },
    {
        "name": "poll_execution",
        "description": (
            "Wait for a running execution; yield_time_ms caps how long this "
            "call waits before the current state is returned."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "execution_id": {
                    "type": "string",
                    "description": "Execution to wait for.",
                },
                "yield_time_ms": {
                    "type": "integer",
                    "description": "Milliseconds to wait before returning the state.",
                },
            },
            "required": ["execution_id"],
        },
    },
    {
        "name": "cancel_execution",
        "description": "Cancel a running execution.",
        "input_schema": {
            "type": "object",
            "properties": {
                "execution_id": {
                    "type": "string",
                    "description": "Execution to cancel.",
                },
            },
            "required": ["execution_id"],
        },
    },
    {
        "name": "server_info",
        "description": (
            "Report the connection details: connect mode, local and public "
            "MCP addresses, and the workspace roots."
        ),
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "read_files",
        "description": (
            "Read up to 20 files in one call (respecting the workspace "
            "whitelist and sensitive-path blacklist, capped at 90 KB total). "
            "Small images are inlined as image content (labeled by filename "
            "when multiple images are returned)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of absolute Windows file paths to read.",
                },
            },
            "required": ["Paths"],
        },
    },
    {
        "name": "project_summary",
        "description": "Return directory tree (up to MaxDepth), git status, and workspace memory summary.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {"type": "string"},
                "MaxDepth": {"type": "integer"},
                "MaxEntries": {"type": "integer"},
                "IncludeOutline": {"type": "boolean"},
                "IncludeMemory": {"type": "boolean"},
            },
            "required": ["Path"],
        },
    },
    {
        "name": "code_outline",
        "description": (
            "Return class, function, and method signatures with line numbers "
            "for a file or directory (200 symbols/file, 45 KB cap). Uses Python "
            "AST for .py and conservative line rules for JS/TS (JS/TS results "
            "are approximate)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Path": {
                    "type": "string",
                    "description": "Absolute Windows path to a source file or directory.",
                },
            },
            "required": ["Path"],
        },
    },
    {
        "name": "apply_patch",
        "description": "Atomically apply contextual patches across one or more files.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Patches": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Path": {"type": "string"},
                            "Target": {"type": "string"},
                            "Replacement": {"type": "string"},
                            "ContextBefore": {"type": "string"},
                            "ContextAfter": {"type": "string"},
                        },
                        "required": ["Path", "Target", "Replacement"],
                    },
                },
                "Confirm": {"type": "boolean"},
            },
            "required": ["Patches"],
        },
    },
    {
        "name": "memory_read",
        "description": "Read workspace progress memory or cross-project search (Query, SearchScope).",
        "input_schema": {
            "type": "object",
            "properties": {
                "Workspace": {"type": "string"},
                "Query": {"type": "string"},
                "SearchScope": {"type": "string", "description": "all|memory|audit|sessions|swarms"},
                "Limit": {"type": "integer"},
            },
            "required": [],
        },
    },
    {
        "name": "memory_update",
        "description": "Replace one fixed section (目标, 已定决策, 已改文件, 下一步, 未决问题) of workspace memory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Workspace": {"type": "string"},
                "Section": {"type": "string"},
                "Content": {"type": "string"},
                "ChangedFiles": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["Section", "Content"],
        },
    },
    {
        "name": "desktop_snapshot",
        "description": (
            "Capture a compressed JPEG screenshot of the Windows desktop plus the list of visible "
            "windows with titles and screen bounds. Coordinates returned match desktop_act."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "MaxWidth": {
                    "type": "integer",
                    "description": "Max resized screenshot width in pixels (320-1920, default 1280).",
                },
                "Quality": {
                    "type": "integer",
                    "description": "JPEG quality (30-95, default 75).",
                },
                "IncludeWindows": {
                    "type": "boolean",
                    "description": "Whether to include visible top-level window titles and rectangles (default true).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "desktop_act",
        "description": "Batch or run Windows desktop actions (click, double_click, right_click, move, scroll, type, shortcut, switch_window, wait).",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "click|double_click|right_click|move|scroll|type|shortcut|switch_window|wait"},
                "X": {"type": "integer"},
                "Y": {"type": "integer"},
                "Text": {"type": "string"},
                "Keys": {"type": "string", "description": "e.g. ctrl+c, alt+tab"},
                "WindowTitle": {"type": "string"},
                "Delta": {"type": "integer"},
                "Clear": {"type": "boolean"},
                "PressEnter": {"type": "boolean"},
                "WaitMs": {"type": "integer"},
                "CaptureAfter": {"type": "boolean"},
                "Steps": {
                    "type": "array",
                    "description": "Up to 30 desktop steps.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Action": {"type": "string"},
                            "X": {"type": "integer"},
                            "Y": {"type": "integer"},
                            "Text": {"type": "string"},
                            "Keys": {"type": "string"},
                            "WindowTitle": {"type": "string"},
                            "Delta": {"type": "integer"},
                            "Clear": {"type": "boolean"},
                            "PressEnter": {"type": "boolean"},
                            "WaitMs": {"type": "integer"},
                        },
                    },
                },
            },
            "required": [],
        },
    },
    {
        "name": "browser_inspect",
        "description": "Inspect browser via ego lite (ego-browser) TaskSpace by default (lists spaces when no Url/SpaceName); falls back to CDP only when CdpUrl is explicitly provided.",
        "input_schema": {
            "type": "object",
            "properties": {
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string"},
                "TabIndex": {"type": "integer"},
                "Url": {"type": "string"},
                "Screenshot": {"type": "boolean"},
                "LaunchEdge": {"type": "boolean"},
                "IncludeConsole": {"type": "boolean"},
                "IncludeNetwork": {"type": "boolean"},
                "IncludeStorage": {"type": "boolean"},
                "ListenMs": {"type": "integer"},
            },
            "required": [],
        },
    },
    {
        "name": "browser_act",
        "description": "Automate browser via ego lite (ego-browser) by default (goto, new_tab, click, fill, upload_file, press, wait, read_text, snapshot, hand_off, finish). Prefer batching sequential actions in Steps (e.g. goto -> wait -> fill -> click -> read_text/snapshot) into 1 call to avoid ego-browser subprocess cold starts; set CaptureAfter=false when screenshot is unneeded. Calls task.handOff() on CAPTCHA; falls back to CDP only when CdpUrl is explicit.",
        "input_schema": {
            "type": "object",
            "properties": {
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string"},
                "TabIndex": {"type": "integer"},
                "LaunchEdge": {"type": "boolean"},
                "CaptureAfter": {"type": "boolean"},
                "Action": {"type": "string", "description": "goto|new_tab|click|fill|upload_file|press|wait|read_text|snapshot|hand_off|finish"},
                "Url": {"type": "string"},
                "Selector": {"type": "string"},
                "Text": {"type": "string"},
                "Placeholder": {"type": "string"},
                "Label": {"type": "string"},
                "FilePaths": {"type": "array", "items": {"type": "string"}},
                "Keys": {"type": "string"},
                "X": {"type": "integer"},
                "Y": {"type": "integer"},
                "Clear": {"type": "boolean"},
                "PressEnter": {"type": "boolean"},
                "WaitMs": {"type": "integer"},
                "Steps": {
                    "type": "array",
                    "description": "Up to 25 browser steps.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Action": {"type": "string"},
                            "Url": {"type": "string"},
                            "Selector": {"type": "string"},
                            "Text": {"type": "string"},
                            "Placeholder": {"type": "string"},
                            "Label": {"type": "string"},
                            "FilePaths": {"type": "array", "items": {"type": "string"}},
                            "Keys": {"type": "string"},
                            "X": {"type": "integer"},
                            "Y": {"type": "integer"},
                            "Clear": {"type": "boolean"},
                            "PressEnter": {"type": "boolean"},
                            "WaitMs": {"type": "integer"},
                        },
                    },
                },
            },
            "required": [],
        },
    },
    {
        "name": "schedule_task",
        "description": "Manage Windows Scheduled Tasks (gwb-job-*) including create_wake_gemini (uses ego-browser TaskSpace by default; falls back to Edge CDP only when CdpUrl is explicitly provided).",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "list|create|create_wake_gemini|run|delete"},
                "Name": {"type": "string"},
                "Command": {"type": "string"},
                "Schedule": {"type": "string", "description": "ONCE|DAILY|HOURLY|MINUTE|ONLOGON"},
                "StartTime": {"type": "string", "description": "HH:mm"},
                "Modifier": {"type": "integer"},
                "Prompt": {"type": "string"},
                "ContextCommand": {"type": "string"},
                "Files": {"type": "array", "items": {"type": "string"}},
                "ReportDir": {"type": "string"},
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string", "description": "Optional explicit Edge CDP URL; omit to use ego-browser."},
                "LaunchEdge": {"type": "boolean"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "rules_skills",
        "description": (
            "List or read user rules and skills under whitelisted .gemini/.agents directories (read-only)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "One of: list, read (default list)."},
                "Kind": {"type": "string", "description": "Required for Action=read: rule or skill."},
                "Name": {"type": "string", "description": "Rule or skill name (matches ^[A-Za-z0-9._-]+$)."},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "mcp_bridge",
        "description": (
            "Discover and invoke other local MCP servers configured in mcp_config.json / mcp_servers.json."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "One of: list_servers, list_tools, call_tool."},
                "Server": {"type": "string", "description": "Target MCP server name."},
                "Tool": {"type": "string", "description": "Target tool name (for call_tool)."},
                "Arguments": {"type": "string", "description": "JSON object string of arguments for call_tool."},
                "TimeoutSec": {"type": "integer", "description": "Timeout in seconds (5-90, default 30)."},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch an HTTP/HTTPS web page, JSON API, or local URL.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Url": {"type": "string"},
                "Method": {"type": "string"},
                "Body": {"type": "string"},
                "BypassProxy": {"type": "boolean"},
                "SaveTo": {"type": "string"},
                "MaxChars": {"type": "integer"},
                "TimeoutSec": {"type": "integer"},
            },
            "required": ["Url"],
        },
    },
    {
        "name": "notify_user",
        "description": (
            "Send a proactive Windows Toast notification and/or webhook alert (configured in notify.json)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "Title": {"type": "string", "description": "Notification title."},
                "Body": {"type": "string", "description": "Notification message body."},
                "Channel": {"type": "string", "description": "toast, webhook, or all (default toast)."},
                "Url": {"type": "string", "description": "Optional URL opened when Toast is clicked."},
            },
            "required": ["Title", "Body"],
        },
    },
    {
        "name": "gemini_web_agents",
        "description": "Orchestrate Gemini Web Agent chats via ego lite (ego-browser) TaskSpace by default (inspect, run_parallel, followup, switch, list_sessions, cleanup, tag_main, auto_continue); falls back to Edge CDP only when CdpUrl is explicitly provided.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "inspect|run_parallel|followup|switch|list_sessions|cleanup|tag_main|auto_continue"},
                "ParentSession": {"type": "string"},
                "Tasks": {
                    "type": "array",
                    "description": "Up to 4 tasks.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Role": {"type": "string"},
                            "Prompt": {"type": "string"},
                            "Files": {"type": "array", "items": {"type": "string"}},
                            "UseMcp": {"type": "boolean"},
                        },
                        "required": ["Prompt"],
                    },
                },
                "ChatId": {"type": "string"},
                "Url": {"type": "string"},
                "NewChat": {"type": "boolean"},
                "TabIndex": {"type": "integer"},
                "Prompt": {"type": "string"},
                "Files": {"type": "array", "items": {"type": "string"}},
                "TimeoutSec": {"type": "integer"},
                "CloseAfter": {"type": "boolean"},
                "CleanupExtraTabs": {"type": "boolean"},
                "AutoRename": {"type": "boolean"},
                "DeleteAfter": {"type": "boolean"},
                "CloseExtraTabs": {"type": "boolean"},
                "DeleteChats": {"type": "boolean"},
                "OnlyRegistered": {"type": "boolean"},
                "MatchSuffix": {"type": "string"},
                "ChatIds": {"type": "array", "items": {"type": "string"}},
                "EnableMcp": {"type": "boolean"},
                "DelaySec": {"type": "integer"},
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string", "description": "Optional explicit Edge CDP URL; omit to use ego-browser."},
                "LaunchEdge": {"type": "boolean"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "git_worktree",
        "description": "Manage isolated Git worktrees under <RepoPath>/.gwb-worktrees/<Name>.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "create|list|diff|merge|discard"},
                "RepoPath": {"type": "string"},
                "Name": {"type": "string"},
                "BaseRef": {"type": "string"},
                "AutoCommit": {"type": "boolean"},
                "CommitMessage": {"type": "string"},
            },
            "required": ["Action", "RepoPath"],
        },
    },
    {
        "name": "autopilot_run",
        "description": "Execute up to 200 local steps unattended (supports {{prev}}).",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "run|status|cancel"},
                "Steps": {
                    "type": "array",
                    "description": "Up to 200 steps.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Tool": {"type": "string"},
                            "Args": {"type": "string"},
                            "Label": {"type": "string"},
                            "Retries": {"type": "integer"},
                            "ContinueOnError": {"type": "boolean"},
                        },
                        "required": ["Tool"],
                    },
                },
                "Workdir": {"type": "string"},
                "StopOnError": {"type": "boolean"},
                "Background": {"type": "boolean"},
                "NotifyOnDone": {"type": "boolean"},
                "RunId": {"type": "string"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "dual_pipeline",
        "description": "Web-only plan/execute/review pipeline in isolated git_worktree. Uses ego lite (ego-browser) TaskSpace by default; falls back to Edge CDP only when CdpUrl is explicitly provided.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "start|status|review|merge|discard|cancel"},
                "RepoPath": {"type": "string"},
                "TaskName": {"type": "string"},
                "Goal": {"type": "string"},
                "ExecutorMode": {"type": "string"},
                "InitialSteps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Tool": {"type": "string"},
                            "Args": {"type": "string"},
                            "Label": {"type": "string"},
                            "Retries": {"type": "integer"},
                            "ContinueOnError": {"type": "boolean"},
                        },
                        "required": ["Tool"],
                    },
                },
                "VerifyCommand": {"type": "string"},
                "MaxRounds": {"type": "integer"},
                "MinIntervalSec": {"type": "integer"},
                "ReviewWithNewTab": {"type": "boolean"},
                "Background": {"type": "boolean"},
                "PipelineId": {"type": "string"},
                "CommitMessage": {"type": "string"},
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string", "description": "Optional explicit Edge CDP URL; omit to use ego-browser."},
                "LaunchEdge": {"type": "boolean"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "goal_loop",
        "description": "Condition-driven background goal loop with auto session refresh (CooldownSec>=40, default 90). Uses ego lite (ego-browser) TaskSpace by default; falls back to Edge CDP only when CdpUrl is explicitly provided.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "start|status|pause|resume|stop"},
                "Name": {"type": "string"},
                "Goal": {"type": "string"},
                "Workdir": {"type": "string"},
                "CheckCommand": {"type": "string"},
                "SuccessPattern": {"type": "string"},
                "TargetChatId": {"type": "string"},
                "ContinuePrompt": {"type": "string"},
                "CooldownSec": {"type": "integer"},
                "MaxRounds": {"type": "integer"},
                "RefreshEveryRounds": {"type": "integer"},
                "StagnationLimit": {"type": "integer"},
                "DeleteOldOnRefresh": {"type": "boolean"},
                "NotifyOnDone": {"type": "boolean"},
                "Background": {"type": "boolean"},
                "GoalId": {"type": "string"},
                "EnableMcp": {"type": "boolean"},
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string", "description": "Optional explicit Edge CDP URL; omit to use ego-browser."},
                "LaunchEdge": {"type": "boolean"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "task_watcher",
        "description": "Zero-token background watcher pushing callbacks to MainChatId. Uses ego lite (ego-browser) TaskSpace by default; falls back to Edge CDP only when CdpUrl is explicitly provided.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "watch|status|cancel"},
                "Name": {"type": "string"},
                "TargetType": {"type": "string", "description": "autopilot|dual_pipeline|goal_loop|swarm|command_task|command_condition|file_watch|port_down"},
                "TargetId": {"type": "string"},
                "CallbackMode": {"type": "string", "description": "push_main_chat|subchat_then_main|wake_new_chat|toast_only"},
                "MainChatId": {"type": "string"},
                "NextInstruction": {"type": "string"},
                "CheckCommand": {"type": "string"},
                "Workdir": {"type": "string"},
                "WatchPath": {"type": "string"},
                "HealthUrl": {"type": "string"},
                "Host": {"type": "string"},
                "Port": {"type": "integer"},
                "FailThreshold": {"type": "integer"},
                "PollIntervalSec": {"type": "integer"},
                "TimeoutSec": {"type": "integer"},
                "Background": {"type": "boolean"},
                "WatcherId": {"type": "string"},
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-browser)."},
                "CdpUrl": {"type": "string", "description": "Optional explicit Edge CDP URL; omit to use ego-browser."},
                "LaunchEdge": {"type": "boolean"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "swarm_board",
        "description": "Local shared-board multi-agent workspace (.gwb-swarm/<SwarmId>/) for 2-4 Gemini Web sub-agents. Uses ego lite (ego-browser) TaskSpace (default gwb-swarm-<SwarmId>) by default; falls back to Edge CDP only when CdpUrl is explicitly provided. Action=run/step persists overrides for SpaceName, CdpUrl, and LaunchEdge.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "create|post|step|run|read|status|stop|cleanup"},
                "SwarmId": {"type": "string"},
                "Goal": {"type": "string"},
                "WorkDir": {"type": "string"},
                "Members": {
                    "type": "array",
                    "description": "2-4 members.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "Name": {"type": "string"},
                            "Role": {"type": "string"},
                            "UseMcp": {"type": "boolean"},
                        },
                        "required": ["Name"],
                    },
                },
                "Sender": {"type": "string"},
                "Message": {"type": "string"},
                "MinIntervalSec": {"type": "integer"},
                "MaxTurns": {"type": "integer"},
                "MainChatId": {"type": "string"},
                "EnableMcp": {"type": "boolean"},
                "Background": {"type": "boolean"},
                "Limit": {"type": "integer"},
                "CloseExtraTabs": {"type": "boolean"},
                "DeleteChats": {"type": "boolean"},
                "SpaceName": {"type": "string", "description": "Ego TaskSpace name (default gwb-swarm-<SwarmId>)."},
                "CdpUrl": {"type": "string", "description": "Optional explicit Edge CDP URL; omit to use ego-browser."},
                "LaunchEdge": {"type": "boolean"},
            },
            "required": ["Action"],
        },
    },
    {
        "name": "workspace_checkpoint",
        "description": "Create, list, diff, restore, or delete ZIP snapshots for any directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "description": "create|list|diff|restore|delete"},
                "Path": {"type": "string"},
                "Name": {"type": "string"},
                "MaxFileMB": {"type": "integer"},
            },
            "required": ["Action", "Path"],
        },
    },
]

# Instructions shown to the model at initialize time.  ``{workspace}`` is
# the only placeholder; build_server renders it with the configured
# workspace roots (one per line) so the model sees the real paths.
INSTRUCTIONS: dict[str, str] = {
    "en": (
        f"{INSTRUCTIONS_VERSION}\n"
        "gemini-win-bridge: a Windows-native MCP tool server.\n"
        "\n"
        "Workspace roots (every path you read or write stays inside them):\n"
        "{workspace}\n"
        "\n"
        "Cross-Turn Continuation Protocol (applies to every workspace):\n"
        "1. Before your first tool call in a workspace, call memory_read to read that "
        "workspace's memory; if non-empty, continue from its 目标 (goals), 已定决策 (decisions), "
        "and 下一步 (next step) without re-asking the user about already-decided items.\n"
        "2. After every meaningful step (decision made, file modified, conclusion reached), "
        "call memory_update to update the corresponding section; before ending your turn, "
        "ensure the '下一步' section clearly states what to do next.\n"
        "3. When the user says 'continue' ('继续') and you are unsure of progress, call "
        "memory_read first and then project_summary; read both before taking action.\n"
        "4. When memory conflicts with current file contents, treat the files as ground truth "
        "and correct the memory with memory_update rather than editing files from stale memory.\n"
        "\n"
        "How to work:\n"
        "- Web Gemini caps tool round-trips per turn: whenever a task needs >=2 read/search/edit/command "
        "steps, batch them into 1 execute call (read_files for multiple files; up to 500 tool calls; only tools/json/print are injected, "
        "no import/def) or 1 autopilot_run call (up to 200 steps; use autopilot_run to chain write_file + "
        "run_command when writing and running scripts that use import). Near the turn limit, you can also "
        "call gemini_web_agents(Action='auto_continue') to schedule an automatic follow-up (after tool calls stop "
        "gwb also auto-schedules a debounced continue if the reply looks unfinished; it works for chats opened in "
        "any client, the user does not need to open the chat in the 9222 Edge). If cut off, state progress and stop; "
        "do not tell the user to type 继续.\n"
        "- Prefer execute (Code Mode) whenever exploring a codebase or reading/"
        "editing multiple files: batch list_dir, find_by_name, grep_search and "
        "read_file inside one snippet to save round-trips.\n"
        "- For a single targeted lookup, use list_dir, grep_search, find_by_name "
        "or read_file directly; read a file before editing it.\n"
        "- During multi-turn design, review, or planning discussions, stay "
        "grounded in the codebase by calling read-only tools (read_files, "
        "grep_search) to verify relevant files before advancing options.\n"
        "- Run tests, builds and git through run_command; its toolSummary "
        "argument is one short sentence saying what the command is for.\n"
        "- For all browser tasks (open pages, scrape data, fill forms, click, logged-in actions, screenshots, frontend QA), "
        "always use the installed ego lite browser (`ego-browser`, fallback `~/.local/share/ego/active_version_dir/ego-browser.exe`) "
        "via browser_inspect/browser_act (default Ego backend) or `ego-browser nodejs`. Do NOT launch standalone Playwright, "
        "Puppeteer, Selenium, or Chrome instances and do NOT touch the user's daily Edge window. "
        "Before the first browser action in a new session or after compaction, run `ego-browser skill` and follow its API "
        "(it is not Playwright; use full absolute file paths inside ego-browser scripts). "
        "Follow one-goal-one-space, never close `(user)` tabs, and call `task.finish({{ keep: [] }})` in a new round when done. "
        "Batch sequential web actions into a single `browser_act(Steps=[...])` or one `ego-browser nodejs` script to avoid per-step subprocess cold starts. "
        "On login walls or CAPTCHAs call `task.handOff()`; NEVER run `Network.clearBrowserCookies`, "
        "`Network.clearBrowserCache`, or `Storage.clearCookies` without `browserContextId` "
        "(only `Storage.clearDataForOrigin` or single `Network.deleteCookies`). "
        "For desktop automation, use desktop_snapshot/desktop_act; batch steps and use schedule_task for gwb-job-* tasks.\n"
        "Additional capabilities: rules_skills (read user rules/skills), mcp_bridge (call local MCP "
        "servers), web_fetch (HTTP/loopback fetch), notify_user (Windows Toast / webhook), "
        "gemini_web_agents (up to 4 parallel Gemini Web agents via ego-browser TaskSpace by default, Edge CDP only on explicit CdpUrl; pass ParentSession to tag child titles, auto-closes extra agent tabs, supports single-tab ChatId switch/followup and history cleanup), git_worktree (isolated gwb/* branches), "
        "autopilot_run (single-confirmation up to 200-step local batch execution), dual_pipeline "
        "(zero-API-key web plan/execute/review loop), goal_loop (condition-driven auto-refreshing loop), "
        "task_watcher (zero-token event/task watcher pushing callbacks to MainChatId), swarm_board (shared local board "
        "for @mention collaboration), and workspace_checkpoint (directory snapshots/rollback). Keep browser automation "
        "low-frequency, never fill passwords, and stop immediately on CAPTCHAs.\n"
        "\n"
        "Waiting rules for non-daemon commands:\n"
        f"- run_command waits WaitMsBeforeAsync milliseconds "
        f"({WAIT_MS_MIN}-{WAIT_MS_MAX}); when the task is still running "
        "after the wait, follow up with manage_task (Action=status, "
        "send_input or kill) using its taskId.\n"
        "\n"
        "Claim rule:\n"
        "- In default workspace mode, write claims are scoped by workspace; "
        "writes from another workspace to an overlapping claimed path are rejected.\n"
        "\n"
        "Dangerous commands:\n"
        "- A rejected dangerous command needs the owner's approval on the "
        "approval page; after approval, retry the exact same call with "
        "Confirm=true.\n"
        "\n"
        "Paths must be absolute Windows paths; use execute for batched "
        "operations."
    ),
    "zh": (
        f"{INSTRUCTIONS_VERSION}\n"
        "gemini-win-bridge：Windows 原生 MCP 工具服务器。\n"
        "\n"
        "工作区根（你的所有读写都必须位于这些路径之内）：\n"
        "{workspace}\n"
        "\n"
        "跨轮续作协议(每个工作区都适用):\n"
        "1. 在一个工作区的第一轮调用工具前,先调 memory_read 读该工作区记忆;若记忆非空,"
        "以其中的目标、已定决策、下一步为准续作,不要重新向用户追问已定事项。\n"
        "2. 每完成一个有意义的步骤(作出决策、改动文件、得出结论),调 memory_update 更新"
        "对应分节;结束本轮回复前,确保“下一步”一节写明了接下来要做什么。\n"
        "3. 用户说“继续”而你不确定进度时,先 memory_read,再 project_summary,两者都读完才动手。\n"
        "4. 记忆与当前文件内容冲突时,以文件内容为准,并在 memory_update 中修正记忆,不要按过期记忆改文件。\n"
        "\n"
        "工作方式：\n"
        "- 网页端 Gemini 对单轮工具调用次数有硬上限：凡需 >=2 步读/搜/改/命令，一律合并为 1 次 execute"
        "（读多文件用 read_files；单次最多 500 次 await tools.<name>({{...}})，仅预注入 tools/json/print，禁用 import/def）"
        "或 1 次 autopilot_run（单次最多 200 步；写并运行含 import 的脚本时用 autopilot_run 串联 write_file + run_command）；"
        "临近上限时可调 gemini_web_agents(Action='auto_continue') 预约自动续跑（每轮停止后本地也会自动防抖检测并续跑；"
        "对话开在软件或任意浏览器都能续，用户不需要在 9222 Edge 里打开对话）。被截断时写清进度后直接停下，不要让用户回复“继续”。\n"
        "- 隐私与防误拦：严禁把 Cookie、私钥、Token、整页 HTML 或大段 PDF/文档原文直接打印进对话；调试与解析一律在本地脚本完成清洗落盘，只向对话回传脱敏后的字段名、状态码、统计结果和文件路径。\n"
        "- 不要从盘符根目录（如 D:\\）开始 find_by_name/grep_search：先 list_dir 定位到项目目录再搜；单次搜索最多 20 秒，超时只返回部分结果。\n"
        "- 探索项目或读取/修改多个文件时，优先用一次 execute（Code Mode）在脚本内"
        "批量调用 tools.list_dir、tools.find_by_name、tools.grep_search、"
        "tools.read_file 并汇总返回，避免多次往返触发单轮调用上限。\n"
        "- 仅需单次定位或读取单个文件时，再直接调用对应工具；编辑前先读文件。\n"
        "- 进行多轮设计、评审或方案探讨时，结合 read_files、grep_search 等只读工具"
        "核对实际文件后再给出或推进下一项建议。\n"
        "- 测试、构建与 git 一律通过 run_command 执行；toolSummary 参数用"
        "一句话说明该命令的用途。\n"
        "- 所有浏览器任务（打开网页、抓取数据、填表点击、登录态操作、截图、前端 QA/验收）一律走本机 ego lite（`ego-browser`，"
        "PATH 找不到时用 `~/.local/share/ego/active_version_dir/ego-browser.exe`），可通过 browser_inspect/browser_act（默认 Ego 后端）"
        "或 `ego-browser nodejs` 执行。严禁私自启动独立 Playwright / Puppeteer / Selenium / Chrome 实例，也不要碰用户日常 Edge 窗口。"
        "每次新会话或上下文压缩后，首个浏览器动作前先运行 `ego-browser skill` 并严格按其 API 操作（它不是 Playwright，脚本内所有文件路径一律写完整绝对路径）。"
        "遵循「一目标一 Space」，严禁关闭标记为 `(user)` 的用户标签页；每个目标完成后必须在新一轮调用 `task.finish({{ keep: [] }})` 关闭临时 TaskSpace。"
        "连续网页动作必须合并进单次 `browser_act(Steps=[...])` 或单次 `ego-browser nodejs` 脚本，避免每步冷启动子进程。"
        "遇登录或验证码调用 `task.handOff()` 交给用户处理；严禁调用 `Network.clearBrowserCookies`、`Network.clearBrowserCache` 或无 `browserContextId` 的 `Storage.clearCookies`"
        "（单站清理仅允许 `Storage.clearDataForOrigin` 或单条 `Network.deleteCookies`）。"
        "桌面操作用 desktop_snapshot/desktop_act，优先通过 Steps 数组批量执行；定时任务用 schedule_task（仅限 gwb-job-* 命名空间）。\n"
        "- 扩展能力：rules_skills（读取本地规则与技能）、mcp_bridge（桥接本地其他 MCP）、"
        "web_fetch（抓取网页/内网接口）、notify_user（桌面 Toast/Webhook 推送）、"
        "gemini_web_agents（默认通过 ego-browser TaskSpace 调度网页子 Agent，仅显式传 CdpUrl 时回退 Edge CDP；传 ParentSession 自动给子会话加母会话后缀、默认关闭多余标签、支持单标签页 ChatId 切换续聊与历史清理）、"
        "git_worktree（独立分支隔离工作区）、autopilot_run（单次确认最多 200 步免弹窗全自动执行）、"
        "dual_pipeline（零 API Key 纯网页双模型规划-执行-审查接力）、schedule_task(create_wake_gemini)（定时主动唤醒新对话）、"
        "goal_loop（条件驱动长循环与自动换新会话）、task_watcher（零 Token 后台/文件/端口监听并主动回推 MainChatId）、"
        "swarm_board（本地共享公屏多子 Agent 自由互 @ 协同）、workspace_checkpoint（非 Git 目录一键快照与回滚）。"
        "浏览器协作须保持低频交互，绝不自动填密码，遇验证码立即停下。\n"
        "\n"
        "非守护命令的等待规则：\n"
        f"- run_command 等待 WaitMsBeforeAsync 毫秒（{WAIT_MS_MIN}-"
        f"{WAIT_MS_MAX}）；等待结束仍在运行时，用 manage_task（Action="
        "status、send_input 或 kill）按 taskId 跟进。\n"
        "\n"
        "认领规则：\n"
        "- 默认 workspace 模式下按工作区键控写认领，同一工作区可跨会话续写，跨工作区重叠写入会被拒绝。\n"
        "\n"
        "危险命令：\n"
        "- 被拒绝的危险命令需要 owner 在审批页批准；批准后以 "
        "Confirm=true 重试同一调用。\n"
        "\n"
        "路径必须是绝对 Windows 路径；批量操作用 execute。"
    ),
}


_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

_TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "read_file": _READ_ONLY,
    "list_dir": _READ_ONLY,
    "grep_search": _READ_ONLY,
    "find_by_name": _READ_ONLY,
    "server_info": _READ_ONLY,
    "poll_execution": _READ_ONLY,
    "read_files": _READ_ONLY,
    "project_summary": _READ_ONLY,
    "code_outline": _READ_ONLY,
    "memory_read": _READ_ONLY,
    "desktop_snapshot": _READ_ONLY,
    "browser_inspect": _READ_ONLY,
    "rules_skills": _READ_ONLY,
    "web_fetch": _READ_ONLY,
    "mcp_bridge": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "notify_user": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "gemini_web_agents": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "git_worktree": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "autopilot_run": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "dual_pipeline": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "goal_loop": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "task_watcher": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "swarm_board": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "workspace_checkpoint": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "desktop_act": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "browser_act": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "schedule_task": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "memory_update": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    "apply_patch": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "write_file": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "edit_file": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "run_command": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "manage_task": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    "execute": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "cancel_execution": ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
}


READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "read_files",
        "list_dir",
        "project_summary",
        "code_outline",
        "grep_search",
        "find_by_name",
        "server_info",
        "memory_read",
    }
)


def tool_defs(allowed: frozenset[str] | None = None) -> list[Tool]:
    """The tools as SDK ``Tool`` objects, schemas sanitized for Gemini."""
    return [
        Tool(
            name=tool["name"],
            description=tool["description"],
            input_schema=sanitize(tool["input_schema"]),
            annotations=_TOOL_ANNOTATIONS.get(tool["name"]),
        )
        for tool in TOOLS
        if allowed is None or tool["name"] in allowed
    ]


async def list_tools(allowed: frozenset[str] | None = None) -> ListToolsResult:
    """The ``tools/list`` result."""
    return ListToolsResult(tools=tool_defs(allowed))


def instructions_for(ctx: AppContext) -> str:
    """The INSTRUCTIONS entry for *ctx*'s language, roots rendered in.

    Every configured workspace root is listed (one per line) so the
    model sees the actual paths rather than a placeholder.
    """
    roots = "\n".join(f"- {root}" for root in ctx.config.workspace)
    text = INSTRUCTIONS[ctx.lang].format(workspace=roots)
    if not ctx.config.unrestricted_paths:
        return text
    if ctx.lang == "zh":
        text = text.replace(
            "工作区根（你的所有读写都必须位于这些路径之内）：",
            "路径权限模式：非限制全盘模式（可读写本机任意有权限路径；以下工作区仅作参考目录）：",
        )
        text = text.replace(
            "路径必须是绝对 Windows 路径；批量操作用 execute。",
            "支持绝对 Windows 路径、相对路径及 ~（家目录）；批量操作用 execute。",
        )
    else:
        text = text.replace(
            "Workspace roots (every path you read or write stays inside them):",
            "Path access mode: unrestricted (you can read/write any accessible path on this machine; listed roots are reference directories):",
        )
        text = text.replace(
            "Paths must be absolute Windows paths; use execute for batched operations.",
            "Absolute Windows paths, relative paths, and ~ are all supported; use execute for batched operations.",
        )
    return text


def session_id_of(request: Any) -> str | None:
    """The ``mcp-session-id`` header of *request*, or None.

    *request* is the transport request the SDK attaches to the request
    context — a Starlette request over HTTP, ``None`` on stdio.  Header
    lookup is case-insensitive, matching the SDK's own spelling.
    """
    if request is None:
        return None
    return request.headers.get("mcp-session-id")


async def call_tool(
    dispatcher: Dispatcher, name: str, args: dict, session_id: str | None
) -> CallToolResult:
    """Dispatch a tool call and adapt the blocks to MCP content.

    Text blocks become ``TextContent``, image blocks ``ImageContent``;
    ``is_error`` carries the dispatcher's verdict (unknown tools and
    every handler failure included).  ``session_id`` binds the call to
    an HTTP session so tasks, claims and audit entries land together.
    """
    blocks, err = await dispatcher.call(name, args, session_id)
    content = []
    for block in blocks:
        if block.get("type") == "image":
            content.append(
                ImageContent(
                    type="image",
                    data=str(block.get("data", "")),
                    mimeType=str(block.get("mimeType", "")),
                )
            )
        else:
            content.append(TextContent(type="text", text=str(block.get("text", ""))))
    return CallToolResult(content=content, is_error=err)


def build_server(
    ctx: AppContext, *, readonly: bool = False
) -> tuple[Server, Dispatcher]:
    """Assemble the low-level MCP server and its dispatcher.

    When *readonly* is True, only :data:`READONLY_TOOLS` are registered
    and exposed (for ``/mcp/readonly``).
    """
    if readonly:
        handlers = {k: v for k, v in HANDLERS.items() if k in READONLY_TOOLS}
        dispatcher = Dispatcher(ctx, handlers, readonly=True)
    else:
        dispatcher = Dispatcher(ctx, {**HANDLERS, **codemode_tools.handlers()})
        ctx.executions = ExecutionManager(dispatcher)
    allowed = READONLY_TOOLS if readonly else None
    server = Server(
        SERVER_NAME,
        version=version(),
        instructions=instructions_for(ctx),
        on_list_tools=lambda rc, params: list_tools(allowed),
        on_call_tool=lambda rc, params: call_tool(
            dispatcher,
            params.name,
            dict(params.arguments or {}),
            session_id_of(rc.request),
        ),
    )

    async def _audit_middleware(req_ctx: Any, call_next: Any) -> Any:
        result = await call_next(req_ctx)
        if getattr(req_ctx, "method", None) == "initialize":
            params = getattr(req_ctx, "params", None)
            client_info = params.get("clientInfo") if isinstance(params, dict) else None
            sid = session_id_of(getattr(req_ctx, "request", None)) or "stateless"
            ctx.audit.add(
                sid,
                "initialize",
                {
                    "clientInfo": client_info,
                    "readonly": readonly,
                    "instructions_version": INSTRUCTIONS_VERSION,
                },
                True,
                "initialized",
                event="initialize",
            )
        return result

    server.middleware.append(_audit_middleware)
    return server, dispatcher
