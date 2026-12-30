# 主智能体工具审批：设计与调用流程

## 一、范围与设计

本功能只在作业主 Agent 接入。用户选择“请求批准”时，主图写工具和未分类工具先展示参数，批准才执行；选择“帮我批准”时跳过人工确认。权限、Skills allowed-tools、Sandbox 审计、路径检查、读后写版本和 Token 预算始终保留。

按用户要求，子 Agent 暂不审批，task 委派入口也不弹审批。审批模式选择框明确标注这个范围；子任务的工具仍受原有权限和沙箱检查约束。

本次使用活跃 Run 内的 Future 等待，不采用 LangGraph interrupt/Command 的图重放恢复。这样审批后继续原工具调用，保留预算、读取证据、模型实例和 Sandbox 引用，不重新提交模型任务或重跑已完成工具。刷新可恢复待审批卡片，进程重启不能恢复已经消失的 Python 协程，历史卡片会失效。

参考当前 DeerFlow [工作流审批所有权约束](../../../deerflow-extension-workflows/AGENTS.md) 中的活跃等待、绑定输出证据、先持久化再唤醒、重复恢复防护；这里只实现主图工具授权，不引入该扩展的脚本执行器，也不宣称实现生产完整持久化人机交互。

## 二、具体例子

```text
用户选择“请求批准”，要求修改 a.txt
  → HTTP 创建 Run，approval_mode=request
  → 主图先 read_file（只读例外，直接执行）
  → 模型提出 write_file
  → 主图审批中间件复制工具名和参数
  → ApprovalService 创建随机审批 ID 和参数 SHA256 证据
  → Run 状态 waiting_approval，发布 approval/pending 事件
  → 原工具协程 await Future，尚未调用 handler
  → 前端显示完整参数，用户批准/拒绝
  → 后端验证用户、Run owner、审批 ID、证据与当前进程所有权
  → 提交决定事件，再唤醒 Future
  → 批准：原 handler 执行一次；拒绝：配对错误 ToolMessage
  → 主模型继续汇总，正常完成后发布 completed/end
```

拒绝并不一定让整个 Run 失败，模型可以解释决定、继续只读工作；它不应换工具绕过拒绝，新写调用仍需再次确认。

## 三、源码导航

1. [config.py](../../harness/mini_deerflow/config.py) 的 ToolApprovalConfig：服务端只读例外列表。
2. [tool_approval.py](../../harness/mini_deerflow/middleware/tool_approval.py)：同步/异步对称包装，实际执行前等待，拒绝生成配对消息。
3. [agent.py](../../harness/mini_deerflow/agents/lead_agent/agent.py)：make_lead_agent 才安装审批；子图调用 _build_middleware 默认不安装。
4. [approvals.py](../../harness/mini_deerflow/runtime/approvals.py)：每 Run 的句柄、记录、Future、决策串行化和关闭。
5. [runs.py](../../harness/mini_deerflow/runtime/runs.py)：绑定运行模式，等待/取消状态、同一线程活跃执行互斥。
6. [HTTP runs.py](../../app/routers/runs.py)：查询和决定审批，先做登录与 owner 检查。
7. [App.vue](../../frontend/src/App.vue)、[approvals.js](../../frontend/src/approvals.js)、[ApprovalCard.vue](../../frontend/src/ApprovalCard.vue)：模式、卡片、SSE 重放与失效恢复。

## 四、状态与并发边界

新状态 waiting_approval 不是 completed，也不发布 end；事件流继续接收心跳、其他并行工具和子任务进度。一个模型响应可请求多个工具，每个写调用有独立审批。尚有未决审批时 Run 保持 waiting_approval，最后一个决定落下后转回 running。

同一用户/thread 有活跃 Run（包括等待）时，新建执行返回 409，避免并发修改相同 checkpoint。其他线程仍可并行。

审批 ID 绑定固定工具参数副本与 fingerprint。决定接口不接收替换参数；不匹配返回 409。相同决定在活跃执行内重复提交可返回已有结果，不会第二次 set_result 或执行工具；不同决定、历史执行、已取消或已结束审批返回 409。

approved 只表示“已授权”，不等于执行成功。审批后文件被外部修改，原来的读后写检查仍可能拒绝；取消也不能承诺已开始的外部副作用回滚。

## 五、生命周期与持久化

ApprovalHandle 放在本次运行 context，不放 checkpoint，也不复制给子 Agent。等待发生在 await，不占数据库 Session。Run 仍持有既有运行资源，用户可以停止；Gateway 关闭先取消并排空 Run，审批 Future 随之结束，再关闭 Sandbox、Bridge 和数据库。

审批请求/决定沿已有事件 Bridge 落库，模式在初始 status 事件中保存；活跃 Future 和准确的可操作状态只属于当前进程。事件持久化不代表断电后可以恢复执行，也不等于 exactly-once。

取消会发布审批取消、Run cancelled/end，不执行仍在等待的写工具。内存审批记录随 Run 清理释放，历史展示从事件存储恢复。

## 六、配置与 HTTP 契约

```yaml
tool_approval:
  timeout_seconds: 300
  read_only_tools: [add, multiply, division, read_file, ls, glob]
```

`timeout_seconds` 必须为有限正数，省略时默认 300 秒，修改配置后对后续 Run 生效。每条审批从发布 pending 事件后独立计时。超时发布 `status: rejected`、`reason: timeout`，返回配对的拒绝 ToolMessage，Agent 继续运行。审批服务在同一把锁内检查单调时钟的截止时间，即使超时协程尚未取得锁，迟到的批准也返回 HTTP 409。

生产仓库中的工作流扩展也在活跃 Run 上串行提交人工决定，参见 [lifecycle.py](../../../deerflow-extension-workflows/deerflow_extension_workflows/lifecycle.py) 的 `apply_control`。Mini 的等待发生在主图的工具调用中，延用原协程和 Future 来继续执行。

未列出的已注册工具默认需要审批，包括未分类 MCP。bash 也默认需要审批。只读例外名单不是工具权限白名单；只有可信操作员配置，不接受模型或 HTTP 请求扩展。

创建 Run：原 message 加 approval_mode=request 或 auto，默认 request。本次模式冻结在运行上下文，修改界面只影响后续执行，不自动批准现有请求。

- GET /api/runs/{run_id}/approvals：当前进程快照，含 live 和 approvals。
- POST /api/runs/{run_id}/approvals/{approval_id}：decision=approve/reject 和 fingerprint；仍需 Cookie 和 CSRF。
- DELETE /api/runs/{run_id}：停止包含待审批在内的本次执行。

旧服务或进程退出后，历史事件不能用来批准新工具。前端重放按审批 ID 去重，终态不被旧 pending 覆盖；刷新补查活跃快照，失去执行所有者的 pending 卡片标记失效。

## 七、审批协调器与 Future：重点复习

### 7.1 对象如何分工

| 对象 | 存放内容 | 生命周期 |
| --- | --- | --- |
| ApprovalService | 全部活跃 Run 的审批集合、锁、事件循环与依赖回调 | RunManager 生命周期 |
| _Run | 当前用户、模式及 records 字典 | 一次 Run，不是整个 Thread |
| _Record | 一次审批的参数、Future、decision、ready | 一次工具调用，随 Run 清理 |
| ApprovalHandle | 共享 Service 引用和绑定的 run_id | 一次 Run 的 context |

Handle 不创建 Service。RunManager 创建共享 Service，每轮 register() 返回一个
新的 Handle。同一 Thread 可以有多次 Run，每次 Run 可以有多个并行审批。
审批模式决定是否需要人工确认，不代替权限校验。

### 7.2 方法的实际调用顺序

```text
RunManager.create_run
  → service.register(run_id, user_id, mode)
  → Handle 放入 context，启动主 Run
  → 中间件发现需要确认的工具
  → handle.ask(call)
  → service.ask(run_id, call)
      → 获取锁，校验 Run
      → 创建 Record 和 Future
      → 更新 waiting_approval，发布 pending，ready=True
      → 释放锁
      → await shield(record.future)

用户点击批准/拒绝
  → HTTP decide_approval（认证、CSRF、owner）
  → service.decide(...)
      → 获取锁，核对记录、fingerprint 和重复决定
      → 发布决定事件，必要时恢复 running
      → 记录 decision
      → future.set_result(True / False)
  → 事件循环调度原等待协程继续
  → ask 的 finally 调用 _abandon（已决定时不做修改）
  → 结果返回中间件
      → True：执行原 handler
      → False：返回拒绝 ToolMessage
```

snapshot() 在刷新页面时查询当前进程快照，不是恢复协程的方法。
close_run() 在整轮收尾时移除集合、取消未完成 Future；_abandon() 则处理
单条等待退出时的未决记录，两者职责不同。

### 7.3 Future 怎么等待、怎么唤醒

Future 是一次性结果通知，不是线程，也不会主动执行任务。下面是脱离业务的
最小示例；真实代码把 Future 保存在 _Record 中，让两个入口拿到同一个对象。

```python
import asyncio

async def main():
    future = asyncio.get_running_loop().create_future()

    async def wait_for_decision():
        approved = await future  # 没结果时挂起当前协程，循环仍可调度别的协程。
        print("批准" if approved else "拒绝")

    task = asyncio.create_task(wait_for_decision())
    await asyncio.sleep(0)  # 仅为了演示：让等待协程先执行到 await。
    future.set_result(True)  # 提供结果，等待者变为可继续调度。
    await task

asyncio.run(main())
```

set_result() 不直接执行工具；它让 ask() 可以返回，中间件才决定调用 handler。
即使用户决定很快、Future 在 await 之前已有结果，之后 await 也会直接拿到
结果，不会丢通知。重复 set_result 会报错，因此先检查 decision 保证重试幂等。

### 7.4 为什么在锁外等待

锁保护审批登记、决定和取消，尤其是它们内部有事件发布、状态更新等 await。
等待用户必须释放锁，否则 ask 持锁等 Future、decide 等锁设置 Future，形成死锁。
同一循环内 snapshot 没有 await，不会在函数执行中被另一个协程插入；它只展示
ready=True 的记录，避免暴露尚未完成初始发布的半成品。

### 7.5 shield、拒绝与取消

| 情况 | Future 行为 | 调用者行为 |
| --- | --- | --- |
| 批准 | set_result(True) | 执行原工具 |
| 拒绝 | set_result(False) | 返回拒绝消息，模型可以继续处理 |
| Run 停止或服务清理 | cancel() | 抛取消信号，结束等待 |

shield 不阻止外层协程被取消，也不是“外层一定等内部完成才退出”。这里它让
外层取消不自动传播到共享 Future，再由 finally 的 _abandon 显式更新审批终态。
await_drained 用来排空清理协程，不负责销毁事件循环。

### 7.6 同步入口为什么不同

ask_sync() 在工作线程使用 run_coroutine_threadsafe 将 ask 协程投递到 Gateway
循环，得到 concurrent.futures.Future（receipt），随后 result() 阻塞工作线程。
Gateway 中的 ask 继续等待 _Record 的 asyncio.Future。用户决定后，ask 返回，
receipt 也完成，工作线程恢复。因此这里有两个不同职责的 Future。

不能在 Gateway 循环线程调用阻塞的 result()，否则批准 HTTP 请求也无法处理；
ask_sync 会检测并拒绝这种用法，要求改用异步入口。

### 7.7 面试表达与易错点

可以这样介绍：“我在主 Agent 的工具执行边界加入审批中间件，以 Run 为单位
维护审批记录，用 Future 将工具执行和用户 HTTP 决定连接起来。审批绑定固定
参数与用户归属，先保存决定再唤醒；等待不持锁，重复决定幂等，取消统一清理。
事件支持页面刷新重建，但当前实现不支持进程重启后恢复 Python 执行。”

重点区分：Thread 与 Run、审批许可与工具权限、授权成功与执行成功、False 与
取消异常、事件落库与执行持久化。不能宣称该实现保证任意故障下 exactly-once，
也不能承诺取消会回滚已经发生的外部副作用。

## 八、验证口径

本轮后端回归：86 项通过、1 项跳过；前端：13 项通过，Vite 构建通过。

使用本地 SQLite、真实文件工具与脚本模型验证批准前文件不变、拒绝不写、自动执行、并行审批、重复决定、参数证据不匹配、跨用户拒绝、等待时取消与关闭，以及子 Agent 不审批。文件读取证据和 Token 用量在等待前后连续，不重新跑模型或重置预算。前端验证卡片重放、去重和历史失效，并做 Vite 构建；没有在线模型或浏览器端到端验收。
