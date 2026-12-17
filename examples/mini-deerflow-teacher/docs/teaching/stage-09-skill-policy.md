# 第九阶段第二课：技能加载上下文与工具权限

## 一、模块怎样设计

第一课只有发现与读取：enabled 表示可发现、可读取，不表示模型已经使用它。第二课增加两个职责：记录成功加载的技能引用，以及按这些技能的 allowed-tools 限制工具。技能声明只能缩小当前 Agent 已有工具范围，不能创建新工具，也不能绕过 Sandbox。

| 模块 | 职责 | 生命周期 |
| --- | --- | --- |
| skills/catalog.py | 解析可信目录元数据，包括工具声明 | Gateway 启动快照 |
| skills/tool_policy.py | 解析声明、计算多个技能的工具并集 | 无可变运行状态 |
| skills/middleware.py | 标记成功读取、提取加载引用、过滤模型工具、拦截调用 | 每个 Agent 的中间件实例 |
| ThreadState.skill_context | 保存已加载技能的名称、路径、说明 | checkpoint 中的 Thread 状态 |
| runtime.context | 保存目录服务对象 | 每次 Run；不持久化服务对象 |

共享的 SkillCatalog 和中间件不保存某个用户的“当前技能列表”。加载列表来自各自 ThreadState，避免不同用户、不同 thread 相互影响。

加载引用不是独立授权凭证。每次计算权限，都用引用路径查可信目录里的技能和 allowed_tools，不读取 checkpoint 或模型输出中自称的权限。当前只支持可信 public 技能；没有实现生产的 action-scoped skill:activate 授权服务。

## 二、一次完整调用流程

```text
启动解析技能清单：已启用，但没有加载
    ↓
模型选择 read_file(SKILL.md)
    ↓
现有读取工具校验路径、启用状态，读取正文
    ↓
工具成功返回 ToolMessage，中间件加 skill_context_entry 元数据
    ↓
下一轮 before_model 根据 AI 调用与 ToolMessage 的 ID、路径核对证据
    ↓
合并更新 ThreadState.skill_context，再执行摘要
    ↓
wrap_model_call 根据可信技能声明过滤 request.tools
    ↓
模型发出工具调用
    ↓
wrap_tool_call 再次检查；不允许则返回配对的错误 ToolMessage
```

第一轮只有目录，不因“安装了一个严格技能”就限制所有任务。成功加载后才进入策略。失败读取不加标记；参考资源不是技能入口，不激活；没有匹配调用证据的普通工具文本不激活。

首次加载同一批的其他工具调用遵循该模型步骤开始时已有的 skill_context。新技能从下一模型步骤开始生效；这不是并发工具的回滚机制，也不是所有 Run 的全局工具访问控制。

## 三、allowed-tools 的规则

```yaml
allowed-tools: [read_file, write_file, str_replace]
```

本课示例 study-notes 可以读取、创建和编辑文件；加载后 add、bash 等工具不在范围。read_file 始终保留，与生产框架保留基础读取能力的原则一致。生产还保留 describe_skill、review_skill_package、tool_search；Teacher 未注册这些工具，因此没有虚构实现。

| 声明 | 含义 |
| --- | --- |
| 缺省或 null | 没有显式声明 |
| [] 或空标量 | 显式空集合，只保留框架读取工具 |
| 多个技能都有声明 | 取所有显式声明的并集 |
| 有声明技能 + 未声明技能 | 未声明者贡献零个工具，不取消其他人的限制 |
| 所有已加载技能都未声明 | 不增加技能层限制，其他层仍正常限制 |

标量 `Read Write Bash` 支持生产便携别名，转换为 read_file、write_file、bash。YAML 列表按生产规则使用原始工具名称，建议直接写运行时名称。未知工具名保持字面量，不会自动注册或授权其他工具。

`Bash(git status)` 作为完整名称保留，不会匹配 bash；本课与生产的这个解析器都不执行命令参数级权限匹配。切勿把它描述成“只允许 git status”的命令防火墙。

工具并集只过滤原有工具，不会打开 host bash 开关。即使技能允许 bash，默认关闭的 LocalSandbox 仍会拒绝执行。

## 四、重点代码与阅读顺序

1. `harness/mini_deerflow/skills/tool_policy.py`：先看 parse_allowed_tools，再看 allowed_names。理解 None 与空集合，以及并集为何不是交集。
2. `harness/mini_deerflow/skills/middleware.py`：先看 _stamp，再看 before_model。工具成功只产生证据；下一模型步骤才把引用归并进 State。
3. 同文件 _model_request：仅 override 本次请求的工具和提醒消息，不向 messages 历史反复追加提醒。
4. 同文件 _blocked、wrap_tool_call、awrap_tool_call：模型工具清单过滤不是执行授权本身；第二道检查防止模型继续调用旧工具。
5. `harness/mini_deerflow/agents/lead_agent/agent.py`：策略中间件放到列表前面，使 before_model 先提取证据，摘要后续删消息也不丢加载引用。
6. `harness/mini_deerflow/agents/thread_state.py`：skill_context 是覆盖型字段；合并去重由中间件显式完成，不能直接用列表追加 reducer 无限重复。

异步方法与同步方法共享内存策略逻辑。await handler(request) 只是等待下游异步模型或工具；不意味着把阻塞 I/O 自动变为非阻塞。本中间件不新增磁盘操作，也不需要额外 to_thread/Task/shield。真正的文件读取仍由已有工具异步包装放到线程，并保留其取消排空行为。

没有 except Exception 包裹 handler：普通工具异常由原有工具错误中间件转换；GraphBubbleUp 与 CancelledError 保持原语义。成功返回前不写激活记录，因此取消或异常不会留下“提前激活”。

## 五、checkpoint 与摘要

skill_context 随 checkpoint 保存，同一 thread 的后续 Run 可以恢复之前已加载的技能引用。它不是仅保存在本次 runtime.context 中的临时集合。另一个 thread 初始没有这些引用，不受此技能约束。

摘要前先提取引用，即使旧 AI/ToolMessage 被摘要删除，skill_context 仍独立存在。请求级 active_skills 提醒只列引用，不冒充完整正文，必要时仍要 read_file 重读。当前 catalog 是启动元数据快照，正文按需读取；不是完整的技能文件版本快照。

## 六、与当前 DeerFlow 对照

- `backend/packages/harness/deerflow/skills/parser.py`：parse_allowed_tools 的标量分词、别名、列表和空声明。
- `backend/packages/harness/deerflow/skills/tool_policy.py`：allowed_tool_names_for_skills、框架保留工具集合。
- `backend/packages/harness/deerflow/agents/middlewares/tool_error_handling_middleware.py`：成功读取的服务端元数据标记及激活授权入口。
- `backend/packages/harness/deerflow/agents/middlewares/skill_context.py`：AI/ToolMessage 配对提取、错误排除与引用提醒。
- `backend/packages/harness/deerflow/agents/middlewares/skill_tool_policy_middleware.py`：模型清单过滤与工具执行双重检查。
- `backend/packages/harness/deerflow/agents/middlewares/durable_context_middleware.py`：持久上下文与摘要协作。

Teacher 将提取与提醒集中在一个策略中间件；生产模块分工更细。本课没有实现 slash 优先级、技能授权服务、凭据绑定、tool_search 结果过滤、自定义技能管理及 RemoteSandbox 投影。不得宣称生产完整授权能力已经移植。

## 七、复习与验收

先回答：为什么 enabled 不等于 active？为什么仅过滤模型工具还不够？为什么无声明不能撤销另一个技能的显式限制？摘要后权限为什么仍存在？工具并行调用为什么不能追溯撤销？

Teacher 的 `tests/test_skill_policy.py` 用假模型驱动实际 create_agent，验证同步/异步加载、被禁止工具的副作用不发生、checkpoint 后续 Run 仍有限制，以及声明解析与并集规则。没有调用在线模型，也没有宣称 PostgreSQL 实测。

作业实现顺序：解析声明 → State 字段 → 成功读取印记 → before_model 归并 → 两层工具检查 → 摘要与 checkpoint 恢复。先完成上述闭环，再扩展 slash 或热更新。
