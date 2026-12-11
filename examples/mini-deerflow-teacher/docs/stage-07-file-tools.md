# 阶段 7 第二课：文件与命令工具

## 对照源码与范围

生产参考：`backend/packages/harness/deerflow/sandbox/tools.py` 的 write_file、
str_replace、read_file、glob、ls、bash，以及 `sandbox/local/local_sandbox.py`
和 `agents/middlewares/read_before_write_middleware.py`。
本课在 Teacher 独立实现本地子集，不导入生产 deerflow 包。
这些是 Harness 的通用执行能力，接入既有 Agent 工具链。

本课已补齐 Provider 分层，先读 [Sandbox 策略与生命周期](stage-07-sandbox-provider.md)。
工具不再直接调用 pathlib/subprocess，而是经 sandbox_from_runtime 取得按
当前身份校验的实例，再调用 Sandbox 接口。LocalSandbox 承担本地路径映射。
本轮提供 local 策略及可信自定义 Provider 类路径，远程实现尚未接入。

Gateway lifespan 把 `create_filesystem_tools()` 结果传入 make_lead_agent。
ThreadDataMiddleware 在 before_agent 重算目录，SandboxMiddleware 获取并保存
sandbox_id；工具通过 ToolRuntime 的当前执行身份查询实例，不信任旧路径或 ID。
runtime 不出现在模型工具 schema 内，模型不能指定身份。
模型仍可选择算术工具，文件能力不替换原有 create_agent 循环。

## 已接入工具

| 名称 | 主要参数 | 行为 |
| --- | --- | --- |
| write_file | path、content、append=False | 创建或覆盖文本，可追加；已有文件先读 |
| read_file | path、start_line、end_line | UTF-8 读取，行号从 1 开始、包含末行 |
| str_replace | path、old_str、new_str、replace_all=False | 精确文本编辑，默认匹配一次 |
| glob | pattern、path、include_dirs、max_results | 按相对模式找文件，报告截断 |
| ls | path | 查看目录第一层文件和子目录 |
| bash | command | 本机命令；Windows 用 PowerShell，POSIX 用 bash |

description 是展示用途说明，不参与执行。glob 是文件名搜索，不是文件内容
搜索；生产 grep、技能路径、远程容器与文件交付工具尚未纳入。

## 路径示例与隔离边界

模型看到 `/mnt/user-data/workspace/report.md`，files.resolve_path 根据当前
thread_data 将它映射到当前用户/thread 的宿主机目录。
例如两个 thread 都写这个虚拟路径，实际落在各自 workspace，互不覆盖。
文件 API 拒绝 ../、宿主机绝对路径、反斜杠、Windows 冒号，以及符号链接
解析后的越界目标。根目录由操作员配置，不能由工具调用参数替换。

这不是 OS 沙箱：拥有宿主机权限的恶意进程仍可制造文件系统竞争；bash
也能使用宿主机绝对路径。默认 cwd 只决定相对路径位置，不限制子进程权限。
服务只面向本机可信教学。不要把此接口开放成不可信多租户命令执行服务。

## 创建、读取、编辑闭环

```text
write_file(report.md, "第一版") → 新文件可直接创建
str_replace(...)              → 拒绝，当前版本尚未读
read_file(report.md)           → 记录完整内容 hash
str_replace(...)              → 校验 hash 后编辑，清除读证据
再次修改                       → 必须重新 read_file
```

读证据按本次 Run 的 context 保存；新 Run 要重新读取。生产把证据绑定到
工具消息，还有更细的并发门控和摘要联动，本课没有声称完整复刻。
同实例文件操作用实例锁包住“验证、读取、写入”步骤，避免自身并发工具竞争。
这不能对抗 bash 或其他宿主机进程同时修改；模型需要先完成依赖读取再编辑，
不要把相依的 read/write 作为同一批并行调用。

本课整文件上限 1 MiB，读取显示最多 50000 字符；显示截断时不授予新写许可。
按行读取可以记录当前文件 hash，与生产按范围读取可授权的方向一致。
write_file 单次 80 KB，追加也受此教学上限；生产的非追加/追加限额策略不同。
文本写入不让 Windows 自动转换换行；str_replace 兼容原文件 CRLF。

## 命令执行与资源生命周期

host bash 默认关闭，由 LocalSandbox 的真实执行入口强制检查。
仅可信任务可在 config.yaml 设置 sandbox.allow_host_bash: true 后重启。
不能用提示词或客户端请求开启。命令在当前 thread 的 workspace 启动，例如：

```text
Windows：Get-ChildItem; Get-Content report.md
POSIX：ls; cat report.md
```

不要把 Windows PowerShell 与 POSIX bash 语法混用。命令支持 workspace 相对
路径和三类 user-data 虚拟路径；先检查原始路径，再映射到真实目录。
含空格的虚拟路径需整体加引号。每次是新 Shell，前一次 cd 和环境变量修改不会保留。

### 开关、路径检查与审计

生产对照：`backend/packages/harness/deerflow/sandbox/security.py`、
`config/sandbox_config.py`、`sandbox/tools.py` 的
`validate_local_bash_command_paths`，以及
`agents/middlewares/sandbox_audit_middleware.py`。

Teacher 对应 `sandbox/config.py`、`sandbox/command_paths.py`、
`sandbox/local/local_sandbox.py` 和 `middleware/sandbox_audit.py`。

执行顺序为审计 → 工具错误处理 → LocalSandbox 开关 → 路径校验与映射 → 执行器。
高风险命令（如 `rm -rf /`、下载后管道送入 bash）不调用 handler，直接返回
配对的错误 ToolMessage；中风险（如 pip install）执行后附警告。每次 bash 调用
记录时间、thread_id、原始命令和 pass/warn/block。pass 只表示通过静态审计，
之后仍可能被开关、路径检查或执行器拒绝，不等于实际执行成功。
通过 app.cli 启动时，INFO 审计日志写入 stderr，可由部署环境收集。
审计截断不是脱敏，日志仍可能包含完整命令，不要把密钥写进命令。

路径检查保留生产的 shlex 分词、复合命令 cd/pushd 目标检查、`..`、绝对路径、
file://、变量路径与主目录展开检查；虚拟路径复用结构化文件 API 的真实路径
与固定根校验。新路径也拒绝 Windows 设备名和末尾空格/点。
Teacher 另外拒绝明显 Windows 盘符、UNC 和 `$env:` 路径表达式，
但不是完整 PowerShell 语法分析。Skills、ACP、MCP 和自定义挂载尚未开放。

**这些检查不构成宿主机权限隔离。** 动态拼接路径、Python open()、编码脚本、
检查后的文件竞争等仍不能保证拦住。显式开启只用于可信本地工作，
不可信代码需要后续真实隔离的 Provider。默认关闭才是防止宿主机命令执行的开关。
拒绝某次工具不会自动停止整个 Run，模型仍可解释失败或使用其他允许的工具；
不要把“返回工具错误”理解成“终止 Agent”。

默认 30 秒超时，无交互 stdin；stdout/stderr 分别持续排空但最多捕获 25000
字节，避免先无限收集再截断。返回 JSON 包含 stdout、stderr、exit_code、
stop_reason。非零退出和超时经错误中间件变成 status=error 的 ToolMessage。
不是只要有 stdout 就算命令成功。

异步命令通过线程执行，取消后通知工作线程终止进程树，等待清理后传播
CancelledError。POSIX 使用独立进程组，Windows 超时/取消使用 taskkill /T。
本课不提供常驻后台服务管理；尤其 Windows 的父进程正常退出后脱离的后台
子进程不能靠本实现保证回收，命令不应自行启动后台任务。生产有更完整的
会话和执行租约管理。环境只继承基础白名单，不自动注入 Gateway API Key；
这不阻止具有本机权限的程序从其他文件读取凭证，也没有完整输出脱敏。

## 同步与异步

StructuredTool.from_function 同时配置 func 与 coroutine。
同步图执行 func；异步 Gateway 执行 coroutine，文件 I/O 移到工作线程。
已经开始的文件写入无法强行撤销，取消时等待它结束再向上传播；取消不是回滚。
普通工具异常继续交给 ToolErrorHandlingMiddleware，框架控制信号保持原语义。

## 阅读与手动验收

1. sandbox/sandbox.py、sandbox_provider.py：执行接口和策略选择。
2. sandbox/local/：LocalSandbox 与按身份创建、缓存、释放。
3. sandbox/middleware.py：当前执行实例获取和归属检查。
4. tools/filesystem.py：参数、读 hash、写前版本与异步包装。
5. sandbox/files.py、commands.py：LocalSandbox 使用的本地 I/O 辅助。
6. app/gateway/app.py、agents/lead_agent/agent.py：生命周期与工具接入。

建议请求：“在 workspace 创建 note.md，写入你好，再读取并将你好改为再见，
最后查找所有 md 文件。”模型应经过 write → read → edit → glob，并返回结果。
默认应先验证 bash 返回关闭错误；可信本地任务显式开启后，再用 echo hello 验证执行。

验收记录需区分本地文件与命令真实执行、假模型图调用、真实模型服务联调。
本课不强制作业测试类，Teacher 的回归检查用于保证参考实现自身正确。
