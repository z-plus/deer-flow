# 第十二阶段第一课：可信身份与资源所有权设计

第二课已实现长期记忆本地教学后端，见 [设计与调用流程](stage-12-long-term-memory.md)。
以下保留第一课的身份设计背景，不作为第二课尚未实现的声明。

## 先解决什么问题

现有数据库、workspace、MCP 会话都按 user_id 隔离，但 HTTP 请求仍能自己填写 user_id。目录哈希和 SQL owner 字段只能按给定身份分区，不能证明调用者确实是该用户。

本阶段先补可信身份与资源访问，再接长期记忆。跨线程记忆归用户所有，若身份来源不可信，先做记忆会把错误归属扩散到更多线程。

## DeerFlow 对照源码

1. [auth_middleware.py](../../../../backend/app/gateway/auth_middleware.py)：验证登录态，在 request.state.user 和运行时身份上下文中保存认证结果。默认拒绝未认证访问。
2. [auth/jwt.py](../../../../backend/app/gateway/auth/jwt.py) 与 [auth/session_cookie.py](../../../../backend/app/gateway/auth/session_cookie.py)：JWT Cookie、有效期和版本校验边界。
3. [authz.py](../../../../backend/app/gateway/authz.py)：资源所有权与细粒度权限，认证通过不代表可访问所有线程。
4. [user_context.py](../../../../backend/packages/harness/deerflow/runtime/user_context.py)：服务端身份的权威顺序，以及运行 context 向后台任务传递身份。
5. [memory_middleware.py](../../../../backend/packages/harness/deerflow/agents/middlewares/memory_middleware.py) 和 [memory/manager.py](../../../../backend/packages/harness/deerflow/agents/memory/manager.py)：下一课长期记忆的中间件与可替换后端边界。

## 模块设计与调用流程

认证回答“你是谁”，资源授权回答“你能否访问这条 thread/run”。两者都通过后，才创建 Run，并将服务器确认的 user_id 注入 context，继续传给 Sandbox、Subagent 和 MCP。

```text
本地登录校验 → 签发会话 Cookie
    → 请求认证中间件核对签名、过期、账户状态与 token_version
    → request.state 保存当前用户
    → router/dependency 取得可信身份并执行资源所有权检查
    → 数据库登记该身份的 Thread/Run
    → RunManager 把身份传入后台任务 context
    → 主/子 Agent、workspace、MCP 使用同一归属
```

后续 Teacher 实现需要形成闭环：用户持久化、本地登录/退出、会话校验、Thread/Run/SSE 的 owner 检查和前端登录流程。具体密码与 Cookie 实现先核对当前生产源码，不能把可随意填写的请求头或 local-user 当成认证。

重点理解：验证 JWT 签名后仍要核对账户有效性；列出资源时直接带 owner 过滤；取得某个 run_id 后仍要检查归属；SSE 重连也要重新认证；后台 Task 使用已核验身份，不依赖即将结束的 HTTP Request 对象。

## 边界与迁移

现有 local-user 数据需要明确迁移策略，不能默认把所有历史数据分给任意第一个登录用户。Cookie 登录的状态修改接口要同时考虑来源/CSRF 约束。生产 OAuth、PAT、内部服务认证和完整 RBAC 后续单独接入，不在第一课冒充已经实现。

本课可信身份实现已接入 Teacher 并同步到作业，详见 [执行讲义](stage-12-trusted-identity.md)。长期记忆现见第二课，已按用户要求同步到作业。
