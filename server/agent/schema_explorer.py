from agentscope.agent import Agent, InjectionConfig, ModelConfig, ReActConfig
from agentscope.message import UserMsg
from agentscope.tool import Toolkit
from pydantic import Field

from ..config import Failure
from ..contracts import Strict
from ..query.service import QueryService
from ..tasks.store import dumps, uid


class SelectedTable(Strict):
    table: str
    columns: list[str]


class Selection(Strict):
    tables: list[SelectedTable]
    rationale: str = Field(max_length=800)
    checks: str = Field(max_length=800)


async def explore(runtime, question):
    _, policy = runtime.guard()
    inspected = {}

    async def read_table_details(tables: list[str]) -> dict:
        """读取目录中一组完整库表名的字段和业务口径，需要时可补选。"""
        view = QueryService.describe_tables(await runtime.load_authorized_metadata(), policy, tables)
        if "message" in view:
            return view
        for name in tables:
            db, table = name.split(".")
            regular = view["tables"].get(db, {}).get(table)
            variants = view["tableFamilies"].get(db, {}).get(table, [])
            types = {}
            for fields in [regular] if regular is not None else [v["columns"] for v in variants]:
                for col, typ in fields.items():
                    types.setdefault(col, set()).add(typ)
            entry = view["tableMetadata"].get(name, {})
            inspected[name] = {
                c: {"types": sorted(t), "description": entry.get("columns", {}).get(c, "")} for c, t in types.items()
            }
        return {key: view[key] for key in ("tables", "tableFamilies", "tableMetadata")}

    scope = f"schema-{uid()}"
    model = None
    try:
        model = runtime.create_child_model(scope)
        child = Agent(
            name="SchemaExplorer",
            system_prompt=(
                "你是报表 Agent 的选表子助手。从授权目录按业务语义选择候选表，用 read_table_details 核实字段，"
                "必要时补选。仅返回当前问题实际用于计数、分组、筛选、连接或核对的字段，"
                "不要追加同表其他可分析维度、备选日期或假设条件。列名为 id 本身不能证明它是主键。"
                "仅选择读过的表及字段。遇到歧义保留候选，在 checks 写出待核实的问题。"
                "区分已配置关系和推测的关联键。按名称、编码等非主键字段关联时，在 checks 写明父 Agent 需要试查的"
                "同名多条、未匹配和计数口径。你只看元数据，不能断言实际数据唯一或匹配成功。"
            ),
            model=model,
            toolkit=Toolkit(tools=[runtime.wrap(read_table_details, budget_scope=scope, finish_task=False)]),
            model_config=ModelConfig(max_retries=0),
            injection_config=InjectionConfig(timezone=runtime.settings.time_zone.key),
            react_config=ReActConfig(max_iters=3, structured_output_grace_iters=1),
        )
        reply = await child.reply(
            UserMsg(
                name="ReportAgent",
                content=dumps(
                    {
                        "question": question,
                        "catalog": policy.catalog(),
                        "context": policy.context,
                    }
                ),
            ),
            structured_schema=Selection,
        )
    except Failure as error:
        runtime.guard()
        return {"message": error.message}
    except Exception:
        runtime.guard()
        return {"message": "选表子 Agent执行失败，可直接调用 discover_metadata 补选。"}
    finally:
        if model is not None:
            await model.client.close()
    runtime.guard()
    if not reply.structured_output:
        return {"message": "选表助手未完成核实，可直接调用 discover_metadata 补选。"}
    selection = Selection.model_validate(reply.structured_output)
    result = {}
    for pick in selection.tables:
        if pick.table not in inspected or not set(pick.columns) <= inspected[pick.table].keys():
            return {"message": "选表结果含未核实的字段，请用 discover_metadata 查看候选表。"}
        result[pick.table] = {c: inspected[pick.table][c] for c in pick.columns}
    return {"tables": result, "rationale": selection.rationale, "checks": selection.checks}
