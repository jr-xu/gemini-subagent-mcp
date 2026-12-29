# 项目协作规则

先明确验收标准，只改目标所需范围。按根因修复，不为单例打补丁，不引入无关抽象或依赖。

## 核心原则

1. **目标与边界先行**：明确预期行为与边界条件，Diff 收敛至最小，严禁顺手重构或夹带无关变更。
2. **克制抽象，拒绝冗余**：不为假设的未来需求提前预留配置或接口，不新增非必要的类、中间层或外部依赖。
3. **根因修复，拒绝特判补丁**：从底层逻辑与业务规则入手，严禁针对特定输入或单个用例硬编码特判。

## 架构与工程边界

- `AGENTS.md`、[契约](CONTRACTS.md) 与 [安全模型](SECURITY.md) 定义核心约束与分层边界，未经明确授权不得改写。
- 命令执行面（`gemini_subagent.host`）严禁导入 `gemini_subagent.subagent` 或 `gemini_subagent.vm_bridge`（由 `maxwell.toml` 的 `[code.dag]` 与 `scripts/check.sh` 双重校验）。
- 禁止在 `maxwell.toml` 白名单外新建 `.md` 文件，现有文档按现状原地更新。
- 源码、脚本、样例配置与文档不得写入本机用户名、真实绝对路径或密钥。
- 运行测试与检查时设置 `PYTHONDONTWRITEBYTECODE=1`（`scripts/check.sh` 已默认设置），临时缓存统一写入 `.build/`。

## 交付前检查

- 执行 `bash scripts/check.sh`（覆盖 `ruff`、`bash -n`、Swift/C 编译自测、host 隔离、全量 `pytest` 与 wheel 校验）。
- 执行 `maxwell check --strict`（覆盖文档、磁盘、AST DAG/复杂度/死代码与自定义检查）。
- 首次克隆仓库后执行 `maxwell install-hook` 安装受保护分支 `reference-transaction` 钩子。
