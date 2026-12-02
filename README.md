# Agentic SWE

<a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white" alt="Python"></a>
<a href="https://docs.pydantic.dev/"><img src="https://img.shields.io/badge/Pydantic-v2-purple?logo=pydantic&logoColor=white" alt="Pydantic"></a>
<a href="https://docs.pytest.org/"><img src="https://img.shields.io/badge/pytest-tested-blue?logo=pytest&logoColor=white" alt="pytest"></a>
<a href="https://platform.openai.com/"><img src="https://img.shields.io/badge/OpenAI_Compatible-API-purple?logo=openai&logoColor=white" alt="OpenAI Compatible"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green" alt="MIT"></a>

面向日常软件开发的通用本地 **Coding Agent**。支持在任意本地项目目录下通过交互式 CLI（`agentic-swe`）进行多轮自然语言交互，完成代码分析、Bug 修复、功能开发、代码重构与按需测试验证。

---

## 核心架构

项目采用统一的 **`LLM → Tool Call → Observation`** 单一 Agent Loop，内置弱约束自主求解、证据驱动测试观测、按需主动验证与自主收敛（轮次 + 墙钟预算感知）；评测体系通过 `app/eval_adapter/` 调用同一套产品 Loop，不反向耦合产品主干。

```text
Interactive CLI (app/cli/)  /  Eval Adapter (app/eval_adapter/)
                         │
                         ▼
               Session (app/session/)
       ├── MessageJournal (messages.jsonl 持久化与恢复)
       ├── Metrics Journal (metrics.jsonl 增量落盘)
       └── Event Stream (流式文本 / 工具状态 / 中断)
                         │
                         ▼
             Core Agent Loop (app/agent/loop.py)
       ├── LLM Client (app/llm/) ───────── OpenAI-compatible 同步/流式 + 取消
       ├── Context Manager (app/context/) ─ Token 校准 + 配对安全压缩
       ├── Convergence Monitor ─────────── 轮次/墙钟预算与软收敛提醒
       └── ProductToolRuntime (app/tools/)
             ├── PermissionPolicy ──────── 三级审批 + 不可绕过硬边界
             ├── LocalWorkspace ────────── 文件级快照、Diff/Undo 保护、命令变更追踪
             └── ProjectEnvResolver ────── 自动解析 .venv / conda / 项目 Python
```

### 核心模块职责

| 模块 | 职责 |
|---|---|
| `app/cli/` | `agentic-swe` 交互式 CLI、流式输出渲染、交互审批、`Ctrl+C` 优雅中断与内置命令 |
| `app/session/` | 多轮会话生命周期、`messages.jsonl` / `workspace_state.json` / `metrics.jsonl` 持久化与恢复 |
| `app/agent/` | 统一 `AgentLoop` 与 `AutonomousConvergenceMonitor`（按需验证，不强制改文件或跑测试） |
| `app/llm/` | OpenAI-compatible 客户端（支持 `stream=True` 与中途取消）、通用系统提示词与配置 |
| `app/context/` | Token 预算校准、工具输出裁剪与保留 tool_call/tool_result 配对的上下文压缩 |
| `app/tools/` | 9 个聚焦产品工具（`list_files`、`read_file`、`grep`、`edit_file`、`write_file`、`show_diff`、`undo_last_edit`、`run_command`、`run_probe`）、参数校验与异常兜底 |
| `app/workspace/` | `LocalWorkspace`（绝不操作用户 Git 历史）与 `ProjectEnvResolver`（统一项目环境解析） |
| `app/verification/` | `test_feedback.py` 结构化提取测试/探针退出码、节点结果与环境/插件信号 |
| `app/eval_adapter/` | 兼容 `run_agent` / `tools/real_issue_admission/` / `scripts/repair_bug.py` 的评测适配层 |

---

## 安装与配置

**环境要求**：Python 3.10+、Git、兼容 OpenAI Chat Completions 接口的模型服务。

```bash
git clone https://github.com/wangd237/agentic-swe.git
cd agentic-swe
python -m pip install -e .
```

配置 `.env`（可放在目标项目目录、仓库根目录或 `~/.agentic_swe/.env`，不要提交到 Git）：

```dotenv
LLM_API_KEY=your_api_key
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-chat
LLM_CONTEXT_WINDOW_TOKENS=128000
```

---

## CLI 使用

在任意本地项目目录下直接启动：

```bash
# 在当前目录启动交互式会话（默认安全审批模式）
agentic-swe

# 指定目标目录、预算或跳过非破坏性确认
agentic-swe --cwd /path/to/your/project
agentic-swe --cwd /path/to/your/project --auto-approve --max-turns 32 --budget-sec 600

# 单次非交互执行
agentic-swe --cwd /path/to/your/project --once "分析权限模型，不要修改文件"

# 排除大仓库中无需复制到 run_probe 的目录（也可通过环境变量 AGENTIC_SWE_PROBE_EXCLUDE_DIRS 配置）
agentic-swe --probe-exclude benchmarks,data

# 查看或恢复历史会话
agentic-swe --list-sessions
agentic-swe --resume <session_id>
```

也可以无需安装直接通过 `python -m app.cli ...` 启动。

### 内置 Slash 命令

| 命令 | 说明 |
|---|---|
| `/diff` | 查看当前会话中 Agent 修改的文件 Diff（终端命令修改的文件单独列出） |
| `/undo` | 撤销最近一次 Agent 文件编辑；若文件后续被用户或外部修改，将拒绝覆盖 |
| `/status` | 查看当前会话 ID、工作区、检测到的 Python、Token 消耗、变更文件及会话授权 |
| `/sessions` | 列出最近保存的会话 |
| `/help` | 显示命令帮助 |
| `/exit` / `/quit` | 退出并打印会话恢复命令 |

运行过程中按 `Ctrl+C` 可优雅中断当前轮次（终止流式输出与运行中的子进程，保持消息配对与工作区状态一致），不会强制退出会话。

---

## 工作区安全与权限机制

### 1. LocalWorkspace 保护边界
- **绝不擅自修改用户 Git 历史**：不执行 `git init`、`git commit`、`git reset --hard`、`git clean` 或强制推送。
- **保护用户原有与后续修改**：Agent 仅在编辑文件前对其原始字节做文件级快照备份（存放在会话目录 `~/.agentic_swe/sessions/<id>/backups/`），完整保留用户原有未提交修改与原始换行符。
- **Diff 与 Undo 边界清晰**：`show_diff` 与 `undo_last_edit` 仅覆盖 Agent 自身文件编辑；若文件在 Agent 编辑后被用户或终端命令再次修改，`undo_last_edit` 会通过 SHA-256 校验触发冲突保护拒绝覆盖。终端命令产生的文件变更单独追踪并展示（自动忽略 `.pytest_tmp` 等常见临时目录）。

### 2. 权限与安全边界（`PermissionPolicy`）
- **`ALLOW`（自动放行）**：只读文件工具（`read_file`、`list_files`、`grep`、`show_diff`）与极小集合的纯只读查询命令（`pwd`、`which`/`where`、`python --version` 以及无危险参数的 `git status/diff/log/show/rev-parse`）。
- **`ASK`（默认安全审批）**：所有文件写入、Undo、`run_probe` 及常规终端命令。交互审批提供 `[y]` 允许本次 / `[s]` 本会话允许 / `[n]` 拒绝；复合管道命令与任意 `python -c` 仅支持单次允许，不提供宽泛的会话级授权。`--auto-approve` 自动放行 `ASK`。
- **`DENY`（硬边界，不可被 `--auto-approve` 或会话授权绕过）**：工作区外路径访问、直接修改 `.git/` 内部文件、破坏性系统/磁盘命令、远程管道执行脚本以及破坏性 Git 命令（`git reset --hard`、`push --force`、`clean -f`、`commit`/`init`/`rebase` 等）。

> **安全说明**：工作目录限制与命令模式拦截属于防误操作的纵深防御护栏，**不能视为 OS 级安全沙箱**。如需强隔离执行，请在容器或受控环境中运行。

---

## Session 持久化与恢复

每次会话在 `~/.agentic_swe/sessions/<session_id>/` 下持久化：
- `session.json`：会话元数据、工作区路径与累计调用统计；
- `messages.jsonl`：追加式、可重放的模型可见消息日志（含压缩替换事件）；
- `workspace_state.json` 与 `backups/`：Agent 基线、Undo 栈、终端变更记录与递增编号备份（恢复后继续递增，绝不覆盖历史备份）；
- `metrics.jsonl`：每轮增量落盘的耗时、Token 与收敛状态指标。

使用 `agentic-swe --resume <session_id>` 即可完整恢复上下文与 Undo 状态继续交互。

---

## 评测兼容与开发测试

现有独立评测入口（`app/runtime/agent_entry.py`、`tools/real_issue_admission/`、`scripts/repair_bug.py`、`evals/`、`benchmarks/`）全部保留，并通过 `app/eval_adapter/` 统一调用产品 `AgentLoop`。

运行回归测试：

```bash
python -m pytest -q
```
