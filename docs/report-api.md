# 报表页面 JSON API 对接文档

后端负责生成页面定义、执行各数据集的 SQL、保存版本，通过 HTTP 返回页面 JSON。独立前端项目持有模板、主题和组件实现，读取响应中的 `data`，按 `blocks[].kind` 选择自己的组件。使用 amis 的项目可在前端将这些业务块映射为 amis 组件。页面协议中的字段以及请求示例适用于任何前端框架。

分类和报表由已认证用户共享。用户可使用其他用户创建的分类生成报表，并在当前数据权限范围内查看、修订和发布报表。删除分类或报表由对应的创建者操作。`/api/report-tasks` 的列表、详情、进度和操作按提交人隔离。报表对话展示已保存版本的历史，进行中和未生成版本的修订消息仅对提交人可见。

## 页面 JSON 契约

已有报表请求 `GET /api/reports/{reportId}/data`，按生效编辑版本的默认筛选条件实时读取业务库。正式大屏用卡片的 `publishedVersion` 指定 `?v={publishedVersion}`。用户切换筛选时，向同一路径 POST 条件，直接用响应的 `data` 更新模板。以下示例包含一张指标卡。

```json
{
  "code": 200,
  "message": "查询成功",
  "data": {
    "schemaVersion": 1,
    "reportId": "r1",
    "version": 2,
    "generatedAt": "2026-11-21 12:00:00",
    "summary": "本报表展示报警总量、报警类型分布和每日变化趋势，可按区域和时间范围筛选。",
    "columnLabels": {"alarm_count": "报警条数"},
    "filters": {"datasets": [], "timeRange": "fixed", "dateFormat": "original"},
    "datasets": {
      "alarmCounts": {
        "columns": {"alarm_count": "integer"},
        "rows": [{"alarm_count": 7}],
        "returnedRows": 1,
        "truncated": false
      }
    },
    "blocks": [
      {"kind":"metric","title":"报警记录总条数","datasetId":"alarmCounts","y":"alarm_count","width":3,"unit":"条","value":"7","note":null,"statusColors":{}}
    ]
  }
}
```

**页面装配。** `schemaVersion` 是页面协议版本，`version` 是该页面快照的版本号。按 `blocks` 的数组顺序排版，`width` 是 12 栏布局中的建议占用栏数。每个组件通过 `page.datasets[block.datasetId]` 读取列定义和行数据，多个组件可以引用同一数据集。字段绑定使用原始列名，显示名称取 `page.columnLabels`，标题和摘要以文本展示。

| `block.kind` | 前端模板读取的内容 |
| --- | --- |
| `metric` | `value` 是已格式化的指标字符串或 `null`，`unit` 为可选单位；`note`、`noteUnit` 可作辅助说明。数值零应正常展示 |
| `table` | 行取绑定数据集的 `rows`；有 `block.columns` 时按指定列及其顺序展示，否则使用数据集的 `columns`。可选的 `statusField/statusColors` 用于状态标识 |
| `bar / horizontalBar / line / area / pie / donut / scatter / bubble / heatmap` | 图表数据非空时可直接使用服务端生成的 ECharts `option`；自有图表模板也可读取 `x/y`、按类型使用 `z/seriesField`，从绑定数据集取值。数据集为空时可以显示空态 |

`datasets` 是**数据集 ID 到查询结果的映射**，`returnedRows` 表示返回行数，`truncated` 表示结果已截断。`filters.datasets` 则是**可筛选数据集的参数定义数组**，用其中的 `datasetId` 与查询结果关联；为空时可隐藏筛选栏。`summary` 稳定说明报表主要展示的数据、维度、时间范围和筛选能力，不随实时数据值或筛选结果改写。`analysis` 为可选的内部展示设计记录，包含 `version/goal/queries/displayReason`。

## 独立前端使用 amis 渲染图表

推荐由独立前端使用百度 amis 的 `chart` 组件渲染 `blocks[].option`。服务端返回的 `option` 已经是完整的 ECharts 配置，前端不需要再安装一份 ECharts，也不需要调用 `echarts.init()` 或 `setOption()`；amis 的 `chart` 组件会使用其内部 ECharts 完成 Canvas 绘制。

本仓库当前使用 amis 6.13.0。独立前端应整体复制或按自己的构建方式安装同一版本，不能只复制 `sdk.js`。使用仓库内置静态文件时，至少保持以下目录结构，使 SDK 可以继续加载 `charts.js` 等分包：

```text
vendor/amis-6.13.0/
  sdk.css
  sdk.js
  charts.js
  rest.js
  iconfont.css
```

页面先加载 amis 资源，再挂载报表：

```html
<link rel="stylesheet" href="/vendor/amis-6.13.0/sdk.css">
<script src="/vendor/amis-6.13.0/sdk.js"></script>
<div id="report-view"></div>
```

接口返回的 `data` 是本项目的报表页面协议，不是可以原样传入 `amis.embed()` 的 amis Schema。前端需要按 `blocks[].kind` 做一次组件映射。图表块的最小映射如下：

```javascript
function chartSchema(block) {
  return {
    type: "panel",
    title: block.title,
    className: `span-${block.width}`,
    body: [
      {
        type: "chart",
        height: 300,
        config: block.option
      }
    ]
  };
}

const page = response.data;
const schema = {
  type: "page",
  body: page.blocks.map(block => {
    if (["bar", "horizontalBar", "line", "area", "pie", "donut", "scatter", "bubble", "heatmap"].includes(block.kind)) {
      return chartSchema(block);
    }
    // metric 和 table 按“页面 JSON 契约”读取绑定数据集后转换为 amis 组件。
  }).filter(Boolean)
};

const amis = amisRequire("amis/embed");
amis.embed("#report-view", schema);
```

也可以直接复用本仓库 `web/report-renderer.js` 中的 `buildReportView()` 和 `mountReport()`。该实现已经处理指标卡、表格、图表、空数据、筛选控件、12 栏宽度、日期格式和大屏样式。独立前端需要为它提供两个适配函数：

```javascript
const instance = mountReport(document.querySelector("#report-view"), response.data, {
  choices: async (datasetId, parameter, search) => {
    const query = new URLSearchParams({
      v: response.data.version,
      datasetId,
      parameter,
      search
    });
    const result = await request(`/api/reports/${response.data.reportId}/filter-choices?${query}`);
    return result.rows;
  },
  refresh: async changes => {
    const result = await request(`/api/reports/${response.data.reportId}/data`, {
      method: "POST",
      body: JSON.stringify({baseVersion: response.data.version, ...changes})
    });
    instance.updateReport(result.data);
  }
});
```

独立前端的接入顺序为：

1. 通过同源网关请求 `GET /api/reports/{reportId}/data?v={version}`。
2. 读取统一响应体中的 `data`。
3. 将 `metric`、`table` 和各类图表块映射为 amis 组件；图表直接把 `block.option` 交给 amis `chart`。
4. 将生成的 amis Schema 挂载到页面。
5. 筛选后调用 `POST /api/reports/{reportId}/data`，用返回的新 `data` 整体更新报表。

如果独立前端不使用 amis，才需要自行引入 ECharts，并把 `block.option` 传给自己的 ECharts 实例。需要中国地图、世界地图等额外地图数据时，从 amis 内部取得 ECharts 后注册地图，避免加载第二份 ECharts：

```javascript
window.echarts = amisRequire("echarts");
```

## 先选调用方式

| 用户操作 | 调用入口 | 返回结果与版本影响 |
| --- | --- | --- |
| 打开或重新加载报表 | `GET /api/reports/{reportId}/data?v={version}` | 用该版本默认条件查询最新数据，省略 `v` 使用当前生效编辑版本 |
| 切换地区、时间或重新查询 | `POST /api/reports/{reportId}/data` | 用本次条件查询最新数据，直接返回同一版本的展示 JSON |
| 创建报表 | `POST /api/report-tasks` | 返回生成任务。完成后取得报表 ID 和可预览版本号 |
| 增删图表、改变指标口径、增加筛选项 | `POST /api/reports/{reportId}/revisions` | 返回同一报表会话的修订任务。成功后保存新编辑版本 |
| 用户确认看板名称并发布 | `PUT /api/reports/{reportId}/publication` | 同步保存名称、简介和用户选定的版本 |
| 删除报表 | `DELETE /api/reports/{reportId}` | 删除报表及其全部版本、任务、对话和不再被引用的脚本 |

生成或修订完成后，从任务 `result` 取 `reportId` 和 `version`，请求 `/data?v={version}`。即使页面没有筛选控件，后端也会执行该版本保存的 SQL。业务库发生变化后，再次请求即可取得新值。

旧版 `/preview`、`/refresh`、`/refresh-options` 已移除。接入方统一使用 `/data` 获取展示数据和筛选项，直接消费响应的 `data`。

制作过程中的任务状态、并行查询和追问走同一条 SSE 连接，订阅方式见 [Agent 事件与断线恢复](#v2-事件与断线恢复)。

## 身份、响应与标识

前端可独立构建和部署。浏览器通过前端域名下的 API 网关访问报表服务，可信反向代理根据已登录用户设置 `user_id`。普通 HTTP 与 SSE 使用相同的代理前缀和身份，写请求采用 `Content-Type: application/json`。`GET /api/identity` 返回以下对象。

```json
{"code":200,"message":"操作成功","data":{"userId":"alice","canDownload":true}}
```

普通业务接口使用 `data`，空结果为 `data: null`。列表直接使用顶层 `rows`，例如 `{"code":200,"message":"查询成功","rows":[]}`。当前报表、版本、类别和候选列表均不返回分页总数。成功和失败都返回中文 `message`，数字 `code` 与 HTTP 状态一致。SSE 每帧的 `data:` 也包含这一层响应体。

| 标识 | 用途 |
| --- | --- |
| `categoryId` | 报表归属类别，创建任务必填，从类别接口获取 |
| `taskId` | 一次生成或修订。订阅进度、回答和取消使用它 |
| `sessionId` | 服务端分配，同一报表跨修订沿用 |
| `reportId`、`version` | 定位一份已保存的报表快照。读取用查询参数 `v`，修订用 `baseVersion` |
| `datasetId` | 当前版本内用于绑定组件、筛选条件和候选项。切换版本后从新快照重新取值 |

## 创建任务与继续修改

先调用 `GET /api/report-categories`，取 `rows[].categoryId`。若列表为空，调用 `POST /api/report-categories` 创建类别。下列示例中的 ID 需替换为当前账号实际返回的值。

**创建** · `POST /api/report-tasks`

```json
{
  "categoryId": "a8f3d9c74c204223b29e354ed66c28a1",
  "instruction": "统计最近三天的报警记录总条数，允许自选起止时间。",
  "idempotencyKey": "alarm-create-20261121-01"
}
```

成功响应中的 `data` 是任务快照。以下为字段节选，受理后状态可能很快从排队变为运行。

```json
{"code":200,"message":"请求已受理","data":{"taskId":"t1","sessionId":"s1","status":"queued"}}
```

**同一会话修订** · `POST /api/reports/{reportId}/revisions`

```json
{
  "baseVersion": 2,
  "instruction": "保留总数卡，再加一张按报警类型比较条数的柱状图，沿用时间筛选。",
  "idempotencyKey": "alarm-revise-20261121-01"
}
```

`instruction` 为 1–4000 字符。创建和修订需要 8–80 字符的 `idempotencyKey`。同一次操作遇到网络超时，重试时复用原键和原请求体，以找回同一任务。新的操作用新键。同一键对应不同内容返回 `409`。

| 操作 | 方法与路径 | 请求或响应 |
| --- | --- | --- |
| 查询进行中的报表任务 | `GET /api/report-tasks` | 按当前账号和数据权限返回顶层 `rows`，按创建时间降序排列。包含 `queued/running/waiting_input` 任务的 `taskId/kind/status/createdAt/createdAtEpoch/instruction/reportId/baseVersion/categoryId`。生成任务的 `reportId/baseVersion` 为 `null`，点击后可用 `taskId` 读取任务快照并订阅。 |
| 读取任务 | `GET /api/report-tasks/{taskId}?eventVersion=2` | `data` 为任务、活动、消息和结果引用的快照 |
| 订阅任务 | `GET /api/report-tasks/{taskId}/events?eventVersion=2` | `text/event-stream` |
| 回答追问 | `POST /api/report-tasks/{taskId}/answer` | `{"answer":"按报警发生时间统计"}`，1–2000 字符；继续追踪原任务 |
| 取消任务 | `POST /api/report-tasks/{taskId}/cancel` | 可发送 `{}`；运行中的任务先确认取消请求，再由 Worker 确认终态 |
| 恢复报表会话 | `GET /api/reports/{reportId}/conversation?v={version}` | `data: {sessionId, version, messages}`，消息含 `id/role/text`。生效版本可含尚未发布的修订消息，历史版本返回其保存的会话 |

### v2 事件与断线恢复

新接入显式传 `eventVersion=2`。创建、修订、回答和取消的 POST 返回默认任务快照；前端使用其中的 `taskId` 获取 v2 快照或直接订阅 v2 流。**省略游标**会先收到最新快照。若已读取 v2 快照，以其 `eventId` 作为 `cursor` 订阅增量。

订阅地址为 `GET /api/report-tasks/{taskId}/events?eventVersion=2`。浏览器按外层事件名 `snapshot`、`progress`、`heartbeat`、`unavailable` 注册监听。业务事件名位于 `progress` 的 JSON 内。推送粒度为一条已保存的业务消息或一次实际状态变化；追问和答复通过 `item.text` 整条送达，模型内部推理和逐 token 文本不在公开协议中。后端会公开正在执行的阶段、计划、Agent、工具名称和查询活动，但不会发送工具参数、SQL、工具返回值、模型提示词或内部推理内容。

| SSE 外层事件 | 前端处理 |
| --- | --- |
| `snapshot` | 从响应体的 `data` 读取 `status`、`activities`、`messages`、`history` 和 `eventId`。活动和消息覆盖整次任务，任务时间线最多 20 条 |
| `progress` | 按内部 `data.type` 分发，下表列出三种业务事件 |
| `heartbeat` | 表示连接在线，并携带当前 `status/phase`。连接建立后可能立即收到一帧，之后运行中的任务约每 10 秒发送一次；可用 `serverTimeEpoch` 计算时钟差。模型提供真实 usage 时还会携带 `modelMetrics` |
| `unavailable` | 展示外层中文 `message`。`data.retryable=true` 时可重连，访问失效时停止订阅 |

| `progress` 的 `data.type` | 业务字段与界面动作 |
| --- | --- |
| `task.updated` | 更新顶部 `status/phase/message/detail`。排队原因见 `queueReason`，取消中见 `cancelRequested`。完成时读取 `result.reportId`、`result.version` |
| `activity.updated` | 按 `activity.activityId` 原位更新卡片，同一活动会从排队或运行更新到终态；同一批或父子活动按 `parentActivityId` 归组。显示 `kind/title/status/detail/startedAt/finishedAt`，查询成功时可带 `returnedRows/truncated` |
| `message.upserted` | 按 `item.id` 合并消息，显示 `role/text`。`kind` 可为 `instruction`、`clarification`、`answer`、`report` |

`activity.kind` 表示后端当前公开的工作类型：

| `activity.kind` | 字段与前端展示 |
| --- | --- |
| `plan` | 一项报表计划。显示 `title/detail/status`；`capability` 表示数据准备、展示探索、筛选验证、最终审阅或发布，`agent` 表示负责人 |
| `agent` | 一次实际子 Agent 执行。显示 `title/detail/status`；`agent` 可为 `planner/schema/display/validation/review` |
| `tool` | 一次受控工具调用。显示 `title/detail/status` 和 `tool`。服务端只发送工具函数名称，不发送调用参数、SQL或返回值 |
| `query` | 一项查询验证。显示标题、状态和尝试次数；成功时显示 `returnedRows/truncated`，失败后可以使用同一活动 ID 增加 `attempt` 重试 |

前端可以把 `task.updated` 作为顶部阶段，把 `plan` 作为任务清单，把 `agent/tool/query` 作为实时执行明细。收到相同 `activityId` 时替换原卡片，不要追加重复卡片。规划内容采用服务端固定的安全标题与说明，不包含模型生成的 SQL 或工具参数。

工具活动示例：

```text
event: progress
data: {"code":200,"message":"状态更新","data":{"schemaVersion":2,"type":"activity.updated","sessionId":"s1","taskId":"t1","eventId":1841,"occurredAt":"2026-11-22T22:00:00+08:00","activity":{"activityId":"tool1","kind":"tool","title":"调用工具：explore_sql_batch","tool":"explore_sql_batch","status":"running","attempt":1,"detail":"工具正在处理当前步骤。","startedAt":1795356000.1}}}
```

这里不会出现 `args`、`kwargs`、`sql`、`parameters` 或工具结果字段。前端不应尝试从事件恢复这些内容。

一条已完成查询的线级示例。浏览器用 `addEventListener("progress", …)` 接收，`JSON.parse(event.data).data` 即为业务事件。

```text
id: 1842
event: progress
data: {"code":200,"message":"状态更新","data":{"schemaVersion":2,"type":"activity.updated","sessionId":"s1","taskId":"t1","eventId":1842,"occurredAt":"2026-11-21T15:04:10+08:00","activity":{"activityId":"a2","parentActivityId":"b1","kind":"query","title":"按报警类型统计条数","status":"succeeded","attempt":1,"returnedRows":5,"truncated":false}}}
```

heartbeat 示例：

```text
event: heartbeat
data: {"code":200,"message":"连接正常","data":{"taskId":"t1","sessionId":"s1","status":"running","phase":"model_stream","serverTime":"2026-11-22 22:00:10","serverTimeEpoch":1795356010.0,"modelMetrics":{"call":2,"state":"streaming","inputTokens":1800,"outputTokens":320,"tokensPerSecond":42.7,"elapsedSeconds":7.5,"firstChunkMs":680,"updatedAt":1795356010.0}}}
```

`modelMetrics` 字段含义：

| 字段 | 含义 |
| --- | --- |
| `call` | 当前任务中的本轮模型调用序号 |
| `state` | `waiting`、`streaming`、`completed` 或 `failed` |
| `inputTokens/outputTokens` | 模型服务返回的真实 usage；服务未返回时省略 |
| `tokensPerSecond` | `outputTokens` 除以实际流式生成耗时后的平均速度；服务未返回 usage 时省略，不能用它判断业务处理进度 |
| `elapsedSeconds` | 用于计算本轮平均生成速度的秒数 |
| `firstChunkMs` | 发起模型请求到收到首个响应片段的毫秒数 |
| `updatedAt` | 指标在后端更新时的 Unix 秒 |

部分兼容模型服务只在响应流结束时返回 usage，这种情况下流式生成期间 heartbeat 只有 `call/state/firstChunkMs`，本轮结束后才出现 token 数和 `tokensPerSecond`。前端应把 token 速度作为可选运行指标，字段缺失时继续显示 `phase` 和活动状态。

- 任务状态有 `queued`、`running`、`waiting_input`、`completed`、`failed` 和 `cancelled`。`waiting_input` 时显示 `clarification` 或追问消息；如果暂停了订阅，回答后用原任务 ID 重新读取快照。排队时直接展示后端中文说明。`phase` 用于说明当前进展，各次任务可经过不同阶段。
- 活动状态有 `queued/running/succeeded/failed/cancelled`。活动失败后任务仍可以继续，例如某次查询或子 Agent失败后由主 Agent调整方案。任务 `completed` 后读取 `GET /api/reports/{result.reportId}/data?v={result.version}`。修订失败或取消时仍可按原版本取数。
- 游标按任务保存。编号是事件表序号，允许跳号。原生 EventSource 重连使用 `Last-Event-ID`，其优先级高于 `cursor`；手动重连可带 `&cursor={eventId}`，从头回放用 `&cursor=0`。断线期间可轮询 v2 任务接口。忽略旧快照、重复增量和其他任务的帧；完成增量与最后快照可能共用游标，同一版本只打开一次。终态后调用 `EventSource.close()`。
- `occurredAt` 为带时区的 ISO 8601 字符串。活动 `startedAt/finishedAt` 为 Unix 秒。任务 `createdAt/phaseStartedAt/serverTime` 使用业务时区展示，并附同名加 `Epoch` 的秒值。默认业务时区为 `Asia/Shanghai`。
- **v1 兼容**：任务和事件 GET 省略 `eventVersion` 时使用 v1。v1 从 `conversationMessage` 取消息，每条 SSE 连接的首个完成帧可以携带 `report` 和 `reportUrl`。v2 使用版本引用获取展示 JSON。旧任务可回放已有阶段和消息。

#### 两条实际任务的交互顺序

| 场景 | 发布到前端的关键变化 | 前端动作 |
| --- | --- | --- |
| 两个维度并行查询并生成页面 | 两个不同的 `activityId` 各经历 `queued → running → succeeded`，共产生 6 次活动更新。随后收到 `kind=report` 的助手消息和 `status=completed` 的任务更新 | 用同一个 `parentActivityId` 分组，每张卡按自己的 ID 更新。完成时用 `result` 读取该版本的页面 JSON |
| 追问、回答后取消 | 先收到 `message.upserted`（`item.kind=clarification`）和 `waiting_input`；回答后收到 `item.kind=answer`，原任务重新排队。取消后先收到 `phase=cancelling`，最终收到 `status=cancelled` | 追问按消息 ID 展示一次，输入框由任务状态控制。用户的回答和取消分别 POST 到原任务的 `/answer`、`/cancel`。收到取消终态后关闭连接，保留当前报表 |

## 按已有筛选条件刷新

从 `/data` 响应的 `data.filters` 读取筛选配置。`datasets[]` 中的每个对象对应一组可调参数，空数组表示没有可调项。以下是一组时间参数的示例。

```json
{
  "datasetId": "alarmCounts",
  "parameters": {"start_dt":"2026-11-18 12:00:00","end_dt":"2026-11-21 12:00:00"},
  "labels": {"start_dt":"开始时间","end_dt":"结束时间"},
  "timeBounds": ["start_dt","end_dt"],
  "timeRange": {"kind":"rolling","unit":"day","count":3},
  "choiceParameters": []
}
```

- `parameters` 是该版本的当前值。`fields` 存在时给出 `label/type/default/multiple/required`。按 `string/integer/number/boolean/date` 提交原 JSON 类型，可选单值用 `null` 清空，多选用数组，最多 100 项，清空用 `[]`。
- `controls` 存在时，从 `datasetId` 取字段定义，按 `targets` 关联数据集。`widget` 为 `input/select/searchSelect/hidden`。`onlyControls=true` 时只显示列出的可见控件。没有布局配置的版本可按各组参数生成控件。
- `timeControl` 存在时，前端渲染一个日期或日期时间范围组件。`widget` 为 `dateRange` 或 `datetimeRange`，`bindings` 给出每个目标数据集的开始、结束参数和值。`presets` 默认返回“昨天、最近3天、最近7天”；用户明确要求时，报表可从“上周、这个月、上个月、上个季度”中追加。前端选择快捷项后计算具体起止值，并按 `submitMode=fixed` 将这些值写入各绑定数据集的 `filters`；快捷项不会调用 Agent或创建新版本。
- 只有 `choiceParameters` 中的字段可请求 `GET /api/reports/{reportId}/filter-choices?v={version}&datasetId={datasetId}&parameter={name}&search={keyword}`。前三个查询参数必填，`search` 可省略，最长 100 字符。对参数进行 URL 编码。展示 `rows[].label`，提交 `rows[].value`。普通下拉可返回完整候选；带关键词或搜索型下拉最多返回 50 项。

时间范围控件示例：

```json
{
  "widget": "datetimeRange",
  "label": "时间范围",
  "valueFormat": "YYYY-MM-DD HH:mm:ss",
  "timeZone": "Asia/Shanghai",
  "endExclusive": true,
  "submitMode": "fixed",
  "selectedPreset": "last3Days",
  "value": {"start":"2026-11-18 12:00:00","end":"2026-11-21 12:00:00"},
  "bindings": [
    {
      "datasetId": "alarmCounts",
      "startParameter": "start_dt",
      "endParameter": "end_dt",
      "startLabel": "开始时间",
      "endLabel": "结束时间",
      "startValue": "2026-11-18 12:00:00",
      "endValue": "2026-11-21 12:00:00"
    }
  ],
  "presets": [
    {"key":"yesterday","label":"昨天","rule":{"kind":"calendar","unit":"day","count":1,"offset":-1}},
    {"key":"last3Days","label":"最近3天","rule":{"kind":"rolling","unit":"day","count":3}},
    {"key":"last7Days","label":"最近7天","rule":{"kind":"rolling","unit":"day","count":7}}
  ]
}
```

`selectedPreset` 是首次加载时默认选中的快捷项。用户切换快捷项后，当前选中状态由前端本地保存；每次自动刷新按该快捷规则和当前时刻重新计算起止值，不能复用上一次请求的旧时间。`value` 是各绑定数据集当前起止值相同时的组件初始值，不一致时为 `null`。`timeZone` 是快捷范围计算使用的 IANA 业务时区。模板渲染 `timeControl` 后不要再重复渲染其 `bindings` 中的单个开始、结束字段。`rule` 只用于前端计算起止时间。例如“最近7天”由前端计算为当前时刻向前 168 小时；“上周”按 `timeZone` 计算上一完整自然周。提交时只使用计算后的明确时间值：

```json
{
  "baseVersion": 2,
  "timeRange": "fixed",
  "filters": {
    "alarmCounts": {
      "start_dt": "2026-11-16 12:00:00",
      "end_dt": "2026-11-23 12:00:00"
    }
  }
}
```

`POST /api/reports/{reportId}/data` 接受 `baseVersion`、`filters`、`timeRange` 和 `dateFormat`。传首次 GET 返回的 `data.version` 可以固定页面使用的定义，也可以指定历史版本。省略 `baseVersion` 使用请求时的生效编辑版本。`{}` 按该版本默认条件重新查询。成功响应的 `data` 包含本次的 `blocks`、`datasets`、`filters` 和 `summary`。

```json
{"baseVersion":2,"timeRange":{"kind":"rolling","unit":"day","count":3}}
```

每次 POST 都从指定版本的默认条件出发。宿主应累计本次页面已应用的筛选，例如先选地区、再改时间时，第二次请求也要带上已选地区。切换到相对范围时，从 `filters` 中移除手工起止值，保留其他筛选。`dateFormat` 只控制显示，可取 `original`、`YYYY-MM-DD`、`YYYY/MM/DD` 或 `YYYY年MM月DD日`。

以下请求查询 11 月 1 日至 7 日全天。`alarmCounts` 替换为该版本实际的 `datasetId`。

```json
{
  "baseVersion": 2,
  "timeRange": "fixed",
  "filters": {"alarmCounts":{"start_dt":"2026-11-01 00:00:00","end_dt":"2026-11-08 00:00:00"}}
}
```

筛选值仅对当次请求生效，查询不会创建任务、版本或对话消息。查询失败直接返回 HTTP 错误和中文 `message`。要改变后续使用的报表定义，例如新增筛选字段、修改默认条件或指标算法，提交自然语言修订。

### 时间范围与多表绑定

| 用户选择 | `timeRange` | 查询边界 |
| --- | --- | --- |
| 近三天，过去 72 小时 | `{"kind":"rolling","unit":"day","count":3}` | 当前时刻向前 72 小时 |
| 含今天的三个自然日 | `{"kind":"calendar","unit":"day","count":3,"offset":0}` | 业务时区前天零点至明天零点 |
| 截至昨天的三个完整自然日 | `{"kind":"calendar","unit":"day","count":3,"offset":-1}` | 三天前零点至今天零点 |
| 指定起止 | `"fixed"` | 用 `filters` 传各数据集的具体边界，含起点、不含终点 |

`rolling.unit` 支持 `minute/hour/day/week`，`count` 为 1–10000 的整数。`calendar.unit` 支持 `day/week/month/quarter/year`，`count` 为 1–1000，`offset` 为 -1000 至 0，周一为周首。两种规则均可指定 IANA `timeZone`。`last7Days` 为兼容写法，等价于过去 168 小时。

**同一个控件可以过滤不同表。** 前端提交一个报表级 `timeRange`；后端按同一基准时刻计算，再分别绑定到各查询的 `timeBounds[0]`、`timeBounds[1]`。各数据集可使用不同的参数名、时间字段和 SQL。切换固定范围时，按每组返回的参数名和数据集 ID 填写起止值。没有时间边界的数据集沿用自身条件。如果各组保存了不同规则，顶层可能显示 `mixed`，沿用各自规则时省略 `timeRange`。

**字段格式由查询处理。** 原生 MySQL `DATETIME/TIMESTAMP` 可直接比较。对于报警表中 `yyyyMMddHHmmss` 文本，已支持在绑定参数上使用 `DATE_FORMAT` 与原列比较。前端统一传规则或标准日期时间字符串。斜杠日期文本以及 Unix 秒、毫秒时间戳目前没有通用的时间边界转换，接新表时需确认实际存储格式和业务时间含义。

生成按任务受理时刻计算相对时间，`GET /data` 和 `POST /data` 均按本次请求的时刻计算。打开大屏只需一次 GET。持续展示时，可按 `data.nextDayRefreshSeconds` 安排下一次跨日查询，并提交页面当前的筛选条件。切换到固定范围时清除该定时器。

## 类别、版本与下载

| 方法与路径 | 请求或返回 |
| --- | --- |
| `GET /api/report-categories` | 顶层 `rows: [{categoryId,name}]`，按名称排序 |
| `POST /api/report-categories` | `{"name":"报警统计"}`，返回 `data: {categoryId,name}` |
| `PUT /api/report-categories/{categoryId}` | 同创建的请求体，返回改名后的类别 |
| `DELETE /api/report-categories/{categoryId}` | 成功返回 `data: null`。类别仍被报表或未结束的生成任务使用时返回 `409` |
| `PUT /api/reports/{reportId}/category` | `{"categoryId":"目标类别ID"}`，成功返回 `data: null` |
| `GET /api/reports` | 顶层 `rows: [{reportId,name,version,publishedVersion,updated,categoryId,categoryName}]`，按更新时间倒序返回最近 100 条。`version` 为当前编辑版本，首次发布前 `name` 和 `publishedVersion` 为 `null` |
| `GET /api/reports/{reportId}/versions` | 顶层 `rows: [{version,active}]`，版本号降序 |
| `PUT /api/reports/{reportId}/active-version` | `{"version":2}`，成功返回 `data: null` |
| `GET /api/reports/{reportId}/view?v={version}`、`GET /reports/{reportId}?v={version}` | 兼容旧展示链接，和 `GET /data` 一样重新查库 |
| `GET /api/reports/{reportId}/download?v={version}` | 需要 `canDownload`。按该版本默认条件实时查库，返回统一 JSON 响应及附件文件名 |
| `DELETE /api/reports/{reportId}` | 删除完整报表，成功返回 `{"code":200,"message":"删除成功","data":null}` |

类别名称去掉首尾空白后为 1–80 字符，同一账号内唯一。类别 ID 为 32 位小写十六进制。生成或修订成功后，新版本自动成为生效编辑版本。按历史版本取数只需指定版本号。要基于历史版本继续修订，先切换生效编辑版本，再以其编号提交修订。

### 删除报表

前端在用户确认删除后调用 `DELETE /api/reports/{reportId}`。后端在一个数据库事务中删除报表主记录、发布版本指针、全部版本、生成和修订任务、对话消息、SSE 事件、临时数据集及幂等请求键。版本、任务或临时数据中引用的 SQL/Python 脚本会一并清理；同一个内容寻址脚本仍被其他报表或任务引用时保留，避免影响其他报表。

报表存在 `queued`、`running` 或 `waiting_input` 任务时返回 HTTP `409`，前端应提示用户等待任务结束，或先调用对应任务的取消接口并在任务进入 `cancelled` 后重试删除。删除成功后，从本地报表列表和已发布列表中移除该项；如果当前页面正在查看该报表，清空当前报表、版本和会话状态并返回列表页。此后访问该报表的 `/data`、`/versions`、`/conversation`、发布信息和下载接口都会失败。

## 发布弹窗与已发布列表

1. 打开发布弹窗时调用 `GET /api/reports/{reportId}/publication`。用 `data.name` 和 `data.description` 回填输入框，保存当时读到的 `data.publishedVersion`。首次发布前这三个值依次为 `null`、`""`、`null`。
2. 点击确认时调用 `PUT /api/reports/{reportId}/publication`。`version` 传用户正在预览的版本，`expectedPublishedVersion` 必传，取第 1 步读到的值。名称去首尾空白后为 1–80 字符，简介最多 200 字符。省略简介沿用原值，传空串清空。仅改名时两个版本字段都传当前已发布版本。

```json
{"name":"近三天报警统计","description":"按报警发生时间统计","version":2,"expectedPublishedVersion":null}
```

成功响应如下。相同提交可重试。若另一窗口已发布不同版本且本次目标与当前记录不同，接口返回 HTTP `409`，前端保留用户输入、重新读取发布信息并提示确认。目标版本不存在返回 `404`。

```json
{"code":200,"message":"发布成功","data":{"reportId":"r1","name":"近三天报警统计","description":"按报警发生时间统计","publishedVersion":2}}
```

3. 发布成功后重新请求 `GET /api/report-publications`。可选参数 `keyword` 按名称或简介做字面包含匹配。结果按分类分组，只含当前身份可访问的已发布看板，无匹配返回顶层 `rows: []`。

```json
{"code":200,"message":"查询成功","rows":[{"categoryId":"c1","categoryName":"报警统计","reports":[{"reportId":"r1","name":"近三天报警统计","description":"按报警发生时间统计","publishedVersion":2}]}]}
```

4. 列表和大屏标题使用卡片的 `name`，同名卡片用 `reportId` 区分。打开大屏请求 `GET /api/reports/{reportId}/data?v={publishedVersion}`，筛选时将同一版本传给 `POST /api/reports/{reportId}/data` 的 `baseVersion`。大屏的布局和查询定义随发布版本变化，行数据每次请求都按业务库现值计算。

## 错误与重试

| HTTP / `code` | 场景与处理 |
| --- | --- |
| `400` | 参数缺失、未知字段、筛选值类型或时间范围无效。请求模型校验详情在 `data.fields`，普通业务校验读取 `message` |
| `401` | 身份缺失、代理来源不可信、跨站写操作或无下载权限 |
| `404` | 路由、指定版本或候选来源不存在 |
| `409` | 基础版本过期、幂等键内容冲突、类别重名或仍被使用、报表存在未结束任务、任务当前状态不允许回答。依据中文说明处理 |
| `413` | 请求体超过 16000 字节 |
| `429` | 任务或实时查询并发已满、请求过频或 SSE 连接过多。每账号最多同时保有 3 条进度流，离开页面时释放连接 |
| `500` | 数据库或服务异常，或当前身份查不到任务、报表或类别。检查 `message`、ID 和身份 |

```json
{"code":400,"message":"请求参数校验失败","data":{"fields":[{"field":"body.categoryId","message":"字段格式不合法或不允许提供"}]}}
```

HTTP `200` 表示提交已受理或读取成功。执行 SQL、模型调用或保存编辑版本时发生的异步失败，通过任务 `status=failed` 和中文说明呈现；宿主继续显示最近一次成功发布的版本。运行环境、代理和平台库升级步骤见[部署文档](deployment.md)。
