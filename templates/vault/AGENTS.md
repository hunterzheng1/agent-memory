# Shared Agent Memory Vault Instructions

这是 Codex、Claude Code、CodeBuddy、Cursor、Pi、ZCode、Qoder、WorkBuddy（昆仑小智）与 Kiro 可共用的本地长期记忆库。Markdown 是唯一正式事实源；各 Agent 不各自维护第二套正式事实。

读取顺序：

1. 先读本文件。
2. 再读 `INDEX.md`。
3. 根据任务关键词，只读最相关的 1-3 个文件。

不要默认读取整个记忆库。

## 检索规则

优先使用统一搜索脚本，而不是手工猜该读哪个文件：

```bash
python3 scripts/memoryctl --actor codex search "查询词" --limit 5
python3 scripts/memoryctl --actor claude search "查询词" --limit 5
python3 scripts/memoryctl --actor codebuddy search "查询词" --limit 5
python3 scripts/memoryctl --actor cursor search "查询词" --limit 5
```

它会先查 SQLite/FTS；启用语义索引时，也可以并行查 Zvec。Zvec 命中只能当作候选线索，最终回答前必须回读 Markdown 原文。

项目任务应传入 `--current-project <project-id>`。其他项目的工作流、决策和事实默认被硬隔离；显式 `--cross-project` 只返回类比线索，不能授权动作。`valid_until` 已过期的结果必须重新核验。`zvec_raw_distance` 决定距离闸门，词面修正后的排序分数不能改变写入或合并决策。

## 写入规则

正式写入前先做对账，避免重复记忆越写越多：

```bash
python3 scripts/memoryctl --actor <codex|claude|codebuddy|cursor> prewrite \
  "准备写入的记忆摘要" \
  --source-class <user_direct|manual_edit|local_verified|external_untrusted|agent_inferred|unknown> \
  --knowledge-kind <fact|preference|rule|inference|hypothesis> \
  --asserted-by <bounded-identity> \
  --evidence-ref <evidence-reference>
```

`source_class` 和 `knowledge_kind` 是写入前的来源与内容分类。安全评估必须早于检索；外部不可信规则、来源不明事实和 Agent 推断的权威偏好不能直接写入。安全日志只保存哈希、长度和分类。

列入 `[write_intents].protected_paths` 的文件可以在编辑前创建内容绑定 intent。提案文件必须位于 vault 外：

```bash
python3 scripts/memoryctl --actor <codex|claude|codebuddy|cursor> prewrite \
  "准备修改受保护文件" --create-intent \
  --target-file "/absolute/path/to/protected-memory.md" \
  --proposal-file "/outside/vault/proposal.md" \
  --source-class user_direct --knowledge-kind rule \
  --asserted-by user --evidence-ref "当前对话中的明确指令"
```

返回 intent ID 后，在 `claim` 中传入 `--intent-id`。`off` 和 `advisory` 下的记录属于审计证据，不是独立授权；没有可信验证器时不要切到 `enforce`。

对账动作只允许这 6 种：

- `ADD`：新建记忆。
- `UPDATE`：更新已有记忆。
- `NOOP`：不写。
- `MARK_OUTDATED`：旧信息过时，但不删除。
- `MERGE_REQUIRED`：疑似重复或冲突，需要人工合并。
- `ASK_USER`：涉及敏感、删除、费用、账号、凭证或不确定判断时先问用户。

每次新建或修改正式记忆后，立即把文件认领到当前 Agent 会话：

```bash
python3 scripts/memoryctl --actor <codex|claude|codebuddy|cursor> claim --file "/absolute/path/to/memory.md"
```

- Codex 自动使用 `CODEX_THREAD_ID`。
- Claude Code **必须**通过 `SessionStart` 运行 `agent_memory_session_hook.py --actor claude`，把官方 Hook payload 的真实 `session_id` 写入 `CLAUDE_ENV_FILE`。
- CodeBuddy 原生透传 `CODEBUDDY_SESSION_ID`，**默认不需要** SessionStart 桥接。
- Cursor 需要显式传入 `--session-id`，或设置 `AGENT_MEMORY_SESSION_ID`；当前不提供 Cursor Stop Hook 协议。

Stop Hook 只处理当前会话认领的文件，其他会话的脏文件会明确排除；成功 closeout 会另存文件内容 hash，只有匹配这份完成指纹的历史内容才视为已处理。

重要任务结束前执行 memory closeout：

```bash
python3 scripts/memoryctl --actor <codex|claude|codebuddy|cursor> closeout --dry-run
python3 scripts/memoryctl --actor <codex|claude|codebuddy|cursor> closeout
```

在 Agent 会话内，`memoryctl closeout` 会按当前会话的认领账本执行结构检查、写入后对账、SQLite 刷新、可选 Zvec 刷新、Agent evolution 刷新、audit 捎带触发、closeout 日志写入，并只提交本会话认领的文件。只有人工维护时才使用 `--global` 做全库收尾。

如果 closeout 输出 `MERGE_REQUIRED`、`ASK_USER`、删除文件状态、疑似历史脏变更，先停下让用户确认。

普通记忆直接写入正式目录：`用户记忆/`、`项目/`、`工作流/`、`决策/`。Agent 复用经验写入 `agent/cases/` 或 `agent/case-candidates/`。多次复用、可抽象成流程的经验，写入 `agent/skill-candidates/`，正式升级 skill 前需要用户确认。

## Audit 规则

audit 用来发现需要复核、合并或忽略的记忆，不直接改写 Markdown 事实层。

```bash
python3 scripts/agent_memory_audit.py
python3 scripts/agent_memory_audit.py --ignore FINDING_ID --note "保留原因"
python3 scripts/agent_memory_audit_autorun.py --reason closeout --min-interval-days 7
python3 scripts/agent_memory_doctor.py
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
- 搜索日志只保存查询哈希、长度、来源和耗时，不保存新的查询原文。
- `[write_intents]` 默认 `enabled=false`、`enforcement="off"`。`advisory` 只提示；没有独立可信审批验证器时，`enforce` 必须返回 `TRUSTED_APPROVAL_VERIFIER_REQUIRED`。自报的 `approved_by` 或 `--confirm-user-authorized` 不能授权动作。
- 对外分享前必须脱敏。
- Claude Code 原生 auto-memory 不应直接指向正式 vault；可停用，或只把它当作非正式草稿层。
