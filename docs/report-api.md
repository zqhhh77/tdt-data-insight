# 报表 API 与 WebView 对接

## 访问与响应

- 浏览器通过同源地址访问接口。身份由可信反向代理注入 `X-User-Id`。`GET /api/identity` 的 `data` 为 `{ "userId": "alice", "canDownload": true }`。
- 正常请求统一返回 HTTP `200`。JSON 的 `code` 是数字，与 HTTP 状态码一致，`message` 使用中文。普通响应使用 `data`，无业务数据时返回 `data: null`。列表使用顶层 `rows`，确实提供分页总数时才带 `total`。
- HTML 预览、HTML 下载和任务 SSE 使用各自的媒体类型。请求建立前的 HTTP 错误仍使用统一 JSON 响应。SSE 的 `data:` 消息内是 JSON 响应体。
- 报表、版本和任务受创建人及当前数据权限约束。类别按账号隔离。下文的 `{reportId}`、`{categoryId}` 和 `{taskId}` 都使用接口返回的实际值。
- 下文路径及 SSE 返回的 `reportUrl` 均相对于报表服务根路径。若宿主挂载在 `/data-insight`，HTTP、EventSource、iframe 和下载地址均使用该前缀，例如 `/data-insight/reports/{reportId}?v=3`。

```json
{ "code": 200, "message": "操作成功", "data": null }
```

```json
{ "code": 200, "message": "查询成功", "rows": [] }
```

### 展示时间与计时字段

`updated`、`createdAt`、`phaseStartedAt` 和 `serverTime` 使用 `yyyy-MM-dd HH:mm:ss` 字符串，时区由后端 `TDT_TIME_ZONE` 指定，默认 `Asia/Shanghai`。任务快照、`history` 和 SSE 事件同时提供已有时间字段对应的 `createdAtEpoch`、`phaseStartedAtEpoch` 或 `serverTimeEpoch`。展示直接使用字符串，计算耗时、阶段等待和时钟偏差使用对应的 Unix 秒字段。新生成或刷新的报表 HTML 页脚也采用该时区和格式。

## 类别管理

| 方法与路径 | 请求体 | 成功响应 |
| --- | --- | --- |
| `GET /api/report-categories` | 无 | `200`，`rows: [{ categoryId, name }]`。按名称排序 |
| `POST /api/report-categories` | `{ "name": "订单统计" }` | `200`，`data: { categoryId, name }` |
| `PUT /api/report-categories/{categoryId}` | `{ "name": "月度订单" }` | `200`，`data: { categoryId, name }` |
| `DELETE /api/report-categories/{categoryId}` | 无 | `200`，`data: null` |
| `PUT /api/reports/{reportId}/category` | `{ "categoryId": "目标类别ID" }` | `200`，`data: null` |

- `categoryId` 是 32 位小写十六进制字符串。使用 `name` 展示类别，使用 `categoryId` 关联报表。名称会去掉首尾空白，长度为 1 至 80 字符，同一账号内名称唯一。
- 重名返回 `409`。当前账号查不到类别或报表时返回 `500`。类别仍有关联报表，或存在排队、运行、等待补充的生成任务时，删除返回 `409`。报表移到其他类别后可重新请求删除。改名保留关联，移动报表保留其所有版本与生效版本。
- 没有可选类别时，先创建类别。历史报表升级后会归入各自账号的「未分类」。

## 创建报表与追踪任务

向 `POST /api/report-tasks` 提交已选类别和分析问题，`categoryId` 为必填项。

```json
{
  "categoryId": "a8f3d9c74c204223b29e354ed66c28a1",
  "instruction": "按月汇总今年的订单金额",
  "idempotencyKey": "d37141e6-f700-4ef9-af78-9eee6f35174e"
}
```

`instruction` 长度为 1 至 4000 字符。`idempotencyKey` 长度为 8 至 80 字符。同一请求重试时复用原键，后端返回相同的 `taskId` 和 `sessionId`。新请求使用新键。同一键提交不同内容，包括更换类别，会返回 `409`。

| 方法与路径 | 用途 |
| --- | --- |
| `POST /api/report-tasks` | `200` 受理，`data` 为任务快照，包含后端生成的 `taskId` 和 `sessionId` |
| `GET /api/report-tasks/{taskId}` | `200`，`data` 为最新任务快照 |
| `GET /api/report-tasks/{taskId}/events` | `text/event-stream`，用于接收 AI 消息、任务进度和已生成的 HTML |
| `POST /api/report-tasks/{taskId}/answer` | 传 `{ "answer": "补充内容" }`，`200` 返回任务快照。补充内容长度为 1 至 2000 字符 |
| `POST /api/report-tasks/{taskId}/cancel` | `200` 返回任务快照。以快照状态判断取消是否完成 |

生成、修订、刷新、补充和取消返回 `200` 表示请求已受理。用 `data.status` 或 SSE 判断处理结果。

当 `status=queued` 时，展示服务端的 `message` 和 `detail`。`queueReason` 为 `ready` 表示已可领取，`capacity` 表示全局执行名额已满，`running`、`waiting_input`、`queued` 分别表示同一会话的前序任务正在运行、等待补充、排队。等待原因变化时服务端会生成新的 `eventId`，轮询和 SSE 都会更新。旧历史事件可能缺少该字段。

模型发起请求时进入 `model`，收到首个流式响应片段后进入 `model_stream`。脚本生成 SQL 时进入 `sandbox`。实际查询依次报告 `validate`、`plan`、`query`、`reading`，前提是该步确实执行。满足发布条件后进入 `render`、`publish`。若达到部署配置的模型或工具调用次数上限，失败阶段分别为 `model_limit` 或 `tool_limit`。

模型一轮回复结束后，任务仍需发布或追问时，`action_required` 表示 Worker 正在让模型继续调用工具。工具执行出现未预期异常时，失败事件使用 `phase=tool_error`，带有 `failedTool` 和 `exceptionType`。工具报告的依赖故障使用 `phase=unavailable`，事件中的 `failedTool` 标明调用位置。

### 通过 SSE 接收进度和 AI 输出

创建、修订、刷新提交成功后，用 `taskId` 建立同源 `EventSource`，订阅 `/api/report-tasks/{taskId}/events?cursor=0`。任务进度、用户与模型的对话、生成的报表 HTML 都通过这条 SSE 连接接收。使用 `phase`、`message` 和 `detail` 展示进度，使用 `conversationMessage` 展示对话。

| SSE 事件 | 前端处理 |
| --- | --- |
| `snapshot` | 读取完整任务状态和最近 20 条 `history`。处理其中的 `conversationMessage` 后，终态时关闭 `EventSource` |
| `progress` | 按 `eventId` 应用状态变化。出现 `conversationMessage` 时，按消息的 `id` 去重并展示 |
| `heartbeat` | 更新连接活跃时间。`data` 包含 `taskId`、`serverTime` 和 `serverTimeEpoch` |
| `unavailable` | `data.retryable` 为 `true` 时允许重连，为 `false` 时关闭连接并展示中文 `message` |

SSE 建立成功时 HTTP 状态为 `200`，流内的 `code` 同样为 `200`。流中故障通过 `unavailable` 和 `data.retryable` 表达。连接建立前遇到权限或服务错误时返回统一 JSON，可用普通任务快照接口读取具体状态码。

`conversationMessage` 包含 `id`、`role`、`kind` 和 `text`，每条消息以完整文本发送。按 `role` 渲染用户和助手气泡，`text` 按纯文本展示。`assistantMessage` 仍可用于读取助手消息，其 `id` 与对应的 `conversationMessage` 相同。

| `role` | `kind` | 发送时机 |
| --- | --- | --- |
| `user` | `instruction` | 首次问题或修订要求已保存 |
| `assistant` | `clarification` | 模型要求补充关键口径 |
| `user` | `answer` | 用户的补充回答已保存 |
| `assistant` | `report` | 报表版本已保存，可以展示概述和 HTML |

报表生成事件示例中的字段为节选。

```text
id: 42
event: progress
data: {"code":200,"message":"状态更新","data":{"eventId":42,"taskId":"任务ID","sessionId":"会话ID","status":"completed","reportId":"报表ID","version":2,"conversationMessage":{"id":"消息ID","role":"assistant","kind":"report","text":"已生成报表版本。订单金额主要集中在两个月 建议核查这两个月的大额订单"},"html":"<!doctype html><html lang=\"zh-CN\"><p>报表内容</p></html>","reportUrl":"/reports/报表ID?v=2"}}
```

`status` 可为 `queued`、`running`、`waiting_input`、`completed`、`failed` 或 `cancelled`。收到 `waiting_input` 时展示提问并保留连接。通过 `POST /api/report-tasks/{taskId}/answer` 提交后，在同一流上继续接收进度。任务进入 `completed`、`failed` 或 `cancelled` 后，服务端发送终态快照并结束流。

每条连接的首个 `completed` 事件携带 `data.html` 和 `data.reportUrl`。前者是本次任务保存的完整 HTML，可以直接赋给带 `sandbox="allow-scripts"` 的 iframe 的 `srcdoc`（宿主 CSP 也须允许快照中图表及筛选交互脚本的 SHA-256 哈希，如果受宿主策略限制，请使用 `reportUrl`）。后者是带 `v` 的预览地址，可用于重新加载同一版。实时追踪时正文随 `progress` 到达，任务已完成后再连接时也能从 `snapshot` 收到正文。前端可以在关闭 SSE 前处理 `html`，然后更新会话和版本列表。同一条连接的后续快照可以继续使用已经收到的 HTML。

新生成的 HTML 可独立打开，可展示柱状图、横向条形图、折线图、面积图、环形图、饼图、散点图、气泡图和热力图。环形图和饼图从完整分类结果计算合计及占比。图表展示查询返回的数据点，较长的分类轴支持拖动缩放。多系列图可点击图例切换类别，图表与明细可放大。Agent 可用 page 编排分区和可折叠明细，普通刷新沿用已发布的页面。指标名称、图表标题和表头使用中文展示名称。指标卡可标注单位和同一查询结果里的辅助数值，明细表可按状态值显示颜色标签。指标卡、图表提示和数值明细使用普通十进制表示并保留小数精度。报表顶部概述在 100 个字符以内，概括本次查询结果并给出相关优化建议，短句用空格分隔。

同一份报表可以使用多组查询结果，分别展示总体指标、分布、趋势和明细。模型决定组件顺序和占栏，HTML 模板负责响应式布局。宽度在 820 像素及以下时，图表和表格各占一行；600 像素及以下时，指标卡按可用宽度换行。前端直接展示 SSE 返回的 HTML 即可。

省略 `cursor` 时，首次连接从最新状态快照开始。使用 `?cursor=0` 可从头回放该任务已保存的事件和对话。断线后由浏览器通过 `Last-Event-ID` 续接。手动重建连接时可带上最后处理的 `?cursor={eventId}`。同一条消息可能出现在提交响应、`snapshot`、`progress` 和历史会话接口中，按消息 `id` 去重即可。升级前已完成的对话可以从历史会话接口读取。

## 报表列表与版本管理

| 方法与路径 | 请求体 | 成功响应 |
| --- | --- | --- |
| `GET /api/reports` | 无 | `200`，`rows: [{ reportId, version, updated, categoryId, categoryName }]` |
| `GET /api/reports/{reportId}/versions` | 无 | `200`，`rows: [{ version, active }]`，按版本号降序 |
| `PUT /api/reports/{reportId}/active-version` | `{ "version": 1 }` | `200`，`data: null` |
| `POST /api/reports/{reportId}/revisions` | `{ "baseVersion": 1, "instruction": "按季度展示", "idempotencyKey": "revision-01" }` | `200`，`data` 为任务快照 |
| `GET /api/reports/{reportId}/refresh-options?v=1` | 无 | `200`，`data` 为该版本的可编辑筛选项和日期设置 |
| `GET /api/reports/{reportId}/filter-choices` | 查询参数见下文 | `200`，顶层 `rows` 为该筛选项可选的值和显示名称 |
| `POST /api/reports/{reportId}/refresh` | `{ "baseVersion": 1, "idempotencyKey": "refresh-01" }` | `200`，`data` 为任务快照 |

`GET /api/reports` 按更新时间倒序返回最近 100 条。`updated` 是配置时区下的时间字符串，`version` 是当时的生效版本。报表列表已带类别，可以直接展示类别名或对已加载的记录按类别分组。

版本列表恰有一条 `active: true`。切换前端预览时可以保留独立的预览版本号。用户确认设为生效后调用 `PUT /api/reports/{reportId}/active-version`，成功后重新读取版本和报表列表。请求指定的版本必须属于当前报表，否则返回 `404`。

### 与 Agent 约定这份报表的筛选条件

对一份查询即可回答的问题，Agent 通过 `publish_query_report` 一次提交参数化查询或脚本、日期等筛选项和图表定义。Worker 在沙箱运行脚本，执行默认查询和抽样，按真实结果生成 HTML。多份不同粒度的查询仍可分别试跑并组合发布。两条路径使用同一套任务接口、SSE 和刷新接口。

对话中的报表助手叫“天地通-智能表哥”。宿主可在首次进入时展示其报表制作、筛选和修改能力。用户在任务中询问身份或能力时，助手通过 `waiting_input` 发送介绍，并询问想分析的业务。宿主按普通助手提问展示整段文本，后续回答继续使用同一任务。

首次生成时把用户原话放入 `POST /api/report-tasks` 的 `instruction`。已有报表需要增加、删除筛选维度或改变判断规则时，把新要求放入 `POST /api/reports/{reportId}/revisions` 的 `instruction`，同时传当前 `baseVersion` 和新的 `idempotencyKey`。调用方无需识别关键词、枚举筛选项或替用户选择数据库字段。

创建或修改查询时，Agent 在一次 `trial_report_script` 中提交默认条件和代表样例。后端先查默认值生成首屏，再从提供的样例中优先选择同时覆盖多项筛选的组合。每个控件按空值、已填值或多选数量（零项、一项、多项）抽样，各状态以两个不同取值为覆盖目标，默认值计入。已声明的时间边界按同月、跨月区间分别抽样。同一轮处理中重复提交相同脚本和定义时复用已成功的样例及首屏数据。发布后，用户可提交任意符合本报表定义的值，后端按实际条件执行只读查询。宿主只提交业务字段。

在报表设计阶段，即使统计口径已经清楚，Agent 也可以主动确认交互需求。例如，用户说“做一份船舶靠港日报，默认显示全部记录”，Agent 可以问：“以后查看日报时，希望按哪些条件筛选？例如按渔港或船名，也可以直接看全部。”如果用户答“只要切换渔港，首次打开看全部”，首屏展示全部授权记录，并提供渔港筛选。用户答“不需要筛选”则继续生成报表。示例中的维度随报表主题和授权数据变化。

统计对象或算法有多种合理解释、需要用户选择时，Agent 先提出具体问题。例如，同一艘船多次到港，可以让用户选择按去重船数或到港艘次统计。设计提问与业务澄清共用 `waiting_input`。宿主收到该状态后，在对话区展示 `conversationMessage.text` 或 `clarification`，开启输入框，通过原任务的 `/answer` 提交回答。`running` 时的 `analysis` 是读取需求的进度。用户已说明的条件直接沿用。

多个独立筛选条件按“同时满足”（AND）组合。例如选择“东部水域”和“拖网渔船”后，结果只包含东部水域内的拖网渔船。可以在 HTML 中连续修改多个条件，再点击“应用筛选并刷新”。宿主将同一条 `refresh` 消息里的全部改动一次提交。比如 `filters: {"数据集ID": {"waterArea": "东部水域", "vesselType": "拖网渔船"}}`；实际参数名取自本版报表。修改其中一项时，其余已生效值继续参与查询。新数据集在查询脚本中定义组合关系，历史版本沿用各自的查询定义。

例如，用户说“只看停留比较久的船，以后我想自己改时长”。如果现有对话和业务定义没有明确“停留”，Agent 可以追问“停留时长按一次连续停留算，还是按同一艘船当天累计？超过多久才纳入？”任务进入 `waiting_input` 后，展示实际返回的 `conversationMessage.text` 或快照中的 `clarification`，把用户原话通过 `POST /api/report-tasks/{taskId}/answer` 作为 `answer` 提交，继续跟踪同一个任务。用户回答“按一次连续停留，超过两小时”后，该版本可以把“两小时”保存为可调阈值，并在字段名称中标明单位。用户明确要看全部数据时，同样可以生成没有可调筛选项的报表。

### WebView 宿主如何接入筛选和刷新

新版报表 HTML 自带筛选栏，按该版本约定生成输入框、可搜索的候选列表及时间控件。外部前端提供一个可信的 iframe 和请求代理，所有报表共用一个接入模块。已有筛选条件的交互全程无需 Agent。宿主使用现有身份和代理前缀发送网络请求。

在生效版本的 iframe 每次 `load` 后调用 `connectReportFrame`，并提供下列回调。[可复制的宿主模块](examples/report-host.mjs)

| 回调 | 宿主实现 |
| --- | --- |
| `getChoices(reportId, query)` | 对 `GET /api/reports/{reportId}/filter-choices` 发送 `query`（`v`、`datasetId`、`parameter`、`search`），返回响应顶层 `rows` 数组。打开候选或输入关键词时触发。 |
| `refresh(reportId, body)` | 将 `body` 原样 POST 至 `/api/reports/{reportId}/refresh`。网络重试复用同一个 `body.idempotencyKey`。取 `data.taskId`，通过现有 SSE 或轮询等待终态，在 `completed` 时返回任务结果。HTTP 错误、`failed` 或 `cancelled` 时抛出带中文消息的异常。HTTP `200` 表示已受理。 |
| `onCompleted(result)` | 保存新 `reportId`、`version`，把版本预览地址加上宿主代理前缀后加载到 iframe，也可以用 SSE 完成事件的 `html` 更新 `srcdoc`。新 HTML 自带新版筛选配置。 |
| `onReady()`（可选） | 报表已完成握手，筛选栏可用。 |

```js
import { connectReportFrame } from './report-host.mjs';

const servicePrefix = ''; // 若服务挂载在 /data-insight，填写 '/data-insight'
let disconnect;
function showVersion(frame, reportId, version, active = true) {
  disconnect?.();
  frame.setAttribute('sandbox', 'allow-scripts');
  frame.onload = active ? () => {
    disconnect?.();
    disconnect = connectReportFrame(frame, {
      reportId, version,
      getChoices: loadChoiceRows,
      refresh: submitRefreshAndWaitForCompletion,
      onCompleted: result => showVersion(frame, result.reportId, result.version)
    });
  } : null;
  frame.removeAttribute('srcdoc');
  frame.src = servicePrefix + '/reports/' + encodeURIComponent(reportId) + '?v=' + version;
}
// 预览历史版本时传入 active=false。用户将其设为生效后，重新加载并连接。
// loadChoiceRows 和 submitRefreshAndWaitForCompletion 复用宿主的鉴权 HTTP 与任务跟踪模块。
// 组件卸载时调用 disconnect?.() 并清理宿主的 SSE 或轮询。
```

**消息协议 v1** 使用浏览器标准 `MessageChannel`。宿主在当前生效版本的可信报表加载完成后，向该 iframe 的 `contentWindow` 发送 `{type:"tdt.report.connect.v1", reportId, version}` 并转移 `port2`。使用 `sandbox="allow-scripts"` 时子页面为不透明源，握手的 `targetOrigin` 使用 `"*"`。只向手中明确持有的可信报表窗口转移端口。子页面检查直接父窗口、报表 ID 和数字版本号，随后双方仅在专用端口上通信。浏览历史版本或离线打开时可保持只读展示。

| 方向 | 端口消息 | 含义 |
| --- | --- | --- |
| 报表 → 宿主 | `{type:"ready"}` | 握手成功，筛选栏已启用。 |
| 报表 → 宿主 | `{type:"choices", requestId, datasetId, parameter, search}` | 按该版参数查候选；搜索时只更新候选列表。 |
| 宿主 → 报表 | `{type:"choicesResult", requestId, rows:[{value,label}]}` | 同一 `requestId` 对应一次搜索；报表忽略迟到的旧搜索结果。 |
| 报表 → 宿主 | `{type:"refresh", requestId, changes}` | 单项筛选选中候选后自动提交；有多项筛选时，点击“应用筛选并刷新”一次提交全部改动，自由输入也可按回车确认。`changes` 可含 `filters`、`timeRange`、`dateFormat`，宿主补 `baseVersion` 和幂等键。 |
| 宿主 → 报表 | `{type:"error", requestId, message}` | 候选查询或刷新失败时显示消息，刷新失败后恢复控件，旧图表继续展示。成功则由宿主直接加载新版本。 |

同一页面只连接一个端口。切换报表、版本或卸载时关闭旧端口并忽略旧任务回调。基础版本冲突时，宿主重新读取生效版本。早期缺少消息桥的 HTML 可通过普通刷新生成新版。使用原生 WebView 的应用可以在宿主网页中嵌入上述 iframe，接入同一协议。

### 按已有筛选条件刷新 HTML（无需 Agent）

新版本的数据集可在 `refresh-options` 的 `datasets[].fields` 中返回按参数名索引的控件定义，每项包含 `label`、`type`（string/integer/number/boolean/date）、`default`、`multiple` 和 `required`。`parameters` 是当前版本的值。可选单值提交 `null` 表示清空，多选提交同类型数组，`[]` 表示清空；省略参数表示沿用当前值。单个多选项最多一百个值。旧 SQL 版本沿用原参数类型。宿主可直接转发 HTML 发出的 changes。

新报表的主查询和候选查询脚本写入共享目录 `TDT_REPORT_DIR/scripts/<SHA-256>.py`，平台数据库在相应定义中用 `scriptPath` 引用文件。路径由服务端管理。试跑、刷新时，Monty 沙箱生成 SQL 和绑定参数，后端依据当前授权在只读业务 MySQL 上执行。请求跨月时校验所选区间的月表覆盖情况。

报表发布后，调用方按该版本返回的字段修改约定值。例如将停留时长从 2 小时改为 4 小时，Worker 读取脚本、传入新值并重新查询，成功后发布新版 HTML。旧 SQL 数据集沿用其保存的参数化查询。若用户提出“改为每天累计”，通过修订接口交给 Agent 处理新的统计口径。

**筛选元数据。** 新版报表 HTML 已内嵌该版本的公开筛选配置，消息桥接入流程可直接加载快照。其他 API 客户端若需单独读取配置，可请求 `GET /api/reports/{reportId}/refresh-options?v=3`。省略 `v` 时读取生效版本。

经过控件修订的版本会返回 `data.controls` 和 `data.onlyControls`。每项的 `parameter` 是参数名，`widget` 为 `input`（按字段类型输入）、`select`（仅下拉）、`searchSelect`（一个下拉入口，展开后可在下拉框内搜索候选）或 `hidden`。`datasetId` 指明读取字段定义和候选项的数据集，`targets` 是提交同一筛选值的全部数据集 ID。`onlyControls=true` 时只渲染列出的可见控件；为 false 时其余参数沿用自动布局。旧版没有这两个字段，继续按 datasets 渲染。以下是一份按时间和港区筛选的报表示例。

```json
{
  "code": 200,
  "message": "查询成功",
  "data": {
    "version": 3,
    "timeRange": "fixed",
    "dateFormat": "original",
    "datasets": [{
      "datasetId": "f18d5fe76e614873bd7e97787aec190a",
      "timeRange": "fixed",
      "labels": { "start_time": "开始时间", "end_time": "结束时间", "port": "港区" },
      "choiceParameters": ["port"],
      "parameters": {
        "start_time": "2026-11-01 00:00:00",
        "end_time": "2026-11-08 00:00:00",
        "port": "东港"
      },
      "fields": {
        "start_time": { "label": "开始时间", "type": "date", "default": "2026-11-01 00:00:00", "multiple": false, "required": true },
        "end_time": { "label": "结束时间", "type": "date", "default": "2026-11-08 00:00:00", "multiple": false, "required": true },
        "port": { "label": "港区", "type": "string", "default": null, "multiple": false, "required": false }
      },
      "timeBounds": ["start_time", "end_time"]
    }]
  }
}
```

`parameters` 是打开这一版时应回显的值。示例中的港区初始值为 `null`（全部），第 3 版的当前值为“东港”。`labels` 给出业务名称，历史版本缺少名称时可显示参数名。提交时使用原参数名和这一版的 `datasetId`。一个控件影响多组查询时，内嵌筛选栏会给所有关联数据集填入各自的值，宿主可直接转发。`datasets: []` 表示没有可调筛选项，可以直接普通刷新。

`timeBounds` 按顺序给出包含的起点和不包含的终点。脚本版本由 Agent 显式声明这两个日期筛选。旧 SQL 版本从查询中识别同一字段的 `>= 起点` 和 `< 终点` 以及已有日期参数值。空数组表示该查询没有可识别的唯一时间范围。至少一组查询具有时间范围时可以选择近七天，滚动范围作用于有该范围的查询，其他查询沿用各自条件。

**按需加载候选项。** 报表内的筛选栏按每个数据集的 `choiceParameters` 决定哪些字段提供候选搜索，自动布局在下拉框展开后提供搜索。关键词只用于加载候选，选择的值才会随刷新提交。宿主收到 `choices` 后调用下方接口。这里的 `port` 仅是示例；各份报表独立约定字段名、显示名称和候选数据来源。其余字段使用当前参数对应的类型输入。兼容旧服务时，缺少 `choiceParameters` 可视为空数组。

请求 `GET /api/reports/{reportId}/filter-choices?v=3&datasetId=f18d5fe76e614873bd7e97787aec190a&parameter=port&search=西`。使用标准 URL 查询参数编码。候选接口仅供 `choiceParameters` 中的业务字段使用。候选值和显示名称均来自授权业务表或字典表的实际字段，支持关联查询。查询无匹配时返回 `rows: []`。自由输入和日期可直接提交。

| 查询参数 | 含义 |
| --- | --- |
| `v` | 必填，使用刚读取的报表版本号。 |
| `datasetId` | 必填，取该版 `datasets[].datasetId`。 |
| `parameter` | 必填，取同一组 `choiceParameters` 中的原参数名。 |
| `search` | 可选，最多 100 字符。省略或为空时列出前 50 项；有值时在显示名称和值中匹配，按名称、值排序，最多返回 50 项。 |

```json
{
  "code": 200,
  "message": "查询成功",
  "rows": [
    { "value": "西港", "label": "西港渔港" }
  ]
}
```

打开选择框或搜索时，后端在当前用户的授权范围内，重跑该版本保存的候选查询。这个接口无需 Agent，也不会创建任务或报表版本。列表展示 `label`，提交 `value`，保留与原参数一致的 JSON 类型。无匹配返回 `rows: []`，即使返回不足 50 项也不提供 `total`。版本、数据集或候选来源不存在时返回 `404`。同一个业务条件用于多个数据集时，刷新体中分别填写对应的绑定值。

**提交刷新。** 请求 `POST /api/reports/{reportId}/refresh`。例如，一次将时间切到近七天、港区切到西港，并将报表日期显示为 `2026/11/18`。

```json
{
  "baseVersion": 3,
  "idempotencyKey": "refresh-port-west-001",
  "timeRange": "last7Days",
  "dateFormat": "YYYY/MM/DD",
  "filters": {
    "f18d5fe76e614873bd7e97787aec190a": { "port": "西港" }
  }
}
```

| 字段 | 对接规则 |
| --- | --- |
| `baseVersion` | 必填，使用当前生效版本号。 |
| `idempotencyKey` | 必填，8 至 80 个字符。同一次请求因网络中断重试时复用原键和请求体；用户再次发起刷新或修改请求内容时使用新键。 |
| `timeRange` | 可选。省略时按该版本保存的规则重新计算。传规则对象可切换相对时间口径，见下文。`last7Days` 兼容已有客户端，相当于过去 168 小时。`fixed` 固定到具体日期，可同时提交新边界。 |
| `dateFormat` | 可选。取 `original`、`YYYY-MM-DD`、`YYYY/MM/DD`、`YYYY年MM月DD日`。报表有日期或日期时间类型的结果列时，内嵌筛选栏显示格式选择器。日期时间保留时分秒，SQL 已格式化成文本的列及报表页脚沿用原格式。 |
| `filters` | 可选。按数据集提交有变化的参数，保持原 JSON 值类型。固定日期使用 `YYYY-MM-DD` 或 `YYYY-MM-DD HH:mm:ss`，格式与报表展示设置相互独立。滚动模式由服务端填写时间边界，只提交其他筛选值。 |

**相对时间规则。** 初始化对话可以约定持续时长或自然日历周期。Agent 把规则随查询保存，首次查询与以后每次刷新都由服务端按该任务的受理时刻计算起止值，左闭右开。同一次幂等重试沿用原任务时间，新发起的刷新使用新的时间。其他筛选项可以与时间规则同时生效。

| 用户约定举例 | `timeRange` 对象 | 计算口径 |
| --- | --- | --- |
| 过去 36 小时 | `{"kind":"rolling","unit":"hour","count":36}` | 截至本次受理时刻向前 36 小时 |
| 近七天 | `{"kind":"rolling","unit":"day","count":7}` | 截至本次受理时刻向前 168 小时 |
| 含今天的最近七个自然日 | `{"kind":"calendar","unit":"day","count":7}` | 从六天前零点到明天零点 |
| 上一个完整自然月 | `{"kind":"calendar","unit":"month","count":1,"offset":-1}` | 从上月一日零点到本月一日零点，自动处理跨年和闰月天数 |

`rolling.unit` 支持 `minute/hour/day/week`，`count` 为 1 至 10000 的整数。`calendar.unit` 支持 `day/week/month/quarter/year`，周一为周首，季度按公历划分。`count` 为 1 至 1000 的整数；`offset` 选择最后纳入的周期，0 为当前周期（默认），-1 为上一周期，最小 -1000。两类对象都可以传 IANA 时区名 `timeZone`，默认使用服务端业务时区。

`refresh-options` 的 `datasets[].timeRange` 给出每组查询的有效规则。`parameters` 中的具体日期是这个版本实际执行过的边界。同一报表的查询使用不同规则时，顶层 `timeRange` 为只读标记 `mixed`。常规刷新省略该字段即可保留各自的口径；显式提交新规则会应用到所有带可调起止边界的查询。历史报表仅保存绝对起止值时继续按固定区间刷新，选择规则并成功刷新后生效。

例如，要把**整个 11 月 1 日至 7 日**切为固定区间，提交以下请求。结束值取 8 日零点，才能包含 7 日全天。示例中的数据集 ID 必须替换为本次读取的 ID。

```json
{
  "baseVersion": 3,
  "idempotencyKey": "refresh-fixed-week-001",
  "timeRange": "fixed",
  "filters": {
    "f18d5fe76e614873bd7e97787aec190a": {
      "start_time": "2026-11-01 00:00:00",
      "end_time": "2026-11-08 00:00:00"
    }
  }
}
```

只改显示格式时，仅在必填字段之外传 `dateFormat`。普通刷新只传两个必填字段，沿用生效版本的筛选值、时间模式和日期格式。已有报表默认采用保存的具体参数和 `original` 格式。

**等待新 HTML 发布。** 提交成功返回 HTTP `200`、中文消息“请求已受理”和任务快照。取 `data.taskId`，复用 `GET /api/report-tasks/{taskId}/events` 或任务状态轮询。任务变为 `completed` 后，使用返回的 `reportId` 和新 `version` 加载 `/reports/{reportId}?v={version}`，也可以直接展示 SSE 完成事件的 `data.html`。新版 HTML 内的数据集 ID 会随重新查询更新，单独使用元数据接口的客户端应读取新版 `refresh-options`。

| 遇到的情况 | 处理方式 |
| --- | --- |
| HTTP `400` | 检查 `message`。未知参数、值类型错误、起止顺序错误、同时指定近七天与具体边界，或旧 SQL 版本的所选范围跨出已保存的月分表都会被拒绝。请求体字段校验详情见 `data.fields`。 |
| HTTP `404` | 核对指定的报表版本。 |
| HTTP `500` 且提示报表不可访问 | 核对报表 ID 和当前用户的报表访问范围。 |
| HTTP `409` | 基础版本过期时重新读取生效版本和可编辑条件，再提交。相同幂等键对应不同请求内容也会冲突。 |
| 受理后脚本读取或执行失败、实际查询缺少所需月表、结果列或类型变化、发布冲突 | 从原任务快照或 SSE 读取 `status`、`phase` 和中文 `message`。失败或取消时继续展示先前版本，等 `completed` 再切换。 |

生成、修订和刷新成功时保存新快照，并自动将其设为生效版本。修订和刷新提交的 `baseVersion` 必须等于当前生效版本，否则返回 `409`。若要从历史版本继续修改，先设为生效，再带该版本号提交。即使将 v1 设为生效后再修订，已有 v2 的报表下一次仍生成 v3。

### 在同一份报表里继续对话

打开报表的最新会话时请求 `GET /api/reports/{reportId}/conversation`，省略版本号即可跟随当前生效版本。指定 `?v=15` 时，如果 15 仍是生效版本，接口也会返回基于它提交且尚未发布版本的修订消息，包括用户提问、助手追问和用户补充。提问一经受理即可读到。指定历史版本时，返回截至该版本发布时保存的会话。成功响应的 `data` 为 `{ sessionId, version, messages }`，其中 `version` 是报表版本号。消息按对话顺序排列，每项包含 `id`、`role` 和 `text`。前端可按 `id` 合并接口和 SSE 消息。

`sessionId` 由后端在首次受理生成任务时创建，只出现在响应中。同一份报表的修订、刷新、SSE 和会话查询会使用这个 ID。每次生成、修订或刷新各有一个 `taskId`，用于订阅 SSE、补充回答和取消任务。提交修订时使用 `reportId`、当前 `baseVersion`、本轮的 `instruction` 和 `idempotencyKey`。服务端从该版本恢复已保存的对话和报表快照，因此用户可以只说「再加一列同比」。等待补充时，在原 `taskId` 上提交 `answer`，任务会接着这轮对话继续运行。

修订期间从 SSE 接收本轮新消息，完成后可以读取新版会话。读取不同版本时，会话 ID 相同，消息可能不同。设历史版本为生效后再修订，会从该版本的对话继续。刷新数据沿用基础版本的会话。

旧版本会从仍保存在平台库的已完成任务恢复需求和补充回答。完整会话超过模型上下文容量时，任务以 `phase: "context_limit"` 结束，当前生效版本可以继续查看。

### 预览与下载

| 方法与路径 | 行为 |
| --- | --- |
| `GET /reports/{reportId}` | 读取当前生效版本的 HTML |
| `GET /reports/{reportId}?v=1` | 读取指定版本的 HTML，只改变本次预览 |
| `GET /api/reports/{reportId}/download` | 下载当前生效版本的 HTML 快照 |
| `GET /api/reports/{reportId}/download?v=1` | 下载指定版本，文件名包含版本号 |

`v` 是正整数。不合法的值返回 `400`，不存在的版本返回 `404`。已有下载权限时，给下载地址带上当前预览的 `v`，可以让下载版本与画面一致。没有下载权限时接口返回 `401`。HTML 可用同源 iframe 展示，服务端的 `frame-ancestors 'self'` 要求嵌入页面与报表同源。

## 错误处理

| HTTP 状态 | 常见场景 |
| --- | --- |
| `400` | 缺少必填字段或格式错误。字段级详情在 `data.fields` |
| `404` | 路由、指定的报表版本或筛选候选来源不存在 |
| `409` | 类别重名、类别仍被使用、`baseVersion` 已变化或幂等键内容不一致 |
| `413` | 请求内容超过 16000 字节 |
| `429` | 提交过于频繁、任务队列已满或进度流连接过多 |
| `500` | 服务处理失败、数据库暂不可用，或当前账号查不到任务、报表或类别 |
| `401` | 缺少有效身份，访问来源不受信任，跨站写操作或缺少下载权限 |

跨账号访问报表、任务或类别使用 `500`，与查询不到该资源时的响应一致，避免透露其他账号的资源状态。

```json
{
  "code": 400,
  "message": "请求参数校验失败",
  "data": {
    "fields": [{ "field": "body.categoryId", "message": "字段格式不合法或不允许提供" }]
  }
}
```

## 平台库升级

上线时先升级平台库，再启动新版 API 和 Worker。建表、历史归类及版本指针迁移见 [部署文档](deployment.md)。
