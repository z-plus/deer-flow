# 第九阶段复习：Skills 模块设计、加载流程与工具策略

本文对应当前 mini-deerflow-backend 的第一、第二课实现。先理解模块职责，再沿真实调用链阅读代码；最后解释我们讨论过的关键语句与面试问题。

## 一、模块设计：为什么需要 Skills

Tool 提供具体操作，例如读文件、写文件；Skill 提供处理某类任务的流程和参考材料。例如 study-notes 规定：先说明模块设计，再介绍调用流程、关键代码和边界，最后生成复习笔记。

技能文档不会自己执行。模型读到流程后，仍需调用已注册工具；工具继续受到技能策略、路径检查以及 Sandbox 配置限制。允许某个工具，也不能让 Agent 获得本来没有注册的能力。

模块围绕三个对象设计：

| 对象 | 保存什么 | 生命周期 |
| --- | --- | --- |
| SkillCatalog | 可信技能元数据、启用状态、读取方法 | 服务启动创建，Agent 间复用 |
| runtime.context | 本次 Run 的目录服务对象引用 | Run 级运行上下文，不写入 checkpoint |
| ThreadState.skill_context | 已加载技能的名称、路径和说明 | Thread 状态，随 checkpoint 恢复 |

目录服务是共享依赖；已加载列表属于各自 thread。不能把某个用户的加载列表保存在共享中间件实例中，否则会污染其他对话。

## 二、两个中间件怎样分工

### SkillsMiddleware：注入目录服务

位置：[skills/catalog.py](../../harness/mini_deerflow/skills/catalog.py)。

它不是扫描器，也不实际读取文件。before_agent 把已经创建的目录服务放入本次运行上下文：

```python
runtime.context["_skills_catalog"] = self.catalog
```

read_file 读取技能路径时，从这里取得 catalog，再调用 catalog.read(path)。服务对象有方法、宿主路径等运行依赖，不应该直接放入 State 或 checkpoint。

### SkillToolPolicyMiddleware：加载记录与工具策略

位置：[skills/middleware.py](../../harness/mini_deerflow/skills/middleware.py)。

它负责四件事：

1. 成功读取 SKILL.md 后，在工具返回结果上添加服务端元数据印记。
2. 下一次 before_model 核对读取请求与结果，归并已加载技能引用。
3. 根据已加载技能的 allowed-tools，过滤模型可见工具并拦截实际调用。
4. 摘要后保留技能引用，并在模型请求里注入轻量提醒。

这里判断的是“已加载技能允许 Agent 调用哪些工具”，不是“技能提供给哪些工具使用”。完整授权服务、凭据绑定等是后续独立能力。

## 三、技能目录与配置

```text
skills/public/study-notes/
├── SKILL.md
└── references/
    └── template.md
```

入口示例：

```yaml
---
name: study-notes
description: 将学习内容整理成复习笔记。
allowed-tools: [read_file, write_file, str_replace]
---

先介绍模块设计，再说明流程，需要模板时读取 references/template.md。
```

名称、说明和工具声明来自 YAML frontmatter；下面的 Markdown 是模型按需读取的正文。

配置文件使用：

```yaml
skills:
  root: skills/public
  enabled: [study-notes]
```

load_config 将相对 root 转成相对于配置文件位置的绝对路径，不依赖启动 cwd。enabled 是技能声明的 name 白名单；模型读取路径使用目录名，两者由目录服务关联，并不要求凭空猜测。

目录提示只包含已启用技能的名称、说明和虚拟入口路径。完整正文和 references 等资源在实际需要时通过 read_file 加载，这叫渐进加载。

## 四、从启动到执行的真实调用链

```text
Gateway lifespan
  → load_config
  → 创建 SkillCatalog，扫描并解析技能元数据
  → 保存 app.state.skills_catalog
  → make_lead_agent 接收 catalog
      → system_prompt 加入 catalog.prompt() 的技能清单
      → guards 注册两个中间件

用户发起 Run
  → before_agent 注入 runtime.context 的目录服务
  → 模型根据清单选择技能
  → read_file(/mnt/skills/public/study-notes/SKILL.md)
      → 目录服务校验技能启用状态及资源路径
      → 成功返回 ToolMessage
      → 策略中间件附加 skill_context_entry 印记
  → 下一次 before_model 核对请求、结果，更新 skill_context
  → wrap_model_call 过滤工具并加入技能引用提醒
  → 模型继续发起工具调用
  → wrap_tool_call 再次检查，允许才调用实际工具
```

策略中间件先于摘要的 before_model 执行，先从工具消息提取证据，再允许摘要删除旧消息。

当前项目仍在 lifespan 创建初始模型和 Agent，后续通过 ReloadingAgentRuntime 更新支持热重载的中间件参数。model、skills、Sandbox 和数据库目前保持启动配置。讨论过的技能索引 mtime 缓存、按 Run 创建模型和热切换依赖尚未实现。

## 五、重点代码逐段理解

### 1. 路径展开与规范化

```python
self.root = Path(root).expanduser().resolve()
```

Path 把字符串变成路径对象；expanduser 展开开头的 `~`，例如当前用户的 `C:\Users\Lenovo`；resolve 得到绝对路径、规范化路径并解析链接。它不会创建目录，因此后续还要检查 is_dir。

配置加载阶段已经确定相对路径基准；目录服务不能依靠“恰好从项目根启动”来保证路径正确。

### 2. _lookup 只识别技能入口

```python
skill = self._lookup(path)
```

它排除非字符串、反斜杠及 `..` 路径段，再按 POSIX 虚拟路径规范化，查找启用且 virtual_path 匹配的 Skill。

| 输入路径 | 结果 |
| --- | --- |
| 已启用技能的 SKILL.md | 返回 Skill 对象 |
| references/template.md | None；资源不是技能入口 |
| 普通 workspace 文件 | None |
| 未启用技能的入口 | None |

_lookup 不执行读取，也不能证明读取成功。外层还必须检查工具名、工具结果和请求配对。

### 3. 为什么核对 AIMessage 与 ToolMessage

AIMessage 保存模型发出的工具调用，例如 call_001 请求读取某个入口。ToolMessage 使用 tool_call_id=call_001 表示这次调用的结果。

```python
calls[call.get("id")] = call.get("args", {}).get("path")
```

先建立“调用 ID → 请求路径”的映射，再检查成功 ToolMessage 上的服务端印记：

```python
skill = self._lookup(entry.get("path"))
called_skill = self._lookup(calls.get(message.tool_call_id))
```

只有印记与原请求都指向同一个有效技能，才登记加载。失败工具结果、普通资源读取、仅在正文里声称“技能已加载”，都不能作为激活依据。

成功结果先得到印记，下一模型步骤才归并 State；不要误认为发出 read_file 请求时就已经激活。

### 4. skill_context 为什么没有追加 reducer

它是普通覆盖字段：

```python
skill_context: list[dict[str, str]]
```

before_model 先把旧列表放进以路径为键的 entries，再加入本次提取的技能，最后返回完整列表：

```python
return {"skill_context": updated} if updated != state.get("skill_context", []) else None
```

例子：

| 操作 | 原状态 | 合并结果 | 返回 |
| --- | --- | --- | --- |
| 首次读取 A | [] | [A] | 覆盖为 [A] |
| 再读取 B | [A] | [A, B] | 覆盖为 [A, B] |
| 重读 A | [A, B] | [A, B] | None，不更新 |

这是“手动合并、按路径去重、整体覆盖”。如果对完整列表再用 operator.add，第二次就会变成 [A, A, B]。

### 5. allowed-tools 怎样计算

位置：[skills/tool_policy.py](../../harness/mini_deerflow/skills/tool_policy.py)。

| 情况 | 规则 |
| --- | --- |
| 没有已加载技能，或全部未声明工具限制 | None，不增加技能层约束 |
| 显式空声明 [] | 只保留框架基础读取工具 read_file |
| 多个显式声明 | 取并集 |
| 显式声明 + 未声明 | 未声明者不贡献工具，也不撤销已有限制 |

例如 A 允许 write_file，B 允许 str_replace，C 未声明，结果为 read_file、write_file、str_replace。

标量 `Read Write` 会转换便携别名；YAML 列表按生产规则保持名字原样，建议写 read_file 等运行时名称。`Bash(git status)` 保持完整字面量，不等于 bash，也没有实现命令参数级白名单。

工具策略只过滤原来已注册的工具；即使技能允许 bash，Sandbox 默认关闭 host bash 的检查仍会拒绝执行。

### 6. 为什么需要两道工具检查

wrap_model_call 通过 override 过滤 request.tools，减少模型提出不允许操作的机会。wrap_tool_call 再检查实际请求，拒绝时返回带原 tool_call_id 的错误 ToolMessage，并且不执行 handler。

只改变模型看到的工具清单不足以约束实际执行，因为模型仍可能提出旧工具名或不符合清单的调用。

## 六、为什么工具结果之外还保存 skill_context

工具结果中已经有完整技能正文，messages 也会写入 checkpoint。但上下文压缩会删除旧 AIMessage、ToolMessage，当前 messages 不再包含完整读取证据。

独立的 skill_context 保存的是轻量引用：

```python
{"name": "study-notes", "path": "/mnt/skills/public/study-notes/SKILL.md", "description": "整理学习笔记"}
```

它有两个用途：摘要后仍知道加载过什么；同一 thread 的后续 Run 从 checkpoint 恢复后继续计算限制。权限仍通过路径查可信 catalog，而不是相信 checkpoint 中自报的工具列表。

正文可以丢出当前上下文，引用和工具约束继续存在。它不是完整正文的第二份备份，也不代表旧 checkpoint 历史快照被物理删除。

## 七、提醒消息与程序约束要分开

```python
updates["messages"] = [
    HumanMessage(content=reminder, name="active_skills"),
    *request.messages,
]
return request.override(**updates) if updates else request
```

这段仅在本次请求前补入“此前加载过哪些技能”的提醒，必要时让模型重读正文。escape 对名称和路径进行 HTML 转义，避免数据破坏提示结构；这不是完整的提示注入防护。

HumanMessage 保持用户级上下文，不把技能提醒提升为系统指令。override 不会把这条提醒反复写进 State.messages 或 checkpoint。

去掉提醒，程序的工具限制仍然存在；但模型可能忘记技能流程。去掉 skill_context 和权限检查，即使提醒还在，也只是依赖模型自觉。

## 八、异步、取消和同批调用边界

abefore_agent、abefore_model 当前只进行内存赋值或遍历，不需要专门 to_thread。文件读取的异步适配由已有文件工具处理。

awrap_tool_call 使用 await handler(request)，等待实际异步调用返回后才标记成功。它不捕获控制信号：取消和 GraphBubbleUp 保持原语义，普通工具异常由原工具错误中间件处理。

新技能的策略从下一模型步骤开始生效。首次 read_file 和其他工具如果来自同一个模型批次，不能把后来确认的技能限制追溯用于撤销已经执行的副作用。通用的高风险工具权限应在独立安全边界控制。

## 九、当前范围与后续扩展

当前支持可信 public 技能、一级目录发现、启用校验、按需读取、加载引用持久化及工具名限制。写工具继续走 Sandbox；技能资源读取由本机目录服务处理，尚未移植生产 RemoteSandbox 的技能投影。

required-secrets、secrets-autonomous 字段目前只要出现就报错，即使值为 false。原因是凭据绑定和自主激活授权尚未实现，不能让配置看似生效。

后续范围包括 slash 显式激活、凭据绑定、完整授权服务、自定义技能管理、远程投影，以及讨论过的索引和模型热更新。不能把本课的 enabled 或 allowed-tools 描述成完整权限系统。

## 十、源码导航与学习顺序

以下路径均指向你的作业代码：

1. [config.py](../../harness/mini_deerflow/config.py)：配置、相对路径规范化。
2. [catalog.py](../../harness/mini_deerflow/skills/catalog.py)：Skill、发现解析、读取、提示清单与 SkillsMiddleware。
3. [Gateway app.py](../../app/gateway/app.py)：lifespan 创建并注入服务。
4. [agent.py](../../harness/mini_deerflow/agents/lead_agent/agent.py)：Agent 提示与目录依赖传递。
5. [guards.py](../../harness/mini_deerflow/middleware/guards.py)：条件注册与摘要前的执行顺序。
6. [filesystem.py](../../harness/mini_deerflow/tools/filesystem.py)：read_file 技能分支，位于 Sandbox 获取之前。
7. [tool_policy.py](../../harness/mini_deerflow/skills/tool_policy.py)：声明解析与并集。
8. [middleware.py](../../harness/mini_deerflow/skills/middleware.py)：印记、配对、归并、提醒和双层拦截。
9. [thread_state.py](../../harness/mini_deerflow/agents/thread_state.py)：覆盖字段 skill_context。
10. [agent_runtime.py](../../harness/mini_deerflow/runtime/agent_runtime.py)：重建 Agent 时继续传递启动目录快照。

生产对照（从当前文档目录回到仓库）：

- [生产声明解析](../../../../backend/packages/harness/deerflow/skills/parser.py)
- [生产工具策略](../../../../backend/packages/harness/deerflow/skills/tool_policy.py)
- [生产技能引用提取](../../../../backend/packages/harness/deerflow/agents/middlewares/skill_context.py)
- [生产工具结果印记](../../../../backend/packages/harness/deerflow/agents/middlewares/tool_error_handling_middleware.py)
- [生产工具权限中间件](../../../../backend/packages/harness/deerflow/agents/middlewares/skill_tool_policy_middleware.py)
- [生产持久上下文](../../../../backend/packages/harness/deerflow/agents/middlewares/durable_context_middleware.py)

Teacher 为本课合并了部分生产职责；生产的 slash 优先级、授权重检查和凭据机制不能从这个简化结构直接推断。

## 十一、面试自测

**如何介绍这个模块？** 将技能目录服务与对话加载状态分开：目录服务负责可信元数据和读取，两个中间件分别负责依赖注入、加载证据与工具策略；模型按需读正文，程序独立执行工具限制。

**为什么启用不等于激活？** 启用使技能可发现、可读取，成功读取入口后才记录使用上下文，否则一个已安装的严格技能会影响所有无关任务。

**为什么不只扫描工具消息？** 消息会被摘要删除，因此把可信读取证据归并为独立状态字段，支持后续恢复。

**为什么保存路径，不直接保存权限？** 引用用于查找可信目录；持久化描述与模型内容不能自己授予工具权限。

**为什么不使用追加 reducer？** 返回的是合并后的完整列表，使用覆盖避免旧记录重复追加。

**为什么模型过滤之外还拦截工具？** 模型清单用于引导，实际调用边界负责执行限制。

**怎样说明验证范围？** 当前已通过作业现有测试，以及离线假模型驱动的加载、拦截、同步/异步与 checkpoint 恢复检查；没有据此宣称在线模型效果、完整生产授权或 PostgreSQL 真实运行均已验证。
