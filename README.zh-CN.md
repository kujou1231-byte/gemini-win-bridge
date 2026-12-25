# gemini-win-bridge（Windows 原生 Gemini 本地助手）

[English](README.md) | [中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/kujou1231-byte/gemini-win-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/kujou1231-byte/gemini-win-bridge/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)
[![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D6.svg)](pyproject.toml)

> **致谢上游**：本项目基于 [`shiyuanzheng/gemini-win-bridge`](https://github.com/shiyuanzheng/gemini-win-bridge)（[MIT License](LICENSE)）深度二次开发增强。

Windows 原生 MCP 服务：让网页版 / 桌面版 Gemini 读写本地文件、运行命令、编排多步后台任务并控制隔离浏览器与桌面。
远程连接沿用原版三种方式（Tailscale、Cloudflare 快速隧道、自有公网地址）；支持危险命令审批、紧急只读熔断与审计留痕。

## 功能特性

- **核心文件、检索、命令与 Code Mode**：`read_file`、`write_file`、`edit_file`、`patch_file`、`list_dir`、`read_files`、`project_summary`、`grep_search`、`find_by_name`、`run_command`、`manage_task`、`execute`、`poll_execution`、`cancel_execution`、`server_info`，以及持久化工作区记忆（`memory_read` / `memory_update`）。
- **单标签页防风控自动化与自动续跑**：默认通过 ego lite（`ego-browser`）TaskSpace 调度多 Agent 与编排任务（仅显式传入 `CdpUrl` 时回退到隔离 Edge CDP），通过 SPA 内点击切换会话，带租约互斥锁、人机验证（`google.com/sorry`）冷却熔断，以及显式续跑的无锁退避重试。
- **全自动编排套件**：`autopilot_run`（本地多步流水线）、`task_watcher`（零 Token 后台事件/任务完成自动回推）、`goal_loop`（条件驱动多轮循环）、`dual_pipeline`（Git worktree 隔离计划/执行/审查）与 `swarm_board`（本地共享公屏多 Agent 协作）。
- **开发与系统扩展**：`git_worktree`、`checkpoint`、`mcp_bridge`（桥接其他本地 stdio/HTTP MCP 服务）、`browser_inspect`/`browser_act`、`desktop_inspect`/`desktop_act`、`web_fetch`、`notify_user`、`rules_skills` 与 `schedule_task`（Windows 计划任务与定时唤醒）。
- **工作区白名单 + 敏感路径黑名单**：文件工具只碰配置的工作区根目录，凭据目录（`.ssh`、`.aws` 等）一律拒绝。
- **危险命令拦截（Git Bash / PowerShell / cmd 三套语法）**：按 shell 完整解析命令行，覆盖包装器、变量展开与嵌套 shell。
- **owner 审批页 `/web`**：被拦截的命令生成待审批项，owner 在浏览器里批准，模型用 `Confirm=true` 重试。
- **会话写认领 + 磁盘审计**：两个会话不会同时写同一路径；所有工具调用持久化写入本地审计日志。
- **远程连接的 OAuth 2.1**：动态客户端注册 + 口令授权页，无需外部身份提供商。
- **交互式 TUI 向导 + 单文件 exe**：一条 `gwb` 命令完成配置；发布版 exe 无需安装 Python。

## 要求

- Windows 11（Windows 10 亦可）。
- Python 3.12+：仅源码安装需要；发布版 exe 自带运行时。
- Git for Windows：提供命令工具默认使用的 `git-bash` shell。
- 可选（远程访问）：[Tailscale](https://tailscale.com) 或
  [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/)。

## 安装

**A）下载 Release（推荐）**

1. 从 GitHub Releases 页面下载 `gwb-windows-x86_64.exe`。
2. 改名为 `gwb.exe`，放到 `PATH` 里的某个目录。
3. exe 未签名，首次运行会出现 SmartScreen 警告：点「更多信息」→「仍要运行」。

**B）源码安装**

```
pip install git+https://github.com/shiyuanzheng/gemini-win-bridge
```

或使用 uv：

```
uv tool install git+https://github.com/shiyuanzheng/gemini-win-bridge
```

需要 Python 3.12+ 与 `PATH` 中的 Git for Windows。

## 快速开始

1. 无参数运行 `gwb` 进入向导，或无头一步到位：

   ```
   gwb init --workspace D:\code --connect local
   ```

   首次运行会打印生成的 **owner 口令**——仅显示一次，请立即保存。

2. 环境自检：

   ```
   gwb doctor
   ```

   全绿即可。`local` 模式下隧道二进制缺失无妨，只有远程模式才需要。

3. 启动服务：

   ```
   gwb serve
   ```

   会打印 MCP 地址（local 模式：`http://127.0.0.1:7676/mcp`）与审批页
   （`http://127.0.0.1:7676/web`）。

4. 在 Gemini 注册连接器：打开 `gemini.google.com/customize/connectors`，
   新建连接器，粘贴 MCP 地址，**Client ID / Secret 留空**；授权页打开后粘贴
   owner 口令。

5. 在 Gemini 对话中用 `@` 提及连接器，开始干活。

## 连接模式

| 模式 | 监听 | 公网地址 | 说明 |
|------|------|----------|------|
| `local` | `127.0.0.1` | 无，无 OAuth | 供同机本地 MCP 客户端使用 |
| `tailscale` | `127.0.0.1` | `tailscale funnel --bg --yes <端口>` → `https://<DNSName>/mcp` | 需在 Tailscale 管理后台开启 Funnel 与 HTTPS 证书；地址稳定 |
| `cloudflare` | `127.0.0.1` | `cloudflared tunnel --url http://127.0.0.1:<端口>` → `https://*.trycloudflare.com/mcp` | trycloudflare 地址每次重启都会变，需更新连接器 |
| `public` | `0.0.0.0` | `publicBaseUrl`（必填、`https://`） | 自备反向代理与证书 |

Google 按 hostname 绑定连接器：同一 hostname 只能挂一个。`serve` 打印出新的
公网主机名时，请先在 Gemini 里删除旧注册再重新注册。

## 配置

查看、定位或修改 `config.json`：

```
gwb config show
gwb config path
gwb config set shell=powershell
```

| 键 | 默认值 | 含义 |
|----|--------|------|
| `workspace` | 用户主目录 | 允许的工作区根目录；可重复（`gwb init --workspace A --workspace B`） |
| `connect` | `local` | `local` / `tailscale` / `cloudflare` / `public` |
| `listenPort` | `7676` | 起始端口；被占用时向上最多试 10 个 |
| `listenHost` | `127.0.0.1` | 监听地址（`public` 模式固定 `0.0.0.0`） |
| `publicBaseUrl` | 空 | `connect=public` 时必填，必须 `https://` |
| `shell` | `git-bash` | `run_command` 使用的 shell：`git-bash` / `powershell` / `cmd` |
| `permissionMode` | `default` | 命令审批模式：`review` / `default` / `auto` / `turbo` |
| `sessionClaims` | `workspace` | 写认领模式：`workspace`（默认：同工作区可续写、跨工作区隔离、带租约）、`strict`（按传输会话严格隔离，可配置退回）、`off`（跳过检查） |
| `claimLeaseS` | `86400` | 工作区写认领无活动自动释放时长（秒，默认 24 小时） |
| `auditRetentionDays` | `14` | `<config>/audit/` 下按天滚动 JSONL 审计日志保留天数（单文件上限 10 MiB） |
| `logicalSession` | `true` | 是否按工作区根哈希（`sha256[:16]`）生成跨传输会话轮换的稳定逻辑会话键并自动恢复工作区围栏 |
| `emergencyReadonly` | `false` | 全局只读急停开关（`true` 时拒绝一切写入与命令执行） |
| `language` | 自动 | 界面语言：`en` / `zh` |
| `holdMs` | `45000` | `manage_task` 等待运行中任务的时长（500–55000） |

所有数据都在 `%USERPROFILE%\.gemini-win-bridge`（可用环境变量 `GWB_CONFIG_DIR`
覆盖）：`config.json`、`auth.json`（owner 口令哈希）、`clients.json`（已注册的
OAuth 客户端）与 `server.pid`（运行中的实例）。

## 命令参考

| 命令 | 一句话说明 |
|------|------------|
| `gwb` | 无参数：交互式安装向导（需要 TTY） |
| `gwb init [--workspace 目录] [--connect 模式] ...` | 写入 `config.json` 并打印注册步骤 |
| `gwb setup` | 显式运行安装向导 |
| `gwb doctor` | 运行环境健康检查 |
| `gwb password [--set 值]` | 生成或设置 owner 口令 |
| `gwb url` | 打印当前模式对应的 MCP 地址 |
| `gwb status` | 报告运行中的服务（pid、端口、地址） |
| `gwb stop` | 停止运行中的服务及其进程树 |
| `gwb stop-writes` | 开启全局只读急停 |
| `gwb resume-writes` | 解除全局只读急停 |
| `gwb config show\|path\|set 键=值` | 查看或修改 `config.json` |
| `gwb workspace list\|add\|remove <目录>` | 管理工作区白名单根目录（支持 `.`） |
| `gwb serve [--port N] [--no-tunnel]` | 启动 MCP 服务（本地或隧道） |
| `gwb stdio` | 以 stdio 模式运行 MCP 服务（本地客户端） |

## 工具一览

| 工具 | 一句话说明 |
|------|------------|
| `read_file` | 读取文本、Office（`.docx`/`.xlsx`/`.pptx`）、PDF（`.pdf`）或图片文件（单次最多 800 行 / 45 KB；图片内联） |
| `write_file` | 新建、覆盖（原子写）或追加文件 |
| `edit_file` | 精确匹配替换，保留原换行风格与 BOM |
| `apply_patch` | 跨单/多文件原子上下文补丁（落盘前生成写前快照） |
| `list_dir` | 列出单个目录（最多 500 项） |
| `read_files` | 单次批量读取最多 20 个文件（总上限 90 KB；小图片内联） |
| `code_outline` | 返回文件或目录的类/函数/方法签名与行号（Python AST，JS/TS 为近似提取） |
| `project_summary` | 单次返回精简目录树、Git 状态、可选根目录符号大纲与工作区记忆摘要 |
| `memory_read` | 读取当前工作区落盘进度记忆（无记忆时返回模板骨架） |
| `memory_update` | 按固定分节原子更新工作区进度记忆（32 KB 上限，拒绝凭据） |
| `grep_search` | 文本或正则搜索（最多 100 个命中） |
| `find_by_name` | 文件名通配搜索（最多 100 个命中） |
| `run_command` | 运行 shell 命令：等待窗口、后台任务与输入 |
| `manage_task` | 后台任务的状态、输出、输入或终止 |
| `execute` | Code Mode：带工具回调的沙箱 Python 片段 |
| `poll_execution` | 获取 Code Mode 执行的日志与结果 |
| `cancel_execution` | 取消运行中的 Code Mode 执行 |
| `server_info` | 报告服务版本、公网地址与工作区根目录 |

## 跨轮续作是怎么工作的

- **进度存在本机记忆文件里**：每个工作区根（按规范化路径的 `sha256[:16]` 隔离）在 `<config>/workspace-memory/<工作区根哈希>/memory.md` 维护一份固定分节的 Markdown 进度摘要（`目标`、`已定决策`、`已改文件`、`下一步`、`未决问题`），不写入用户项目目录，不污染 git 状态；单份上限 32 KB，更新前自动留快照。
- **换对话、重启也能接上**：新对话或 `mcp-session-id` 轮换后，模型按协议先调 `memory_read`（或在 `project_summary` 中读取摘要）即可继续上次进度。将具体项目目录加入白名单（并移除宽泛父目录）即可按项目完全隔离记忆与认领。
- **记忆里不存密码**：`memory_update` 只存任务进度，会拒绝写入令牌、密码、私钥或连接串等疑似凭据内容。
- **边界说明**：以上机制解决了服务端跨 session ID 轮换与记忆续作问题；如果发生“第一层问题”（Gemini Web 某一轮未向服务端发出工具调用），服务端无法代为触发，请按断连恢复操作单重连后读记忆续作。

### 断连恢复操作单

当模型某一轮突然不再调用工具，或 `/web` 提示「连接可能已过期（超过 30 分钟无调用）」时：
1. **重启 serve**：停止并重新启动 `gwb serve`。
2. **重连连接器**：在 Gemini Web 里重新连接一次 Gemini Win Bridge 连接器，不要沿用旧连接状态。
3. **先小探测**：每轮开头先让模型用 `read_file` 读项目里一个小文件；探测成功再继续设计或编码，然后调 `memory_read` 续作。
4. **探测失败时回传信息**：记录发生时间（精确到分钟）、模型回复截图、以及 `/web/audit` 对应时段的审计记录。

## 安全模型

**工作区白名单。** 文件工具把每个路径归一化为真实形态（符号链接、junction、
8.3 短名、subst 盘符、`\\?\` 前缀与大小写花招都会被归一），拒绝工作区之外的
一切路径；相对路径一律拒绝。

**敏感路径黑名单。** 以下位置永不可读写，即使位于工作区根目录内：`.ssh`、
`.gnupg`、`.aws`、`.kube`、`.docker`、`.gemini`、`.azure`、`.password-store`、
`.config/gh`、`.config/gcloud`、`.config/configstore`、`.config/op`、
`.local/share/keyrings`、`.netrc`、`.git-credentials`、`.pypirc`、`.npmrc`
（均在 `%USERPROFILE%` 下），外加 `%APPDATA%\Microsoft\Credentials`、
`%LOCALAPPDATA%\Microsoft\Credentials` 与本程序配置目录本身。

**写前快照。** `write_file` 或 `edit_file` 修改文件前，原文件字节会备份到
`<config_dir>/history/<会话>/`（每会话最多 50 次 / 200 MB，且被文件黑名单隔离），
可在 `/web` 历史列表一键恢复。经 `run_command` 触发的命令删除不做拦截式备份。

**持久化路径隔离。** 工作区内的 `.git/hooks` 与 `.git/config` 禁止通过文件工具写入
（读取仍放行）；命令若写入持久化位置（`.git/hooks`、`.git/config`、shell profile、
Startup 目录、`schtasks /create`、注册表 `Run`/`RunOnce`）须走逐条审批。

**只读端点（`/mcp/readonly`）。** 同一服务进程挂载 `/mcp/readonly`，仅注册只读工具
（`read_file`、`read_files`、`list_dir`、`project_summary`、`code_outline`、`memory_read`、
`grep_search`、`find_by_name`、`server_info`）。为只读端点签发的 OAuth token 仅带 `server:read`
scope，访问 `/mcp` 会被拒绝；全功能 token（`gemini-win-bridge`）可向下兼容访问
`/mcp/readonly`。在 Gemini Web 中可将其注册为独立的只读连接器。

**会话目录围栏与全局急停。** 可在 `/web` 会话列表将单个会话设为 `open`（默认）、
`write_fence`（写与 `run_command` 工作目录限定在绑定根内，命令内路径仍由命令守卫
处理）或 `full_jail`（读写均限定在绑定根内）。`/web` 顶部「急停」按钮及
`gwb stop-writes` / `gwb resume-writes` 可立即拒绝所有会话（含 `turbo`/`auto`）
的写文件与命令执行，状态落盘并在重启后保持，直到手动解除。

**危险命令。** 按配置的 shell 解析命令行并匹配规则表：递归删除（`rm -rf`、
`Remove-Item -Recurse`、`del /s /q` 及 PowerShell 别名 `ri`/`rm`/`rd`/`del`/
`erase`）、磁盘工具（`mkfs`、`format`、`diskpart`、`Format-Volume`）、电源
（`shutdown`、`Stop-Computer`）、git 危险操作（`git reset --hard`、
`git clean -f`、`git push --force`、配置/环境注入）与动态执行（`find -exec`、
`xargs`、`Invoke-Expression`）。编码或嵌套变形（`powershell
-EncodedCommand`、bash 内的 `cmd /c ...`）会被解码后再按目标 shell 解析。
规则表无法穷举所有写法，详见 `docs/acceptance.md` 的已知限制。

**审批流程。** 被拦截的命令返回一个待审批 id；owner 在 `/web` 页（用 owner
口令登录）批准或拒绝。批准 5 分钟内有效、仅对该命令字符串、一次性消费：模型
用同一命令加 `Confirm=true` 重试。

**stdio 模式。** 没有 HTTP 服务与审批页，危险命令永远不可用；拒绝信息会说明
原因并建议改用 `gwb serve`。

**审计。** 最近 200 次工具调用（名称、参数、结果、截断后的输出）保存在内存并
显示在 `/web` 页。

## 自启（可选，默认关闭）

gwb 不会自行注册任何开机项。如需登录时启动服务，自行创建计划任务：

```
schtasks /create /tn "gwb serve" /tr "\"C:\path\to\gwb.exe\" serve" /sc onlogon
```

说明：服务是被计划任务拉起的普通前台进程，控制台输出不可见。`gwb stop` 可像
任何实例一样停止它。删除该任务：

```
schtasks /delete /tn "gwb serve" /f
```

## 故障排查

- **`doctor` 全绿但 Gemini 连不上**：Google 按 hostname 绑定连接器。该主机名
  已挂另一个连接器时会返回 401——先在 `gemini.google.com/customize/connectors`
  删除旧注册，再重新注册。
- **隧道模式重启后 401**：token 已通过当前 Windows 用户的 DPAPI 加密持久化到
  `tokens.dat`（仅限同机同用户解密）。若 `tokens.dat` 损坏或刚执行过
  `gwb password` 改口令，在授权页重新授权一次即可。
- **`port taken`**：serve 会从 `listenPort` 起向上自动换端口（最多试 10 个）；
  实际端口以 `gwb status` 为准，固定端口用 `gwb config set listenPort=<n>`。
- **Code Mode `SnippetRejected`**：片段只能使用白名单内建名；`await` 只能用在
  `tools.<名>(...)` 调用内；禁止 `import`；用 f-string，禁用 `str.format` 系列；
  预注入名字（`tools`、`json`、`print`）不可重绑定。
- **超长路径仍然失败**：exe manifest 已声明 `longPathAware`，但系统策略也要
  允许：把 `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem` 下的
  `LongPathsEnabled` 设为 1（或经组策略开启）并重启。
- **隧道二进制缺失**：`doctor` 会给出对应的 winget 安装命令；gwb 绝不自动
  安装。
- **`shell=powershell` 下的守护进程命令**：PowerShell 会忽略 detach 标志，
  `IsDaemon=true` 退化为普通运行；默认 `git-bash` 不受影响。

## 卸载

1. `gwb stop`（若服务在运行）。
2. 删除 `%USERPROFILE%\.gemini-win-bridge`（配置、口令哈希、OAuth 客户端与
   审计日志）。
3. 删除 `gwb.exe`，或 `pip uninstall gemini-win-bridge` /
   `uv tool uninstall gemini-win-bridge`。
4. 如配置过自启：`schtasks /delete /tn "gwb serve" /f`。

## 开发

```
uv sync
uv run pytest -q
uv run python scripts/build_exe.py
uv run python scripts/smoke_exe.py dist/gwb.exe
```

测试套件全部在 Windows 上运行（目标平台）；CI 在 `windows-latest` 上依次执行
test → build → release。

## 参与贡献

欢迎提交 Issue 与 Pull Request！开发与提交流程请见
[CONTRIBUTING.md](CONTRIBUTING.md)，安全漏洞披露请见
[SECURITY.md](SECURITY.md)。本项目基于 [MIT 协议](LICENSE) 开源。
