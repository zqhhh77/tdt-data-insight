# 架构与信任边界

## 调用路径

```mermaid
flowchart TD
    Web[浏览器] --> Proxy[宿主反向代理: 已认证用户 ID]
    Proxy --> API[FastAPI: 可信来源 / 同源检查 / 严格请求模型]
    API --> Platform[(平台 MySQL: 任务 / 有序事件 / 数据集与脚本相对路径 / 报表版本)]
    Worker[独立 Python Worker] --> Platform
    Worker --> Agent[AgentScope 2.0.12 父 Agent]
    Agent --> Children[选表 / 展示探索 / SQL验证 / 最终展示审阅子 Agent]
    Children --> Metadata[授权元数据与口径]
    Children --> Trial[多维试查、筛选样例与数据集分页检查]
    Trial --> Sandbox[Monty 独立进程生成 SQL 和绑定参数]
    Sandbox --> Query[AST / 库表列授权 / 只读事务 / 执行限制]
    Agent --> Publish[审阅后的数据集、组件和版本定义]
    Trial --> Files[(共享查询脚本目录)]
    Query --> Business[(业务 MySQL: 多个获准数据库)]
    Publish --> Platform
    API --> Refresh[按所选版本实时取数]
    Refresh -->|历史 Python 查询| Sandbox
    Refresh -->|参数化 SQL| Query
    Platform --> API
```

`server/api` 提交生成和修订任务。打开报表、切换筛选和搜索候选项时，API 直接调用只读查询服务。任务状态和事件保存在平台 MySQL，多进程共享调度器行锁，限制全局活跃任务数和单用户队列。每个会话串行，waiting_input 释放任务槽位。

Worker 使用有限常驻线程执行独立任务，每个任务独立 Agent/Toolkit/异步上下文，避免平台数据库阻塞调用卡住其他任务和调度循环。业务数据库阻塞 I/O 再由任务内受限线程执行；取消时保留槽位直到驱动退出，MySQL MAX_EXECUTION_TIME 和读超时兜底。平台控制事务短小，调度锁内绝不执行模型或业务查询。生产通过容器内存限制约束进程资源。

## 发布一致性

查询工具保存数据集并返回引用、列信息和五行预览。展示探索和最终审阅子 Agent可通过受控分页工具读取当前任务已验证的结果，不执行额外数据库查询。最终展示审阅通过后，服务在同一事务中检查任务、权限、取消、租约和基础版本，保存会话、数据集及布局，更新编辑版本并完成任务。审阅模型异常时继续使用宿主的字段、权限和组件校验。发布指针由用户单独确认。

API 按指定版本读取各数据集的查询定义和默认条件，将请求中的筛选值应用于本次查询，通过进程共享的二十线程池并行执行保存的 SQL 或历史查询脚本，用全部成功结果构造页面 JSON。没有筛选参数的数据集也会执行。任一只读查询失败时取消尚未开始的同请求查询、等待运行中查询有界退出，并向调用方返回错误，不返回部分页面。

## 安全出口

AgentScope 原始事件、最终回复、工具参数和历史不提供 API。SSE 只发送固定中文阶段、状态、时间及公开报表引用；需要澄清时，Agent 按当前业务需求提出具体问题，宿主以纯文本传递并保存对话。发布工具只接收受限纯文本概述和声明式组件，不接受页面标题、Markdown、HTML 或自由分析结论；概述长度受限并经模板转义。修订上下文和新报表定义不保存标题，报表仅提供可嵌入 WebView 的内容，页面标题及操作栏由宿主管理。模板不接收 SQL/参数。

平台库中的数据集、已保存报表版本及其对话按数据权限指纹共享。任务及未生成版本的修订消息按提交人与权限指纹隔离。服务按内容哈希读取共享目录中的查询脚本。HTTP 响应带 `Cache-Control: no-store`，下载额外检查授权。

## 权限模型

平台不保存账号和密码。现有宿主系统完成认证，受信反向代理删除客户端自带的 `user_id` 并注入已认证用户 ID；后端只接受配置的代理源 IP。配置文件只保存一套所有用户共用的库表或表族权限、业务 context、模型数据授权及下载许可，不预定义用户 ID。任意格式合法的宿主用户 ID 都可使用这套查询范围；运行时仅用用户 ID 隔离各自的任务和报表，并用全局权限指纹阻止权限变化后的旧任务继续执行。首期无共享报表，行权限需使用管理员审核的受限视图。平台数据库连接不注册为 Agent 工具，不允许模型查询业务来源之外的连接。

## 预算

父 Agent的正常推理、上下文压缩和压缩回退使用任务配置的调用次数，任务补充后延续计数。首次生成由独立规划子 Agent使用 AgentScope 原生 `TaskCreate`、`TaskUpdate`、`TaskList` 和 `TaskGet` 创建任务；状态、负责人、依赖和领域能力保存在 `AgentState.tasks_context`，并随会话检查点恢复。Runtime根据原生 Task 的 `metadata.capability` 和状态开放工具，不维护第二套计划模型，也不按关键词选择流程。已有报表修订直接创建原生 direct Task，不调用规划模型。选表、SQL验证和最终展示审阅子 Agent各自最多三次模型、六次工具调用；展示探索子 Agent最多六次模型、十二次工具调用。子预算记录在 `budget_usage.children`，不减少父预算。展示探索返回已验证的数据集和组件后，Runtime直接执行最终审阅和发布，父 Agent不再重复查询或重抄组件。父工具预算最后一次调用固定保留给发布、单查询并发布或关键口径追问。AgentScope 在首次生成时按估算上下文长度触发压缩。模型服务返回的输入、输出 Token 记录在 Worker 日志中，父子调用都会产生实际服务费用。

## AgentScope复用边界

Agent创建、ReAct循环、工具注册和参数校验、结构化输出、上下文压缩、运行时状态注入、计划Task及其状态和依赖均直接使用AgentScope。父子Agent统一通过 `InjectionConfig` 注入业务时区；父Agent直接读取框架注入的Task状态，不再额外调用 `TaskList`、`TaskGet`消耗模型轮次，也不在用户消息中重复携带Task数组。

平台继续负责AgentScope通用组件无法替代的报表事务：双MySQL权限和租约、不可变报表版本、SSE事件、父子独立调用次数预算、查询取消、SQL并发、数据集引用及发布原子性。AgentScope的 `ReplyBudgetControlMiddleware`只控制单次回复Token，不能替代跨回复和父子作用域的模型/工具次数预算；`TeamPipeline`由Leader再次选择成员并只把成员回复交回Leader，不能替代由计划Task确定路由、由Runtime直接消费结构化结果并发布的流程；`GoalPipeline`围绕文本执行报告循环调用执行者和审阅者，不适合已经由Pydantic结构化结果、字段校验和发布事务约束的报表候选；AgentScope App的SOP是依赖独立Session、Storage和MessageBus的固定里程碑执行器，会把开放式数据展示探索重新固化为预设步骤；`ToolOffloadMiddleware`允许超时工具继续执行并让Agent前进，不适合必须等待数据库查询或发布事务结束的工具；`AskUser`要求多选项外部回传，不能替代支持任意中文回答的业务口径澄清；AgentScope App的SessionService和状态事件中间件同样不能直接接管当前宿主API、平台MySQL和报表版本契约。上述能力保持为平台适配，不另造Agent状态、计划或结构化输出框架。

任务失败不自动重试，避免重跑和重复发布。Worker 丢失租约后由 API/Worker 的监督循环标记失败，用户可重新提交。事件持久化后按游标回放，页签关闭不取消任务。当前使用数据库事件轮询（0.7 秒）实现 SSE 分发，无额外消息中间件。
