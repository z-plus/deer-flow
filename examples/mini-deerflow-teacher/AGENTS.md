# Teacher 教学实现

后续教学以 mini-deerflow-backend 当前阶段接口为基线：模型工厂 model=，
SSE POST 路由、RunManager messages+values 流、streaming/memory.py 与
middleware/llm_error_handling.py。旧图工厂和流模块名仅用于兼容导入，不新增分叉实现。
同步代码不得复制 .env、虚拟环境、缓存或硬编码服务商密钥。

遵循根目录 Mini DeerFlow 教学原则，参考代码与讲义必须有详细中文说明。

阶段 6 摘要入口为 `middleware/summarization.py`，由 lead_agent/graph.py 注入
摘要模型后经 guards.py 接入 create_agent。summary_text 是 ThreadState 的
覆盖字段；before_model 成功生成摘要后才返回消息删除与摘要更新。
wrap_model_call 请求级注入已有摘要，禁止重复写入消息历史或提升为系统指令。
摘要内部模型使用 TAG_NOSTREAM；GraphBubbleUp 和取消保持透传。

生产对应 summarization_middleware.py 与 durable_context_middleware.py。
教学边界及验收以 docs/stage-06-summarization.md 为准；不能将生产专有的
记忆钩子、分块、任务归档等未实现能力加入作业强制验收。
