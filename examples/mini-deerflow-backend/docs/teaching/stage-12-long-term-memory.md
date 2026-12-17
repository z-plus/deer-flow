# 第十二阶段：长期记忆存储、检索与更新

## 1. 先看模块设计

用户在 A 对话说“我更喜欢详细的 asyncio 示例”，希望 B 对话仍能按这个偏好回答。
checkpoint 保存单个 Thread 的消息与执行状态；摘要压缩该 Thread 的旧历史；
长期记忆保存可跨 Thread 使用的用户事实。临时任务和一次授权不能变成长期权限。

上一版单文件教学后端已经移除。现在直接固定当前仓库可独立运行的 DeerMem 核心，
保留生产的存储、检索、结构化更新算法；宿主适配层只处理可信身份、生命周期和注入。
生产源码不是运行时依赖，Teacher 安装后可以独立运行，不需要启动生产 Gateway。

```text
Gateway / Agent 中间件
  → MemoryManager 教学接口
  → LocalMemoryManager 宿主适配
  → vendor/deer_mem.py 生产门面
      ├─ FileMemoryStorage：规范持久化、修订与恢复日志
      ├─ RetrievalPort / FTS5：可重建派生索引
      ├─ MemoryUpdater：提案、门禁、合并、纠正、审查与容量控制
      └─ MemoryUpdateQueue：按键防抖、紧急捕获、关闭排空
```

## 2. 与 DeerFlow 的关系、来源和边界

来源固定在 [vendor/SOURCE.json](../../harness/mini_deerflow/memory/vendor/SOURCE.json)，
记录仓库修订和 28 个原文件的 SHA256。快照保留原许可；仅补中文注释、格式化及
后端公共契约 import 重定向。按用户要求，另显式适配用户目录映射与全量索引扫描范围；
其余算法 AST 保持一致，原 YAML 提示模板和消息模式文件原样复制。

维护者运行 [sync_deermem.py](../../scripts/sync_deermem.py) 更新快照，然后重新验收。
[快照一致性验证](../../tests/test_deermem_snapshot.py) 对比生产源哈希、Python AST、
公共契约类及 YAML 内容；已授权的路径适配归一化后再比较，防止算法漂移。生产原入口是
[deer_mem.py](../../../../backend/packages/harness/deerflow/agents/memory/backends/deermem/deer_mem.py)。

本次对齐存储/检索/更新核心，未移植生产全部宿主能力：仍采用主图被动采集、
可信账号身份和冻结的 HumanMessage 注入；未注册主动记忆工具/HTTP 管理界面，
未接入生产 PII、外部后端、预筛选模型及观测服务。SDK 超时、配置重启和生命周期
由教学 Gateway 显式管理；后台提取消费尚未回填主 Run Token 预算。

## 3. 阅读顺序与对应源码

1. [memory/local.py](../../harness/mini_deerflow/memory/local.py)：先看宿主服务如何调用生产门面。
2. [middleware/memory_middleware.py](../../harness/mini_deerflow/middleware/memory_middleware.py)：首次读取、冻结、执行后入队。
3. [vendor/deer_mem.py](../../harness/mini_deerflow/memory/vendor/deer_mem.py)：生产后端的组装与公开操作。
4. [core/storage.py](../../harness/mini_deerflow/memory/vendor/deermem/core/storage.py)：先读 apply_changes → _commit_changes_locked → _recover_if_needed。
5. [core/retrieval.py](../../harness/mini_deerflow/memory/vendor/deermem/core/retrieval.py)：FTS5 查询、BM25 排序；再看门面的 search 和回退。
6. [core/updater.py](../../harness/mini_deerflow/memory/vendor/deermem/core/updater.py)：_prepare_update_prompt → _finalize_update → _apply_updates。
7. [core/queue.py](../../harness/mini_deerflow/memory/vendor/deermem/core/queue.py)：_enqueue_locked、_process_queue、flush_sync。
8. [core/prompt.py](../../harness/mini_deerflow/memory/vendor/deermem/core/prompt.py) 和 [relevance.py](../../harness/mini_deerflow/memory/vendor/deermem/core/relevance.py)：注入预算、类别保证、相关性与多样性。
9. [summarization_hook.py](../../harness/mini_deerflow/memory/summarization_hook.py)：摘要删除前紧急捕获。
10. [app.py](../../app/gateway/app.py) 的 _init_memory；[agent_runtime.py](../../harness/mini_deerflow/runtime/agent_runtime.py) 的共享实例复用。

关键方法前有中文注释；先理解接口调用链，再深入生产事务与更新规则，不必从几千行
storage.py 第一行开始顺读。

## 4. 写入完整流程

```text
认证 → context 捕获可信 user_id/thread_id
  → 主图完成回答 → aafter_agent → aadd（线程池）
  → 适配层复制消息、排除本项目注入提示
  → 生产过滤用户与最终 AI，排除工具意图、纯确认和上传事件
  → 识别纠正、强化等信号，按 user/thread/agent 入队
  → Timer 到期取出素材，串行提取
  → 内容身份水位筛选新增后缀
  → 当前规范记忆 + 新素材 + 生产 memory_update.chat.yaml
  → 模型返回结构化提案
  → 确定性门禁和容量/审查/整合规则
  → apply_changes 提交规范文件，再通知索引
  → 成功后推进有界内存水位
```

after_agent 等待的是提交，不是提取落盘，completed 后立刻新建对话仍可能读到旧记忆。
后台原生线程不依赖已结束的 HTTP ContextVar，用户身份必须在入队前捕获。
子智能体临时任务不自动提取为用户偏好；本项目已有主工具审批继续生效。

## 5. 存储：摘要清单与独立事实

```text
{storage_root}/
  users/{identity_key(user_id)}/     # 与现有 workspace 共用同一个用户目录
    threads/...                     # 原线程资源，不随记忆调整而移动
    memory/
      memory.json                   # version=2.0，共享摘要、revision、时间戳
      .memory.lock                  # 用户级文件锁
      .memory.journal.json          # 写入期间恢复日志
      .recovery/{operation_id}/      # 本次操作备份
      agents/__default__/facts/{hash-prefix}/{fact-id}.md
  .retrieval/                       # 可重建 SQLite 派生索引
```

逻辑用户标识仍是认证后的 UUID/local-user，传给队列、索引和事实作用域；磁盘目录
统一采用本项目已有的 identity_key(user_id)，不是用户名或邮箱，也不提前重复哈希。
这是用户明确要求的宿主路径差异：生产默认安全化 ID 直放用户目录，本项目放在已有
用户目录的 memory 内。全量重建仅扫描规范 memory/agents 路径，并校验同一哈希映射，
不将 workspace 或备份里的 Markdown 当成事实。缺省 agent 桶仍为 __default__。
**memory.json 不保存事实列表或事实索引。**
单个 Markdown 用 YAML front matter 保存 id、category、confidence、source、revision、
createdAt、updatedAt、可选 expected_valid_days/确认等元数据，正文保存事实内容。

定点修改只备份/重写指定事实，不重写所有 Markdown。读取文档时临时组装 facts。
手工编辑后应显式 reload；元数据缓存不能变成规范源。createdAt 不允许被普通更新改写。

### 多文件一致性

先持进程内用户锁与跨进程文件锁，再校验共享 manifest 和事实修订前置条件。
备份被触及的文件，写 prepared 日志，修改事实和摘要，写 committed，最后清理。
下一次读写若发现 prepared 日志，恢复旧快照；committed 则保留新状态并清理尾部。

共享修订冲突时，整批提取必须 reload 后重算；定点操作只有原事实前置条件仍成立时
才能安全重基。不能把内存锁或单个 JSON 的 replace 当成整个系统的数据库事务。
底层具备跨进程锁，不代表教学 Gateway 已实现多 worker Run 调度或崩溃自动续跑。

## 6. 检索：规范数据与派生索引分离

默认 retrieval_adapter=fts5，通过 SQLite FTS5/BM25、时效衰减与置信度排序。
支持自然语言分词 OR 查询以及高级 MATCH 语法，语法失败按生产策略回退。
先过滤用户/agent/category，再取 top_k，避免其他用户或类别挤掉目标结果。

索引写入失败会标记脏作用域，搜索从规范事实回退；可 rebuild_index 重建。
生产还比较 manifest 的 mtime_ns、size、revision，识别其他实例写入；代际围栏
和发布锁避免重建与增量更新交错后覆盖更新鲜结果。

FTS 索引不是权威存储。多实例共用规范目录时，各自配置本地 retrieval_index_path，
不要将 SQLite WAL 放在网络共享目录并让实例相互重建。

可选 retrieval_relevance_enabled=true 切换为生产的全作用域词法相关性排序，结合
置信度和多样性，不依赖字面整句子串命中。这是词法检索，不能称为向量数据库。
中文 FTS 分词可安装 `uv sync --extra memory-zh`，与生产一样使用可选 jieba；
未安装时使用生产回退分词行为，不能保证相同的中文召回质量。

```python
results = manager.search("asyncio", user_id=trusted_user_id,
                         top_k=5, category="preference")
context = manager.get_context(trusted_user_id, query="如何学习 asyncio")
```

这些是后端公开接口，尚未作为模型工具或浏览器管理 API 暴露。

## 7. 更新：模型只能提案，规则决定能否落盘

生产提取输出至少包含 user、history、newFacts；不再接收上一版的 summary/facts
整库替换 JSON。例如：

```json
{
  "user": {}, "history": {},
  "newFacts": [{
    "content": "Prefers detailed asyncio examples",
    "category": "preference", "confidence": 0.9,
    "scope": "user", "durability": "durable", "authority": "descriptive"
  }],
  "factsToRemove": []
}
```

自动事实必须同时为 user、durable、descriptive。临时线程约束、项目规则、
一次删除/发布授权不能变为用户长期权限。缺标签被拒绝；置信度必须位于 [0,1]，
模型输出 90 不会被换算成 0.9。阈值以下事实不写入。

纠正移除指定 id、scope、reason，可通过 replacementFactIndex 关联替代提案；
替代未通过门禁不能先删除旧事实。摘要 prose 同样要符合用户作用域和描述性质。
被规则拒绝的提案可以构成成功的无变更批次；解析或提交失败则不推进水位。

可选近重复合并只针对同类别新事实，不能借它覆盖显式纠正的内容。
hybrid-v1 使用明确确认、访问热度、置信度及纠正保留位；强化必须有确定性用户
确认信号，不能由模型自行编造确认次数。

### 审查、整合和容量

- expected_valid_days 到期是进入审查候选，不是直接删除；明确确认可重置审查时钟。
- staleFactsToRemove/Extend 只能操作服务端选出的候选，受单轮上限及保护类别约束。
- consolidation_enabled 默认关闭；启用后仅整合同类合格来源，校验来源 ID、提案
  门禁与数量，不允许把受保护纠正随意合并掉。
- max_facts 超量由生产容量策略选择保留项，不是简单丢弃旧文件。默认 confidence，
  可选 hybrid-v1 与影子审计。

## 8. 水位、队列、摘要与关闭

水位根据消息身份定位新增后缀，使用有界 LRU，不保存上一版无限增长的 seen。
重启或 LRU 淘汰后可能重提一批；事实去重/修订规则与水位不是同一层。
紧急摘要快照绕过普通水位且不推进它，避免旧片段令水位回退。

同键防抖截止时间为 min(本次到达+debounce, 首次到达+max_wait)，不同对话不相互
延期。信号取并集；普通背压可跳过，重要信号和紧急快照按生产规则保护。
Timer 队列是内存数据，规范记忆持久化不等于队列抗进程崩溃。

摘要生成成功、删除提交前调用 MemoryFlushHook，交给 add_nowait 保护原片段。
接收不等于已持久化，后台提取仍可能失败。冻结记忆提示保留，不反复作为新素材提取。

新 Thread 首次读取共享摘要与默认桶事实，query 来自当前真实用户问题；格式化器按
预算及保证类别选择注入。记忆使用 HumanMessage 并保存冻结快照，同 Thread 后续
不反复重写前缀。关闭 enabled 或 injection_enabled 后清理旧提示，保留真实消息。

Gateway start/close 责任仍在 _init_memory 和 AsyncExitStack。主 Run 排空后，
shutdown_flush 在同一预算内先等在途线程再清空待办，成功后 close 派生索引。
False 明确作为关闭失败，不能强杀同步模型或提前关闭仍在使用的索引。
aadd/aget_context/aclose 用线程池并排空取消，避免阻塞 Gateway 循环。

## 9. 配置与迁移

若用过上一版 `users/<原始安全化ID>/memory.json` 布局，先停服，在项目目录执行：

```powershell
uv run python scripts/migrate_memory_layout.py --root C:\Users\Lenovo\.mini-deerflow --user-id local-user
# dry-run 确认后添加 --apply；注册账号使用真实 user_id，不填邮箱或哈希目录名。
uv run python scripts/migrate_memory_layout.py --root C:\Users\Lenovo\.mini-deerflow --user-id local-user --apply
```

新命令将规范文件复制、逐文件校验并发布到已有用户目录的 memory；验证 ZIP 备份后
才移除旧专用目录，备份在存储根 memory-layout-backups 下。目标有不同内容、源含
额外用户资源/链接/未恢复事务日志时拒绝覆盖。threads 保持原位。未迁移的旧布局
会明确阻止启用，不静默读取空桶。自定义 storage_path 时 --root 使用实际存储根。

memory 默认关闭；所有参数仍是启动快照，改后重启。配置结构与生产分层：

```yaml
memory:
  enabled: true
  injection_enabled: true
  extraction_timeout_seconds: 60
  shutdown_timeout_seconds: 120
  backend_config:
    retrieval_adapter: fts5
    token_counting: char
    debounce_seconds: 5
    max_wait_seconds: 30
    max_facts: 30
    fact_confidence_threshold: 0.7
    max_injection_tokens: 2000
```

完整模板包括索引路径、去重、相关性、审查、整合与容量选项。旧平铺
max_pending/max_input_chars/max_fact_chars 等参数已移除，不静默叠加旧规则。
生产更新器目前按其自身提示组装对话，不再宣称执行旧版字符分块提取。

若曾启用上一版教学记忆，先停服，再显式迁移；不会从账号哈希猜归属：

```powershell
uv run python scripts/migrate_teaching_memory.py --root C:\Users\Lenovo\.mini-deerflow --user-id 真实用户ID
# 查看 dry-run，再决定是否应用；不输出记忆正文。
uv run python scripts/migrate_teaching_memory.py --root C:\Users\Lenovo\.mini-deerflow --user-id 真实用户ID --apply
```

自定义目标根时同时提供 --storage-path。迁移先验证旧格式和备份，再调用生产导入，
验证后改名源文件；已有不同目标内容则拒绝覆盖，保留源文件。生产自己的 v1→v2
迁移另有已验证备份与恢复逻辑，不能混同这两类格式。未操作你的真实用户数据。

## 10. 重点复习与验收

面试可以按“规范数据/派生索引/提案门禁/事务重试”四条线说明：事实独立存储，
摘要只保存共享上下文；索引可重建，读失败不让它成为权威；模型只提出变更，
确定性门禁和修订前置条件决定落盘；冲突重算、日志恢复保护规范状态。

专项离线验证包含真实 Markdown/FTS、CRUD、重开、跨用户、类别过滤、对端实例
刷新、索引失败回退、共享/事实修订冲突、写入中断恢复、作用域与置信度门禁、
纠正替换、失败不推进水位、强化整合、容量裁剪、审查保护、摘要、冻结注入、
关闭排空、旧教学迁移，以及生产快照 AST/资源一致性。脚本模型不证明在线提取质量；
没有浏览器 E2E 或完整多 worker Gateway 调度验收。

本轮完整回归：Teacher 183 项通过、1 项跳过；作业 109 项通过、1 项跳过。
静态/格式检查通过；Teacher wheel 构建包含 11 个 YAML 资源与来源清单，
在独立解包目录验证导入未加载生产 deerflow 宿主。没有在线模型提取质量验收。

长期记忆复习与面试整理：[设计、调用流程与重点问答](../review/stage-12-memory-review-interview.md)。
