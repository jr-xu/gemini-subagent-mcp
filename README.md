# gemini-subagent-mcp

**Arch 3 · Tart macOS 虚拟机 + Plan A · 默认并发上限 8**。宿主机（本机 Mac）上的外部代理通过 SSH 把标准 stdio MCP 请求转发到隔离的 macOS 虚拟机。每个新任务（`conv_id=""`）都在虚拟机内的 Gemini.app 打开一个全新的 Task 对话，挂载已连接目录，以任务标题开头。只有显式传入已有 `conv_id` 才会续办。最多 8 个任务可以同时推进，辅助功能（AX）操作串行执行。

```text
宿主机    Antigravity / Codex / Claude Code / Cursor → gemini-subagent-mcp --vm
                                                      ↓ SSH stdio
虚拟机    任务派发服务: gemini-subagent-mcp → subagent.db → daemon → AX helper → Gemini.app
          命令执行服务: Gemini.app Local MCP → gemini-subagent-host-mcp → bus.db → worker → /bin/bash -c
共享目录  宿主机项目目录 ↔ VirtioFS ↔ 虚拟机 Connected Folder
```

这里的 `--role host` 指负责执行命令的 worker（`gemini-bus` 命令执行服务），在该架构中它运行于**虚拟机内**。命令以虚拟机登录用户身份执行，共享目录内的改动会直接写回宿主机。先阅读[安全边界](SECURITY.md)。

## 快速开始

准备 Apple Silicon Mac、Tart 和已创建的 macOS 虚拟机。宿主机和虚拟机两端均需准备 `uv`、`rsync`、Python ≥ 3.11 和本项目源码。虚拟机内还需要 Xcode Command Line Tools（`swiftc`、`clang`）、已登录并支持 Task 模式的 `/Applications/Gemini.app`、可交互的 Aqua 桌面和已启用的密钥 SSH 登录。用普通用户在各自的仓库根目录执行安装命令。以下名称和绝对路径均需按实际环境替换。

### 1. 在宿主机安装 CLI，配置共享目录

```bash
bash install.sh --no-service
export PATH="$HOME/.local/bin:$PATH"
mkdir -p -m 700 "$HOME/.config/gemini-subagent"
```

`--no-service` 只安装命令，不在宿主机创建 AX 应用或加载虚拟机内服务。末尾的本机只读诊断允许未就绪。将以下内容保存为 `~/.config/gemini-subagent/vm.json`。选用专用 SSH 私钥，仅共享必要的项目根。每个挂载名和目录末级名称应唯一，各根互不嵌套。

```json
{
  "vm_name": "dev-macos",
  "ssh_user": "vmuser",
  "ssh_key": "/Users/<user>/.ssh/dev_macos",
  "mounts": [
    {"name": "project", "host_path": "/Users/<user>/work/project", "guest_path": "/Volumes/My Shared Files/project"}
  ]
}
```

```bash
chmod 600 "$HOME/.config/gemini-subagent/vm.json" "/Users/<user>/.ssh/dev_macos"
gemini-subagent install-vm-service --dry-run
```

首次配置时可在带图形界面的虚拟机中完成登录和授权。用相同的共享参数启动，例如 `tart run --dir=project:/Users/<user>/work/project dev-macos`。核对实际挂载点与 `guest_path` 一致。确认虚拟机账号可用密钥非交互登录，并核验其 SSH 主机密钥。桥接按 VM 名在专用的 `~/.config/gemini-subagent/vm_known_hosts` 中记录密钥。

### 2. 在虚拟机内安装两个服务并授权

```bash
export PATH="$HOME/.local/bin:$PATH"
bash install.sh --role all --allowed-roots "/Volumes/My Shared Files/project"
```

1. 在 Gemini.app 的 Connected Folders 中逐个连接虚拟机共享挂载点。若需要多个 worker 允许根，用冒号分隔绝对路径。
2. 在虚拟机「系统设置 → 隐私与安全性 → 辅助功能」只授权安装目录中的 `GeminiSubagent.app`，默认路径为 `~/.local/share/gemini-subagent/GeminiSubagent.app`。若有按应用控制选项，允许它操作 Gemini.app。无需授权终端、IDE 或 worker。
3. 在 Gemini.app Local MCP 中只注册命令执行服务 `gemini-bus`，命令为虚拟机内的 `/Users/<vm_user>/.local/bin/gemini-subagent-host-mcp`。调用 `get_host_info` 确认 worker 及允许根。禁止向 Gemini.app 注册任务派发 MCP（`gemini-subagent-mcp`）或委托技能。
4. 重启 daemon，等候心跳。检查下面输出中的 `gemini_app.active_user_alias`。

```bash
gemini-subagent restart --role subagent
gemini-subagent doctor --read-only --json
```

**VirtioFS 必做预检**。先确认共享内容可恢复，再在隔离虚拟机的登录账号下执行以下命令。把整个 `<alias>` 替换成上一步的真实别名。此偏好影响该账号的所有相关文件夹，只消除备份警告，不提供备份。切勿在日常使用的宿主机上设置。

```text
defaults write com.google.GeminiMacOS <alias>_backup_warning_suppressed_for_all -bool true
```

必要时重新启动虚拟机内的 Gemini.app，确认 `gemini_app.backup_warning_suppressed` 为 `true`。再运行 `gemini-subagent doctor --read-only --strict --json`。虚拟机本地检查只对未抑制的 VirtioFS 警告给出提示，宿主机的 VM 严格检查会将明确的 `false` 判为未就绪。

### 3. 在宿主机托管 VM，接入外部代理

先正常关闭手动启动的 VM，避免两个进程争用同一实例。宿主机的 LaunchAgent 以无图形窗口、无音频、无剪贴板模式启动 Tart。确保虚拟机启动后登录目标用户、桌面可交互且 Gemini.app 已运行。宿主机锁屏可以与虚拟机工作并存，宿主机休眠、虚拟机锁屏或显示器休眠仍会影响任务。

```bash
gemini-subagent install-vm-service
# 等待 SSH、虚拟机桌面、daemon 和 worker 就绪
gemini-subagent vm-doctor --strict --json
gemini-subagent setup-agent --agent all --vm
```

检查 `ready`、`issues` 和 `hints`（含 `gemini_app.ui_warning` 窗口/侧边栏可读性提示）。每个挂载点都须被虚拟机连接目录和有效派发根覆盖。若 `vm_plist_drift=true`，核对配置后重新运行 `install-vm-service`。未安装 VM plist 时也能检查手动启动的虚拟机。两种 doctor 默认按 `ok` 退出，`--strict` 按 `ready` 退出。`doctor` 不带 `--read-only` 时可初始化或迁移数据库，`vm-doctor` 始终请求虚拟机只读诊断。

重启客户端。用宿主机绝对路径调用 `get_subagent_health(cwd="/Users/<user>/work/project")`，确认 `db_ok`、`daemon_alive`、`ax.ok`、`ax.ui_warning`、`dispatch_allowed` 和 `dual_allowlist.mount_dir`。缺库时 `db_ok` 也可能为真，用 `guest_doctor.northbound.schema_ready` 复核。涉及命令时再确认 `dual_allowlist.ok`、worker 状态和 `approval_policy`。

## 并发、审批和派发

在**虚拟机内**用 `install-service` 更新服务参数。daemon 默认并发上限为 8 个任务，worker 模板默认上限为 4 个并发命令。两者分别计数。以下配置保持自动审批关闭，并将两个上限都设为 8。

```bash
gemini-subagent install-service --role all \
  --max-concurrent-tasks 8 --max-workers 8 \
  --allowed-roots "/Volumes/My Shared Files/project" --approval-policy deny
```

- `--role subagent`（默认）或 `all` 支持 `--max-concurrent-tasks N`、`--approval-policy deny|readonly_gemini_bus|allowlist`、`--approval-allowlist TOOLS`（逗号分隔）和 `--allow-unrestricted-roots`。最后一项允许 daemon 接受空根列表，MCP 还会独立校验，建议始终显式配置根目录。不要为通过预检而放宽权限。
- `--role host` 或 `all` 支持 `--max-workers N`、`--allowed-roots PATHS`。显式参数覆盖已有值。省略参数时保留原 plist 中的设置。未配根时直接调用命令执行服务可能不受目录限制。
- `install-service` 和 `install-vm-service` 都支持 `--dry-run` 和 `--no-load`。

新任务用简短、可区分的标题起头，在 brief 中写清可改文件、禁区和验收条件。示例为 `dispatch_subagent` 的文件审查请求。

```json
{
  "cwd": "/Users/<user>/work/project",
  "prompt": "Check parser empty-input handling\nRead-only review of src/parser.py without running shell commands. List edge cases, evidence, and checks to run.",
  "conv_id": "",
  "request_id": "parser-review-001",
  "host_commands": false,
  "tool_approval_mode": "deny"
}
```

并行任务先全部入队。按 ID 轮询时，建议将 `wait_seconds` 设为 `get_subagent_health` 返回的 `default_wait_seconds`。多任务也可用 `gemini-subagent wait --vm` 等待终态，减少空轮询。使用独立且不重叠的工作区，同一 Git 仓库的子目录可能共用工作区锁。并行修改同一项目时，可在共享根下创建各自独立的克隆，验收后再整合。宿主机路径仅在已知字段中映射，提示正文和命令内容不会自动改写。

## 客户端与配置

`setup-agent --agent all --vm` 向四个外部客户端写入任务派发命令的绝对路径和 `["--vm"]` 参数。也可单选下表中的客户端，先用 `--dry-run` 预览。VM 配置会刷新 `PATH` 和两个等待时间，移除本地 `GEMINI_BUS_DIR` 与 `SUBAGENT_STATE_DIR`，保留其他自定义字符串环境项。Codex 还设置 `tool_timeout_sec = 300`。

| 客户端 | 用户配置 | [委托技能](skills/gemini-subagent/SKILL.md) |
|---|---|---|
| Antigravity（`antigravity`） | `~/.gemini/config/mcp_config.json` | `~/.agents/skills/gemini-subagent` |
| Codex（`codex`） | `~/.codex/config.toml` | `~/.codex/skills/gemini-subagent` 是由 `setup-agent` 管理的符号链接，指向 `~/.agents/skills/gemini-subagent` |
| Claude Code（`claude`） | `~/.claude.json` | `~/.claude/skills/gemini-subagent` |
| Cursor（`cursor`） | `~/.cursor/mcp.json` | `~/.cursor/skills/gemini-subagent` |

`gemini-subagent-mcp --vm` 等同于 `gemini-subagent subagent-mcp --vm`。仅任务派发 MCP 可通过 `SUBAGENT_VM_MODE=1` 启用代理。支持 `--vm` 的命令也接受 `--vm-config PATH`（隐含 `--vm`）。`vm-doctor` 和 `install-vm-service` 使用 `--config PATH`。显式路径优先于 `SUBAGENT_VM_CONFIG`，再回退到默认配置文件。配置字段及环境变量见[接口契约](CONTRACTS.md)。

## 运维与卸载

下表命令均以 `gemini-subagent` 开头。前七项省略 VM 参数时操作当前机器；无 MCP 的纯 Shell 代理可直接用 `vm-doctor` / `dispatch --vm` / `wait --vm` / `status --vm` / `cancel --vm` / `logs --vm` 走完完整闭环。

| 命令 | 行为 |
|---|---|
| `dispatch --vm --cwd DIR (--prompt TEXT \| --prompt-file PATH) [--conv-id ID] [--request-id ID] [--no-host-commands] [--tool-approval-mode MODE] [--json]` | 通过 CLI 派发或追问子任务并立即返回（`--prompt-file -` 读标准输入，`--vm` 下经 SSH stdin 透传正文，不经命令行参数） |
| `cancel --vm TASK_ID [--cancel-host-commands] [--json]` | 请求取消指定子任务（可选联动取消同工作区 shell 命令） |
| `status --vm [--role ROLE] [--cwd DIR] [--limit N] [--task-id ID ...] [--json]` | 查看虚拟机心跳与近期任务，默认每个角色 10 条。可按任务 ID 筛选，目录传宿主机路径 |
| `wait --vm TASK_ID... [--any] [--timeout N] [--interval S] [--json]` | 批量等待子任务进入终态（加 `--any` 在首个终态即返回用于流式接力），JSON 中的 `result_path` 映射到宿主机 |
| `logs --vm [--role ROLE] [--source result\|log] [TASK_ID]` | 读取虚拟机服务日志、任务结果或每任务事件日志（`--source log`）。默认任务派发面，命令输出用 `--role host` |
| `clean --vm [--role ROLE] [--keep-days 14] [--keep-min 50] [--dry-run]` | 清理虚拟机终态记录，建议先预览。默认处理两个角色 |
| `restart --vm` | 默认或 `--role all` 重启宿主机 Tart LaunchAgent，可能中断所有任务。单独传 `--role subagent` 或 `--role host` 只重启对应虚拟机服务 |
| `install-vm-service [--tart-bin PATH]` | 写入并加载 `com.local.gemini-subagent.vm`。自定义 Tart 绝对路径建议同步写入配置的 `tart_bin`，以便检查一致性 |
| `doctor --role all --read-only --strict --json` | 在虚拟机内检查两套数据库、服务、权限和允许根 |
| `vm-doctor --strict --json` | 在宿主机检查配置、plist、SSH、虚拟机诊断和共享目录 |
| `resolve-mount --dir DIR [--json]` / `build-helper` | 在虚拟机内查找连接目录或按需构建 AX helper |
| `refresh-env` / `unlock DIR` / `unlock --all` | 在虚拟机内请求 worker 刷新环境，或在确认残留进程结束后解除工作区隔离 |

`install.sh` 将文件同步到专用空目录或已标记的安装树，执行 `uv sync --frozen`，将 CLI 和两个 MCP 入口链接到 `~/.local/bin`。自定义目录用 `--dir PATH`，不要在安装树内存放个人文件。`--offline` 使用本地缓存，`--add-path` 更新 zsh 配置，`--test` 在安装副本显式加载 dev 组运行 pytest。`--role host` 只测 `tests/test_host_core.py` 和 `tests/test_mcp_common.py`，无需原生编译器。开发门禁在源码目录运行 `bash scripts/check.sh --offline`，覆盖 Ruff、Shell、Swift、C、导入隔离、全量测试及 wheel 资产与版本。默认使用 `uv build`。已有完整离线环境（含 dev、lint 和 Hatchling 及其依赖）时，可设置 `UV_NO_SYNC=true UV_NO_BUILD_ISOLATION=true` 跳过依赖同步，在当前环境直接调用 Hatchling 构建同一 wheel。

任务派发服务可用 `--codesign-identity ID` 指定稳定证书。升级沿用已保存身份，`-` 代表临时签名，也是首次安装的默认值。签名变化后可能需要重新授权辅助功能。

退出相关客户端，在对应系统中运行 `bash uninstall.sh --dry-run` 预览，再去掉 `--dry-run` 执行。自定义安装传相同的 `--dir PATH`。默认卸载本项目的 daemon、worker、对应 plist、命令链接和安装树。

- 宿主机加 `--vm` 可一并卸载 VM LaunchAgent。`--all --vm` 还删除默认 `vm.json`，保留 VM 镜像、SSH 私钥及专用主机密钥文件。
- `--all` 另清理默认任务派发状态、客户端中的任务派发条目与同名技能。若 VM 服务仍加载且未传 `--vm`，会告警并保留其日志目录。缺少 `tomllib` 时保留 Codex 配置并提示手动移除条目。解析失败的配置保持原样，卸载完成后返回非零。
- 卸载不清理命令执行面数据、项目内的 `.gemini-task/`、shell 配置、TCC 授权或 Gemini.app Local MCP 注册。按需检查自定义路径并撤销授权。

## MCP 参考

无默认值的参数必填。以下布尔值采用 JSON 写法。`dispatch_subagent` 始终立即返回，有界等待统一由 `get_subagent_status` 承担；`run_host_command` 中 `wait_seconds=-1` 使用默认等待，`0` 立即返回。任务派发端默认等待 / 上限为 45 / 55 秒（`SUBAGENT_DEFAULT_WAIT_SECONDS`、`SUBAGENT_MAX_WAIT_SECONDS`；`setup-agent` 为 Antigravity / Codex 写入 120 / 150 秒，并为 Codex 设置 `tool_timeout_sec = 300`），命令执行端为 15 / 17 秒（`GEMINI_BUS_DEFAULT_WAIT_SECONDS`、`GEMINI_BUS_MAX_WAIT_SECONDS`）。

### 任务派发服务（`gemini-subagent`）

| 工具 | 参数及默认值 | 用途 |
|---|---|---|
| `dispatch_subagent` | `cwd, prompt, conv_id="", model="", timeout_minutes=15, request_id="", tool_approval_mode="deny", host_commands=true` | 立即入队并返回 `task_id`，时限 1–120 分钟，提示最多 256 KiB |
| `get_subagent_status` | `task_id, wait_seconds=0` | 查询状态、终态摘要与工作区活动 |
| `read_subagent_result` | `task_id, source="result", start_line=0, end_line=0, search="", max_chars=6000, cursor=""` | 结果或 `log`，每页 256–12000 字符 |
| `cancel_subagent_task` | `task_id, cancel_host_commands=false` | 请求取消，联动可能误停同工作区其他命令 |
| `list_subagent_tasks` | `limit=10, status="", cwd=""` | 查最近任务，1–200 条 |
| `get_subagent_health` | `cwd=""` | 查 `db_ok`、AX、服务和目录策略 |

### 命令执行服务（`gemini-bus`）

| 工具 | 参数及默认值 | 用途 |
|---|---|---|
| `run_host_command` | `command, cwd, timeout_seconds=120, wait_seconds=-1, request_id=""` | 在绝对目录执行，0 继承 worker 时限，显式 1–3600 秒 |
| `get_task_status` | `task_id, wait_seconds=0` | 查询退出码、摘要和续读参数 |
| `read_task_output` | `task_id, start_line=0, end_line=0, search="", context_lines=3, max_chars=4000, cursor=""` | 日志，匹配上下文 0–10 行，每页 256–8000 字符 |
| `cancel_task` | `task_id` | 取消排队任务或终止进程组 |
| `list_tasks` | `limit=10, status="", cwd="", workspace=""` | 查最近任务，1–200 条 |
| `get_host_info` | `cwd="", include_path=false` | 检查 worker、环境与工具路径 |

### 任务生命周期与边界

- 给每个意图独立的 `request_id`，保存 `task_id`。等待到期不代表执行超时，继续轮询对应状态工具，禁止重复派发。断线先查列表。状态从 `pending` 到 `running`（任务派发端另有 `dispatching`），终态为 `done`、`failed`、`cancelled`、`timed_out`、`interrupted`。
- 任务派发端将任务提示写入 `<cwd>/.gemini-task/<task_id>/brief.md`。要求逐步写 `result.md`，完成后最后一行单独写 `DONE`。聊天回复不能代替结果文件。按 `next_read` 续读，再用 `next_cursor` 翻页；读取每任务日志（`SUBAGENT_STATE_DIR/logs/<task_id>.log`）传 `source="log"`，翻页时须同时重复 `source="log"` 与 `cursor=next_cursor`。行号从 1 起，结束行包含在内，0 表示默认边界。`file_truncated` 表示已触及文件读取上限。
- 续办使用原 `conv_id` 和新的请求 ID。`model` 可覆盖 `SUBAGENT_DEFAULT_MODEL`，没有 thinking-effort 调节参数。锁屏、显示器休眠或 TCC 拒绝时 AX 操作会受阻，不会自动解锁。恢复桌面后先查原任务。
- `tool_approval_mode` 默认 `deny`，另有 `readonly_only`、`allow_host_commands`，不可超过 daemon 在 `subagent_state.json` 中声明的审批上限（超限会在预检失败）。待确认时先检查卡片、策略及任务日志 `logs/<task_id>.log`。不要为消除等待而放宽权限。
