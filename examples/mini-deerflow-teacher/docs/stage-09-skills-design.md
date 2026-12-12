# 第九阶段第一课：Skills 的模块设计与加载链路

本文保留第一课的实现边界；Teacher 当前已继续接入 [第二课工具策略](stage-09-skill-policy.md)，其中 allowed-tools 已支持，凭据授权仍未实现。

第八阶段已经提交。Teacher 已接入第一课：可信 public 技能发现、元数据解析、启用白名单、模型目录提示及 read_file 按需读取正文和资源。后续工具白名单、凭据、slash 激活和技能管理平台尚未实现。

## Teacher 模块设计与调用流程

本课把 SkillCatalog 作为只读的服务对象：负责发现、解析、启用校验和资源路径边界；Skill 保存元数据；SkillsMiddleware 只把目录对象注入本次 Run 的 context。Agent 工厂把已启用技能的名称、说明和虚拟路径加入系统提示，正文不提前塞进模型上下文。

1. `harness/mini_deerflow/config.py` 读取 skills.root 和 enabled。相对路径以 config.yaml 所在目录为基准，默认使用 Teacher 自带示例。
2. `app/gateway/app.py` 在 lifespan 创建 SkillCatalog，存入 app.state，并注入 Agent 与配置重载包装器。目录和启用配置属于启动快照，修改后重启；中间件参数热更新重建图时复用同一个目录。
3. `harness/mini_deerflow/skills/catalog.py` 扫描第一层技能目录，解析 SKILL.md 的 YAML frontmatter，校验 name、description、名称唯一及启用名单。不支持的授权声明直接拒绝启动，不会解析了却不执行限制。
4. `agents/lead_agent/agent.py` 构造 create_agent，注入元数据清单；SkillsMiddleware 在 before_agent / abefore_agent 设置 runtime.context，不写入 checkpoint。
5. 模型选择技能，调用现有 read_file，参数例如 `/mnt/skills/public/study-notes/SKILL.md`。`tools/filesystem.py` 将技能读取交给目录服务，检查启用和路径归属；再按需读取 references/template.md。同步/异步工具共享读取逻辑，异步工具已有 to_thread 与取消排空处理。
6. 读取结果成为正常 ToolMessage，后续模型据此完成任务；如需保存产物，仍调用 Sandbox 的 write_file。技能写入路径没有开放。

重点先看 `SkillCatalog.__init__ → prompt → read → _read`，再看工具 read_file 的分流和 Agent 工厂的注入，最后看 Gateway 与 ReloadingAgentRuntime 如何保持同一启动快照。

### 边界与生产差异

- 本课只支持操作员维护的一级 public 技能目录；生产支持更多分类、嵌套目录与别名管理。本课禁止技能目录链接，具体资源 resolve 后必须仍在所属技能目录内。
- 生产通过 Sandbox 投影技能路径并在工具中间件处理更完整的授权和激活。本课在 read_file 边界委托本机只读目录服务；没有宣称已经实现 RemoteSandbox 技能投影。host bash 开启时仍是宿主权限，技能校验不能替代操作系统隔离。
- enabled 控制读取资格，不是完整的工具权限策略；allowed-tools、required-secrets、secrets-autonomous 出现时本课报错。未启用技能不能通过猜路径读取。
- 启动扫描缓存元数据，正文按需从可信目录读取；正文不是不可变内容快照。操作员应在服务停止时更新技能包并重启，不能让不可信用户修改目录。读正文会进入正常工具消息与 checkpoint，这与“不把目录服务对象写入 State”不同。
- Skill 是工作流说明，不会因读取就自动执行 scripts；现有工具权限与默认关闭 host bash 的限制继续生效。

### 手动体验

在 Teacher 的 config.yaml 增加与模板一致的 skills 段，重启服务，发送“用 study-notes 整理这节课的学习笔记，参考模板，保存到 outputs”。观察调试事件中的 read_file：先 SKILL.md，再 references/template.md；需要保存时再出现 write_file。模型是否选择调用由实际模型决定。

离线测试 `tests/test_skills.py` 使用可调用工具的假模型，验证真实 create_agent 的同步/异步读取链和启用/路径拒绝；它不能证明在线模型会主动选择技能。

## 一、为什么 Agent 有工具后还需要 Skill

工具解决“能做什么”，例如读取文件、编辑文本和执行命令。
Skill 解决“遇到一类任务时怎样组织这些能力”，例如先确认报告要求，再收集材料、按模板生成、检查结果。

用户说“整理一次项目周报”时，不应该每次都重新猜工作顺序。可以把可复用的方法、约束和资源引用放进技能包，由模型在适用任务中读取。

| 概念 | 作用 | 是否直接执行操作 |
| --- | --- | --- |
| Tool | 提供明确参数与执行代码 | 是，由程序执行 |
| Skill | 描述流程、判断标准和参考资源 | 文档本身不执行 |
| Sandbox | 承载工具的文件与命令操作 | 通过具体实现执行 |
| Skill 授权策略 | 判断当前技能是否可用、允许哪些能力 | 在运行时检查与约束 |

Skill 可能包含脚本，但读取 SKILL.md 不等于执行脚本。脚本仍需通过真实工具、权限和执行环境运行。

## 二、一个技能包怎样组织

```text
weekly-report/
  SKILL.md
  references/
    report-template.md
  scripts/
    collect.py
```

入口示例，仅用于理解格式，不表示当前已安装或执行：

```markdown
---
name: weekly-report
description: 根据项目进展、问题与计划整理周报。
---

# 周报流程

1. 确认本周范围与收件对象。
2. 收集已完成事项、阻塞问题和下周计划。
3. 需要时读取 references/report-template.md。
4. 生成结果，并检查是否有未经证实的结论。
```

YAML frontmatter 提供可检索元数据，正文提供执行方法。name 用来识别技能，description 帮助判断是否适用。
文件存在、已安装、已启用、已加载到上下文、当前被授权，是不同状态，不能用一个 exists() 混为一谈。

## 三、为什么采用渐进加载

如果把所有技能正文永久塞进 system prompt，会让每轮请求携带大量不相关内容，也增加冲突与维护成本。
生产方案先提供名称、描述和可访问位置等目录信息；需要使用时才加载正文，再按需加载关联资源。

```text
技能目录：知道有哪些能力、何时适用
    ↓ 选择相关技能
SKILL.md：知道具体流程
    ↓ 确实需要某份材料
references / scripts 等资源
```

按需读取减少无关上下文，但并非权限措施。禁用或未授权内容必须在运行边界检查，不能只依赖模型自觉不读。

## 四、模块应该怎样分工

| 模块 | 职责 | 不承担什么 |
| --- | --- | --- |
| Skill 数据类型 | 规范名称、描述、来源、路径和声明元数据 | 不执行命令 |
| Parser | 解析 frontmatter、校验格式、生成元数据对象 | 不决定用户权限 |
| SkillStorage / 目录层 | 查找技能包、按来源和用户组织、提供稳定目录 | 不把发现等同授权 |
| Prompt 组装 | 向模型提供可用目录与加载指导 | 不替代实际执行检查 |
| 上下文与激活层 | 追踪本次使用的技能及显式激活 | 不凭模型伪造的名字授予能力 |
| 工具策略与授权层 | 判断访问是否允许、限制工具能力 | 不由提示词文字代替 |
| Sandbox 路径映射 | 把模型可见位置映射到实际技能资源 | 不向模型泄漏任意宿主机读取权限 |

本阶段会分课实现，不一次复制生产的技能编辑、市场、审查、凭据管理与发布系统。已纳入课次的能力再提供对应 Teacher 闭环与验收要求。

## 五、当前 DeerFlow 的真实源码入口

路径相对仓库根目录：

1. `backend/packages/harness/deerflow/skills/types.py`：Skill、SkillCategory、路径与声明字段。
2. `backend/packages/harness/deerflow/skills/parser.py`：SKILL.md 解析与 allowed-tools 等元数据处理。
3. `backend/packages/harness/deerflow/skills/storage/skill_storage.py`：技能存储抽象和目录流程。
4. `backend/packages/harness/deerflow/skills/storage/local_skill_storage.py`：本地来源实现。
5. `backend/packages/harness/deerflow/agents/lead_agent/prompt.py`：get_enabled_skills_for_config、get_skills_prompt_section，目录与渐进加载说明。
6. `backend/packages/harness/deerflow/agents/middlewares/skill_context.py`：技能上下文相关契约。
7. `backend/packages/harness/deerflow/skills/tool_policy.py`：技能工具声明合并与能力边界。
8. `backend/packages/harness/deerflow/agents/middlewares/tool_error_handling_middleware.py`：技能资源读取的授权及上下文记录相关接入点。

实际实现较早期教程复杂，不能凭空假设存在统一的 skills/loader.py 入口。要顺着当前类型、解析、存储和 Agent 接入点阅读。

## 六、整体调用链怎么理解

```text
操作员配置与用户启用状态
    ↓
从受管理来源发现技能包
    ↓
解析 SKILL.md 元数据，形成可用目录
    ↓
Agent 提示中展示目录
    ↓
显式激活或模型选择加载技能
    ↓
运行时验证访问、读取正文并记录技能上下文
    ↓
按技能流程调用工具，工具策略和 Sandbox 继续检查
```

生产显式 slash 激活可以由运行时注入正文，不必重复 read_file；自主选择技能则遵循渐进加载入口。不能把二者误说成完全相同的读取动作。

## 七、与上一阶段怎样衔接

统一 YAML 可以提供技能相关操作员配置；后续若加入用户启用状态，可持久化管理数据，但技能正文仍是技能包资源，不必全塞入 checkpoint。
Sandbox 需要允许访问受管理的技能位置，不能直接把任意宿主机路径开放给 read_file。
启用一个技能不会自动开启 host bash；工具授权也不能被 SKILL.md 中一句“请执行此命令”绕过。

## 八、第一课先掌握什么

Teacher 已提供本课参考实现。先看本文前面的 Teacher 调用流程，再对照生产 types.py → parser.py → SkillStorage → prompt.py，把“目录元数据与完整正文”的区别讲清楚。作业尚未自动同步。

重点理解：

- 为什么 Skill 不是 Tool，文档本身没有执行权。
- 为什么先展示目录，再按需加载正文与资源。
- 为什么发现、启用、上下文激活和授权需要分开。
- 为什么解析器只负责解析，不负责推断权限。
- 为什么技能资源读取要沿用真实工具与 Sandbox 边界。

技能包解析、目录提示和 Agent 按需读取已接通；完整激活上下文、工具策略、凭据绑定和远程技能投影留待后续。
