# TDT 问数平台

Python / FastAPI + **AgentScope 2.0.12** 的只读 MySQL 问数与 HTML 报表工程。业务库使用只读账号。平台库使用独立读写账号，保存任务、事件、数据集、报表版本以及查询脚本和 HTML 的相对路径。脚本正文和 HTML 快照保存在共享报表目录。

当前实现和测试边界见 [验收记录](docs/acceptance.md)。真实业务连接、模型及部署环境未配置前，不能视为上线验收完成。

类别管理、异步生成、历史版本与 HTML 预览的请求格式见 [报表前端对接文档](docs/report-api.md)。

## 目录

```text
server/
  api/app.py           FastAPI、统一响应、SSE、报表及任务端点
  agent/runtime.py     AgentScope 2.x、Skill 注入、工具与硬预算
  contracts/           严格请求模型和声明式图表协议
  query/               MySQL 方言 AST、跨库授权、受限只读执行
  reports/             HTML 渲染、文件快照、版本校验和发布
  security/            可信代理用户 ID、同源检查、限流
  tasks/               MySQL 持久化队列、Worker、取消及租约
  config.py            环境变量和管理员权限配置
  database.py          独立 MySQL 连接池
  manage.py            初始化及升级平台库
web/                   无前端构建依赖的中文界面
report-templates/      离线 ECharts Canvas 图表、指标卡和表格模板
skills/database-report/ AgentScope 查询工作流和三个参考文档
migrations/            平台 MySQL 初始化 DDL
tests/                 策略、SDK、HTTP、报表与真实 MySQL 集成测试
docs/                  部署、结构和验收说明
plan/                  原始实施计划（保留不覆盖）
```

## 本地运行

要求 **uv 0.12.3、Python 3.11.15、MySQL 8.0/8.4**。正常运行严格按 uv.lock，不隐式升级依赖。

```powershell
uv sync --locked
Copy-Item .env.example .env
Copy-Item config.example.json config.local.json
```

把连接、密码、模型 API Key 和报表目录填入 `.env`，全局数据范围填入 `config.local.json`，两个文件均不提交。连接串密码必须 URL 编码。模型支持 OpenAI Chat Completions 兼容接口。配置含义与权限要求见 [部署文档](docs/deployment.md)。

只在平台专用库执行初始化，然后分别启动 API 和 Worker：

```powershell
uv run --locked python -m server.manage init-db
uv run --locked uvicorn server.api.app:app --host 127.0.0.1 --port 8000
# 另一个终端
uv run --locked python -m server.tasks.worker
```

访问 `http://127.0.0.1:8000`。管理员确认允许向模型发送授权结构和五行预览后，将全局策略的 `model_data_allowed` 设为 `true`；下载权限由 `download` 独立控制。API 和 Worker 必须使用同一个 `TDT_REPORT_DIR`，容器部署时挂载同一持久卷。

## 跨库授权

同一业务 MySQL 实例可以跨库 JOIN，所有实体表显式限定库名：

```json
"tables": {
  "business_a": {"orders_readonly": ["id", "customer_id", "amount"]},
  "business_b": {"customers_readonly": ["id", "name"]}
}
```

只读账号还必须在 MySQL 层拥有这些对象的 SELECT 权限。平台配置不会自动 GRANT。行权限通过受限视图和账号权限实施；不能依赖模型补 WHERE。跨不同 MySQL 实例的联邦查询不在首期范围。

## 行为边界

- 生成和分析修订时，Agent 为各数据集生成筛选定义和 Python 查询脚本。后端用默认条件生成首屏，从候选样例中合并抽测各筛选控件，同一轮复用成功结果。Monty 沙箱生成 SQL，只读 MySQL 执行。试跑通过后，脚本写为共享报表目录下的 `.py` 文件，平台库通过 `scriptPath` 引用。普通刷新重跑当前版本的脚本，旧版报表继续执行保存的 SQL。展示修订复用授权快照。
- 创建报表接口必须提交本账号的 `categoryId`。类别可新增、改名或删除。有关联报表的类别可在移动报表后删除，等待处理的生成任务也会暂时占用类别。
- 每次成功生成、修订或刷新都会保存一个快照并将其设为生效版本。历史版本可单独预览、下载及设为生效。基于历史版本继续修订时，版本号仍按该报表已有的最大版本号递增。
- JSON API 使用 `code`、中文 `message`、`data`，列表使用顶层 `rows`。HTML 和 SSE 以对应媒体类型交付；SSE data 帧仍使用统一响应格式。
- 刷新可调整已有查询的筛选绑定值、时间范围和报表日期格式。调用方先读取当前版本的可编辑项，具体请求见 [报表前端对接文档](docs/report-api.md#按已有筛选条件刷新-html无需-agent)。
- 报表默认仅创建者访问；权限配置发生变化后，旧任务与快照失败关闭，需重新生成。ID 不是访问令牌。
- 图表和表格来自真实完整结果；模型只能拿五行预览。十进制金额以字符串保留精度。下载是离线快照，不自带认证和刷新能力。
- 报表提供适合 WebView 嵌入的自适应内容页，无独立标题和返回平台页脚；标题及操作栏由宿主管理。Agent 必须用自然中文生成数据范围概述，可按实际需求说明数据对象、指标、时间、口径、单位和边界等内容，不套固定句式，也不依据有限预览推断全量结论；发布工具不接收 title、脚本或其他自由文本。没有外部 Wren 服务时使用原生授权元数据和管理员 context，不伪造 MCP 工具。

## 检查

```powershell
uv run --locked ruff check server tests
uv run --locked ruff format --check server tests
uv run --locked pytest -q
```

真实 MySQL 集成测试需显式设置 `TDT_TEST_MYSQL_ADMIN_URL` 指向**可建删临时库/账号的专用测试实例**。测试只操作随机生成的 `tdt_test_*` 库和账号，不使用业务环境连接。没有此变量时明确跳过 MySQL 测试。CI 已配置 MySQL 8.4 service，但本地创建工作流不代表远程 CI 已运行。
