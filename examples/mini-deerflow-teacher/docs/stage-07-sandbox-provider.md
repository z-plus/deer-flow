# 阶段 7：Sandbox 接口、LocalSandbox 与 Provider 策略

## 生产对照与本课修正

上一版工具直接调用本地 pathlib/subprocess，能完成操作，但缺少 DeerFlow 的
执行环境抽象。本次将本地 I/O 收到 LocalSandbox，由工具依赖统一接口，
Provider 负责按配置选择、创建、归属校验、复用和释放。

已核对的生产源码（路径相对仓库根）：

- `backend/packages/harness/deerflow/sandbox/sandbox.py`：统一操作契约。
- `backend/packages/harness/deerflow/sandbox/sandbox_provider.py`：Provider 与策略工厂。
- `backend/packages/harness/deerflow/sandbox/local/local_sandbox.py`：本地执行。
- `backend/packages/harness/deerflow/sandbox/local/local_sandbox_provider.py`：按身份缓存。
- `backend/packages/harness/deerflow/sandbox/middleware.py`：获取、恢复和生命周期。
- `backend/packages/harness/deerflow/sandbox/tools.py`：工具获取当前 Sandbox。
- `backend/packages/harness/deerflow/sandbox/lease.py`：生产执行引用和清理边界。

## 三层职责

| 层 | 负责什么 | 不负责什么 |
| --- | --- | --- |
| 模型工具 | 参数、读后写校验、返回格式、错误转换 | 宿主机路径与 subprocess |
| Sandbox | 读写、列目录、glob、命令的统一接口 | 选哪个实现、模型提示词 |
| SandboxProvider | 获取、查找、归属验证、复用、释放 | 编辑业务、工具消息展示 |

`LocalSandbox` 是 Sandbox 的本地实现；未来远程实现也实现同一契约。
不能将 `RemoteSandbox` 当成所有服务必须共享的具体类名：生产有多个远程
Provider 和对应实例实现。本课没有网络远程实现，只有用于验证协议的内存替身。

## 完整调用链

```text
Gateway lifespan
  → load_config() → AppConfig.sandbox_config()
  → get_sandbox_provider(config)：启动时选定，保存 app.state
  → make_lead_agent → _build_middleware → guards
Run 开始
  → ThreadDataMiddleware：计算三类目录路径
  → SandboxMiddleware.before_agent：acquire 当前用户/thread
  → State.sandbox = {sandbox_id: 服务端ID}
  → 工具 runtime 注入
  → sandbox_from_runtime：get_scoped 验证当前归属
  → Sandbox.read_file/write_file/glob/execute_command
  → LocalSandbox：虚拟路径映射后执行本地 I/O
Run 结束
  → after_agent 释放一次引用
  → RunManager.finally 幂等补齐失败/取消路径
Gateway 关闭
  → RunManager.aclose 排空任务
  → Provider.shutdown 清理缓存
```

checkpoint 只保存 sandbox_id，不保存 Python 实例、锁、进程对象或远程客户端。
恢复时不会直接把旧 ID 当授权；before_agent 始终按当前身份 acquire。
工具查找必须使用 get_scoped，不可只调用 get 后就使用。

## 策略配置

本教学项目统一读取 Teacher 根目录的 config.yaml，生产对应
config/app_config.py、sandbox.use 与反射类解析。首次启动复制 config.example.yaml。
所有中间件参数与模型名称也在此文件配置，详见 [统一配置](configuration.md)。

```yaml
sandbox:
  use: local
  base_dir: C:/Users/Lenovo/.mini-deerflow
  max_cached_threads: 256
  allow_host_bash: false
```

默认 use=local，根目录为 Path.home()/.mini-deerflow。
根目录是存储位置，Provider use 是执行策略，两者不同。
配置 remote 将抛 NotImplementedError；未知名字抛 ValueError，不悄悄降级本地。

未来接入可信自定义实现可使用：

```text
sandbox.use: my_package.provider:MySandboxProvider
```

类必须继承 SandboxProvider，构造接收 SandboxConfig。这会导入操作员指定的
Python 代码，不能向模型参数或客户端 API 开放。失败直接停止初始化。
进程只共享一份 Provider；运行中收到不同配置会报错，不能跨 Run 偷换策略。

## LocalSandbox 与缓存

Provider 按 user_id/thread_id 生成稳定 ID，初始化本机三类目录并缓存实例。
同用户/thread 多次 acquire 得到相同实例并增加执行引用；不同身份不共享。
虚拟路径的宿主映射使用 Provider 计算的目录，工具不能通过篡改旧 thread_data
来决定本次执行环境的目录。

release 减少本次执行引用，不删除文件。闲置实例超过缓存上限时按 LRU 清理，
活动实例不能被驱逐；很多活动执行可暂时超过闲置缓存容量上限。
被清理的 thread 再次 acquire 会重建实例，但仍使用同一磁盘目录，文件保留。
shutdown 拒绝仍有活动引用的状态，要求先排空执行任务。

例子：缓存上限 1，Run A 正用 thread A，Run B 正用 thread B，两份实例都
必须保留。A 结束后其引用归零，可从缓存清理；B 不受影响。下一次 A 请求时
重建实例，仍能读到上一次的文件。缓存淘汰不等于删除工作目录。

## 同步、异步、失败与取消

同步获取使用 acquire；异步使用 acquire_async，把同步创建放到工作线程。
线程创建开始后，取消等待无法证明资源不存在，因此 acquire_async 排空任务，
若拿到结果则 release，再传播 CancelledError。

命令的异步取消由具体 Sandbox 实现负责。LocalSandbox 复用命令执行器，
清理进程树后才结束；工具不感知 subprocess。文件异步包装同样排空已启动写入。
RunManager 的 finally 补齐 after_agent 没执行到时的释放，并不销毁磁盘目录。

直接使用 graph.invoke/ainvoke 的独立程序若异常或取消，也应在 finally 调用
release_runtime_sandbox(context)。正常返回时 after_agent 已释放，该函数幂等。
不要在独立图异常路径只依赖 after_agent。生产通过更完整的执行租约和外层
fence 统一管理；本课只覆盖当前 Gateway 和显式独立调用的生命周期。

## 远程后续接入条件

统一接口不意味着接入任意远程服务已经完成。真实 Provider 还需要：

- 实现 Sandbox 读写、搜索与同步/异步命令协议，保持虚拟路径和错误语义。
- 按用户/thread 绑定实例，恢复时验证归属，避免复用其他身份的资源。
- 将阻塞 SDK/网络生命周期放到正确执行器，定义超时与取消后的资源清理。
- 补齐 release_async、远程删除/停车与并发持有者租约；当前 release 仅用于
  本地短内存操作，不应将远程网络删除直接放进事件循环。
- 按具体服务定义上传同步、挂载、会话保持、凭证、授权和网络限制。

本课未实现惰性获取/预热、懒获取后 Command 回写、远程网络批准、Skills
投影、生产 RBAC、分布式租约和完整远程资源池。立即获取模式已形成闭环，
这些能力是后续范围，不把假的远程类作为已支持的远程环境。
LocalSandbox 的命令依旧拥有宿主机权限；统一接口本身不提供安全隔离。

## 建议阅读顺序和验收

1. sandbox/sandbox.py：先看工具究竟需要哪些能力。
2. sandbox/config.py、sandbox_provider.py：策略与生命周期契约。
3. sandbox/local/local_sandbox_provider.py：身份缓存和引用。
4. sandbox/local/local_sandbox.py：本地实现。
5. sandbox/middleware.py：State ID、按身份查找、幂等释放。
6. tools/filesystem.py、app/gateway/app.py、runtime/runs.py：完整接入。

Teacher 检查包含：策略拒绝、类路径替身、工具不依赖本地 State 路径、
身份错配、缓存淘汰、图异常 finally、创建取消后回收，以及已有文件和命令回归。
验收区分真实本地 I/O、确定性图和真实远程 SDK，本课不声称远程联调通过。
