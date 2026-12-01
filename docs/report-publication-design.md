# 看板名称、手动发布与已发布列表

适用场景：用户在独立前端预览 Agent 生成的报表，填写名称，点击「发布」后，大屏使用该名称和用户确认的版本。名称属于整份报表，组件标题仍由页面 JSON 的 `blocks[].title` 表达。

## 现状与发布时机

生成或修订成功后，后端保存版本并更新 `reports.active_version`。任务的 `completed` 表示该版本可预览。点击发布才会保存用户填写的名称，并将大屏指向 `published_version`。例如已发布第 2 版，Agent 生成第 3 版后，编辑器可以预览第 3 版，大屏继续展示第 2 版，直到用户再次发布。

## 前端交互

1. 任务完成后，编辑器按 SSE 返回的报表 ID 和版本读取页面 JSON，允许用户继续修改或点击「发布」。
2. 发布弹窗显示本次预览的版本、所属分类、「看板名称」（必填）和「列表简介」（选填）。名称和简介由用户填写；再次发布预填上次保存的值，可直接沿用。输入中的文案保留在表单状态，任务事件和预览更新不覆盖用户输入。所属分类沿用报表现有类别。
3. 提交时锁定弹窗所显示的报表 ID、版本和名称。服务端成功后再更新列表标题和已发布版本。取消弹窗不改变发布状态；提交失败保留输入。

## 发布接口

**`PUT /api/reports/{reportId}/publication`** 在一个事务中保存名称和发布版本。请求中的 `version` 取自用户确认的页面。后端校验账号权限及该版本归属，直接引用已保存的版本快照。发布操作同步返回，不执行 Agent、SQL 或生成新版本。

```json
{"name":"渔船报警近三天统计","description":"查看最近三天的报警总量，可切换统计时间范围。","version":3,"expectedPublishedVersion":2}
```

`expectedPublishedVersion` 是打开弹窗时读到的已发布版本，首次发布传 `null`。若目标名称、简介及版本已与当前发布记录一致，重复提交返回成功。若另一人已发布了不同版本则返回 `409`，由前端保留输入、展示当前发布版本并让用户重新确认。同一版本上单改文案采用最后一次成功保存的值。首次省略 `description` 时使用空字符串；再次发布省略时沿用原简介，显式传空字符串可清空。

```json
{"code":200,"message":"发布成功","data":{"reportId":"r1","name":"渔船报警近三天统计","description":"查看最近三天的报警总量，可切换统计时间范围。","publishedVersion":3}}
```

**`GET /api/reports/{reportId}/publication`** 返回与发布成功响应相同的 `data`。已有报表尚未发布时，返回 `200`，其中 `name` 和 `publishedVersion` 均为 `null`。编辑器可据此初始化弹窗。正式大屏用 `name` 展示标题，用 `publishedVersion` 请求现有 `GET /api/reports/{reportId}/data?v={publishedVersion}` 取得页面 JSON。未发布时展示「尚未发布」。带相对时间或临时筛选的查询继续调用现有 `POST /data`，`baseVersion` 使用已发布版本。名称保存在报表级记录，历史页面快照无需重写。

**现有 `GET /api/reports`** 的每条 `rows[]` 增加 `name` 和 `publishedVersion`，保留 `version` 表示当前编辑版本。前端据此展示「未发布」「已发布」或「当前编辑版本与发布版本不同」。查看指定历史版本继续使用现有 `GET /data?v=…`。

## 看板名称的存储与读写

用户确认的看板名称保存在平台 MySQL 的 `reports.name`，一份报表一条记录，以 `reports.id` 为主键。分类名已有 `report_categories.name`，通过 `reports.owner + category_id` 关联；单张图的标题仍在相应版本的 `blocks[].title`。三个名称各有独立的取值来源。

新安装通过建表脚本创建以下字段和约束。已有平台库执行 `python -m server.manage init-db` 时按需补齐。

```sql
ALTER TABLE reports
  ADD COLUMN name VARCHAR(80) NULL,
  ADD COLUMN description VARCHAR(200) NOT NULL DEFAULT '',
  ADD COLUMN published_version INT NULL,
  ADD CONSTRAINT reports_published_version_fk
    FOREIGN KEY (id, published_version) REFERENCES versions (report_id, version);
```

| 操作 | 写入和读取规则 |
| --- | --- |
| 生成或继续编辑 | 初次生成时 `name`、`published_version` 为 `NULL`。Worker 按原流程保存版本并维护 `active_version`。后续修订、试查和筛选刷新均沿用已保存的名称 |
| 点击发布 | 按当前账号、权限范围和报表 ID 读取并锁定 `reports` 行；校验名称去首尾空白后为 1–80 字符、目标版本属于该报表，并处理上文约定的重复提交及版本冲突。在同一事务更新 `name`、`description` 和 `published_version`，提交后返回数据库保存的值 |
| 只改名称 | 使用同一发布接口，`version` 和 `expectedPublishedVersion` 均传当前已发布版本。只更新变更的文案，报表 ID、分类、版本号和现有页面链接保持有效 |
| 列表、搜索与大屏标题 | 已发布列表在账号和权限范围内筛选 `published_version IS NOT NULL`，卡片标题及名称搜索直接使用 `reports.name`。大屏标题读取同一字段，页面内容按已发布版本读取。渲染标题时使用普通文本 |

例如，用户把第 3 版发布为「风力海况实况」后，记录为 `name='风力海况实况', active_version=3, published_version=3`。Agent 生成第 4 版草稿时只把 `active_version` 更新为 4。用户将第 4 版改名为「重点渔区海况」并发布，原记录更新为 `name='重点渔区海况', active_version=4, published_version=4`。列表仍只有一张卡。

名称允许重复，卡片选中、链接及接口请求一律用 `reportId`。本方案保存当前正式名称；历史版本保留自己的页面内容和组件标题，如需追溯历次发布名称，应另行设计发布历史。存量报表升级后默认未命名、未发布，原快照及读取入口继续可用，可在首次明确发布时补名。

## 已发布看板列表

`GET /api/report-publications` 返回看板选择列表。`keyword` 可选，按名称或简介做字面包含匹配，去掉首尾空白后为空则返回全部。服务端按当前账号、数据权限及关键词筛选已发布看板，再按类别分组。编辑列表 `GET /api/reports` 同样接受 `keyword`，按报表名称匹配，并按更新时间倒序返回全部匹配报表。

首次加载只取卡片元数据。响应示例使用简短 ID 展示绑定关系。

```json
{
  "code": 200,
  "message": "查询成功",
  "rows": [
    {
      "categoryId": "c1",
      "categoryName": "气象海况",
      "reports": [
        {"reportId":"r1","name":"风力海况实况","description":"重点渔区风力、浪高、水温与能见度实况","publishedVersion":3}
      ]
    },
    {
      "categoryId": "c2",
      "categoryName": "渔政执法",
      "reports": [
        {"reportId":"r2","name":"违规案件与AIS稽查统计","description":"查看违规案件立案及登检情况","publishedVersion":2}
      ]
    }
  ]
}
```

| 界面元素 | 前后端约定 |
| --- | --- |
| 搜索框 | 输入关键词可调用 `GET /api/report-publications?keyword=海况`。只保留有匹配看板的类别，无匹配返回顶层 `rows: []` |
| 分类、左侧序号、右侧数量 | 按 `categoryId` 标识分组，显示 `categoryName`。第一版每组返回全部匹配卡片，右侧数量取 `reports.length`，左侧序号取分组在响应中的位置加一。建议分类按名称、卡片按名称排序，同名按 ID 稳定排序 |
| 卡片标题与副标题 | 使用发布时保存的 `name` 和 `description`。简介为空时省略副标题，前端负责截断长文本 |
| 选中及打开 | 前端按 `reportId` 高亮选中项，直接使用卡片返回的 `publishedVersion` 请求 `GET /api/reports/{reportId}/data?v={publishedVersion}`。列表不携带页面 JSON、图表行数据或 SQL |

同一份看板在列表中只出现一次。用户再次确认发布后，前端重新读取当前关键词的列表，用同一 `reportId` 定位新版本。类别改名或移动报表后，列表随当前分类展示。

## 联调验收

首次发布后重新打开列表和大屏，名称与版本一致；产生新编辑版本后，大屏仍展示已发布版；取消发布保留旧名称与旧版本；请求超时重试不生成重复版本；两个编辑窗口发布不同版本时，旧弹窗收到冲突提示。发布前后核对任务数和报表版本数均未增加。

列表联调覆盖草稿排除、同一看板重复发布后仍只有一张卡、同名不同 ID 的看板可以分别打开、搜索后分组数量正确、无结果空态，以及列表可见的版本能通过同一身份打开。
