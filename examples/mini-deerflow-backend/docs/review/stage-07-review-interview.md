# 第七阶段复习与面试：工作目录、Sandbox、工具与动态配置

本文以 `examples/mini-deerflow-backend` 当前实现为准。下文作业源码路径均相对该目录；生产对照路径相对仓库根目录。

## 一、先理解这个模块为什么这样设计

### 1. 从需求推导模块，而不是先记类名

这一阶段要让 Agent 能持续处理文件。一个典型需求是：用户先让它生成报告，下一次追问再修改报告。由此需要解决四个设计问题：

1. 文件放在哪里，下一次对话怎样找到？
2. 工具在哪里执行，将来改用远程环境时需要改哪些代码？
3. 执行失败或被取消后，谁负责释放资源？
4. 操作员修改执行参数后，什么时候生效？

这四个问题分别引出工作目录、Sandbox/Provider、生命周期中间件、统一配置与运行适配器。下面先看它们如何组成一个整体，再看实现重点。

### 2. 整体分层如何划分

从外到内可以理解为三层：Gateway 负责服务启动与依赖注入；Agent 与中间件负责一次执行的流程；工具通过 Sandbox 接口完成真实操作。

```text
Gateway：读取配置，创建模型、Provider、checkpointer
  ↓
RunManager：登记、执行、取消一次 Run，发布运行事件
  ↓
ReloadingAgentRuntime：选择本次配置快照与 Agent 图
  ↓
create_agent + 中间件：准备目录、获取环境、处理工具调用
  ↓
模型工具：参数、编辑规则、工具结果
  ↓
Sandbox：读写文件、搜索、执行命令的统一契约
  ↓
LocalSandbox：本地路径与进程执行
```

Provider 从旁管理 Sandbox 的获取、归属、缓存和释放。它不代替 Sandbox 执行文件编辑，也不负责模型工具返回什么提示。

### 3. 每个子模块怎样设计

| 子模块 | 需求与设计选择 | 为什么放在这里 |
| --- | --- | --- |
| 工作目录 | 按 user_id/thread_id 生成稳定目录，每次 Run 初始化并重算路径 | 文件属于持续会话，不能随着单次执行结束丢失 |
| Sandbox | 定义统一操作接口，由 LocalSandbox 实现 | 工具不依赖本机文件系统，将来可接不同执行环境 |
| Provider | 管理实例创建、复用、身份归属和执行引用 | 环境的管理生命周期不同于一次文件操作 |
| SandboxMiddleware | 在 Agent 执行前获取、执行后释放，异常由 finally 补齐 | 将资源获取与运行流程绑定，避免每个工具重复管理 |
| 文件工具 | 在接口之上加入先读后改、版本检查与结果格式 | 编辑规则属于工具业务，不应写死在某个存储实现里 |
| 命令防护 | 审计判断行为风险，LocalSandbox 检查宿主机开关与路径 | 模型提示不能代替执行边界的强制检查 |
| 配置加载器 | 集中校验并缓存 YAML，返回独立快照 | 避免配置散落、重复解析和调用者污染共享缓存 |
| 运行适配器 | 每 Run 选图，配置变化时重建中间件，保留共享依赖 | 文件更新不会自动改变已经构造好的组件 |

### 4. 状态与资源为什么分开

设计时先问一个对象需要“恢复历史”，还是需要“管理活着的资源”。

消息、目录信息、sandbox_id 可以保存到 checkpoint；锁、Sandbox 实例和引用计数留在服务端 Provider。本次身份和临时读取证据放在 Run context。

这样恢复会话时可以知道之前发生了什么，但仍必须根据当前身份重新获取有效资源。历史 ID 不会被误当成授权。

### 5. 把设计串成一个实际场景

用户第一次要求创建 note.md：Gateway 已准备共享服务；本次 Run 选择配置快照；中间件计算目录并 acquire 环境；工具委托 LocalSandbox 写文件；结束时 release 引用，文件保留。

用户下一次要求修改：仍映射到相同用户与 thread 的目录；先读取当前文件，记录版本，再校验后写入。若此时预算配置已经变化，新 Run 使用新中间件，上一 Run 的图和配置不被中途修改。

如果用户取消执行，则按已获取资源的实际状态清理。取消协程等待不等于线程、远程创建请求或子进程已经停止。

以上是模块设计。下面进入实现重点：逐项解释这些设计如何落实到代码，以及成立的条件与限制。

## 二、实现重点与代码阅读

### 1. Thread、Run 与工作目录

#### 为什么目录按 user_id 和 thread_id 组织？

Thread 表示一个持续对话，Run 表示这次问题的一次执行。同一个 thread 的后续问题应继续使用之前生成的文件。

```text
配置根目录/
  users/<user_id 的摘要>/threads/<thread_id 的摘要>/user-data/
    workspace/  工作文件
    uploads/    输入材料目录，上传 API 尚未在本课实现
    outputs/    输出成果目录，交付 API 尚未在本课实现
```

如果把 run_id 放进目录，每次追问都会创建新工作空间，上一次文件难以自然复用。
如果只按 thread_id，不区分用户，不同用户提供相同 thread_id 可能共用目录。

身份用 SHA-256 转成稳定目录名，避免将 `../`、盘符等用户输入直接拼接到路径。摘要只是目录命名策略，不是身份认证或加密。

#### 为什么每次 before_agent 都重算 thread_data？

Checkpoint 可能保存旧路径和旧 Sandbox ID。它描述历史状态，不能代替本次身份验证。
ThreadDataMiddleware 根据当前 context 的 user_id、thread_id 和受信任的配置根重新计算路径，检查真实路径并创建目录，再返回 State 更新。

默认根目录是 `~/.mini-deerflow`；在当前 Windows 用户下通常为 `C:/Users/Lenovo/.mini-deerflow`。
修改根目录不会自动搬迁旧文件。Run 结束也不自动删除目录。


### 2. 为什么需要 Sandbox 和 Provider 两层？

| 对象 | 回答的问题 | 典型操作 |
| --- | --- | --- |
| Sandbox | 已经有一个环境，怎样操作它？ | read_file、write_file、glob、execute_command |
| SandboxProvider | 怎样得到、管理和释放这个环境？ | acquire、get_scoped、release、shutdown |

模型工具只通过接口调用，不直接使用 pathlib、subprocess，也不需要知道环境在本机还是远程。
未来接远程实现时，需要实现 Sandbox 的操作契约和 Provider 的生命周期契约。

#### acquire 只是生成一个 ID 吗？

不是。它可能需要创建或复用目录和环境、登记身份归属、增加执行引用，最后才返回 ID。
本地实现开销较小，远程实现可能涉及网络和容器创建。

#### Provider 如何选择？

`config.yaml → SandboxSettings → SandboxConfig → get_sandbox_provider → create_sandbox_provider`。

- `local` 选择本地实现。
- `module:Class` 加载可信操作员指定的 Provider 类，必须满足接口契约。
- `remote` 尚未实现，选择它会明确报错，不能悄悄改为本机执行。

动态导入意味着执行操作员配置的 Python 代码，因此不能让模型参数或普通客户端随意指定类路径。

#### 为什么缓存环境？

同一用户和 thread 的多次获取可复用实例，减少初始化成本。每次 acquire 增加引用，release 减少引用。
缓存超过容量时只淘汰空闲实例，活动实例不能被驱逐。淘汰 Python 实例不会删除工作文件；再次获取仍映射到同一目录。

本地 Provider 的引用计数是本阶段的生命周期管理，不等于生产完整的跨进程执行租约。


### 3. Checkpoint、context 与 Provider 分别保存什么？

| 位置 | 保存内容 | 原因 |
| --- | --- | --- |
| Thread State / checkpoint | 消息、summary_text、thread_data、sandbox_id | 可序列化、可恢复的会话状态 |
| 本次 Run 的 context | 当前身份、执行引用标记、文件读取版本证据等 | 按执行隔离，不把临时授权证据带到下一次 Run |
| Provider | Sandbox 实例、归属映射、引用计数、缓存 | 对象和资源由服务端持有并管理 |

不把锁、子进程、客户端连接或整个 Sandbox 对象塞进 checkpoint。它们无法仅凭反序列化恢复成有效资源，也可能属于已失效的运行环境。

工具通过 `sandbox_from_runtime → get_scoped` 获取实例，同时验证当前 user_id、thread_id。知道某个 sandbox_id 不等于有权使用它。


### 4. 完整生命周期与失败收尾

```text
Gateway 启动
  → 读取配置，初始化共享 Provider、模型和 checkpointer
  → 创建初始 Agent 与 ReloadingAgentRuntime
  → 将运行适配器交给 RunManager，服务保存到 app.state

每次 Run
  → 读取配置快照，选择本次 Agent 图
  → ThreadDataMiddleware 初始化路径
  → SandboxMiddleware 获取当前身份的 Sandbox，登记执行引用
  → 模型调用工具，工具按身份取 Sandbox 并执行
  → after_agent 释放执行引用
  → RunManager.finally 幂等补齐失败/取消路径的释放

Gateway 关闭
  → 停止并排空 RunManager
  → 关闭 Provider
  → 关闭事件桥
```

`after_agent` 覆盖正常路径，`finally` 覆盖失败、取消等异常退出。两处释放要幂等，避免同一执行引用释放两次。
调用前释放本 context 可能遗留的执行引用，是为了防止重复 before_agent 导致引用泄漏，不是每次都销毁整个环境。

先关闭 Provider 再停止 Run，会让仍在执行的工具失去环境。本地 shutdown 遇到活动引用会拒绝关闭，暴露生命周期顺序错误。


### 5. asyncio、线程与取消：重点面试题

#### 为什么同步操作放进 to_thread？

文件系统调用、同步环境创建和 subprocess 等待会阻塞线程。直接放在事件循环中执行，会拖慢其他请求。
`asyncio.to_thread()` 将这些操作交给工作线程，当前协程 await 时让出事件循环。

#### 为什么取消 await 不等于工作停止？

Python 无法因为协程被取消，就自动强杀已运行的线程或回滚其副作用。
例如远程环境创建已发出请求，此时取消等待，远端仍可能成功创建资源。

#### shield 保护了什么？

`await asyncio.shield(task)` 防止外层取消直接取消子任务。外层仍会收到 CancelledError；代码必须捕获它并决定如何排空与清理。

Provider 获取流程：

```text
创建获取任务 → shield 等待
  → 外层被取消
  → 等获取任务完成，清理期间再次取消也继续排空
  → 若获取成功，release 取得的引用
  → 重新抛出 CancelledError
```

因此不能说“shield 会自动等待子任务结束”。真正等待和清理是 except 分支中的显式逻辑。

命令取消还需要主动通知执行线程，让它结束进程树并完成管道清理，再向 RunManager 传播取消。
选图准备也先排空再传播取消，避免后台构造图与 Gateway 关闭 Provider 竞争。


### 6. 文件工具：为什么要求先读再改？

文件工具包括 write_file、read_file、str_replace、glob 和 ls，运行时对象由 ToolRuntime 注入，不暴露给模型作为可填写参数。

#### 虚拟路径与真实路径

模型使用 `/mnt/user-data/workspace/...` 等虚拟路径，LocalSandbox 将它映射到当前身份的真实目录。
先检查合法目录、路径片段、`..`、反斜杠和冒号，再 resolve 检查符号链接后的真实位置。LocalSandbox 还固定获取时的目录根，避免根链接改变后把外部位置重新认作合法根。
新路径拒绝 Windows 设备名和尾部空格/点，减少系统对名称归一化造成的歧义。

路径检查使用目录关系，不用 `str.startswith()` 判断：`workspace-backup` 与 `workspace` 共享字符串前缀，但不是它的子目录。

#### 读后写版本检查

```text
read_file 返回内容
  → 保存 (sandbox_id, 虚拟路径) 对应的内容 SHA-256
  → 修改已有文件时重新读取完整内容并计算摘要
  → 与本次 Run 的读取证据比较
  → 一致才允许写入，写完删除旧证据
```

这能避免模型没有看当前文件就覆盖，也能发现读取后内容已改变的情况。
新文件没有旧内容，可以创建；写后再编辑已有文件，需要重新读取。
过度截断的读取不能冒充完整版本证据。分段读取的证据与完整文件版本关联。

“读取 → 比较 → 写入”使用 Sandbox 实例的同一把锁，减少同进程工具并发覆盖。
它不是操作系统文件锁，也不是远程存储的事务，不能防住外部进程或其他服务同时修改。


### 7. 命令工具：开关、路径、审计各解决什么？

#### 为什么默认关闭 host bash？

命令 cwd 在 workspace，并不意味着进程只能访问 workspace。Python、PowerShell 或 shell 都可能计算并打开其他宿主机路径。
结构化 write_file 的拒绝也不会自然约束另一个 bash 工具。

`sandbox.allow_host_bash` 默认 false，由 LocalSandbox 的真实执行入口检查，同步和异步都必须经过它。只在模型工具层检查，直接调用 Sandbox 时就可能绕过。
显式开启需操作员修改 YAML 并重启，只用于可信本地任务。

#### 三道防护的职责

| 防护 | 作用 | 局限 |
| --- | --- | --- |
| 开关 | 默认不启动宿主机命令 | 开启后不会自动得到 OS 隔离 |
| 路径检查 | 拦截明显的绝对路径、穿越、变量路径和危险目录切换 | 无法完整分析任意程序动态生成的路径 |
| 审计 | 已知高风险阻断、中风险提醒，记录调用 | 静态规则可能误报、漏报，日志也不是权限隔离 |

实际调用大致为：审计 → 工具异常处理 → LocalSandbox 开关 → 路径校验与虚拟路径映射 → 执行器。

审计高风险例子：`rm -rf /`、下载内容后管道送入 bash。中风险例子：pip install。中风险只有在后续开关、路径和执行器也允许时才实际执行。
高风险直接返回配对的错误 ToolMessage，不调用执行 handler。中风险结果附加警告，保留工具 ID、元数据和退出码证据。

审计日志保存时间、thread_id、命令和 pass/warn/block。pass 只是通过静态分类，不是执行成功。
CLI 需要初始化 INFO 日志才能显示常规审计记录；日志截断不是密钥脱敏，不应把密钥写入命令。

#### 为什么拦截后模型还会继续尝试？

工具错误是交给模型的信息，不是整个 Run 的终止信号。模型可解释失败、调整允许的参数或改用其他工具。
因此安全不能只依靠“希望模型收到错误就停止”。高风险操作必须在每个实际执行边界执行策略。

#### 如何避免执行器拖垮服务？

当前命令默认超时 30 秒，无交互 stdin。stdout/stderr 持续排空，各自只保留最多 25000 字节，避免无限收集占满内存，也避免管道堵塞。
返回 stdout、stderr、exit_code 和 stop_reason。非零退出或超时会被工具识别为失败，不能有输出就算成功。
POSIX 使用进程组，Windows 超时/取消使用 taskkill /T。每次新 Shell，不保留上次 cd 或环境修改。
不支持常驻后台服务；尤其 Windows 父进程正常退出后脱离的后台进程，不在本实现保证回收的范围内。


### 8. 统一配置、缓存与动态生效

#### 为什么不用散落的环境变量？

YAML 集中声明当前策略，配置模型统一检查类型、范围和阈值关系。配置拼错字段直接报错，防止操作员以为设置已经生效。
SDK 凭据仍沿用 API_KEY/BASE_URL 等已有凭据接入，不写入可提交模板。操作系统 PATH 属于执行环境依赖，也不是中间件策略。

#### 第一层：文件解析缓存

`load_config()` 将绝对文件路径与 `(mtime_ns, size, inode)` 作为缓存识别依据。

```text
每次调用 stat
  → 签名相同：返回缓存配置深拷贝，不重新打开/解析 YAML
  → 签名不同：稳定读取 → safe_load → 参数校验 → 规范化目录 → 更新缓存
```

比较“不相等”，不能只比较 mtime 是否增加，因为备份恢复可能让时间倒退。
读取前后检查文件签名；遇到保存/替换竞争会重试，避免把旧内容登记成新版本。
锁保护比较、读取和缓存提交，深拷贝防止调用者污染缓存。非法文件明确报错，校验成功才提交。

**已知差异：** 生产还比较内容摘要，能发现元数据全部不变但内容改变的情况。当前按需求采用元数据缓存，遇到该情况需改变文件时间或重启，不能宣称与生产内容签名能力完全等同。

#### 第二层：运行组件更新

只重新读取文件不够。TokenBudgetMiddleware 等对象在构造时已经保存参数，旧实例不会自动改变。

ReloadingAgentRuntime 在每次 Run 开始前取得新快照：有效中间件配置相同则复用图，不同则调用 make_lead_agent/create_agent 构造新图。
新旧图共享 checkpointer、模型和工具，重建图不会清空对话历史。
只改注释会触发文件重读，但有效参数相同，不重建图。

运行中的 Run 持有自己的局部图引用，其他 Run 更新 self._agent 不会改变它已经选中的图。

| 配置类型 | 生效边界 |
| --- | --- |
| 模型重试、循环检测、Token 预算、摘要参数 | 下一次 Run 开始 |
| Sandbox Provider、目录根、host bash 开关 | 重启后；沿用生产基础设施重启边界 |
| 当前教学模型客户端 | 重启后；本版未实现动态替换模型客户端 |

app.state.config 保存启动快照，不代表每次 Run 的最新中间件参数。
没有后台监听文件的线程；“动态加载”是在下一次读取/执行时检查更新。


## 三、面试表达与常见追问

### 怎样概括这个项目

可以这样介绍：

> 我为 Agent 接入了按用户和会话组织的持久工作目录，以及文件和命令工具。工具依赖 Sandbox 抽象，Provider 负责环境获取、归属检查、复用和释放。执行资源不会直接写进 checkpoint。文件编辑使用读后写版本检查，宿主机命令默认关闭，并有路径校验与审计。配置集中到 YAML，按文件元数据缓存，中间件参数在下一次 Run 开始时生效，执行中的 Run 保持原快照。

要能解释这段话中的每一个边界，避免只罗列类名。

本阶段的设计思想包括：

- **依赖抽象**：工具描述操作意图，Sandbox 实现执行细节。
- **职责分离**：存储目录、环境生命周期、文件编辑策略、命令风险判断分别处理。
- **资源与状态分离**：checkpoint 保存可恢复数据，Provider 持有运行资源。
- **按身份取资源**：恢复状态不等于恢复授权，每次使用仍核对当前身份。
- **按 Run 固定策略**：配置可更新，但运行中的预算和执行环境不随文件编辑突然变化。
- **防护分层**：开关、路径检查、审计各有职责，不能混同为操作系统隔离。

### 常见追问

**Q：Sandbox 是否一定安全？**

A：Sandbox 是接口名，安全能力取决于具体实现。LocalSandbox 是本地执行适配；路径与审计是尽力防护。不可信代码需要真正隔离的容器、虚拟机或远程执行环境及正确权限配置。

**Q：为什么 checkpoint 有 sandbox_id，恢复后还要 acquire？**

A：ID 可能失效，资源可能已被释放，历史状态也不能作为当前授权。重新按身份获取并核对归属，才能得到本次有效的执行引用。

**Q：release 与 shutdown、删除文件有什么区别？**

A：release 结束一次使用，shutdown 关闭服务持有的缓存和资源；用户文件需要独立保留与清理策略，不能随着 Run 结束直接删除。

**Q：读后写为什么用 hash？能完全防并发吗？**

A：hash 是内容版本证据，能检查当前内容是否仍等于模型读过的版本。实例锁保护本进程复合操作，外部进程和远程多实例竞争还需要底层条件写入、版本号或事务。

**Q：异步方法为什么还需要线程？**

A：async def 里调用同步阻塞函数仍会阻塞事件循环。to_thread 负责把工作移走，取消时再按资源类型处理未完成工作。

**Q：为什么不在 YAML 改动后直接修改所有中间件字段？**

A：中间件可能服务多个并发 Run，逐字段修改可能让一次执行同时看到两版配置。按 Run 选不可共享修改的配置快照和图，行为更容易解释与复现。

**Q：为什么 Provider 不支持同样的热替换？**

A：旧 Run 可能仍持有实例、引用和目录映射，直接切换会造成资源归属和关闭顺序混乱。本阶段明确要求重启，不伪造无损热迁移能力。

**Q：把 ReloadingAgentRuntime 移到 harness 有什么要求？**

A：harness 只能依赖自身和通用库，不能反向 import app。模型、工具、checkpointer 由 Gateway 注入；迁移后需要同步更新测试、讲义和所有调用方。

### 自查清单与表达边界

- 能画出 Gateway → RunManager → 运行适配器 → create_agent 中间件 → 工具 → Provider → Sandbox 的调用链。
- 能解释 user_id、thread_id、run_id、sandbox_id 分别代表什么。
- 能讲清 acquire/release 引用、空闲缓存淘汰和磁盘文件保留的区别。
- 能解释 checkpoint 不存实例、旧 ID 不直接授权的原因。
- 能描述先读后写的 hash 证据、加锁范围以及它防不住什么。
- 能解释 to_thread、Task、shield 与取消后排空，不把取消等同于强杀线程。
- 能区分命令开关、路径检查、风险审计、日志与 OS 隔离。
- 能解释文件缓存命中与运行组件重新构造的区别，以及旧 Run 保持快照的原因。
- 能说明本阶段是单机单进程教学实现，远程 Provider、完整租约、持久 Shell、多租户认证等没有完整实现。

验收应区分源码检查、编译、离线测试、假模型图执行、本机无害命令执行和真实模型服务联调。
不要把假模型测试通过描述成真实模型联调完成，也不要把 LocalSandbox 描述成已实现安全远程代码执行平台。

相关细节见 [配置缓存与动态加载](../teaching/configuration.md)。上一阶段摘要复习见 [上下文摘要面试笔记](context-summarization-interview.md)。

## 四、源码导航与生产对照


| 作业源码 | 主要职责 | DeerFlow 对照 |
| --- | --- | --- |
| `sandbox/workspace.py`，位于 `harness/mini_deerflow` | 计算工作目录，初始化 thread_data | `backend/packages/harness/deerflow/agents/middlewares/thread_data_middleware.py`、`config/paths.py` |
| `harness/mini_deerflow/sandbox/sandbox.py` | 执行环境契约 | `backend/packages/harness/deerflow/sandbox/sandbox.py` |
| `harness/mini_deerflow/sandbox/sandbox_provider.py` | Provider 接口、策略工厂与共享实例 | `backend/packages/harness/deerflow/sandbox/sandbox_provider.py` |
| `harness/mini_deerflow/sandbox/local/` | 本地执行与按身份缓存 | `backend/packages/harness/deerflow/sandbox/local/` |
| `../harness/mini_deerflow/middleware/sandbox_middleware.py` | Run 获取和释放执行引用 | `backend/packages/harness/deerflow/sandbox/middleware.py`、`sandbox/lease.py` |
| `harness/mini_deerflow/tools/filesystem.py` | 工具参数、读后写策略、结果处理 | `backend/packages/harness/deerflow/sandbox/tools.py` |
| `harness/mini_deerflow/sandbox/files.py`、`command_paths.py` | 真实路径检查、命令路径检查与映射 | `backend/packages/harness/deerflow/sandbox/tools.py`、`utils/host_paths.py` |
| `harness/mini_deerflow/middleware/sandbox_audit.py` | bash 分类、拦截、警告和日志 | `backend/packages/harness/deerflow/agents/middlewares/sandbox_audit_middleware.py` |
| `harness/mini_deerflow/config.py` | YAML 校验、缓存和配置快照 | `backend/packages/harness/deerflow/config/app_config.py`、`file_signature.py` |
| `harness/mini_deerflow/runtime/agent_runtime.py` | 每 Run 选择配置与 Agent 图 | 参考生产按 Run 读取配置及 `config/reload_boundary.py` 的重启边界，适配当前教学架构 |
| `app/gateway/app.py` | lifespan 初始化、共享服务、关闭顺序 | DeerFlow Gateway 生命周期设计 |

建议先看 `sandbox.py → sandbox_provider.py → local/ → middleware.py`，再看工具和执行器。动态配置独立按 `config.py → runtime/agent_runtime.py → Gateway` 阅读。
