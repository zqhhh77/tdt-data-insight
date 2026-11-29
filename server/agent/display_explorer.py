from agentscope.agent import Agent, InjectionConfig, ModelConfig, ReActConfig
from agentscope.message import UserMsg
from agentscope.tool import Toolkit
from pydantic import Field

from ..config import Failure
from ..contracts import Block, Strict
from ..query.service import QueryService
from ..tasks.store import dumps, uid


class DisplayDataset(Strict):
    datasetId: str
    purpose: str = Field(min_length=1, max_length=240)


class DisplayPlan(Strict):
    datasets: list[DisplayDataset] = Field(min_length=1, max_length=12)
    blocks: list[Block] = Field(min_length=1, max_length=8)
    summary: str | None = Field(default=None, min_length=1, max_length=600)
    columnLabels: dict[str, str] = Field(default_factory=dict)
    layoutRationale: str = Field(min_length=1, max_length=800)
    omittedDimensions: list[str] = Field(default_factory=list, max_length=20)


async def explore_display(runtime, question):
    _, policy = runtime.guard()

    async def read_table_details(tables: list[str]) -> dict:
        """读取候选表的字段、业务说明和关系，用于选择展示维度。"""
        return QueryService.describe_tables(await runtime.load_authorized_metadata(), policy, tables)

    scope = f"display-{uid()}"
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
                "summary 只说明报表展示的指标、维度、时间范围和筛选能力，不解释数据原因，不罗列组件类型。"
                "组件应匹配数据形态：单行汇总使用 metric，多列业务明细使用 table，时间序列使用 line 或 area，"
                "分类分布使用 bar、horizontalBar 或 donut，数值关系才使用 scatter。核心总量查询成功时应保留指标卡；"
                "不要把明细数据做成图表，不要同时保留含义和数据高度重复的维度。分类 SQL 应把 NULL、空字符串和"
                "字符串 null 统一为“未填写”，并为结果字段使用简短中文别名。通常选择五到八个互补组件，"
                "只返回 Block 必需字段，避免冗长配置。"
                "读取所需表结构后，一次并行提交核心指标、趋势、分类、区域和明细等候选查询；失败项最多"
                "再集中修正一批，保留已经成功的数据集。完成查询后立即返回结构化方案，不继续追加同类查询。"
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
            react_config=ReActConfig(max_iters=3, structured_output_grace_iters=1),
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
            structured_schema=DisplayPlan,
        )
        runtime.guard()
        if not reply.structured_output:
            return {"message": "展示探索子 Agent未返回候选报表方案。"}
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
        dataset_ids = {item.datasetId for item in plan.datasets}
        if dataset_ids - runtime.datasets.keys():
            return {"message": "展示探索结果引用了不存在的数据集。"}
        purposes = {item.datasetId: item.purpose for item in plan.datasets}
        numeric_types = {"integer", "number", "float", "decimal"}
        normalized = []
        for block in plan.blocks:
            if block.datasetId is None or block.datasetId not in dataset_ids:
                return {"message": "展示探索结果中的每个组件都必须绑定候选数据集。"}
            data = runtime.datasets[block.datasetId]
            columns = data["columns"]
            references = {
                value
                for value in (block.x, block.y, block.z, block.seriesField, block.noteField, block.statusField)
                if value
            }
            references.update(block.columns or [])
            if references - columns.keys():
                return {"message": "展示探索结果中的组件引用了不存在的数据字段。"}
            title = block.title or purposes[block.datasetId]
            detail = len(columns) >= 6 or any(word in title for word in ("明细", "列表", "清单"))
            numeric = [name for name, kind in columns.items() if kind in numeric_types]
            if detail and data.get("returnedRows") != 1:
                normalized.append(
                    Block(
                        kind="table",
                        datasetId=block.datasetId,
                        title=title,
                        columns=list(columns)[:10],
                        width="full",
                    )
                )
            elif data.get("returnedRows") == 1 and numeric:
                normalized.append(
                    Block(
                        kind="metric",
                        datasetId=block.datasetId,
                        title=title,
                        y=block.y if block.y in numeric else numeric[0],
                        width=block.width,
                    )
                )
            elif block.kind == "table":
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
        return {"message": error.message}
    except Exception:
        runtime.guard()
        return {"message": "展示探索子 Agent执行失败，Harness可使用已经验证的数据生成降级方案。"}
    finally:
        if model is not None:
            await model.client.close()
