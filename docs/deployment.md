# 配置与部署

## 嵌入现有页面 / WebView

报表内容地址为 `/reports/{reportId}`，可直接嵌入宿主页面。宿主负责页面标题、导航和操作栏。报表按模型提交的顺序渲染指标卡、图表和明细表，并显示数据时间、版本、空结果及截断提示。深蓝模板统一处理配色和排版样式。

同源 iframe 示例（容器必须有明确高度）：

```html
<iframe
  src="/reports/实际报表标识"
  title="业务数据报表"
  sandbox="allow-scripts"
  style="display:block;width:100%;height:100%;border:0;color-scheme:dark"
></iframe>
```

报表自身声明 `color-scheme:dark`，不随系统、宿主或 WebView 的浅色偏好切换配色。报表地址仍要求宿主反向代理提供有效用户 ID，不能把 reportId 当访问令牌。当前 CSP 为 `frame-ancestors 'self'`，应将报表服务反向代理到宿主同源路径；不同源嵌入需要明确配置可信宿主，不默认放开任意来源。

本次调整应用于新生成及刷新/修订后的版本。历史已保存 HTML 和已下载文件不会自动改写；旧定义中的 title 不再用于新版本渲染，也不会传给模型。

含图表的新快照内嵌 ECharts 6.0.0、初始化脚本和每张图的 option。预览、SSE 完成事件与同版本下载使用同一份 HTML，离线查看无需访问 CDN。报表响应的 CSP 只允许固定脚本哈希，iframe 只授予脚本执行权限。使用 srcdoc 的宿主如果限制内联脚本，可通过带版本的报表地址加载。升级绘图库或初始化脚本时，API 需继续允许历史版本使用的可信脚本哈希。

外部宿主接入新版报表内的筛选栏，见[消息协议与宿主示例](report-api.md#webview-宿主如何接入筛选和刷新)。现有内置页面仍可按当前版本读取可编辑条件。多个数据集使用相同的业务名称、当前值和时间边界角色时，共用一个输入框，提交时分别绑定到各组查询自己的参数名。未声明业务名称的历史条件逐组显示。任务成功后预览和下载一起切换到新版本。

## 自然语言修改布局

输入是自由文本，由模型结合当前报表理解语义，没有固定口令、关键词匹配或必填句式。下面的表达仅为举例；用户可以用自己的说法描述顺序、位置、大小或希望呈现的效果，不需要知道内部布局参数。

在「继续修改这份报表」中输入要求，例如「左边图占四分之三，右边图占四分之一，只保留这两张图」。模型提交完整组件数组，由 `blocks` 决定组件和顺序。可用 `width` 指定 1 至 12 栏的宽度，上例分别占 9 栏和 3 栏。820 像素及以下图表与表格各占一行，600 像素及以下指标卡按可用宽度换行并保持原顺序。省略宽度时，指标卡默认占 3 栏，图表和表格占 12 栏。已有宽度名称仍可读取。

仅修改展示时复用原数据快照和概述并保存新版本。调整时间范围、筛选或统计维度时，模型按需重新查询。总量、分类分布和明细可各自使用查询结果，并在同一份报表中组合。同一行组件等高。报表可组合多种图表，指标卡使用单行汇总结果。报表顶部的中文概述限 100 个字符，聚焦当前查询结果和优化建议，短句用空格分隔。普通刷新沿用布局并执行该版本保存的各组查询。查询结果变化时，根据当前结果更新概述和建议。

## 两套 MySQL

业务库配置 `TDT_MYSQL_URL`，使用仅有获准库表 SELECT 权限的账号；平台库配置 `TDT_PLATFORM_MYSQL_URL`，使用单独读写账号。业务多个 db 必须在同一 MySQL 实例内，连接串默认库不代表授权范围。平台库可以在另一实例。要求 MySQL 8.0/8.4，不默认兼容 MariaDB 的执行超时语法。

平台库应预先创建，初次 `init-db` 执行 `migrations/001.sql` 创建平台表。初始化命令仅操作平台库中的表。平台建表后可以撤销日常账号的 DDL 权限，只保留平台表的读写权限。`versions.html_path` 保存 HTML 相对路径。主查询和下拉候选的 Python 脚本位于 `TDT_REPORT_DIR/scripts/<SHA-256>.py`；`datasets.definition` 和 `versions.definition` 以 `scriptPath` 引用文件。同一脚本可被多个版本引用，修改脚本会产生新路径。读取时核验文件哈希。升级时 `init-db` 会把历史内嵌脚本先写成文件，再将相应字段换为路径，可重复执行。备份和恢复应使用平台库与该目录的一致快照。

从旧表结构升级时，先停止旧版 API 和 Worker，使用具有平台库 DDL 权限的账号运行 `uv run --locked python -m server.manage init-db`，然后启动新版 API 和 Worker。迁移会将旧的当前版本指针保留在 `reports.active_version`，并将旧报表归入各自账号的「未分类」。新版创建报表任务需要提交 `categoryId`。

数据库 URL 中密码用 URL 编码。远程数据库按环境配置 TLS（PyMySQL 支持 ssl_ca/ssl_cert/ssl_key URL 参数）；凭据从受控环境变量或仅服务账号可读的 `.env` 注入，禁止写进镜像或 Skill。修改授权采用原子替换 `config.local.json`，各 API/Worker 必须读取相同配置，避免不同实例权限漂移。

按月分表不需要在策略中逐月列出。`table_families` 按“库名 → 固定前缀 → 字段规则”配置。主要业务表可写 `"tracking": {"track_list": "*"}`，服务端从 `information_schema.COLUMNS` 自动发现当前只读账号可见的全部字段；需要列级限制时再写显式字段数组，例如 `"track_list": ["id", "recorded_at", "longitude", "latitude"]`。服务端只展开严格符合 `track_listYYYYMM` 的实际表，YYYYMM 的月份只允许 01-12；`track_list202409_backup`、`track_list202413` 和其他库不会被放行。显式字段模式下，新增月份缺少配置字段会拒绝整个表族；`"*"` 模式会按每张月表的实际字段分别授权，跨月查询某字段时仍要求该字段在对应月份表存在。精确 `tables` 规则同样支持 `"*"`，并在同名表上优先。

数据库只读账号仍应只对获准业务库授予 SELECT。`"*"` 表示该账号在匹配表中可见的全部字段也允许模型查询；若表中含密码、身份证号、原始载荷等不应进入模型或报表的字段，应改用显式字段数组，或让账号只访问受限视图。MySQL GRANT 不能用应用层的表名前缀表达同等细粒度权限，因此“只允许该前缀”由服务端表族白名单和 SQL AST 校验实施；若还需要数据库层逐表隔离，应使用受限视图或逐表 GRANT。新版本由 Python 查询脚本按本次时间范围和当前授权表名选择月份，后端检验实际覆盖的月份。旧 SQL 报表继续在已保存的月表范围内刷新，可通过分析修订生成脚本版本。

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

设置 `TDT_ADAPTIVE_REASONING=true` 并重启 Worker 后，Agent 逐轮选择 `reasoning_effort`，适用于新建和修订报表。需求判断用 `low`。读取授权结构后，普通单查询用 `none`，多数据集用 `medium`，Agent 也可在读取结构时按业务口径指定档位。一次工具纠错用 `medium`（已选 `high` 则保留），连续纠错用 `high`，工具成功后恢复任务档位。按任务 ID 查看 Worker 日志的 `reasoningEffort`、`lastTool` 和 `lastToolState`。

自动选档关闭时，可用 `TDT_FAST_SINGLE_QUERY=true` 让新建报表首次准备单查询时使用 `none`，其余轮次使用服务端默认设置。

API 与 Worker 是两个独立常驻进程。多 Worker 的 TDT_MAX_ACTIVE 是共享平台库上的全局活跃上限，必须设置一致；物理连接池按进程数核算，不能只按活跃数估算连接总量。单进程平台池 4、业务池 max_active，无 overflow；部署应限制 Worker 数量与数据库 max_connections。API 不持有业务连接池。

`TDT_REPORT_DIR` 默认为项目下的 `var/reports`。数据库只保存相对此目录的路径，API 读取、Worker 写入，因此所有进程必须看到同一持久目录并具有相应读写权限；多容器或多主机部署应挂载同一共享卷，不能各用各的容器本地目录。报表目录不得直接配置为 Web 静态目录，文件仍通过带用户归属检查的 `/reports/{reportId}` 和下载接口读取。

平台没有独立登录页、密码、认证 Cookie 或 CSRF Token。宿主系统先认证用户，反向代理必须删除客户端传入的 `X-User-Id`，再用宿主认证结果覆盖该请求头；严禁直接转发 `$http_x_user_id`。应用根据连接的实际源 IP 核对 `TDT_TRUSTED_PROXY_IPS`，并对写请求检查同源 Origin，不启用 CORS。生产应只让受信代理访问应用监听端口，使用 HTTPS，并正确传递 Host 和协议。

```nginx
location / {
    # $authenticated_user_id 必须来自宿主认证模块，不能来自客户端请求头。
    proxy_set_header X-User-Id $authenticated_user_id;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_pass http://127.0.0.1:8000/;
}
```

反向代理通过 `127.0.0.1` 或 `::1` 连接后端时，直接使用后端内置的信任范围。代理与后端分开部署时，可通过 `TDT_TRUSTED_PROXY_IPS` 指定后端看到的代理来源地址，多个地址用逗号分隔。

## SSE 代理示例

```nginx
location /api/report-tasks/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header X-User-Id $authenticated_user_id;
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

默认全局未完成任务 32 个，同时运行 2 个，每用户 4 个。模型请求默认 12 次、工具 24 次、单次输出 2048 Token，以部署配置为准。模型服务报告的 Token 用量仅供观测。SQL 执行 15 秒、排队 300 秒、等待补充 1800 秒。结果最多 1000 行、2 MB，HTML 最多 8 MB。EXPLAIN 的 query_cost 超过 100000 时会拒绝查询。

平台没有账号密码、用户白名单和租户层级。`config.local.json` 本身就是一份全局权限对象，所有格式合法且来自受信代理的用户 ID 共用其中的查询范围、下载权限和模型数据授权；用户 ID 不需要预先写入配置。任务和报表仍按用户 ID 隔离，用户只能访问自己创建的内容。旧版本若已初始化过平台库，先备份平台库与报表目录并停掉 API/Worker，再执行 `python -m server.manage init-db`；初始化过程会删除旧认证会话表及 tenant 列，并把旧 `versions.html` 写入 `TDT_REPORT_DIR`、改存相对路径后删除旧 HTML 列。迁移期间该账号临时需要平台库 DDL 权限和报表目录写权限。新库直接使用新结构。全局权限变化后，旧策略下的任务与报表不会自动迁移为当前权限可见。

取消首先记录请求，实际驱动退出前不宣称查询已停止；不授予 KILL/PROCESS 权限。进程被强制终止后由租约收敛。平台数据库不可用时无法持久化进度与失败状态，恢复后监督器处理过期任务，不自动无损续跑。

Worker 默认将 INFO 日志写到标准错误。在 Worker 终端或进程管理器日志中搜索 `taskId=<任务ID>`，可跟踪模型请求轮次、连接建立、响应流耗时、首个响应片段耗时、工具名、脚本试跑组次、数据库执行阶段、返回行数与截断状态。模型服务返回用量时记录 `inputTokens` 和 `outputTokens`。同一条 SQL 的日志共用 `queryRef`。筛选候选请求在 API 进程执行，可在 API 日志中按 `queryRef` 查看。平台库 `budget_usage` 记录模型与工具调用次数，旧记录的 `tokens` 为当时的预扣值。

## 数据与依赖

确认模型供应商允许接收授权 schema、管理员 context 和最多五行业务预览后才启用 model_data_allowed。发布只接收受限的数据范围概述和声明式组件，其他模型自由文本不进入浏览器；数据库数据本身仍需按授权分类，敏感字段不要加入允许列。下载权限默认关闭。

AgentScope 为 Apache-2.0；FastAPI/Pydantic/SQLAlchemy/SQLGlot 为 MIT；Jinja2 为 BSD-3-Clause；PyMySQL 为 MIT；uv 为 MIT/Apache-2.0。当前 Windows 生产环境的 102 个运行包元数据及许可文件清单见 [dependency-licenses.md](dependency-licenses.md)，分发时保留各包 LICENSE/NOTICE；Linux 镜像需针对最终选中的平台依赖复核。项目未复制 Wren/Vanna 源码，不默认运行外部 MCP；浏览器端绘图使用随服务分发的 Apache ECharts 6.0.0，许可与第三方声明位于 `report-templates/echarts-6.0.0/`，也随含图表的 HTML 快照分发。

平台事件、数据集、历史版本及对应 HTML 文件会长期积累，需制定一致的数据保留、备份和清理周期。本期不自动删除历史业务报表或孤立文件；只清理过期限流与 SSE 连接记录。
