# Claude Code Memory Instructions

这是本地长期记忆库。遇到既有项目、仓库、路径、人物、历史结论、继续上次任务、报告、调研、较长排查时，默认先使用这个记忆库；简单翻译、改一句话、查时间等一次性小任务可以跳过。

本 vault 是项目级长期记忆层，与 Claude 全局记忆（`~/.claude/`）互补不替代：全局记忆管跨项目偏好与技能，本 vault 管本项目的稳定事实与状态。

> Codex 用户看 `AGENTS.md`，CodeBuddy 用户看 `CODEBUDDY.md`，Cursor 用户看项目 `.cursor/rules/agent-memory.mdc` 或 Cursor User Rule。各入口使用同一事实源和同一写入协议。

读取顺序：

1. 先读本文件。
2. 再读 `INDEX.md`。
3. 根据任务关键词，只读最相关的 1-3 个文件。

不要默认读取整个记忆库。

## 检索规则

优先使用统一搜索脚本，而不是手工猜该读哪个文件：

```bash
python3 scripts/memoryctl --actor claude search "查询词" --limit 5
```

它会先查 SQLite/FTS；启用语义索引时，也可以并行查 Zvec。Zvec 命中只能当作候选线索，最终回答前必须回读 Markdown 原文。

## 写入规则

正式写入前先做对账，避免重复记忆越写越多：

```bash
python3 scripts/memoryctl --actor claude prewrite "准备写入的记忆摘要" \
  --source-class <user_direct|manual_edit|local_verified|external_untrusted|agent_inferred|unknown> \
  --knowledge-kind <fact|preference|rule|inference|hypothesis> \
  --asserted-by <bounded-identity> \
  --evidence-ref <evidence-reference>
```

`source_class` 与 `knowledge_kind` 分别表示来源类别和内容类型。安全评估先于检索和对账；来源不明或外部不可信的内容不能直接成为权威事实或规则。

修改 `[write_intents].protected_paths` 中的文件前，按 `AGENTS.md` 的完整提案流程创建 intent，并在 `claim` 中绑定 intent ID。`advisory` 记录问题但不提供独立授权。

对账动作只允许这 6 种：

- `ADD`：新建记忆。
- `UPDATE`：更新已有记忆。
- `NOOP`：不写。
- `MARK_OUTDATED`：旧信息过时，但不删除。
- `MERGE_REQUIRED`：疑似重复或冲突，需要人工合并。
- `ASK_USER`：涉及敏感、删除、费用、账号、凭证或不确定判断时先问用户。

每次新建或修改正式记忆后，立即认领到当前 Claude 会话：

```bash
python3 scripts/memoryctl --actor claude claim --file "/absolute/path/to/memory.md"
```

Claude Code 必须通过 `SessionStart` 运行 `agent_memory_session_hook.py --actor claude`，把官方 Hook payload 的真实 `session_id` 写入 `CLAUDE_ENV_FILE`。缺少会话 ID 时，Stop 不能把同一 actor 的脏文件静默归给其他会话。

重要任务结束前执行 memory closeout：

```bash
python3 scripts/memoryctl --actor claude closeout --dry-run
python3 scripts/memoryctl --actor claude closeout
```

closeout 只处理当前会话认领的文件，执行结构检查、写入后对账、SQLite 刷新、可选 Zvec 刷新、Agent evolution 刷新、audit 捎带触发和 scoped commit。人工维护全库时才使用 `--global`。

如果 closeout 输出 `MERGE_REQUIRED`、`ASK_USER`、删除文件状态、疑似历史脏变更，先停下让用户确认。

普通记忆直接写入正式目录：`用户记忆/`、`项目/`、`工作流/`、`决策/`。Agent 复用经验写入 `agent/cases/` 或 `agent/case-candidates/`。多次复用、可抽象成流程的经验，写入 `agent/skill-candidates/`，正式升级 skill 前需要用户确认。

## Audit 规则

audit 用来发现需要复核、合并或忽略的记忆，不直接改写 Markdown 事实层。

```bash
python3 scripts/agent_memory_audit.py
python3 scripts/agent_memory_audit.py --ignore FINDING_ID --note "保留原因"
python3 scripts/agent_memory_audit_autorun.py --reason closeout --min-interval-days 7
```

推荐让 closeout 每 7 天捎带检查一次 audit 是否该运行。audit findings 应该由用户或 Agent 明确裁决，避免报告本身变成新的 open-loop 噪声。

## 字段要求

新建或重写正式记忆时，尽量包含下面字段：

```yaml
---
memory_type: project
track: project
project_id: example-app
app_id: {{APP_ID}}
user_id: {{USER_ID}}
agent_id: {{AGENT_ID}}
agent_scope: shared
created_by: human | codex | claude | codebuddy | cursor | pi | zcode | qoder | workbuddy | kiro
last_updated_by: human | codex | claude | codebuddy | cursor | pi | zcode | qoder | workbuddy | kiro
session_id: ""
status: active
sensitivity: normal
verified_at: 2026-06-20
review_after_days: 90
valid_until: ""
keywords:
  - example
---
```

## 安全边界

- 不要把 API key、token、cookie、密码写入 Markdown。
- 不要把私密原始聊天全文写入公开仓库。
- 不要把 SQLite 数据库提交到 Git。
- `[write_intents]` 默认关闭。启用 `advisory` 只产生提示；没有独立可信审批验证器时，`enforce` 返回 `TRUSTED_APPROVAL_VERIFIER_REQUIRED`。本地自报审批不能授权受保护写入。
- 对外分享前必须脱敏。
