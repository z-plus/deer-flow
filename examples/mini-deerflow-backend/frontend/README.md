# Vue 调试台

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

点击“断开 SSE”只停止本地订阅；点击“重新订阅”会携带 Last-Event-ID。修改 Thread ID 可开始新会话。事件日志最多显示 500 条。

Gateway 地址默认是 http://127.0.0.1:8001，需要修改时在本目录的 `.env.local` 中设置 `GATEWAY_URL=http://127.0.0.1:其他端口`，然后重启 Vite。不要在前端配置模型密钥。

```powershell
npm run build
```

生产构建输出到 dist；部署时需要由反向代理将 /api 转发给 Gateway，Vite 的开发代理不包含在构建文件中。
