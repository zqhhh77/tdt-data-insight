import json

from agentscope.agent import Agent, InjectionConfig, ModelConfig, ReActConfig
from agentscope.message import UserMsg
from agentscope.tool import Toolkit
from pydantic import Field, ValidationError, model_validator

from ..config import Failure
from ..contracts import Block, Strict
from ..query.service import QueryService
from ..tasks.store import dumps, uid


class DisplayDataset(Strict):
    datasetId: str
    purpose: str = Field(min_length=1, max_length=240)


class DisplayPlan(Strict):
    datasets: list[DisplayDataset] = Field(min_length=1)
    blocks: list[Block] = Field(min_length=1)
    summary: str | None = Field(default=None, min_length=1, max_length=600)
    columnLabels: dict[str, str] = Field(default_factory=dict)
    layoutRationale: str = Field(min_length=1, max_length=800)
    omittedDimensions: list[str] = Field(default_factory=list)


async def explore_display(runtime, question):
    _, policy = runtime.guard()

    async def read_table_details(tables: list[str]) -> dict:
        """读取候选表的字段、业务说明和关系，用于选择展示维度。"""
        return QueryService.describe_tables(await runtime.load_authorized_metadata(), policy, tables)

    scope = f"display-{uid()}"
    failed_attempts = runtime.child_tool_failures[scope] = []

    def failed(message, **details):
        return {"message": message, "failedAttempts": failed_attempts, **details}

    class CheckedDisplayPlan(DisplayPlan):
        @model_validator(mode="after")
        def check_references(self):
            aliases = {f"Q{i}": key for i, key in enumerate(runtime.probes, 1)}
            selected = {aliases.get(item.datasetId, item.datasetId) for item in self.datasets}
            issues = []
            missing = selected - runtime.datasets.keys()
            if missing:
                issues.append({"invalidDatasetIds": sorted(missing), "availableDatasetIds": list(runtime.datasets)})
            for index, block in enumerate(self.blocks, 1):
                key = aliases.get(block.datasetId, block.datasetId)
                if key not in selected or key not in runtime.datasets:
                    issues.append({"block": index, "invalidDatasetId": key, "candidateDatasetIds": sorted(selected)})
                    continue
                columns = runtime.datasets[key]["columns"]
                references = {
                    name
                    for name in (block.x, block.y, block.z, block.seriesField, block.noteField, block.statusField)
                    if name
                }
                references.update(block.columns or [])
                if references - columns.keys():
                    issues.append(
                        {
                            "block": index,
                            "datasetId": key,
                            "invalidFields": sorted(references - columns.keys()),
                            "availableColumns": columns,
                        }
                    )
            if issues:
                raise ValueError(dumps({"message": "按具体字段修正当前候选，保留有效组件和数据集。", "issues": issues}))
            return self

    model = None
    try:
        model = runtime.create_child_model(scope)
        child = Agent(
            name="ReportDisplayExplorer",
            system_prompt=(
                "你是报表多维度展示探索子助手。围绕用户要展示的业务数据，从时间、分类、区域、主体、"
                "状态、数值分布和交叉维度中选择有信息量且互补的展示。可以读取表结构、并行试查 SQL、"
                "分页检查已验证数据集，并返回实际 datasetId、候选 blocks、字段展示名称和布局理由。"
                "库表目录来自 catalog，字段和注释通过 read_table_details 获取，需要补选时继续调用该工具。"
                "SQL 函数从 allowedFunctions 中选择，按 MySQL 语法使用。"
                "库表名按 `库名`.`表名` 分别引用，不要把 `库名.表名` 整体放进一对反引号。"
                "字段名按元数据原样引用，中文或关键字字段使用反引号。filters 键使用英文字母开头的"
                "字母数字下划线标识符，SQL 占位符与 filters 键一致。可选文本筛选的 default 必须为 null；"
                "例如名称模糊查询可使用"
                "(:name_filter IS NULL OR `实际名称字段` LIKE CONCAT('%', :name_filter, '%'))。"
                "不要用空字符串或 * 代替未选择。批量查询可逐项覆盖 filters、trials、timeBounds、timeRange；"
                "不需要筛选的样例查询可同批提交，传 filters={}、trials=[]、timeBounds=[]、timeRange=fixed 和 resultUse=diagnostic。"
                "模糊查询默认用输入框，不添加下拉候选查询。字段含义不明确时继续核实，不把相似字段改名冒充用户维度。"
                "先统一时间、金额等单位，再让汇总、分档和明细复用同一口径；DATEDIFF 是天数，满周年用 TIMESTAMPDIFF(YEAR,...)。"
                "区间标签须对应真实边界，必要时用诊断查询核对边界样例和分类合计。"
                "summary 只说明报表展示的指标、维度、时间范围和筛选能力，不写当前总数、峰值、排名或占比，"
                "不解释数据原因，不罗列组件类型。"
                "组件应匹配数据形态：单行汇总使用 metric，多列业务明细使用 table，时间序列使用 line 或 area，"
                "分类分布使用 bar、horizontalBar 或 donut，数值关系才使用 scatter。核心总量查询成功时应保留指标卡；"
                "不要把明细数据做成图表，不要同时保留含义和数据高度重复的维度。分类 SQL 应把 NULL、空字符串和"
                "字符串 null 统一为“未填写”，并为结果字段使用简短中文别名。选择互补组件，"
                "只返回 Block 必需字段，避免冗长配置。"
                "每个组件展示绑定数据集的全部行，不支持组件内按行过滤或二次聚合；不同粒度分别查询，"
                "相同粒度可以复用，不要将独立维度 UNION ALL 到同一结果后分别绑定图表。"
                "读取所需表结构后，并行提交核心指标、趋势、分类、区域和明细等候选查询；失败项根据 message、"
                "failures 中的实际参数、数据库原因、字段差异和 schema"
                "集中修正，保留已经成功的数据集。证据齐备后立即返回结构化方案。"
                "探索目标是让数据在图表和表格中更清楚，不分析数据形成原因，不推断因果关系，不追加"
                "与用户目标无关的业务调查。已有报表的删除组件、调整顺序、宽度、位置、图表类型、标题、"
                "标签、单位或筛选控件属于直接修订，不应调用你。不要发布报表。"
            ),
            model=model,
            toolkit=Toolkit(
                tools=[
                    runtime.wrap(read_table_details, budget_scope=scope, finish_task=False),
                    runtime.wrap(runtime.trial_report_sql, budget_scope=scope, finish_task=False),
                    runtime.wrap(runtime.explore_sql_batch, budget_scope=scope, finish_task=False),
                    runtime.wrap(runtime.inspect_dataset, budget_scope=scope, finish_task=False),
                ]
            ),
            model_config=ModelConfig(max_retries=0),
            injection_config=InjectionConfig(timezone=runtime.settings.time_zone.key),
            react_config=ReActConfig(max_iters=runtime.settings.model_calls, structured_output_grace_iters=1),
        )
        base = None
        if runtime.original:
            base = {
                "summary": runtime.original.get("summary"),
                "blocks": runtime.original.get("blocks", []),
                "columnLabels": runtime.original.get("columnLabels", {}),
                "currentFilters": dict.fromkeys(runtime._current_filters(), "current"),
            }
        reply = await child.reply(
            UserMsg(
                name="ReportAgent",
                content=dumps(
                    {
                        "question": question,
                        "catalog": policy.catalog(),
                        "context": policy.context,
                        "allowedFunctions": runtime.allowed_functions,
                        "baseReport": base,
                        "availableDatasets": {
                            key: {
                                "columns": data["columns"],
                                "returnedRows": data.get("returnedRows"),
                                "truncated": data.get("truncated"),
                                "filters": list(data.get("parameters", {})),
                            }
                            for key, data in runtime.datasets.items()
                        },
                    }
                ),
            ),
            structured_schema=CheckedDisplayPlan,
        )
        runtime.guard()
        if not reply.structured_output:
            return failed("展示探索子 Agent未返回候选报表方案。")
        plan = DisplayPlan.model_validate(reply.structured_output)
        aliases = {f"Q{i}": key for i, key in enumerate(runtime.probes, 1)}
        plan = plan.model_copy(
            update={
                "datasets": [
                    item.model_copy(update={"datasetId": aliases.get(item.datasetId, item.datasetId)})
                    for item in plan.datasets
                ],
                "blocks": [
                    block.model_copy(update={"datasetId": aliases.get(block.datasetId, block.datasetId)})
                    for block in plan.blocks
                ],
            }
        )
        purposes = {item.datasetId: item.purpose for item in plan.datasets}
        numeric_types = {"integer", "number", "float", "decimal"}
        normalized = []
        for block in plan.blocks:
            data = runtime.datasets[block.datasetId]
            columns = data["columns"]
            title = block.title or purposes[block.datasetId]
            numeric = [name for name, kind in columns.items() if kind in numeric_types]
            if block.kind == "table":
                normalized.append(
                    Block(
                        kind="table",
                        datasetId=block.datasetId,
                        title=title,
                        columns=block.columns or list(columns)[:10],
                        width=block.width,
                        statusField=block.statusField,
                        statusColors=block.statusColors,
                    )
                )
            elif block.kind == "metric" and data.get("returnedRows") == 1 and numeric:
                normalized.append(
                    Block(
                        kind="metric",
                        datasetId=block.datasetId,
                        title=title,
                        y=block.y if block.y in numeric else numeric[0],
                        width=block.width,
                    )
                )
            elif block.kind == "metric":
                normalized.append(
                    Block(
                        kind="table",
                        datasetId=block.datasetId,
                        title=title,
                        columns=list(columns)[:10],
                        width="full",
                    )
                )
            else:
                if block.kind in {"pie", "donut"} and any(row.get(block.y) is None for row in data.get("rows", [])):
                    block = block.model_copy(update={"kind": "bar"})
                value_fields = [block.y]
                if block.kind in {"scatter", "bubble"}:
                    value_fields.append(block.x)
                if block.kind in {"bubble", "heatmap"}:
                    value_fields.append(block.z)
                if any(
                    data.get("rows") and all(row.get(field) is None for row in data["rows"])
                    for field in value_fields
                    if field
                ):
                    normalized.append(
                        Block(
                            kind="table",
                            datasetId=block.datasetId,
                            title=title,
                            columns=list(columns)[:10],
                            width="full",
                        )
                    )
                    continue
                normalized.append(
                    block.model_copy(
                        update={
                            "columns": None,
                            "noteField": None,
                            "noteUnit": None,
                            "statusField": None,
                            "statusColors": {},
                            "seriesField": block.seriesField
                            if block.kind in {"bar", "horizontalBar", "line", "area"}
                            else None,
                            "z": block.z if block.kind in {"bubble", "heatmap"} else None,
                        }
                    )
                )
        plan = plan.model_copy(update={"blocks": normalized})
        return plan.model_dump(exclude_none=True) | {"nextStep": "候选方案已返回 Harness，可直接审阅并发布。"}
    except Failure as error:
        runtime.guard()
        return failed(error.message, **error.details)
    except ValidationError as error:
        runtime.guard()
        return failed(
            "展示探索候选格式有误。",
            validationErrors=json.loads(error.json(include_url=False, include_context=False)),
        )
    except Exception as error:
        runtime.guard()
        return failed(
            "展示探索子 Agent执行失败，请结合具体失败记录和已有数据继续修正。", exceptionType=type(error).__name__
        )
    finally:
        runtime.child_tool_failures.pop(scope, None)
        if model is not None:
            await model.client.close()
