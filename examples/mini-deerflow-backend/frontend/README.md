# Vue 调试台

主 Agent 工具审批：发送前选择“请求批准”或“帮我批准”。前者在非只读工具
执行前展示名称和参数，用户批准或拒绝后继续；后者跳过人工确认。子 Agent
暂不审批。刷新会查询活跃审批，服务重启后的旧请求失效，不自动续跑。
完整设计见 [工具审批讲义](../docs/review/main-tool-approval.md)。

已接入可信账号：启动后先恢复 Cookie 会话，未登录显示登录/注册；支持改密、
退出，401 清理私有消息和订阅。JWT 只由 HttpOnly Cookie 管理，不落 localStorage。
所有写请求自动携带 CSRF。旧浏览器记录不自动迁移，需在账号设置中确认归属。
Vite 代理保留 Host，以便后端同源校验；后端也必须升级并 uv sync 后重启。
密码最少6位；登录页通过 /api/auth/options 获取开关。allow_default_login 开启后
显示“使用默认账号 local-user 登录”，无需邮箱密码，直接复用其旧数据归属。

子任务卡片接收 `custom` 中的 task 生命周期事件，展示角色、模型、状态、步骤、
工具结果、最终结果和累计用量。刷新时从数据库事件重建；重复步骤只显示一次，
旧 running 不覆盖终态。子任务用量快照直接替换，不再次加进会话总 Token。
父执行结束但缺少子任务终态时显示“执行中断”，不会伪造成功。
实现入口：`src/App.vue` → `src/subtasks.js` → `src/SubagentCard.vue`。

当前对话列表、标题和消息从数据库 API 加载，新数据不再写入 localStorage。
刷新恢复优先采用已保存的终态事件，避免旧 running 快照误报为执行中断。
旧版本浏览器记录由用户确认归属后手动迁移，服务端确认成功才删除旧键；失败保留并提示。
Gateway 需配置 database.backend 为 sqlite/postgres。详情见
[`../docs/teaching/stage-08-conversations.md`](../docs/teaching/stage-08-conversations.md)。

对话顶部累计当前会话内各 Run 已报告的输入、输出及总 Token，用量在回答完成后
更新。旧记录或失败/取消的 Run 缺少用量时提示统计不完整；不会把缺失报告当作
真实零消费。切换会话独立统计，刷新后从保存的消息重新汇总。

模型错误处理和 Token 预算：回答下方展示模型降级原因、预算/循环保护结束原因，
以及本次 Run 已报告的输入、输出和总 Token。保护终止或模型降级时显示最终
State 的回答；过程中的工具片段仍保留供调试，未执行的调用标为 blocked。
用量在完成事件到达后显示，由服务端事件落库，刷新时重建，不代表实时计费或完整账单。

在 `examples/mini-deerflow-backend` 启动 Gateway：

```powershell
..\..\backend\.venv\Scripts\python.exe -m uvicorn app.gateway.app:app --host 127.0.0.1 --port 8001
```

另开终端，进入本目录：

```powershell
npm install
npm run dev
```

访问 http://127.0.0.1:5173。页面先 POST 创建 Run，再通过 fetch POST 订阅 SSE，兼容当前后端接口。可以查看文本、模型提供的 reasoning 字段、工具调用原始事件和 Run 快照。

点击“断开”只停止本地订阅；点击“重新连接”会携带 Last-Event-ID。调试面板保留本次接收到的全部 SSE 帧，包含心跳、重放帧和原始文本，最新在前，完成状态默认展开。旧版本已裁剪的事件无法恢复。日志随会话保存，超过浏览器存储容量时会提示保存失败。

Gateway 地址默认是 http://127.0.0.1:8001，需要修改时在本目录的 `.env.local` 中设置 `GATEWAY_URL=http://127.0.0.1:其他端口`，然后重启 Vite。不要在前端配置模型密钥。

```powershell
npm run build
```

生产构建输出到 dist；部署时需要由反向代理将 /api 转发给 Gateway，Vite 的开发代理不包含在构建文件中。
