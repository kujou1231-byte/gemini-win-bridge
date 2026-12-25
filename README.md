# gemini-win-bridge

[English](README.md) | [中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/kujou1231-byte/gemini-win-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/kujou1231-byte/gemini-win-bridge/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)
[![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D6.svg)](pyproject.toml)

> **Upstream attribution:** Forked and extensively enhanced from [`shiyuanzheng/gemini-win-bridge`](https://github.com/shiyuanzheng/gemini-win-bridge) under the original [MIT License](LICENSE).

A Windows-native MCP server that lets the web/desktop version of Gemini read and
write local files, run commands, orchestrate multi-step workflows, and automate
isolated browser/desktop tasks inside your workspaces. Remote access works over
three connection options (Tailscale, a Cloudflare quick tunnel, or your own
public base URL), and dangerous commands can be gated by owner approval.

## Features

- **Core file, search, command & Code Mode tools** — `read_file`, `write_file`,
  `edit_file`, `patch_file`, `list_dir`, `read_files`, `project_summary`,
  `grep_search`, `find_by_name`, `run_command`, `manage_task`, `execute`,
  `poll_execution`, `cancel_execution`, `server_info`, plus persistent
  workspace memory (`memory_read` / `memory_update`).
- **Single-tab anti-CAPTCHA Gemini Web automation & auto-continue** — defaults
  to ego lite (`ego-browser`) TaskSpaces (falling back to Edge CDP only when
  `CdpUrl` is explicitly provided) with in-page SPA switching, lease-based
  driver mutual exclusion, `google.com/sorry` cooldown circuit-breaker, and
  lock-free retry backoff for explicit turn continuation.
- **Autonomous orchestration** — `autopilot_run` (multi-step local pipelines),
  `task_watcher` (zero-token background event/task callbacks), `goal_loop`
  (condition-driven multi-round loops), `dual_pipeline` (worktree-isolated
  plan/execute/review), and `swarm_board` (local shared-board multi-agent
  collaboration).
- **Developer & OS extensions** — `git_worktree`, `checkpoint`, `mcp_bridge`
  (bridge other local stdio/HTTP MCP servers), `browser_inspect` /
  `browser_act`, `desktop_inspect` / `desktop_act`, `web_fetch`, `notify_user`,
  `rules_skills`, and `schedule_task` (Windows Task Scheduler + Gemini wake
  jobs).
- **Workspace whitelist plus sensitive-path blacklist** — file tools only
  touch paths inside the configured roots and never touch credential
  directories (`.ssh`, `.aws`, ...).
- **Dangerous-command interception in three shell grammars** — the command
  line is parsed (not string-searched) for Git Bash, PowerShell and cmd
  syntax, including wrappers, variable expansion and nested shells.
- **Owner approval page at `/web`** — a blocked command creates a pending
  approval; the owner approves it in the browser and the model retries with
  `Confirm=true`.
- **Per-session write claims and an audit log** — two sessions never write
  the same path, and tool calls are recorded to disk audit logs.
- **OAuth 2.1 for remote connections** — dynamic client registration and a
  password-based consent page, no external identity provider needed.
- **Interactive TUI wizard and a single-file exe** — one `gwb` command
  configures everything; the release build needs no Python installed.

## Requirements

- Windows 11 (Windows 10 also works).
- Python 3.12+ — only needed for a source install; the release exe is
  self-contained.
- Git for Windows — provides the default `git-bash` shell the command tools
  run in.
- Optional, for remote access: [Tailscale](https://tailscale.com) or
  [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/).

## Installation

**A) Release exe (recommended)**

1. Download `gwb-windows-x86_64.exe` from the GitHub Releases page.
2. Rename it to `gwb.exe` and put the folder on your `PATH`.
3. The exe is unsigned, so the first launch shows a SmartScreen warning —
   choose "More info" → "Run anyway".

**B) From source**

```
pip install git+https://github.com/shiyuanzheng/gemini-win-bridge
```

or with uv:

```
uv tool install git+https://github.com/shiyuanzheng/gemini-win-bridge
```

This requires Python 3.12+ and Git for Windows on the `PATH`.

## Quick start

1. Start the wizard with `gwb` (no arguments), or go headless:

   ```
   gwb init --workspace D:\code --connect local
   ```

   The first run prints the generated **owner password** — shown once, save
   it now.

2. Check the environment:

   ```
   gwb doctor
   ```

   All checks should be green. A missing tunnel binary is fine for
   `local`; it only matters for remote modes.

3. Start the server:

   ```
   gwb serve
   ```

   It prints the MCP URL (local mode: `http://127.0.0.1:7676/mcp`) and the
   approval page (`http://127.0.0.1:7676/web`).

4. Register the connector in Gemini: open
   `gemini.google.com/customize/connectors`, create a new connector, and
   paste the MCP URL. Leave **Client ID** and **Client Secret empty**. When
   the consent page opens, paste the owner password.

5. In a Gemini conversation, mention the connector with `@` and start
   working on your files.

## Connection modes

| Mode | Listens on | Public URL | Notes |
|------|------------|------------|-------|
| `local` | `127.0.0.1` | none, no OAuth | for local MCP clients on the same machine |
| `tailscale` | `127.0.0.1` | `tailscale funnel --bg --yes <port>` → `https://<DNSName>/mcp` | enable Funnel and HTTPS certificates in the Tailscale admin console; stable address |
| `cloudflare` | `127.0.0.1` | `cloudflared tunnel --url http://127.0.0.1:<port>` → `https://*.trycloudflare.com/mcp` | the trycloudflare URL changes on every restart; update the connector afterwards |
| `public` | `0.0.0.0` | `publicBaseUrl` (required, `https://`) | you provide the reverse proxy and certificate |

Google binds connectors by hostname: one hostname can only carry one
connector. If `serve` prints a new public hostname, remove the old
connector registration in Gemini first.

## Configuration

Show, locate or change `config.json`:

```
gwb config show
gwb config path
gwb config set shell=powershell
```

| Key | Default | Meaning |
|-----|---------|---------|
| `workspace` | your home directory | allowed roots; repeatable (`gwb init --workspace A --workspace B`) |
| `connect` | `local` | `local` / `tailscale` / `cloudflare` / `public` |
| `listenPort` | `7676` | first port tried; occupied ports walk up (max 10 tries) |
| `listenHost` | `127.0.0.1` | bind address (`public` mode forces `0.0.0.0`) |
| `publicBaseUrl` | empty | required for `connect=public`, must be `https://` |
| `shell` | `git-bash` | shell for `run_command`: `git-bash` / `powershell` / `cmd` |
| `permissionMode` | `default` | command approval policy: `review` / `default` / `auto` / `turbo` |
| `sessionClaims` | `workspace` | write-claim mode: `workspace` (same-workspace continuable, cross-workspace isolated; leased), `strict` (per-transport-session), or `off` |
| `claimLeaseS` | `86400` | idle lease seconds before a workspace write claim expires (default 24h) |
| `auditRetentionDays` | `14` | days to keep rotated JSONL audit files under `<config>/audit/` (10 MiB max per file before rotation) |
| `logicalSession` | `true` | derive a stable logical session key (`sha256[:16]` of workspace root) across transport session rotations and restore persisted workspace confinement |
| `emergencyReadonly` | `false` | global emergency read-only stop (`true` blocks all writes and commands) |
| `language` | auto | UI language: `en` / `zh` |
| `holdMs` | `45000` | how long `manage_task` waits for a running task (500–55000) |

Everything lives in `%USERPROFILE%\.gemini-win-bridge` (override with the
`GWB_CONFIG_DIR` environment variable): `config.json`, `auth.json` (the
owner password hash), `clients.json` (registered OAuth clients) and
`server.pid` (the running instance).

## Command reference

| Command | One-liner |
|---------|-----------|
| `gwb` | no arguments: the interactive setup wizard (needs a TTY) |
| `gwb init [--workspace DIR] [--connect MODE] ...` | write `config.json` and print the registration steps |
| `gwb setup` | run the setup wizard explicitly |
| `gwb doctor` | run the environment health checks |
| `gwb password [--set VALUE]` | generate or set the owner password |
| `gwb url` | print the MCP URL for the configured mode |
| `gwb status` | report the running server (pid, port, URL) |
| `gwb stop` | stop the running server and its process tree |
| `gwb stop-writes` | enable global emergency read-only stop |
| `gwb resume-writes` | disable global emergency read-only stop |
| `gwb config show\|path\|set key=value` | inspect or change `config.json` |
| `gwb workspace list\|add\|remove <dir>` | manage allowed workspace roots (supports `.`) |
| `gwb serve [--port N] [--no-tunnel]` | start the MCP server, local or tunneled |
| `gwb stdio` | run the MCP server on stdio (for local clients) |

## Tools

| Tool | One-liner |
|------|-----------|
| `read_file` | read a text, Office (`.docx`/`.xlsx`/`.pptx`), PDF (`.pdf`), or image file (max 800 lines / 45 KB per call; images inlined) |
| `write_file` | create, overwrite (atomic) or append to a file |
| `edit_file` | exact-match replace that preserves the file's line endings and BOM |
| `apply_patch` | atomically apply contextual patches across one or more files (pre-write snapshotted) |
| `list_dir` | list one directory (max 500 entries) |
| `read_files` | batch-read up to 20 files in one call (90 KB cap; small images inlined) |
| `code_outline` | return class/function/method signatures and line numbers (Python AST + approximate JS/TS) |
| `project_summary` | compact directory tree, git status, and optional root symbol outline in one call |
| `grep_search` | text or regex search (max 100 hits) |
| `find_by_name` | glob file-name search (max 100 hits) |
| `run_command` | run a shell command with a wait window, background tasks and input |
| `manage_task` | status, output, input or kill for background tasks |
| `execute` | Code Mode: run a sandboxed Python snippet with tool callbacks |
| `poll_execution` | fetch a Code Mode execution's log and result |
| `cancel_execution` | cancel a running Code Mode execution |
| `server_info` | report the server version, public URL and workspace roots |

## Security model

**Workspace whitelist.** File tools resolve every path to its real form
(symlinks, junctions, 8.3 short names, subst drives, `\\?\` prefixes and
case tricks all normalize) and reject anything outside the configured
roots. Relative paths are always rejected.

**Sensitive-path blacklist.** These locations are never readable or
writable, even when they sit inside a workspace root: `.ssh`, `.gnupg`,
`.aws`, `.kube`, `.docker`, `.gemini`, `.azure`, `.password-store`,
`.config/gh`, `.config/gcloud`, `.config/configstore`, `.config/op`,
`.local/share/keyrings`, `.netrc`, `.git-credentials`, `.pypirc`,
`.npmrc` (each under `%USERPROFILE%`), plus
`%APPDATA%\Microsoft\Credentials`,
`%LOCALAPPDATA%\Microsoft\Credentials` and the gwb config directory
itself.

**Pre-write snapshots.** Before `write_file` or `edit_file` modifies a file,
the original bytes are saved under `<config_dir>/history/<session>/` (up to
50 entries / 200 MiB per session, blacklisted from file tools) and can be
restored one step at a time from `/web`. Shell deletions via `run_command`
are not snapshotted.

## How Cross-Turn Continuation Works

**Workspace memory & how cross-turn continuation works.** Progress is stored
locally per workspace root at `<config>/workspace-memory/<sha256[:16]>/memory.md`
(never inside your git repository). `memory_read` reads the fixed-section
Markdown progress (`目标`, `已定决策`, `已改文件`, `下一步`, `未决问题`), and
`memory_update` atomically replaces one section with a 32 KB limit and
pre-write snapshots while rejecting passwords, tokens, private keys, or
connection strings. Even if you start a brand-new conversation or rotate
sessions, the model reads the workspace memory and continues from the last
recorded state. *(Note: this fixes server-side claim/state loss across
session rotations; server changes cannot prevent Gemini Web from failing to
invoke the connector on a given turn.)*

### Reconnect Runbook

When a turn stops invoking tools or `/web` flags the connection as stale (>30 min idle):
1. Restart `gwb serve` so the tunnel and server start cleanly.
2. Reconnect the Gemini Win Bridge connector in Gemini Web (do not reuse an expired connection).
3. Run a small `read_file` probe on a small project file before continuing design or edits.
4. If the probe still fails without reaching the server, record the exact minute, a screenshot of the model reply, and the `/web/audit` entries around that timestamp.

**Persistence-path isolation.** File writes to `.git/hooks` and `.git/config`
are blocked even inside a workspace root (reads remain allowed). Commands
targeting persistence locations (`.git/hooks`, `.git/config`, shell profiles,
Startup folders, `schtasks /create`, registry `Run`/`RunOnce`) require
per-command `/web` approval.

**Read-only endpoint (`/mcp/readonly`).** A second Streamable HTTP endpoint
at `/mcp/readonly` exposes only read-only tools (`read_file`, `read_files`,
`list_dir`, `project_summary`, `code_outline`, `memory_read`, `grep_search`,
`find_by_name`, `server_info`).
OAuth tokens issued for `/mcp/readonly` carry scope `server:read` and are
rejected on `/mcp`, while full-access tokens (`gemini-win-bridge`) work on both.
In Gemini Web, register `/mcp` and `/mcp/readonly` as separate connectors
when you want a strictly read-only connector.

**Session confinement & emergency stop.** Each session can be set on `/web` to
`open` (default), `write_fence` (writes and `run_command` cwd confined to the
session's bound root; command-level paths still go through the command guard),
or `full_jail` (reads and writes confined to the bound root). The `/web`
Emergency Read-Only Stop button (and `gwb stop-writes` / `gwb resume-writes`)
immediately blocks all file writes and commands across every session and
persists across restarts until resumed.

**Dangerous commands.** The command line is parsed per the configured
shell and matched against rule tables for recursive deletion
(`rm -rf`, `Remove-Item -Recurse`, `del /s /q`, PowerShell aliases like
`ri`/`rm`/`rd`/`del`/`erase`), disk tools (`mkfs`, `format`,
`diskpart`, `Format-Volume`), power (`shutdown`, `Stop-Computer`), risky
git operations (`git reset --hard`, `git clean -f`, `git push --force`,
config/env injection), and dynamic execution (`find -exec`, `xargs`,
`Invoke-Expression`). Encoded or nested variants
(`powershell -EncodedCommand`, `cmd /c ...` inside bash) are decoded and
re-parsed. The tables cannot enumerate every possible spelling — see the
known limitations in `docs/acceptance.md`.

**Approval flow.** A blocked command is refused with a pending approval
id. The owner reviews it at the `/web` page (login with the owner
password) and approves or denies it. Approval is valid for 5 minutes, for
that exact command string, and is consumed once: the model retries the
identical command with `Confirm=true`.

**stdio mode.** There is no HTTP server and no approval page, so
dangerous commands are never available in `gwb stdio`; the refusal message
says so and points at `gwb serve`.

**Audit.** The last 200 tool calls (name, arguments, outcome, truncated
output) are kept in memory and shown on the `/web` page.

## Autostart (optional, off by default)

gwb never registers itself anywhere. To start the server at logon, create
a Windows scheduled task yourself:

```
schtasks /create /tn "gwb serve" /tr "\"C:\path\to\gwb.exe\" serve" /sc onlogon
```

The server is a normal foreground process launched by Task Scheduler, so
its console output is not visible. `gwb stop` stops it like any other
instance. Remove the task with:

```
schtasks /delete /tn "gwb serve" /f
```

## Troubleshooting

- **`doctor` is all green but Gemini cannot connect** — Google binds
  connectors by hostname. If this hostname already carries another
  connector, requests fail with 401: remove the old registration in
  `gemini.google.com/customize/connectors` and register again.
- **401 in a tunnel mode after a restart** — issued tokens are persisted
  encrypted with your Windows DPAPI key (`tokens.dat`, same machine and
  same Windows user only). If `tokens.dat` is missing/corrupt or you rotated
  the owner password (`gwb password`), re-authorize once on the consent page.
- **`port taken`** — serve walks up from `listenPort` and picks the next
  free port (max 10 tries). The actual port is authoritative in
  `gwb status`; pin it with `gwb config set listenPort=<n>`.
- **Code Mode `SnippetRejected`** — snippets only see whitelisted
  builtins; `await` is only allowed inside `tools.<name>(...)` calls;
  `import` is banned; use f-strings instead of the `str.format` family;
  the injected names (`tools`, `json`, `print`) cannot be rebound.
- **Very long paths still fail** — the exe manifest already declares
  `longPathAware`, but the *system* policy must allow it too: set
  `LongPathsEnabled` to 1 under
  `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem` (or via Group
  Policy) and reboot.
- **Tunnel binary missing** — `doctor` reports the exact winget install
  command; gwb never installs anything itself.
- **Daemon command with `shell=powershell`** — PowerShell ignores the
  detach flag, so `IsDaemon=true` degrades to a normal run there; the
  default `git-bash` shell is unaffected.

## Uninstall

1. `gwb stop` (if a server is running).
2. Delete `%USERPROFILE%\.gemini-win-bridge` (the config, password hash,
   OAuth clients and audit log).
3. Delete `gwb.exe`, or `pip uninstall gemini-win-bridge` / 
   `uv tool uninstall gemini-win-bridge`.
4. If you configured autostart: `schtasks /delete /tn "gwb serve" /f`.

## Development

```
uv sync
uv run pytest -q
uv run python scripts/build_exe.py
uv run python scripts/smoke_exe.py dist/gwb.exe
```

The full test suite runs on Windows (that is the target platform); CI runs
test → build → release on `windows-latest`.

## Contributing

Contributions are welcome! Please see [CONTRIBUTING.md](CONTRIBUTING.md) for
development setup and PR guidelines, and [SECURITY.md](SECURITY.md) for
reporting security vulnerabilities. Licensed under the [MIT License](LICENSE).
