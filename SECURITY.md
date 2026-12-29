# 安全边界

## 隔离虚拟机与窗口焦点

Arch 3 把 Gemini.app、AX 自动化、任务队列和命令执行 worker 放在专用的 Tart macOS 虚拟机中。宿主机（本机 Mac）只运行外部客户端、任务派发 SSH 代理和 VM LaunchAgent。仅共享必要的项目根，排除用户主目录、SSH 私钥、凭据和服务配置。VirtioFS 允许虚拟机写回共享内容。虚拟机修改的构建脚本、钩子和依赖在宿主机上执行前都需要审查。

Plan A 以隔离的无头虚拟机为运行环境。新任务会打开新对话、切换 Task 模式、挂载文件夹并写入提示。默认并发上限为 8 个任务，AX 操作串行，仍可能切换窗口焦点、侧边栏选择和滚动位置。不要与人工操作或另一套 AX 自动化共用该桌面。daemon 派发前要求 Gemini.app 已运行，底层 Swift `dispatch` 自身具备启动应用、打开主窗口的能力。被动状态查询不切换选中会话，检查确认卡、续办和停止操作可能切换会话。

宿主机的 `com.local.gemini-subagent.vm` 通过 `caffeinate -i` 防止空闲休眠，Tart 关闭图形窗口、音频与剪贴板。虚拟机仍要有已登录、可交互的 Aqua 会话。宿主机锁屏不会解锁虚拟机。遇到锁屏、显示器休眠、密码要求或缺少辅助功能授权时，先检查虚拟机状态，禁止自动绕过保护。

### VirtioFS 备份警告

共享目录可能触发阻断派发的备份警告。先确认宿主机有独立、可恢复的备份，再在**隔离虚拟机**用当前 Gemini.app 账号的 `gemini_app.active_user_alias` 替换整个 `<alias>`，执行下列偏好设置。

```text
defaults write com.google.GeminiMacOS <alias>_backup_warning_suppressed_for_all -bool true
```

`*_backup_warning_suppressed_for_all` 对该别名下的相关文件夹统一生效，范围超出本次挂载和单个任务。此设置会隐藏警告，不能提供备份、阻止覆盖或限制文件访问。不要在个人宿主机上设置。虚拟机 `doctor --read-only --json` 返回的 `gemini_app.backup_warning_suppressed` 应为 `true`。若为 `null`，先确认账号和偏好文件是否可读。`vm-doctor --strict` 会拒绝明确的 `false`。

### SSH 信任

`vm.json` 和 SSH 私钥使用当前用户持有的单链接普通文件，权限设为 `0600`，并逐级以 `O_NOFOLLOW` 校验祖先目录，拒绝 `..` 和非可信符号链接父目录。SSH 显式指定隔离的 `UserKnownHostsFile`（`~/.config/gemini-subagent/vm_known_hosts`，`0600`）、`GlobalKnownHostsFile=/dev/null` 与 `HostKeyAlias=<vm_name>`，以 VM 名标识虚拟机，避免复用动态 IP 时混淆身份。即使更换配置文件路径，专用密钥记录文件也保持不变。

`StrictHostKeyChecking=accept-new` 首次自动接受新密钥，后续拒绝变更。首次连接前应通过独立渠道核实虚拟机身份，必要时预置已核验的密钥。VM 重建后先核实新指纹再处理旧记录。SSH 关闭代理转发、X11、连接复用和转发通道。空闲断线后代理可以重连并恢复 MCP 初始化，在途调用不会重放。断线后按任务 ID 或列表核实结果。

## 虚拟机进程与权限

仓库内容、提示、工具输出、确认卡和任务结果都可能包含诱导指令。命令执行 worker 以虚拟机登录用户身份运行 `/bin/bash -c`，能读取该用户可见文件、写入工作区外路径和访问网络。命令没有单独的 OS 沙箱。不要在 brief、命令行或日志中放入密钥。两个服务共享同一 UID，保护安装树、plist、数据库与可执行文件。

- `com.local.gemini-subagent.daemon` 经签名的 `GeminiSubagent.app` 使用辅助功能。只向该应用授予必要的 AX 权限。其 LaunchAgent 设置 `Umask=63`（`0077`）。`doctor` 与 `get_subagent_health` 读取 daemon 的 `ax_check`（含窗口与侧边栏可读性诊断），带目录的健康检查还会调用无需 TCC 的 `resolve-mount`。
- `com.local.gemini-subagent.worker` 负责执行命令。不要向 worker、通用 shell、终端或外部 IDE 授予辅助功能权限。
- `launcher.c` 忽略调用者参数，使用编译期固定的 daemon 和 helper 路径。签名启用 Hardened Runtime。启动器逐级检查 daemon 路径，要求目标为本用户或 root 拥有、组和其他用户不可写的单链接普通可执行文件。
- 启动器为 daemon 建立独立进程组，通过 `kqueue` 将 `SIGTERM`、`SIGINT`、`SIGHUP` 只转发给 daemon。首次信号启动默认 160 秒的退出宽限期，重复信号不延长。超时或监控失败时向整个子进程组发送 `SIGKILL` 并回收 daemon。单独的 worker 由自己的服务管理。

启动前清除 `PYTHON*`、`DYLD_*`、`__PYVENV_LAUNCHER__`、`OPENSSL_*`、`PATH`、`DEVELOPER_DIR`、`TOOLCHAINS`、`SDKROOT`、`XCRUN_*`、`SWIFT_*`、`XCODE_*` 以及五个精确匹配的覆盖项（`GEMINI_SUBAGENT_DAEMON_BIN`、`GEMINI_SUBAGENT_HELPER_BIN`、`GEMINI_SUBAGENT_PLIST`、`GEMINI_SUBAGENT_ACCOUNT_CONFIG`、`GEMINI_SUBAGENT_USER_ALIAS`）。启动器随后重置 `PATH=/usr/bin:/bin:/usr/sbin:/sbin`，仅在编译时指定了 helper 路径时重新设置 `GEMINI_SUBAGENT_HELPER_BIN`；`ax_client` 调用 `/usr/bin/{lipo,xattr,swiftc}` 时同样传入净化环境。

ad-hoc 签名在升级后可能因代码哈希变化而失去辅助功能授权。核对安装路径后重新勾选 `GeminiSubagent.app`，或用 `--codesign-identity ID` 指定稳定证书。启动器缓存检查目录、可执行文件、Info.plist 和构建摘要，不能证明二进制未被篡改。托管 helper 以及带摘要的覆盖路径走构建检查，外部可执行文件在没有摘要时可能被直接执行，只使用可信的 `GEMINI_SUBAGENT_HELPER_BIN`。

## 目录与队列

默认 `host_commands=true` 时，任务派发端要求真实目标目录位于 **Connected Folders ∩ GEMINI_BUS_ALLOWED_ROOTS**。选择最深匹配的连接目录，排除 `/`、`/Users`、`/Volumes`、`/tmp`、`/private/tmp` 及对应 `/System/Volumes/Data` 宽泛根。worker 心跳失效、命令关闭、根列表为空或无效、目录不匹配、工作区被隔离或隔离查询出错时，预检失败。若 `bus.db` 缺失，MCP 会退回心跳中的隔离列表（字段缺失时按空列表处理，值为 `null` 或条目格式非法时 fail-closed 返回 `host_quarantine_unavailable`）。daemon 的 `read_host_workspace_activity` 用 `db_checked` 区分已查库和缺库，缺库时仍需校验心跳中的隔离数据，非法数据会置 `degraded=true`。保持 `SUBAGENT_ALLOW_UNRESTRICTED_ROOTS=0`，设为 `1` 会放行未配置的空根列表。

安装 worker 时可用 `--allowed-roots PATHS` 指定冒号分隔的绝对路径，只允许必要的项目目录。直接调用命令执行服务不经过任务派发预检。worker 未设置根列表时不限制 cwd，且 cwd 检查无法约束绝对路径、`cd`、子进程或网络。`host_commands=false` 允许仅应用任务跳过 worker 就绪要求，仍需连接目录，也不会撤销已有工具权限。

任务派发端只读查询 `bus.db` 和 `subagent.db` 时使用私有临时副本与只读快照（macOS APFS 上优先 `clonefileat` 无打开克隆），避免 SQLite 改写原库 WAL 索引或释放同进程 POSIX 字节范围锁。`db_ok=false` 时查看 `db_error`，不要据零计数认定没有在途任务。缺库时 `db_ok` 仍可为真。`doctor --read-only` 通过私有临时副本读取已提交的快照，可核对 `schema_ready`。

活动按工作区关联，可能包含其他任务的命令片段。保留 `cancel_host_commands=false`，除非明确授权终止重叠任务。只有任务派发端的取消请求被接受且显式启用联动时，`cancel_subagent_task` 才会尝试取消重叠的命令任务，可能波及其他任务。取消不撤销既有副作用。

## 确认卡审批上限

`SUBAGENT_TOOL_APPROVAL_POLICY` 在 daemon 环境中设置。请求只能缩小范围。

| daemon 策略 | 可自动批准的最大集合 |
|---|---|
| `deny`（默认或未知值） | 无 |
| `readonly_gemini_bus` | `get_task_status`、`read_task_output`、`list_tasks`、`get_host_info` |
| `allowlist` | `SUBAGENT_TOOL_APPROVAL_ALLOWLIST` 指定的逗号分隔工具名，规范化后精确匹配，忽略通配符条目 |

请求 `tool_approval_mode=deny` 禁止自动点击，`readonly_only` 再与四个查询工具取交集，`allow_host_commands` 仍受上表限制。任务派发预检要求 daemon 在线且 MCP 进程允许派发。心跳缺少 `allow_dispatch` 时按允许处理，字段存在时只接受布尔值 `true`。超出审批上限或申请自动审批但无可用工具时拒绝入队。`doctor` 在 daemon 离线时按当前环境与 plist 预测配置，此时 MCP 健康检查的 `dispatch_allowed` 为 `false`。

在 `allowlist` 模式下，daemon 发布清洗后保留前缀的条目。策略层在 `host_commands=false` 时排除六个命令工具（含 `cancel_task`）以及带命令服务前缀的条目。工具名规范化只剥离识别出的 gemini-bus 前缀，保留第三方 `mcp__*__` 前缀，拒绝 Unicode 控制/格式字符并仅做 ASCII 小写折叠。当 `host_commands=false`、worker 离线或工作区被隔离时，daemon 会向 helper 传递 `--deny-host-prefixed`；对仅允许带前缀的自定义条目传递 `--require-host-prefixed`，在点击前按原名复核并在记录审计前再次校验。

只读结果也可能泄露敏感数据。工具名匹配无法验证参数或命令安全性，放行 `run_host_command` 意味着信任任意命令。手动授权、应用已有持久授权和未出现确认卡的操作不受自动点击策略控制。

自动审批计数上限 `SUBAGENT_MAX_AUTO_APPROVALS_PER_RUN` 默认每任务 20 次，设 0 可禁用。命令工具还要检查 worker 存活及工作区隔离。helper 被动检查不切换会话，`--inspect-attention` 可选中待处理会话。自动审批要求唯一可识别的确认卡。helper 从包含有效按钮对的最内层容器定位卡片，拒绝多标题和已识别的危险提示（含单标题卡片内冲突文本）。缺少 `AXHeading` 时仅在首项为直接子级 `AXStaticText` 且无冲突时尝试识别。点击前会复核会话、卡片与按钮，检查可见标签和 `AXHelp`，仅选择 `Allow once` 或 `Allow`，排除识别出的永久或会话授权。

在 `subagent.db` 的 `approval_audit` 中可查任务、会话、原始工具名、规范名、策略、决定、原因与时间。daemon 收到匹配的 `tool_allowed` 回执后原子记录 `allow` 并计数，未通过复核的异常点击也会强制记录审计并扣减配额。执行中超时、信号终止或输出不是 JSON 对象时，`run_helper_json` 会标记 `ambiguous=true`。界面操作可能已经发生，先核对会话和任务状态，避免重复操作。派发、执行及两端取消工具的 `destructiveHint=true` 仅供客户端提示。

## 防递归

1. **注册隔离**。外部代理使用任务派发 MCP（`gemini-subagent-mcp`），Gemini.app Local MCP 只接命令执行 MCP（`gemini-subagent-host-mcp`）。禁止把任务派发技能放到 `~/.gemini/config/skills/` 或 `~/.gemini/skills/`，策略模块提供误装扫描。宿主机代理与虚拟机 MCP 都会检查派发来源。
2. **命令来源**。worker 注入 `GEMINI_BUS_IN_HOST_COMMAND=1` 和 `GEMINI_BUS_HOST_TASK_ID` 并剥离 `SUBAGENT_ALLOW_NESTED`，任务派发端拒绝带前者的派发。
3. **应用来源**。检查 `APP_SANDBOX_CONTAINER_ID` 中的 Gemini 标识及 Gemini.app 祖先进程，命中即拒绝。
4. **任务路径**。进程当前目录及原始/解析后的目标 `cwd` 若含 `.gemini-task` 路径分量（兼容 APFS 大小写折叠与 NFD 归一化）即拒绝。

环境标记和进程识别用于防误调用，无法抵御主动清除标记的同用户代码。`SUBAGENT_ALLOW_NESTED=1` 仅供测试。

## 状态与文件

安装和卸载仅使用专用目录。macOS 上按 NFD 归一化和大小写折叠比较路径，防止把共享目录或总线的祖先当作安装树。卸载还检查安装标记。标记无法证明目录内容可信。脚本优先检查已标记安装的解释器，然后优先找 Python 3.11+（PATH 与隔离离线 `uv python find`），最后才在检测到开发工具时尝试系统 Python。请使用可信 PATH。

任务派发端私有状态目录及其 `logs/` 子目录使用 `0700`，数据库、锁、状态文件和私有日志（含 `logs/<task_id>.log`）使用 `0600`。任务文件在项目内，可能被版本控制、同步或索引；`prepare_task_dir` 会在 `mount_dir` 边界内以 `O_NOFOLLOW` 和属主/单链接校验尽力将 `.gemini-task/` 幂等写入本地 `.git/info/exclude`（兼容同挂载根内 worktree 的 `commondir`，不改 `.gitignore`），提交前仍须核查暂存区。保留活跃任务的文件，只在验收并确认无续办需要后按任务 ID 清理。日志和审计中也可能出现敏感内容。

读取任务日志和 `result.md` 时防范符号链接和 FIFO。固定父目录，使用 `O_NOFOLLOW | O_NONBLOCK` 打开，对文件描述符用 `S_ISREG` 验证普通文件、属主并拒绝多重硬链接，限制读取量（默认 2 MiB）。超限或不完整结果不能作为完成依据。末行 `DONE` 只证明符合交付协议，仍需核验变更和测试。

## 独立停用与处置

- 在所有任务派发 MCP 进程和 daemon 的实际启动环境设置 `SUBAGENT_ALLOW_DISPATCH=0`，阻断新派发及 daemon 领取。
- 在实际运行的 worker 环境设置 `GEMINI_BUS_ALLOW_HOST_COMMANDS=0`，阻断新的命令执行。

修改后重新加载对应 LaunchAgent、重启相关 MCP 客户端并检查健康信息。终端临时 export 不会更新已运行服务。两个开关独立，均不能保证终止已启动的进程。发现异常时先隔离客户端，检查两端在途任务及进程，按 ID 取消，保留脱敏日志和审批记录，核查改动并轮换可能暴露的凭据。
