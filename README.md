# TDT 问数平台

Python / FastAPI + **AgentScope 2.0.12** 的只读 MySQL 问数与结构化报表工程。后端保存参数化 SQL、筛选定义和版本化页面 JSON，独立前端项目按页面定义渲染自己的模板。业务查询与平台存储使用独立账号。

当前实现和测试边界见 [验收记录](docs/acceptance.md)。真实业务连接、模型及部署环境未配置前，不能视为上线验收完成。

页面 JSON 的完整响应、组件与数据集的绑定、v2 任务事件和筛选请求示例见[报表页面 JSON API 对接文档](docs/report-api.md)。

## 目录

```text
server/
  api/app.py           FastAPI、统一响应、SSE、报表及任务端点
  agent/runtime.py     AgentScope 2.x、Skill 注入、工具与硬预算
  contracts/           严格请求模型和声明式图表协议
  query/               MySQL 方言 AST、跨库授权、受限只读执行
  reports/             查询解析、组件校验、版本化 JSON 快照和发布
  security/            可信代理用户 ID、同源检查、限流
  tasks/               MySQL 持久化队列、Worker、取消及租约
  config.py            环境变量和管理员权限配置
  database.py          独立 MySQL 连接池
  manage.py            初始化及升级平台库
web/                   中文界面、本地 amis SDK 和报表组件渲染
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

## 生成与修订业务描述

配置业务 MySQL、模型服务及策略的 `model_data_allowed` 后，在项目根目录手动运行独立脚本：

```powershell
uv run --locked python generate_table_metadata.py
```

脚本启动 AgentScope 父 Agent，派发子 Agent 为每张授权表起草中文说明。子 Agent 每次只接收当前表的结构和 MySQL 注释，宽表分批处理。宿主核对字段名后，逐表保存到当前策略 JSON（默认 `config.local.json`）的 `table_metadata`。月表族生成一份说明。重新运行只补缺少的表描述和字段，保留人工修订与手写关联。单表生成失败时，修复后重跑即可接续。业务人员在 JSON 中检查 `description` 和 `columns`，例如将进出港报备表的 `recordtime` 定义为“报备时间”。`context` 可继续保存通用业务口径。

报表父 Agent 可派发选表、展示探索、SQL与筛选验证、最终展示审阅子 Agent。`explore_display` 从时间、分类、区域、主体、状态、数值分布和交叉维度选择互补展示，任务内分页工具可检查已验证数据集；最终审阅只检查覆盖、选图、字段绑定、筛选、可读性和布局，不分析业务原因。各子 Agent使用独立调用预算，失败不直接结束父任务。管理员可以在来源表的 `relations` 登记已核实的关联键及基数，格式见 `config.example.json`。

仓库的 Compose 将单个配置文件以只读方式挂载。使用该部署方式时，在宿主机运行生成命令并修订文件，再执行 `docker compose up -d --force-recreate api worker` 重新挂载更新后的 JSON。

## 行为边界

- 每个数据集直接试跑参数化 SQL。指标、图表、明细和多个下拉候选源可使用独立 SQL，也可复用同一个来源。SQL 按内容哈希保存为共享目录下的 `.sql` 文件。普通刷新重跑版本绑定的查询；历史 Python 查询仅在旧版本刷新时使用兼容执行器。
- 创建报表接口必须提交本账号的 `categoryId`。类别可新增、改名或删除。有关联报表的类别可在移动报表后删除，等待处理的生成任务也会暂时占用类别。
- 生成和对话修订成功后保存版本。打开报表、修改已有筛选或重新加载时，API 按所选版本的查询定义直接读取业务库。没有筛选项也会执行 SQL。历史版本可单独取数、下载及设为生效。
- JSON API 使用 `code`、中文 `message`、`data`，列表使用顶层 `rows`。HTML 和 SSE 以对应媒体类型交付；SSE data 帧仍使用统一响应格式。
- 外部前端通过 `GET /api/reports/{reportId}/data` 打开报表，修改筛选时向同一路径 POST。两者均直接返回展示 JSON。请求示例见[报表前端对接文档](docs/report-api.md#按已有筛选条件刷新)。
- 报表默认仅创建者访问；权限配置发生变化后，旧任务与快照失败关闭，需重新生成。ID 不是访问令牌。
- 图表和表格来自真实结果；父 Agent先接收五行预览，展示探索和最终审阅子 Agent可按需分页读取当前任务数据集。十进制金额以字符串保留精度。下载是离线快照，不自带认证和刷新能力。
- 报表以结构化 JSON 交付，由前端 amis 渲染。组件标题、列名和概述支持中英混排。省略列名时沿用查询字段，省略概述时根据组件标题和筛选标签生成稳定的展示范围说明。新增图表、调整查询和修改筛选可以在同一次修订中发布。

## 检查

```powershell
uv run --locked ruff check server tests
uv run --locked ruff format --check server tests
uv run --locked pytest -q
```

真实 MySQL 集成测试需显式设置 `TDT_TEST_MYSQL_ADMIN_URL` 指向**可建删临时库/账号的专用测试实例**。测试只操作随机生成的 `tdt_test_*` 库和账号，不使用业务环境连接。没有此变量时明确跳过 MySQL 测试。CI 已配置 MySQL 8.4 service，但本地创建工作流不代表远程 CI 已运行。
