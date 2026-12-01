# AgentScope 2.x 实际工具契约

FunctionTool 包装 Python 函数，Toolkit 仅注册以下工具。每个任务独立实例、数据引用和预算，没有通用编码工具。

| 工具 | 输入 | 输出 |
|---|---|---|
| discover_metadata | 可选 tables（完整库表名数组）、multipleDatasets、reasoningEffort、explorationGoal | 省略 tables 返回授权表目录，指定表时返回其真实结构、字段说明和关联。可继续补选表。声明探索目标后可批量试查并启用高思考 |
| explore_schema | question，业务问题及已知统计口径 | 父 Agent 按需派发选表子 Agent，返回核对过的库表和字段、选择理由和待查事项。子 Agent 只可读取元数据并使用独立预算。 |
| explore_display | question，用户要开放式设计的业务范围和效果 | 仅用于首次生成时明确委托的多维设计，返回实际 datasetId、候选 blocks、字段名称和布局理由，不发布报表或分析业务原因；已有报表的修订不提供此工具，直接复用基础版本或查询明确新增的数据 |
| explore_sql_batch | 一组独立的 SQL，可附 purpose、baseDatasetId；每项可覆盖共享 filters、trials、timeBounds、timeRange，并指定 filterSources | 一批计一次工具调用，按提交顺序返回结果。同批 SQL 和筛选配置均相同才共用试查，每个任务最多同时执行二十条；已有报表换源时返回可直接发布的 replaceDatasets |
| inspect_dataset | datasetId，可选 offset、limit（最大 50）、includeDefinition | 分页读取当前任务已验证数据集；includeDefinition=true 同时返回完整查询和筛选定义，不执行 SQL |
| validate_with_subagents | 一至两项独立 SQL、filters、trials 和时间范围 | 两个验证子 Agent并行试跑，分别返回实际 datasetId 和核实依据，失败互不结束 |
| choose_visuals | displayReason 说明各图的数据依据，或用 missingEvidence 记录待补查的问题 | 可选。Agent 按实际数据决定何时选图、继续探索或发布 |
| publish_query_report | query（SQL 字符串或独立查询列表）、filters、blocks，可选 columnLabels、trials、timeBounds、timeRange、controls、only、filterSources、additionalTimePresets、summary、displayReason | 一次完成查询试跑、抽样、审阅及发布。列表项采用批查的筛选覆盖字段，组件用 query:1、query:2 等绑定本批查询，也可保留已有 datasetId；全部成功才发布；失败保留原始错误，并返回 retry 参数草稿，其中只含失败查询，成功数据集和全部组件绑定已保留。省略 summary 时自动生成概述，展示参数与 publish_report 同义。时间快捷项只按用户明确要求从枚举中追加 |
| trial_report_sql | sql、filters，可选 trials、timeBounds、timeRange、filterSources | 默认条件的 queryRef、datasetId、columns、preview（最多五行）、returnedRows、truncated、generatedAt；试跑失败返回原因 |
| publish_report | datasetId、blocks，可选 summary、columnLabels、displayReason、additionalTimePresets | reportId、version、reportUrl、downloadUrl |
| request_clarification | question: 确认可调筛选项、默认范围或统计口径的具体业务问题，单行纯文本，最多 500 字 | waiting_input，释放槽位、保留预算 |
| revise_filter_controls | controls 按已有参数名指定 input、select（普通下拉）、searchSelect（展开后在下拉框内搜索）或 hidden，可选 only | 基于原查询和图表发布新版本，默认局部修改，only=true 时仅显示列出的可见控件 |

修订时两个发布工具都支持 `replaceBlocks`。序号从 1 起，引用基础版本的组件。省略时追加，保留未点名的组件和各自的数据集；仅删除时使用 `publish_report` 并传空 blocks。

删除组件、调整顺序或 width、改变图表类型、标题、字段名称、单位、状态样式和筛选控件时，直接复用基础版本的数据集和定义，不读取元数据、不重新执行 SQL，也不调用任何探索或验证子 Agent。只有新增字段、指标、统计口径、筛选数据源或数据集时才试跑受影响的查询；明确的新增要求不需要展示探索。

在同一次 `publish_report` 里可用 `replaceDatasets` 将旧数据集绑定到已试跑的新数据集，用 `blocks` 追加图表、用 `controls` 配置筛选框。只改 SQL 条件时传空 blocks 即可保留原布局。修订可直接试跑 SQL，授权元数据由宿主按需读取。沿用基础版本筛选时，filters 可直接传 baseReport.currentFilters 或其中的相关参数。标记为 current 的参数沿用当前所选值及原有定义，显式提供定义可指定新默认值。

每份数据集保存一条只读 SQL。可选单值使用 `(:kind IS NULL OR kind = :kind)`，可选多选使用 `(:ports IS NULL OR port IN (:ports))`。用户值始终通过绑定进入查询。候选列表独立试跑 `SELECT id AS value, name AS label FROM 授权库.字典表`，主查询通过 filterSources 关联返回的 datasetId。逻辑月表写成 `库名.前缀`，时间参数声明在 timeBounds，服务端逐月校验覆盖和授权。

summary 用纯文本说明报表主要展示的数据、指标、维度、时间范围和筛选能力，不写当前值、峰值、排名、占比或原因分析。columnLabels 可给部分字段指定展示名称，其余沿用查询列名。各数据集用含义明确的别名。blocks 决定组件类型和顺序，width 指定十二栏布局。seriesField 将真实分类列映射为趋势图或柱状图的多个系列。table 的 columns 可以选择展示列及顺序。每项可以填写 kind、x、y、z、width，以及可选的中文 title 和 datasetId。kind 支持 metric、table、bar、horizontalBar、line、area、donut、pie、scatter、bubble、heatmap。环形图和饼图需要完整的非负分类数据，后端计算合计和占比。散点图用数值 x 和 y，气泡图额外用 z 表示非负大小，热力图用 x、y 作类别并用 z 表示强度。unit 可为指标和图表标注单位。指标卡可用 noteField 和 noteUnit 显示辅助数据。明细表可用 statusField 指定状态列，并在 statusColors 中按原值指定 normal、warning 或 danger。x、y 引用该组件所绑定的数据集字段。省略 datasetId 时使用工具的默认 datasetId。width 接受 1 至 12 的整数，也兼容原有宽度名称。最终展示审阅通过后才保存版本；审阅子 Agent可分页读取当前任务数据集，技术异常不结束父任务。报表由可信模板渲染，页面标题及操作栏由宿主 WebView 管理。

只读业务 MySQL 和读写平台 MySQL 独立。授权按库/表/列配置，行权限通过管理员维护的受限视图及数据库账号实施。公开 JSON 先原子写入受控文件目录，再通过事务保存查询定义、布局和相对路径。baseVersion 冲突时删除本次文件。

JSON 接口使用数字 code（等于 HTTP 状态码）、中文 message、data；列表使用顶层 rows。HTML 页面/下载与 SSE 是媒体端点，SSE data 帧内部仍使用统一响应格式。
