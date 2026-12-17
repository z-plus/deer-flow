# 阶段 7 第一课：Thread 工作目录生命周期

## 目标与生产对照

本课对照 `backend/packages/harness/deerflow/agents/middlewares/thread_data_middleware.py`
和 `backend/packages/harness/deerflow/config/paths.py`，完成 Gateway 启动配置、
Agent before_agent 初始化目录、State 保存路径和后续 Run 复用的闭环。
生产支持惰性创建与立即创建；Teacher 本课使用立即创建。
这是 Harness 基础生命周期，不新增业务扩展。

生产目录按用户和 thread 组织，包含 workspace、uploads、outputs。
Teacher 同样分三类，身份使用 SHA-256 生成稳定目录名，避免把用户输入直接
拼成路径；这属于本地存储布局，不改变“同用户同 thread 复用”的生命周期。

```text
配置根目录/
  users/<user-hash>/threads/<thread-hash>/user-data/
    workspace/  工作文件
    uploads/    上传材料（本课尚未实现上传接口）
    outputs/    输出成果（本课尚未实现交付接口）
```

## 关键例子

用户 A 在 thread X 发两个问题，产生 Run 1、Run 2：两次路径相同。
用户 A 在 thread Y 开始另一对话：路径不同。
用户 B 即使使用 thread X：也不会复用用户 A 的目录。
run_id 不进入路径，否则每次追问都找不到上一次生成的文件。

## 阅读顺序与调用链

`app/gateway/app.py` 的 lifespan 读取 config.yaml 的 sandbox.base_dir，注入 Agent 工厂；
未配置时使用 `Path.home() / ".mini-deerflow"`，在当前 Windows 用户下通常是
`C:\Users\Lenovo\.mini-deerflow`。实际目录在执行 Run 时创建；修改默认路径
不会自动搬迁旧目录。服务账号不同，Path.home() 对应的主目录也会不同。
agent.py → _build_middleware → guards.py → ThreadDataMiddleware。
before_agent 根据本次 context 的 user_id/thread_id 初始化三类目录，返回
thread_data State 更新，由 checkpoint 保存；后续 Run 会重算路径，不直接
信任 checkpoint 中的旧身份路径。异步文件系统操作使用 asyncio.to_thread。
Run 完成、失败或取消时都不删除目录；目录清理策略属于后续运维范围。

## 范围边界

本课只完成目录生命周期，未暴露模型文件工具，没有实现 read_file、write_file、
ls、虚拟路径映射、文件下载、上传接口或 Shell 执行。
下一课将对照生产 `sandbox/tools.py` 接入路径校验、文件工具及错误消息。
目录隔离不是容器隔离，也不能防住拥有宿主机权限的恶意程序。
当前教学 user_id 由请求提供，不能宣称完成多租户认证安全。

## 作业

在 backend 实现同等目录中间件与 Gateway 配置注入，详细注释参数和身份映射：

- 同用户同 thread 的不同 Run 复用路径。
- 不同用户、不同 thread 路径隔离。
- workspace/uploads/outputs 均存在，State 包含三个路径。
- ../ 等身份输入不能跳出配置根目录。
- 同步和异步入口都能运行，运行结束不删除目录。
- 不修改 create_agent 的 Agent 循环，不手写 StateGraph。

验收区分目录/图运行验证和真实模型调用，不强制编写测试类。
