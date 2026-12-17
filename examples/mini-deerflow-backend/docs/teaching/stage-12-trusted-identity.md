# 第十二阶段第一课：可信身份与资源所有权

## 一、模块设计

此前 user_id 由前端写入 JSON/query，目录哈希、SQL 条件和 MCP 会话只能按这个字符串分区，不能证明调用者身份。本课把“服务器确认你是谁”和“你能访问哪条资源”分开。

```text
公开登录/注册入口
  → 密码校验与用户仓库
  → 服务器签发 JWT Cookie
  → 每次受保护请求验签并重新查用户状态/版本
  → request.state.user 保存认证结果
  → router 用可信 UUID 检查 Thread/Run owner
  → RunManager 登记并传入 user_id/thread_id context
  → Agent、Sandbox、Subagent、MCP 沿用同一身份
```

认证失败返回 401；认证通过但资源不属于该用户，读取/取消/重连返回 404。创建 Run 时存储仍会核对线程归属，拒绝为别人的线程创建新执行。服务内部调用保持原来的 Store 接口，不把 HTTP Request、JWT 或密码传给模型。

生产对应：[AuthMiddleware](../../../../backend/app/gateway/auth_middleware.py)、[JWT](../../../../backend/app/gateway/auth/jwt.py)、[密码](../../../../backend/app/gateway/auth/password.py)、[Cookie 策略](../../../../backend/app/gateway/auth/session_cookie.py)、[CSRF](../../../../backend/app/gateway/csrf_middleware.py)、[授权](../../../../backend/app/gateway/authz.py)、[运行身份](../../../../backend/packages/harness/deerflow/runtime/user_context.py)。本课保留其本地登录、JWT Cookie、账户状态/版本核对和 owner 边界，尚未复制完整权限系统。

## 二、先从哪里看

1. [auth_config.py](../../harness/mini_deerflow/auth_config.py)：注册、会话有效期、进程内认证限流。
2. [users.py](../../harness/mini_deerflow/persistence/users.py)：User DTO、mini_users 表、SQL/内存仓库。
3. [service.py](../../app/auth/service.py)：密钥、bcrypt v2、JWT 签发和认证。
4. [middleware.py](../../app/auth/middleware.py)：同源/CSRF、身份验证、current_user/owned_run。
5. [auth.py](../../app/routers/auth.py)：注册、登录、me、退出和改密。
6. [threads.py](../../app/routers/threads.py)、[runs.py](../../app/routers/runs.py)：可信身份代替客户端 user_id，所有权过滤。
7. [app.py](../../app/gateway/app.py)：存储初始化后调用 _init_auth；认证服务借用现有仓库。

## 三、具体例子

Alice 注册得到 UUID A，创建 thread T，再向 T 发消息。服务端登记 Run R 的 user_id=A，并把 A 放入后台 context。Bob 的 UUID 是 B，即使知道 T/R，或在 query/JSON 写 user_id=A，也不能读取、重连或取消 R。JSON 额外身份字段返回 422，query 的 user_id 不参与身份解析。

用户 UUID 由服务端生成，邮箱只用于本地登录。公开用户响应仅含 id/email，不返回密码哈希或 JWT。请求校验错误也剔除 input 字段，不能把不符合长度要求的密码原样回显。

## 四、密码、令牌和 Cookie

新密码至少 6 字符。密码采用与 DeerFlow 当前 v2 相同的流程：UTF-8 → SHA256 → base64 → bcrypt，保存带 $dfv2$ 前缀的哈希。预哈希避免 bcrypt 的 72 字节限制忽略长密码后半段。本课新表无历史旧哈希，因此尚未实现生产 v1 兼容/自动升级。

bcrypt 是阻塞 CPU 工作，通过 asyncio.to_thread 执行。不存在邮箱也校验一份同等级虚拟哈希；错误邮箱与错误密码统一返回 401。注册、登录和改密按直接对端地址共享进程内计数窗口；不依赖可伪造的转发请求头，也不冒充跨进程分布式限流。

JWT 固定 HS256，包含 sub/exp/iat/ver；只允许固定算法，并要求字段存在。JWT 是签名而非加密，不能放密码。验签后仍从仓库核对用户存在、未禁用、token_version 相同。修改密码与版本递增同一条数据库 UPDATE，随后签发新 Cookie，旧版本 JWT 即使未过期也返回 401。

access_token 是 HttpOnly、SameSite=Lax Cookie，前端不读取/落 localStorage。HTTPS 设置 Secure；HTTP loopback 可保留有效期，普通非 loopback HTTP 只发会话 Cookie。当前请求 scheme 由已部署入口确认，本模块不自行信任任意 X-Forwarded-*。

退出与 DeerFlow 一致，只删除当前浏览器 Cookie，不宣称复制出去的 JWT 立即撤销；全旧会话失效依赖改密后的版本变化。账号禁用/删除由每次新请求的账户检查生效，已建立的 SSE 和已开始的 Run 不会因此自动中止。

## 五、CSRF 与入口同源

首次登录/注册尚无 CSRF Cookie，允许直接请求，但有 Origin 时必须与当前 Host/scheme/port 同源。其他 POST/PUT/PATCH/DELETE 同时要求 csrf_token Cookie 与 X-CSRF-Token 头一致，使用常量时间比较。添加任意 Authorization 头不能绕过；本课没有 Bearer/PAT 通道。

GET /api/auth/me 用于 Cookie 恢复会话；后续写请求现读 CSRF Cookie，登录/改密后会轮换。SSE 重连是受保护 POST，同样需要 Cookie、CSRF 和 Run owner 校验。

作业 Vite 代理保留浏览器 Host（changeOrigin=false），让后端看到真正入口的 Origin/Host；不能通过重写 Origin 假装同源。没有打开任意 CORS 或信任客户端填写的用户头。

## 六、资源隔离与历史迁移

Thread 列表在 SQL 中按当前 UUID 过滤。查询详情先过滤 Thread owner，读取其关联 Run 时还核对 user_id 和 thread_id。Run 查询、取消、订阅都先调用 owned_run，再继续原来的业务逻辑。

memory 后端也为 thread_id 登记 owner，防止两个用户把同一内存 checkpoint 当成公共上下文。它只在进程内有效，数据库模式仍由持久 ThreadRow 的归属和事务保证。

历史 local-user 数据不自动转给首个新账号，不改已有 owner 或 checkpoint。用户 UUID 未匹配时它们仍在原数据库中，只是新账户无权读取。后续可另做受控的操作员迁移，本课不提供自动接管入口。

浏览器旧记录改为用户明确确认属于当前账号后手动导入。导入先按本线程已有 runId 去重，再删除 runId/storedEvents/cursor/live 等服务器引用；防止伪造旧快照触发服务器读取别人的执行。迁移不是把旧展示消息注入 Agent checkpoint。

## 七、生命周期与持久化

初始化顺序：open_storage 创建 UserStore → _init_auth 载入密钥并准备服务 → 其他运行依赖 → RunManager。用户库复用同一个数据库配置与 SQLAlchemy Engine，不每请求创建新 Engine；每次仓库操作独立 Session。

数据库增加 mini_users：id、唯一 email、password_hash、token_version、disabled。SQLite 与 PostgreSQL 都注册到当前 Base.metadata；本轮仅新增表，已有 Thread/Run/checkpoint 列不变。memory 使用 MemoryUserStore，重启不保存用户；需要真实对话目录和持久账号时使用 sqlite/postgres。

密钥位于 sandbox.base_dir/auth/jwt_secret，默认 Windows 为 C:/Users/Lenovo/.mini-deerflow/auth/jwt_secret。它不在 config.yaml、不输出、不进入 Git；已有密钥复用，文件无效则停止启动，不偷偷换密钥。POSIX 创建请求 0600，Windows 继承目录 ACL。本课单进程启动，不声称完成分布式密钥管理。

auth 参数为启动快照，修改后重启。Cookie/JWT 只在 HTTP 边界消费，后台 Run 只持有服务器确认的 UUID，不依赖请求结束后仍可访问 Request。

## 八、如何运行与验证

在项目目录 uv sync，按 config.example.yaml 合并 auth 节后重启 CLI。默认注册普通账号开启，已有本地配置没有 auth 节时也会使用默认安全认证行为，不恢复匿名身份。

Mini DeerFlow Backend 可直接访问 http://127.0.0.1:8001/ 的最小登录与对话页面；用户作业的 Vue 前端也已接入登录、注册、改密、退出和会话恢复。首次注册后只显示该账号自己的对话。

HTTP 调用示例：POST /api/auth/register 或 /login，JSON 为 email/password；保留响应 Cookie。GET /api/auth/me 验证当前身份；写操作把 csrf_token Cookie 的值放入 X-CSRF-Token。POST /api/threads 只传 {}，创建 Run 只传 message，不能再传 user_id。

验证区分：真实 SQLite/HTTP/Cookie、脚本模型跑 Agent、前端状态检查和构建；不将它们描述为在线模型、PostgreSQL 或真实浏览器端到端验收。

## 九、后续范围

OAuth/OIDC、PAT、管理员操作、完整 RBAC、生产凭据文件初始引导、分布式限流与密钥轮换、多 worker 身份生命周期仍未接入。长期记忆属于下一课，本课不额外修改摘要/记忆语义。

## 十、本轮验证

当前作业全量 80 通过、1 跳过；Teacher 全量 161 通过、1 跳过；Vue 12 项行为检查通过，Vite 构建通过。Ruff、HTML 内联脚本语法和文档链接检查通过。

作业自身 .venv 另外完成真实 SQLite + HTTP Cookie + 脚本模型的完整调用：未登录 401、注册后创建私有 Thread/Run、另一账号读取 Thread 和订阅 SSE 被拒绝，并正常关闭存储。没有使用在线模型，未进行 PostgreSQL 或浏览器端到端验收。


## 默认账号开关（按用户要求增加）

密码最小长度已统一为 6，注册、登录和改密的前后端一致，仍允许更长密码。

```yaml
auth:
  allow_default_login: true
```

模板默认 false；当前本地配置已开启，重启 Gateway 后登录页显示“使用默认账号 local-user 登录”。这是无需密码的固定账号入口：任何能访问该入口的人共享 local-user 的历史资源；不是任意身份选择或管理员权限。

GET /api/auth/options 只返回公开开关；POST /api/auth/default-login 只接受 {}，服务器固定签发 sub=local-user、mode=default 的正常 JWT/CSRF Cookie 对，不创建账号行、不改旧数据归属。其他 API 仍需 Cookie、CSRF 与 owner 校验。

默认账号没有密码，不能改密。关闭开关并重启后，已有默认账号令牌也被拒绝；普通邮箱账号不受影响。该便利模式是用户指定的教学扩展，不宣称是 DeerFlow 生产默认认证方案。
