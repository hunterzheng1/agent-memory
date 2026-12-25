# Agent Memory Vault：多 Agent 共享的长期记忆库

这是一个可由 Claude Code、Codex、CodeBuddy Code CLI、Cursor、Pi、ZCode、Qoder、WorkBuddy（昆仑小智）与 Kiro 共用的长期记忆库模板。它把普通 Markdown 文件作为唯一长期事实源，用 SQLite 建全库索引，并用少量固定字段支持按用户、Agent、项目、应用、会话和记忆类型过滤。需要语义检索时，也可以额外启用本地 EmbeddingGemma + Zvec 向量旁路。

这个仓库只包含模板、脚本和假示例，不应该包含你的真实记忆、真实路径、API key、私人项目名或聊天原文。

所有运行入口都使用平台中立命名：配置首选 `AGENT_MEMORY_*`，脚本使用 `agent_memory_*`，统一命令为 `memoryctl`。已有安装仍可通过 `CODEX_MEMORY_*` 回退别名迁移，但新配置不要继续扩展旧前缀。

## 它解决什么问题

- 让 Claude Code、Codex、CodeBuddy、Cursor、WorkBuddy（昆仑小智）等宿主每次开始重要任务时，读取同一份相关长期记忆。
- 让每次任务结束时，把稳定事实、项目状态、工作流和 Agent 经验沉淀到 Markdown。
- 让 Markdown 仍然是源文件，SQLite 只做索引和搜索，Obsidian 只是可选的查看和编辑方式。
- 可选增加向量检索：只记得大概意思时，用 embedding + Zvec 找到相关 Markdown，再回读原文。
- 把真实信息留在本地私有 vault，模板只提供结构和方法。

## 是否必须安装 Obsidian？

不必须。

这个项目本质上是一个 Markdown 文件夹 + SQLite 索引脚本。你可以直接用 Codex、VS Code 或任意文本编辑器管理它。

如果你想用更舒服的笔记界面查看、编辑和搜索这些 Markdown 文件，可以安装 Obsidian，然后把生成出来的记忆库文件夹作为一个 Obsidian vault 打开。

## 核心结构

```text
templates/vault/
  AGENTS.md              # 两端共享的读取和写入规则
  INDEX.md               # 记忆路由索引
  用户记忆/              # 用户偏好、边界、长期画像
  项目/                  # 项目级状态和结论
  工作流/                # 可复用流程、字段规范、收尾规则
  决策/                  # 权衡和取舍
  agent/                 # Agent case、skill 候选、未闭环事项

scripts/
  bootstrap.py           # 从模板创建本地私有 vault
  agent_memory_index.py  # 全库 SQLite 索引和搜索
  agent_memory_search.py # 统一搜索入口：SQLite + 可选 Zvec + 手动 rg
  agent_memory_claim.py  # 会话文件认领账本，防止多宿主串提交
  agent_memory_intent.py # 受保护写入的内容绑定意图与完成回执
  agent_memory_safety.py # 来源分类和写入前安全评估
  agent_memory_state.py  # SQLite 安全连接与权限模型报告
  agent_memory_decision_outcomes.py
                          # 决策—结果记录覆盖率报告
  agent_memory_policy_benchmark.py
                          # 离线对账与来源安全策略基准
  agent_memory_closeout.py
                          # 任务结束收尾：检查、对账、刷新索引、审计、可选提交
  agent_memory_audit.py  # 定期体检：过期、重复、open-loop、裁决记录
  agent_memory_audit_autorun.py
                          # audit 自动触发器：超过间隔才运行
  agent_memory_doctor.py  # 全链路体检：Markdown/SQLite/FTS/Zvec/Git/自动化
  agent_memory_session_hook.py
                          # Claude SessionStart 会话 ID 桥接，防止与外层 Codex 串号
                          # CodeBuddy 使用原生 CODEBUDDY_SESSION_ID（默认无需 SessionStart）
  agent_memory_prompt_hook.py
                          # Claude UserPromptSubmit 自动召回：按当前输入检索并注入相关记忆
                          # fail-open（出错静默）、只读、按会话去重、有字数上限
  agent_memory_stop_hook.py
                          # 可选 Stop 自动 closeout + 到期 audit（Claude/Codex/CodeBuddy）
  install-claude-hooks.ps1
                          # 幂等合并 Claude 四个 hook（SessionStart/UserPromptSubmit/Stop/SessionEnd）
                          # 保留无关 hook；被 provider 切换器清空后重跑即可修复
  install-workbuddy-hooks.ps1
                          # 幂等合并 WorkBuddy（昆仑小智）的 UserPromptSubmit/Stop/SessionEnd
                          # 写入 ~/.kunlunxiaozhi/settings.json；原生会话 ID，无需 SessionStart 桥
  install-kiro-hooks.ps1
                          # 写入 Kiro 全局 hook（~/.kiro/hooks/agent-memory.json）和三个启动脚本
                          # 原生 KIRO_SESSION_ID，stdout 纯文本注入，Stop 失败只报 stderr 不阻断
  install-pi-extension.ps1
                          # 幂等安装 Pi 的 TS 扩展（Pi 无 JSON hook 配置，宿主接入靠扩展）
                          # 从 templates/pi/ 复制到 ~/.pi/agent/extensions/；默认不覆盖本地改过的副本
  install_runtime.py     # 把当前 Git 版本安装为可校验的本机 Runtime
  memoryctl               # 所有宿主共用的平台中立命令入口
  agent_memory_zvec_index.py
  agent_memory_retrieval_benchmark.py
  agent_memory_evolution.py
  agent_memory_check.py
```

## 快速开始

Windows 用户优先阅读 [Windows 原生安装与运行](docs/windows.md)。兼容性和验证边界见 [Windows 兼容性审计摘要](docs/windows-compatibility-audit.md)。

```bash
git clone https://github.com/hunterzheng1/agent-memory.git
cd agent-memory
cp .env.example .env
```

编辑 `.env`，把 `AGENT_MEMORY_ROOT` 改成你的本地记忆库路径。它可以只是一个普通文件夹；如果你使用 Obsidian，也可以把这个文件夹作为 Obsidian vault 打开。

脚本会安全解析仓库根目录的 `.env`，不依赖 shell 是否把变量 `export` 给子进程。若源码仓库里既没有 `.env`、也没有 Runtime TOML，所有 SQLite、日志和向量等派生状态会落到仓库内已忽略的 `.agent-memory/`，不会误用另一套已安装记忆系统的正式状态库。

```bash
python3 scripts/bootstrap.py --memory-root "$HOME/agent-memory-vault" --write-env
source .env
python3 scripts/agent_memory_evolution.py --init --scan --report
python3 scripts/agent_memory_index.py --init --scan --report
python3 scripts/agent_memory_check.py
python3 scripts/agent_memory_doctor.py
```

需要让多个 Agent 从固定本机入口调用时，可把 GitHub 仓库作为唯一源码安装到 Runtime；升级时重复运行同一命令即可，私人 TOML 和本机适配器不会被覆盖：

```bash
python3 scripts/install_runtime.py --config-root "$HOME/.config/agent-memory"
cp config/agent-memory.example.toml "$HOME/.config/agent-memory/config/agent-memory.toml"
# 编辑 TOML 中的 memory_root / git_root / state_db
"$HOME/.config/agent-memory/scripts/install_runtime.py" \
  --config-root "$HOME/.config/agent-memory" --verify --json
```

## Claude Code、Codex、CodeBuddy、Cursor 与 WorkBuddy 共用

保持一个 Markdown vault、一个 Git 基线、一个 SQLite、一个 Zvec 和一个 audit 调度器。各宿主只维护薄适配层：

- Codex 的 `AGENTS.md` 指向 vault 规则。
- Claude Code 的 `CLAUDE.md` 使用 `@/absolute/path/to/AGENTS.md` 导入同一规则。
- CodeBuddy 的 `CODEBUDDY.md` 指向同一 vault 规则；Bash 原生提供 `CODEBUDDY_SESSION_ID`。
- Kiro（CLI V3）读取全局 steering `~/.kiro/steering/agent-memory.md`，原生提供 `KIRO_SESSION_ID`，每个 hook 载荷也带 `session_id`；hook 用 `install-kiro-hooks.ps1` 写入 `~/.kiro/hooks/agent-memory.json`（SessionStart 提示会话 ID、UserPromptSubmit 召回、Stop 自动收尾）。Kiro 把这些 hook 的 stdout 当纯文本注入上下文，所以 `kiro` 协议输出文本而不是 JSON。
- WorkBuddy（昆仑小智）同样读取 `CODEBUDDY.md`，配置根是 `~/.kunlunxiaozhi`（与 CodeBuddy CLI 的 `~/.codebuddy` 分离），也原生提供 `CODEBUDDY_SESSION_ID`；hook 用 `install-workbuddy-hooks.ps1` 合并。
- Cursor 使用项目规则或 [Cursor User Rule](docs/cursor-user-rule.md)，并通过 `--actor cursor` 进入同一检索 scope。Cursor 当前没有 Stop Hook 协议，写入时需显式设置 `AGENT_MEMORY_SESSION_ID` 或传入 `--session-id`。
- Claude Code 原生 auto-memory 不要指向正式 vault；推荐关闭，或只把它当作非正式草稿层。
- 通过 `memoryctl --actor codex|claude|codebuddy|cursor|pi|zcode|qoder|workbuddy|kiro` 使用同一搜索和 closeout。

```bash
python3 scripts/memoryctl --actor claude search "项目状态" --limit 5
python3 scripts/memoryctl --actor codebuddy search "项目状态" --limit 5
python3 scripts/memoryctl --actor workbuddy search "项目状态" --limit 5
python3 scripts/memoryctl --actor cursor search "项目状态" --limit 5
python3 scripts/memoryctl --actor codex prewrite "准备写入的记忆摘要" \
  --source-class user_direct --knowledge-kind fact \
  --asserted-by user --evidence-ref "当前对话中的明确指令"
python3 scripts/memoryctl --actor codex claim --file "/absolute/path/to/changed-memory.md"
python3 scripts/memoryctl --actor claude closeout
```

写完正式记忆后先 `claim`。认领记录保存在 SQLite，只存 session ID 的哈希；Agent 会话内的 closeout 和 Stop Hook 只处理本会话认领的文件，其他会话的脏文件明确排除。当前会话没有有效认领，但所有待处理文件都能证明属于其他活跃会话时，Stop Hook 保持静默；真正未认领、同一 actor 无法确定会话或证据不完整时仍会阻止静默结束。成功 closeout 还会记录每个文件的内容哈希，只有具备这份完成证据的历史文件才允许 Git 观察基线跨过。普通事实默认 `agent_scope: shared`；只有宿主特有经验才标为 `codex`、`claude`、`codebuddy`、`cursor`、`pi`、`zcode`、`qoder`、`workbuddy` 或 `kiro`。

异常退出可能留下旧认领。Stop Hook 不会继续信任超过 24 小时的认领，Doctor 会把它列为警告。清理时先预览，再显式应用；这只把 SQLite 账本状态改为 `expired`，不会删除或改写 Markdown：

```bash
python3 scripts/memoryctl --actor human claims-expire --older-than-hours 24 --json
python3 scripts/memoryctl --actor human claims-expire --older-than-hours 24 --apply --json
```

## 安全写入与审计恢复

`prewrite` 先执行来源安全评估，再按项目边界检索和对账。必须提供 `source_class`、`knowledge_kind`、`asserted_by` 与可选 `evidence_ref`。外部不可信规则、来源不明事实和 Agent 推断的权威偏好不会直接写入。安全日志只保存哈希、长度和分类。

写意图采用分阶段启用，示例配置保持：

```toml
[write_intents]
enabled = false
enforcement = "off"
```

建议先为少量高影响文件开启 `advisory`。当前没有独立可信审批验证器；若直接设置 `enforcement = "enforce"`，check 和写入闸门会返回 `TRUSTED_APPROVAL_VERIFIER_REQUIRED`。本地 CLI 自报的 `approved_by`、`approval_ref` 或 `--confirm-user-authorized` 标记为 `self_attested`，不能授权受保护写入、删除或恢复。

已明确授权且可恢复的删除，以及具备完整意图—回执—Git 证据链的提前提交，可以先预览：

```bash
python3 scripts/memoryctl --actor human observe-deletion \
  --file "/absolute/path/to/deleted.md" \
  --trash-path "/recoverable/trash/copy.md" \
  --deletion-commit <git-object-id> \
  --evidence-ref "authorization reference"

python3 scripts/memoryctl --actor human observe-committed \
  --file "/absolute/path/to/memory.md" \
  --intent-id <expired-intent-id> \
  --evidence-ref "recovery reference"
```

公共 CLI 不提供可信授权注入，因此 `--apply` 默认稳定拒绝。只有进程内接入独立可信验证器并返回内容绑定回执时，才允许写入观察记录。恢复验证会检查 Git ancestry、40/64 位对象 ID、tree mode、blob、clean filter、当前工作树 CAS 和最新路径变更；符号链接、gitlink、rename/copy 和竞态均 fail closed。

策略与决策报告：

```bash
python3 scripts/memoryctl --actor human decision-outcomes --strict --json
python3 scripts/memoryctl --actor human policy-benchmark --kind all --json
```

公共 benchmark 只包含假样本。显式传入的私有 fixture 默认仅返回聚合指标；除非人工排查，不要使用 `--show-private-details`。

搜索示例：

```bash
python3 scripts/agent_memory_search.py "项目 收尾" --limit 5
python3 scripts/agent_memory_search.py "偏好" --track user
python3 scripts/agent_memory_search.py "复用流程" --memory-type workflow
```

任务结束时建议使用统一收尾脚本。它会读取当前会话认领账本，同时追踪“上次成功 closeout 观察到的提交”之后的 Git 历史，因此 Obsidian Git 等工具提前自动提交也不会造成漏处理。随后执行结构检查、字面与语义双重对账、SQLite 刷新、可选 Zvec 补漏/清理、Agent evolution 刷新，并在 audit 超过间隔时顺手跑一次体检。全局锁负责串行化，认领账本负责隔离文件归属，两者解决的是不同问题。人工维护全库时可显式使用 `memoryctl ... closeout --global`。

```bash
python3 scripts/memoryctl --actor codex closeout --dry-run
python3 scripts/memoryctl --actor codex closeout
```

写入正式记忆前，可以先让脚本做一次对账，判断应该新建、更新旧文件、跳过、还是需要人工合并：

```bash
python3 scripts/memoryctl --actor codex prewrite "准备写入的记忆摘要"
```

audit 可以手动运行，也可以由 closeout 捎带触发：

```bash
python3 scripts/agent_memory_audit.py
python3 scripts/agent_memory_audit_autorun.py --reason manual --json
```

当 7 天闸门真正到期时，autorun 会在内容 audit 后顺带运行一次只读 Doctor，把基础设施结果写到 `reports/latest-doctor.json`。因此远端备份滞后、旧会话认领、模型/Python 断链和 Hook 漂移不只靠人工发现；有内容 finding 或 Doctor 变黄时才通知。

全链路健康检查：

```bash
python3 scripts/agent_memory_doctor.py
python3 scripts/agent_memory_doctor.py --repair-derived  # 只重建派生索引，不改 Markdown
```

Doctor 还会检查语义检索虚拟环境的基础 Python 是否仍存在、会话认领是否卡死，以及记忆 Git 提交是否长期没有推送。默认容忍少量刚生成的本地提交；记忆提交累计到 10 个，或最老一条超过 3 天仍未推送时才报警，避免日常噪声。

可选的 Stop hook 与 macOS `launchd` 周期兜底见 [docs/automation.md](docs/automation.md)。

## 可选：语义检索

SQLite 适合关键词明确的问题；向量检索适合“只记得意思，不记得原词”的问题。这个模板把语义检索做成可选旁路，不替代 Markdown 和 SQLite。

安装可选依赖：

```bash
python3 -m venv "$HOME/.config/agent-memory/.venv"
"$HOME/.config/agent-memory/.venv/bin/python" -m pip install -U pip
"$HOME/.config/agent-memory/.venv/bin/python" -m pip install -r requirements-vector.lock
```

默认 embedding 模型是 `google/embeddinggemma-300m`。首次下载后，生产用法建议把固定 revision 复制或 APFS 克隆到 Runtime 自管目录，配置 `require_local_model = true`、本地 `embedding_model` 路径和 `model_manifest`。这样清理 Hugging Face 通用缓存也不会让语义检索突然失效。模型缓存、自管模型和向量库都只应保存在本地，不要提交到公开仓库。

```bash
python3 scripts/agent_memory_index.py --init --scan --report
"$HOME/.config/agent-memory/.venv/bin/python" scripts/agent_memory_zvec_index.py --init
"$HOME/.config/agent-memory/.venv/bin/python" scripts/agent_memory_zvec_index.py --scan --prune
"$HOME/.config/agent-memory/.venv/bin/python" scripts/agent_memory_zvec_index.py --report
"$HOME/.config/agent-memory/.venv/bin/python" scripts/agent_memory_zvec_index.py --search "只记得大概意思的问题"
```

对比 SQLite 和向量检索：

```bash
"$HOME/.config/agent-memory/.venv/bin/python" scripts/agent_memory_retrieval_benchmark.py --limit 5
```

## 设计原则

1. Markdown 是事实源，SQLite 是索引。
2. 普通记忆直接进入正式目录，不做无意义候选池。
3. Agent 自我进化单独放在 `agent/`，其中 case 和 skill 候选用于复用经验沉淀。
4. 用正交字段过滤记忆：`user_id`、`agent_id`、`app_id`、`project_id`、`session_id`、`track`、`memory_type`、`status`。
5. 语义检索只作为候选召回层，最终答案必须回读 Markdown 原文。
6. closeout 负责“任务结束后的自动整理”，audit 负责“定期发现要复核、合并或忽略的记忆”，但二者都不自动改写事实层。
7. API key、模型缓存、SQLite、audit 裁决库和向量库只放本地，永远不写进 Markdown 记忆和公开仓库。
8. `verified_at` 必须区分真实复核与文件 mtime 回退；不同记忆类型用 `review_after_days` 设置不同复核周期。
9. 统一搜索会同时合并关键词与语义结果，所有筛选在合并后再次执行，并用距离阈值拒绝“硬凑出来”的无关近邻。
10. audit 通过机器可读不变量检查当前摘要、核心路径、脚本前缀和 scope；实时计数不要长期手写在摘要里。

## 致谢

本项目的部分设计思路受 [EverOS](https://github.com/EverMind-AI/EverOS) 启发，详见 [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md)。
