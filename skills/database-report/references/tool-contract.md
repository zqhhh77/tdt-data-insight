# AgentScope 2.x 实际工具契约

FunctionTool 包装 Python 函数，Toolkit 仅注册以下工具。每个任务独立实例、数据引用和预算，没有通用编码工具。

| 工具 | 输入 | 输出 |
|---|---|---|
| discover_metadata | 可选 multipleDatasets（默认 false）、reasoningEffort（none、low、medium、high） | 授权数据库、表、列类型、管理员 context 和下一步。multipleDatasets 表示预计需要多组查询，读取结构后即可试查。Agent 可在读取结构时按业务复杂度为后续轮次选档 |
| publish_query_report | query、filters、blocks、columnLabels，可选 trials、timeBounds、timeRange | 一份查询的脚本试跑、抽样和报表发布。成功返回 reportId 和 version。若仅展示定义需修正，返回可复用的 datasetId |
| trial_report_script | script、filters，可选 trials、timeBounds、timeRange、filterSources | 默认条件的 queryRef、datasetId、columns、preview（最多五行）、returnedRows、truncated、generatedAt；试跑失败返回原因 |
| publish_html_report | datasetId: string, summary: string, blocks: array, columnLabels: object | reportId、version、reportUrl、downloadUrl |
| request_clarification | question: 确认可调筛选项、默认范围或统计口径的具体业务问题，单行纯文本，最多 500 字 | waiting_input，释放槽位、保留预算 |
| revise_filter_controls | controls 按已有参数名指定 input、select（普通下拉）、searchSelect（展开后在下拉框内搜索）或 hidden，可选 only | 基于原查询和图表发布新版本，默认局部修改，only=true 时仅显示列出的可见控件 |

修订时两个发布工具都支持 `replaceBlocks`。序号从 1 起，引用基础版本的组件。省略时追加，保留未点名的组件和各自的数据集；仅删除时使用 `publish_html_report` 并传空 blocks。

脚本用 Python 子集定义 `def build_query(filters, available_tables)`，返回 `{"sql": sql, "parameters": binds}`。available_tables 是库名到实际授权表名数组的字典。脚本只能计算查询，不能连接数据库、访问文件或网络。单值绑定名称与筛选名称相同，多选逐个绑定为 name_0、name_1 等，用户值不得拼入 SQL。例如：

```python
def build_query(filters, available_tables):
    sql = "SELECT v.id FROM biz.visits v"
    params = {}
    if filters["ports"]:
        keys = []
        for i, port in enumerate(filters["ports"]):
            key = f"ports_{i}"
            keys.append(":" + key)
            params[key] = port
        sql += " WHERE v.port IN (" + ", ".join(keys) + ")"
    return {"sql": sql, "parameters": params}
```

示例 filters 为 `{"ports":{"label":"港口","type":"string","multiple":true,"default":[]}}`，trials 为 `[{"ports":["东港","西港"]}]`。type 支持 string、integer、number、boolean、date。可选单值用 null 表示全部，多选用 []；必填项声明 required=true。无筛选时传 filters={}。默认条件自动试跑，在一次 trials 中提交少量代表值，一组可以改变多项。后端从同类样例中抽测，重复成功的试跑可复用同一 datasetId。多选或跨月逻辑可以按实际业务场景取样。各组查询列及类型必须一致。脚本只能从 available_tables 选择动态表名，每次按实际日期选择完整月份；缺少需要的月份应报错。候选来源先用无筛选脚本查出 value、label 两列，将其 datasetId 填入主脚本的 filterSources。

summary 用 100 个字符以内的中文纯文本概括当前查询结果并给出相关优化建议，短句用空格分隔。columnLabels 是字段名到中文展示名称的映射。各数据集用含义明确的别名。两个发布工具的 page 可编写页面结构，支持 div、section、details、summary、h2、h3、p 和 <block ref="1"/>，分别引用最终组件编号。span 定义十二栏宽度，accent 可指定六位颜色值。页面会随控件修订和刷新沿用。blocks 决定组件类型和顺序。seriesField 将真实分类列映射为趋势图或柱状图的多个系列。table 的 columns 可以选择展示列及顺序。每项可以填写 kind、x、y、z、width，以及可选的中文 title 和 datasetId。kind 支持 metric、table、bar、horizontalBar、line、area、donut、pie、scatter、bubble、heatmap。环形图和饼图需要完整的非负分类数据，后端计算合计和占比。散点图用数值 x 和 y，气泡图额外用 z 表示非负大小，热力图用 x、y 作类别并用 z 表示强度。unit 可为指标和图表标注单位。指标卡可用 noteField 和 noteUnit 显示辅助数据。明细表可用 statusField 指定状态列，并在 statusColors 中按原值指定 normal、warning 或 danger。x、y 引用该组件所绑定的数据集字段。省略 datasetId 时使用工具的默认 datasetId。width 接受 1 至 12 的整数，也兼容原有宽度名称。需要明细时在相应位置放入 table。展示修订可复用 baseReport 的默认和附加数据集，以及概述和字段名称。数据引用必须属于当前任务或授权的基础报表。报表由可信模板渲染，页面标题及操作栏由宿主 WebView 管理。

只读业务 MySQL 和读写平台 MySQL 独立。授权按库/表/列配置，行权限通过管理员维护的受限视图及数据库账号实施，模型 WHERE 不是权限保障。HTML 先原子写入受控文件目录，事务再保存查询定义、快照、布局和相对路径；baseVersion 冲突拒绝覆盖并删除本次文件。

JSON 接口使用数字 code（等于 HTTP 状态码）、中文 message、data；列表使用顶层 rows。HTML 页面/下载与 SSE 是媒体端点，SSE data 帧内部仍使用统一响应格式。
