# 配置与部署

## 前端接入

独立前端通过同源网关调用 `/api/reports/{reportId}/data`，首次打开用 GET，应用筛选用 POST。两者均执行版本保存的查询并将返回的 `data` 交给前端模板。详见[页面 JSON 契约](report-api.md#页面-json-契约)。

## 自然语言修改布局

输入是自由文本，由模型结合当前报表理解语义，没有固定口令、关键词匹配或必填句式。下面的表达仅为举例；用户可以用自己的说法描述顺序、位置、大小或希望呈现的效果，不需要知道内部布局参数。

在「继续修改这份报表」中输入要求，例如「左边图占四分之三，右边图占四分之一，只保留这两张图」。模型提交完整组件数组，由 `blocks` 决定组件和顺序。可用 `width` 指定 1 至 12 栏的宽度，上例分别占 9 栏和 3 栏。820 像素及以下图表与表格各占一行，600 像素及以下指标卡按可用宽度换行并保持原顺序。省略宽度时，指标卡默认占 3 栏，图表和表格占 12 栏。已有宽度名称仍可读取。

仅修改展示时复用原数据快照和概述并保存新版本。删除组件、调整顺序、宽度、位置、图表类型、标题、字段名称、单位或筛选控件时直接修改基础版本，不调用展示探索、选表、验证子 Agent，也不重新执行 SQL。用户明确要求新增字段、指标、统计口径、筛选数据源或数据集时，只试跑受影响的查询。用户委托开放式自由设计时，展示探索子 Agent可从时间、分类、区域、主体、状态、数值分布和交叉维度并行试查候选结果，再由父 Agent组合指标、图表和明细；探索用于改善展示，不推断业务原因。同一行组件等高，指标卡使用单行汇总结果。报表顶部的纯文本概述只说明主要数据、维度、时间范围和筛选能力。省略概述时，宿主根据组件标题和筛选标签生成。普通刷新并行执行该版本保存的各组查询，保留原概述。

## 两套 MySQL

业务库配置 `TDT_MYSQL_URL`，使用仅有获准库表 SELECT 权限的账号；平台库配置 `TDT_PLATFORM_MYSQL_URL`，使用单独读写账号。业务多个 db 必须在同一 MySQL 实例内，连接串默认库不代表授权范围。平台库可以在另一实例。要求 MySQL 8.0/8.4，不默认兼容 MariaDB 的执行超时语法。

平台库应预先创建。全新初始化时由数据库管理员直接执行 `migrations/001.sql` 创建最终表结构，不需要先运行旧版迁移。`versions.definition` 保存版本的上下文、布局、筛选定义和生成时的数据。主查询和下拉候选的 SQL 或历史 Python 脚本保存在 `TDT_REPORT_DIR/scripts/`，通过 `scriptPath` 引用，读取时校验内容哈希。备份和恢复应使用平台库与脚本目录的一致快照。

从旧表结构升级时，先停止旧版 API 和 Worker，使用具有平台库 DDL 权限的账号运行 `uv run --locked python -m server.manage init-db`，然后启动新版 API 和 Worker。迁移保留编辑版本，缺少分类的旧报表归入对应账号的「未分类」。首次增加发布字段时，已有报表默认未发布，用户确认后才进入已发布列表。重复运行会保留已保存的名称、简介和发布版本。

数据库 URL 中密码用 URL 编码。远程数据库按环境配置 TLS（PyMySQL 支持 ssl_ca/ssl_cert/ssl_key URL 参数）；凭据从受控环境变量或仅服务账号可读的 `.env` 注入，禁止写进镜像或 Skill。修改授权采用原子替换 `config.local.json`，各 API/Worker 必须读取相同配置，避免不同实例权限漂移。配置变化不会隐藏已有任务或报表；保存的查询每次执行时仍按当前库表和字段白名单校验。

按月分表不需要在策略中逐月列出。`table_families` 按“库名 → 固定前缀 → 字段规则”配置。主要业务表可写 `"tracking": {"track_list": "*"}`，服务端从 `information_schema.COLUMNS` 自动发现当前只读账号可见的全部字段；需要列级限制时再写显式字段数组，例如 `"track_list": ["id", "recorded_at", "longitude", "latitude"]`。服务端只展开严格符合 `track_listYYYYMM` 的实际表，YYYYMM 的月份只允许 01-12；`track_list202409_backup`、`track_list202413` 和其他库不会被放行。显式字段模式下，新增月份缺少配置字段会拒绝整个表族；`"*"` 模式会按每张月表的实际字段分别授权，跨月查询某字段时仍要求该字段在对应月份表存在。精确 `tables` 规则同样支持 `"*"`，并在同名表上优先。

数据库只读账号仍应只对获准业务库授予 SELECT。`"*"` 表示该账号在匹配表中可见的全部字段也允许模型查询；若表中含密码、身份证号、原始载荷等不应进入模型或报表的字段，应改用显式字段数组，或让账号只访问受限视图。MySQL GRANT 不能用应用层的表名前缀表达同等细粒度权限，因此“只允许该前缀”由服务端表族白名单和 SQL AST 校验实施；若还需要数据库层逐表隔离，应使用受限视图或逐表 GRANT。新 SQL 使用授权的 `库名.表族前缀` 作为逻辑表，运行时按起止时间展开为当前授权的月份，逐表复核字段后执行。历史 Python 版本继续使用原沙箱刷新。API、Worker 和外部前端应一起更新；旧前端若只读取 SSE 的 `html` 字段将无法展示新快照。

API 和 Worker 使用同一份锁文件安装 `pydantic-monty`（含独立执行程序）。脚本沙箱运行时无需 Docker daemon 或额外服务，不挂载宿主目录。数据库由后端连接，沙箱只接收筛选值和表名。API 搜索动态候选项时也需要可启动 Monty 子进程。

## 固定环境

uv 0.12.3，Python 3.11.15，AgentScope 2.0.12。生产：

```powershell
uv sync --locked --no-dev
uv run --locked --no-dev python -m server.manage init-db
uv run --locked --no-dev uvicorn server.api.app:app --host 0.0.0.0 --port 8000
uv run --locked --no-dev python -m server.tasks.worker
```

本地模型需要支持 Chat Completions 工具调用。`TDT_MODEL_CONTEXT_TOKENS` 填部署服务实际启用的上下文长度（示例 32768）。首次生成由 AgentScope 按估算长度管理上下文压缩，后续报表对话保留已存对话原文。模型服务返回 `context_length_exceeded` 时任务进入 `context_limit`。

显式配置 `TDT_MODEL_BASE_URL` 后，无鉴权的兼容服务允许 `TDT_MODEL_API_KEY` 留空。默认供应商需要有效的 Key。Worker 使用流式 Chat Completions 接收模型增量，模型连接仍有 60 秒的网络超时。前端从任务 SSE 接收进度、对话和报表。任务结束后关闭该任务的模型 HTTP 客户端。

程序内置按任务阶段和纠错状态逐轮选择 `reasoning_effort`，无需配置开关，模型接口需支持 `none`、`low`、`medium`、`high`。新建和修订报表均适用：需求判断用 `low`；读取授权结构后，普通单查询用 `none`，多数据集用 `medium`，Agent 也可在读取结构时按业务口径指定档位。主 Agent 一次工具纠错用 `medium`（已选 `high` 则保留），连续纠错用 `high`，工具成功后恢复任务档位。展示子 Agent 探索和纠错用 `high`，结果就绪后用 `none` 收尾；最终审阅用 `medium`。输出截断后的恢复请求使用 `none`，为完整工具参数留出输出空间。字段说明生成脚本使用 `none`。按任务 ID 查看 Worker 日志的 `reasoningEffort`、`lastTool` 和 `lastToolState`。

API 与 Worker 是两个独立常驻进程。多 Worker 的 `TDT_MAX_ACTIVE` 是共享平台库上的全局活跃任务上限。每个 API 进程也会建立业务连接池处理实时取数和候选查询，需按 API 和 Worker 进程总数核算数据库连接。

`TDT_REPORT_DIR` 默认为项目下的 `var/reports`。API 读取查询脚本，Worker 写入脚本，多容器或多主机部署应挂载同一持久卷。查询脚本目录仅供服务进程访问。

## 使用 GHCR 镜像部署

推送 `v*` Git 标签后，GitHub Actions 会将对应版本的 `linux/amd64` 镜像发布到 `ghcr.io/<所有者>/<仓库名>`。在部署目录准备 `.env` 和 `config.local.json`，再将 `TDT_IMAGE` 设置为完整镜像地址。使用私有镜像时，先用有包读取权限的账号登录 `ghcr.io`。

```sh
export TDT_IMAGE=ghcr.io/your-owner/tdt-data-insight:v1.0.0
docker compose -f compose.yaml -f compose.deploy.yaml pull api worker
docker compose -f compose.yaml -f compose.deploy.yaml run --rm --no-deps api uv run --locked --no-dev python -m server.manage init-db
docker compose -f compose.yaml -f compose.deploy.yaml up -d --no-build
```

从旧版升级时，在执行 `init-db` 前先停止旧版 API 和 Worker。两个服务使用同一发布版本并共享报表卷。

平台没有独立登录页、密码、认证 Cookie 或 CSRF Token。宿主系统先认证用户，反向代理用宿主认证结果覆盖 `user_id` 请求头。`proxy_set_header` 的值使用认证模块提供的变量。应用校验 `user_id` 的格式。生产应通过网络配置只允许认证网关访问应用监听端口，并使用 HTTPS、正确传递 Host 和协议。

```nginx
location / {
    # $authenticated_user_id 必须来自宿主认证模块，不能来自客户端请求头。
    proxy_set_header user_id $authenticated_user_id;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_pass http://127.0.0.1:8000/;
}
```

## SSE 代理示例

```nginx
location /api/report-tasks/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header user_id $authenticated_user_id;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 65s;
}
```

其余路由同源反代。SSE 每十秒发送连接心跳。任务阶段更新时间和 Worker 租约各自独立。每账号最多三个活跃 SSE 连接，事件按一百条一批读取。

任务快照 `data.history` 包含最近 20 条已持久化进度记录，每条带 `eventId`、`phaseStartedAt`、中文 `message` 和 `detail`；查询结果返回事件还带 `returnedRows`、`truncated`。这属于单任务对象的历史，不是独立列表接口。前端按事件序号去重和拒绝状态倒退，重连使用已接收游标，刷新页面可恢复最近记录。耗时以服务端时间校准，明确包含排队和补充等待，不显示估算百分比或预计完成时间。

SSE 支持游标续接。`waiting_input` 期间保持连接，提交 `answer` 后继续推送同一任务的事件。连接在任务进入完成、失败或取消后结束。事件字段和前端处理见 [报表前端对接文档](report-api.md)。

## 默认限制

默认全局未完成任务 32 个，同时运行 2 个，每用户 4 个。模型请求默认 12 次、工具 24 次、单次输出 2048 Token，以部署配置为准。模型服务报告的 Token 用量仅供观测。SQL 执行 15 秒、排队 300 秒、等待补充 1800 秒。结果最多 1000 行、2 MB，生成时的页面 JSON 最多 8 MB。EXPLAIN 的 query_cost 超过 100000 时会拒绝查询。

`config.local.json` 保存全局查询范围、下载权限和模型数据授权。任务按提交人的用户 ID 隔离，分类和报表由已认证用户共享。全新平台库由数据库管理员执行 `migrations/001.sql`，脚本不包含 `scope` 配置指纹字段。若需要保留旧平台库数据，由数据库管理员单独制定迁移步骤。初始化需要建表、索引、外键和 `REFERENCES` 权限。

取消首先记录请求，实际驱动退出前不宣称查询已停止；不授予 KILL/PROCESS 权限。进程被强制终止后由租约收敛。平台数据库不可用时无法持久化进度与失败状态，恢复后监督器处理过期任务，不自动无损续跑。

Worker 默认将 INFO 日志写到标准错误。在 Worker 终端或进程管理器日志中搜索 `taskId=<任务ID>`，可跟踪模型请求轮次、连接建立、响应流耗时、首个响应片段耗时、工具名、脚本试跑组次、数据库执行阶段、返回行数与截断状态。模型服务返回用量时记录 `inputTokens` 和 `outputTokens`。同一条 SQL 的日志共用 `queryRef`。筛选候选请求在 API 进程执行，可在 API 日志中按 `queryRef` 查看。平台库 `budget_usage` 记录模型与工具调用次数，旧记录的 `tokens` 为当时的预扣值。

## 模型调用超限记录

新建或修订报表因模型调用次数超限而以 `model_limit` 结束时，Worker 将样本写入平台库 `report_model_limit_cases`。以任务 ID 为主键，每个任务保存一条。记录包括需求原文、补充回答、报表与基础版本、失败前的阶段、模型名称、触发上限的 Agent 范围和调用上限，以及主 Agent 与各子 Agent 的用量。

已有部署先使用具备建表权限的账号运行 `uv run --locked --no-dev python -m server.manage init-db`，再启动新版 Worker。样本从新版 Worker 开始记录。使用平台库账号查询，`task_id` 可关联任务事件和 Worker 日志。

```sql
SELECT task_id, kind, report_id, base_version, instruction, answers,
       last_phase, model_name, budget_scope, model_call_limit, budget_usage,
       FROM_UNIXTIME(failed_at) AS failed_at
FROM report_model_limit_cases
ORDER BY failed_at DESC;
```

## 数据与依赖

确认模型供应商允许接收授权 schema、管理员 context 和最多五行业务预览后才启用 model_data_allowed。发布只接收受限的数据范围概述和声明式组件，其他模型自由文本不进入浏览器；数据库数据本身仍需按授权分类，敏感字段不要加入允许列。下载权限默认关闭。

AgentScope 为 Apache-2.0；FastAPI/Pydantic/SQLAlchemy/SQLGlot 为 MIT；Jinja2 为 BSD-3-Clause；PyMySQL 为 MIT；uv 为 MIT/Apache-2.0。当前 Windows 生产环境的 102 个运行包元数据及许可文件清单见 [dependency-licenses.md](dependency-licenses.md)，分发时保留各包 LICENSE/NOTICE；Linux 镜像需针对最终选中的平台依赖复核。项目未复制 Wren/Vanna 源码，不默认运行外部 MCP；浏览器端绘图使用随服务分发的 Apache ECharts 6.0.0，许可与第三方声明位于 `report-templates/echarts-6.0.0/`，也随含图表的 HTML 快照分发。

平台事件、数据集、历史版本及查询脚本会长期积累，需制定一致的数据保留、备份和清理周期。服务不会自动删除历史报表或孤立脚本。
