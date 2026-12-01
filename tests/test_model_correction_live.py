"""设置 TDT_RUN_MODEL_CORRECTION=1，用配置中的真实模型和隔离样例验证纠错。"""

import json
import os
import sqlite3
import time
from contextlib import aclosing, closing, nullcontext
from datetime import datetime
from threading import Event
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest
from agentscope.message import UserMsg
from sqlglot import transpile

from server.agent.model import create_model
from server.agent.runtime import PresentationReview, ReviewIssue, Runtime, build_agent
from server.config import Failure, Policy, Settings
from server.query.policy import QueryDefinitionError, validate
from server.reports.refresh import refresh_options
from server.reports.sql import prepare_sql
from server.tasks.store import Store, uid

pytestmark = pytest.mark.skipif(
    os.environ.get("TDT_RUN_MODEL_CORRECTION") != "1", reason="需要显式启用真实模型纠错验证"
)


async def test_model_first_response_with_short_and_long_context():
    settings = Settings(output_tokens=128)
    runtime = Runtime(settings, Mock(), None, None, {"id": "latency-probe"}, Event())
    runtime.consume = Mock(side_effect=range(1, 4))
    runtime.discovered = True
    metrics = {}
    runtime.model_metrics = lambda **item: metrics.setdefault(item["call"], {}).update(item)
    model = create_model(runtime)
    endpoint = urlsplit(settings.model_base_url)
    metrics_url = urlunsplit((endpoint.scheme, endpoint.netloc, "/metrics", "", ""))

    async def cache_metrics():
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(
                    metrics_url, headers={"Authorization": "Bearer " + settings.model_api_key.get_secret_value()}
                )
            return (
                {
                    name: sum(
                        float(line.rsplit(" ", 1)[1])
                        for line in response.text.splitlines()
                        if line.startswith("vllm:" + name + "{")
                    )
                    for name in ("prefix_cache_queries_total", "prefix_cache_hits_total")
                }
                if response.status_code == 200
                else {}
            )
        except httpx.HTTPError:
            return {}

    catalog = "\n".join(
        f"sample_{index}: id INTEGER 主键, event_time DATETIME 记录时间, category VARCHAR 分类, amount DECIMAL 金额, region VARCHAR 地区。"
        for index in range(700)
    )
    try:
        for name, context in (("short", ""), ("long", catalog), ("long_repeat", catalog)):
            before = await cache_metrics()
            started = time.monotonic()
            response = await model([UserMsg(name="user", content=context + "\n这是合成的延迟测试，请只回复：收到。")])
            async with aclosing(response) as stream:
                async for _ in stream:
                    pass
            result = metrics[len(metrics)]
            elapsed = time.monotonic() - started
            after = await cache_metrics()
            assert result["state"] == "completed"
            print(
                f"latencyCase={name} inputTokens={result['inputTokens']} firstChunkMs={result['firstChunkMs']} elapsedSeconds={elapsed:.2f} cacheDelta={ {key: after[key] - before[key] for key in before.keys() & after.keys()} }"
            )
    finally:
        await model.client.close()


@pytest.mark.parametrize("stage", ["query", "inventory", "publication", "serial", "batch", "combined", "repair_last"])
async def test_real_model_corrects_original_errors_and_publishes(stage):
    await run_correction_case(stage)


@pytest.mark.parametrize("repair_error", ["filters", "syntax"])
async def test_prepared_retry_corrects_errors_in_one_call(repair_error):
    await run_correction_case("repair_last", repair_error=repair_error)


async def run_correction_case(stage, *, repair_error="column"):
    settings = Settings()
    if stage in {"combined", "repair_last"}:
        settings.model_calls = settings.tool_calls = 1
    multiple = stage in {"serial", "batch", "combined", "repair_last"}
    policy = Policy(tables={"main": {"vessels": ["length", "region", "ship_type"]}})
    band = "CASE WHEN length < 12 THEN '12m以下' WHEN length <= 24 THEN '12-24m' ELSE '24m以上' END"
    sql = f"SELECT {band} AS 船长分档, COUNT(*) AS 数量 FROM main.vessels GROUP BY {band}"
    filters = {
        "region": {"label": "地区", "type": "string", "default": None},
        "ship_type": {"label": "船型", "type": "string", "default": None},
    }
    instruction = "按船长小于12米、12至24米（含边界）、大于24米统计数量，支持地区和船型输入筛选，默认全部。"
    ddl = "CREATE TABLE vessels(length REAL, region TEXT, ship_type TEXT)"
    insert = "INSERT INTO vessels VALUES (?,?,?)"
    samples = [(8, "东区", "拖网"), (12, "东区", "刺网"), (24, "西区", "拖网"), (30, "西区", "刺网")]
    if stage == "inventory":
        policy = Policy(tables={"main": {"stock": ["balance", "warehouse_code", "material_kind"]}})
        band = "CASE WHEN balance < 10 THEN '不足' WHEN balance <= 50 THEN '适中' ELSE '充足' END"
        sql = f"SELECT {band} AS 库存分档, COUNT(*) AS 数量 FROM main.stock GROUP BY {band}"
        filters = {
            "warehouse_code": {"label": "仓库", "type": "string", "default": None},
            "material_kind": {"label": "物料类型", "type": "string", "default": None},
        }
        instruction = "按库存小于10、10至50（含边界）、大于50统计物料数量，支持仓库和物料类型输入筛选，默认全部。"
        ddl = "CREATE TABLE stock(balance REAL, warehouse_code TEXT, material_kind TEXT)"
        insert = "INSERT INTO stock VALUES (?,?,?)"
        samples = [(5, "一仓", "原料"), (12, "一仓", "成品"), (50, "二仓", "原料"), (80, "二仓", "成品")]
    executed = []

    class LocalQuery:
        def execute(self, statement, parameters, policy, cancelled, progress, tables):
            statement = validate(statement, parameters, tables)
            with closing(sqlite3.connect(":memory:")) as db:
                db.row_factory = sqlite3.Row
                db.execute(ddl)
                db.executemany(insert, samples)
                try:
                    rows = [
                        dict(row)
                        for row in db.execute(transpile(statement, read="mysql", write="sqlite")[0], parameters)
                    ]
                except sqlite3.Error as error:
                    raise QueryDefinitionError(str(error), details={"sql": statement}) from error
            assert rows
            executed.append((statement, parameters))
            return dict(
                datasetId=uid(),
                queryRef=uid(),
                columns={key: "integer" if isinstance(value, int) else "string" for key, value in rows[0].items()},
                rows=rows,
                returnedRows=len(rows),
                truncated=False,
                generatedAt=datetime.now().isoformat(),
            )

    scripts = {}
    store = Mock()

    def save_script(source, **kwargs):
        path = f"scripts/{uid()}.sql"
        scripts[path] = source
        return path

    store.save_script.side_effect = save_script
    store.read_script.side_effect = scripts.__getitem__
    store.dataset_scripts.side_effect = lambda data, **kwargs: Store.dataset_scripts(store, data, **kwargs)
    state = {"status": "running"}
    store.finish.side_effect = lambda *args, **kwargs: state.update(status="failed")
    database = Mock()
    database.exec_driver_sql.return_value.scalar_one.side_effect = lambda: state["status"]
    store.db.side_effect = lambda *args, **kwargs: nullcontext(database)
    task = {"id": "isolated-correction", "created": time.time(), "payload": "{}"}
    store.guard.return_value = task, policy
    reports = Mock()
    published = []

    def publish(*args, **kwargs):
        published.append((args, kwargs))
        state["status"] = "completed"
        return {"reportId": "isolated-report"}

    reports.publish.side_effect = publish
    runtime = Runtime(settings, store, LocalQuery(), reports, task, Event())
    runtime.authorized_tables = policy.tables
    runtime.discovered = True

    async def review(summary, blocks, labels, datasets, filter_layout, analysis):
        if multiple and (len(datasets) != 2 or len(blocks) != 2):
            return PresentationReview(
                approved=False,
                rationale="核对本用例明确要求的两个表格。",
                issues=[
                    ReviewIssue(
                        severity="high",
                        message="需求要求两个独立表格：船长分档和全库地区对比，请保留两条查询的数据集并分别绑定表格。",
                    )
                ],
            )
        return None

    runtime._review_presentation = AsyncMock(side_effect=review)

    def consume(kind, scope="parent"):
        assert scope == "parent"
        attribute = "model_usage" if kind == "model" else "tool_usage"
        number = getattr(runtime, attribute) + 1
        limit = settings.model_calls if kind == "model" else settings.tool_calls
        if number > limit:
            raise Failure("调用次数已达上限", 409)
        setattr(runtime, attribute, number)
        return number

    runtime.consume = consume
    reused_id = None
    if multiple:
        sql = f"SELECT {band} AS 船长分档, COUNT(*) AS 数量 FROM main.vessels WHERE (:region IS NULL OR region = :region) AND (:ship_type IS NULL OR ship_type = :ship_type) GROUP BY {band}"
        feedback = {
            "queries": [
                {"sql": sql, "filters": filters, "purpose": "船长分档"},
                {
                    "sql": "SELECT region AS 地区, COUNT(*) AS 数量 FROM main.vessels GROUP BY region",
                    "filters": {},
                    "purpose": "全库地区对比",
                },
            ]
        }
        instruction = "直接试跑给定的两条独立查询并发布两个表格。第一张按船长小于12米、12至24米（含边界）、大于24米统计数量，支持地区和船型输入筛选；第二张全库地区对比固定展示全部地区。默认筛选为空。"
        if stage == "repair_last":
            if repair_error == "column":
                feedback["queries"][1]["sql"] = (
                    "SELECT missing_region AS 地区, COUNT(*) AS 数量 FROM main.vessels GROUP BY missing_region"
                )
            elif repair_error == "filters":
                feedback["queries"][1]["filters"] = filters
            else:
                feedback["queries"][1]["sql"] = (
                    "SELECT region AS 地区 COUNT(*) AS 数量 FROM main.vessels GROUP BY region"
                )
            feedback = await runtime.publish_query_report(
                feedback["queries"],
                {},
                [{"kind": "table", "datasetId": "query:1"}, {"kind": "table", "datasetId": "query:2"}],
            )
            reused_id = feedback["results"][0]["datasetId"]
            assert "message" in feedback["results"][1] and not published
            runtime.tool_needs_correction = True
            runtime.query_retry_ready = True
    elif stage != "publication":
        feedback = await runtime.explore_sql_batch([{"sql": sql, "purpose": "分档数量"}], filters=filters)
        assert "查询参数不匹配" in feedback["results"][0]["message"]
    else:
        data = await runtime.trial_report_sql(
            f"SELECT {band} AS 船长分档, COUNT(*) AS 数量 FROM main.vessels "
            f"WHERE (:ship_length_band IS NULL OR {band} = :ship_length_band) GROUP BY {band}",
            {"ship_length_band": {"label": "船长分档", "type": "string", "default": None}},
        )
        feedback = await runtime.publish_report(
            data["datasetId"], [{"kind": "table"}], controls={"ship_length_band": "select"}
        )
        assert "缺少下拉候选来源" in feedback["message"]
        instruction = "按船长小于12米、12至24米（含边界）、大于24米统计数量，保留船长分档筛选，默认全部。"

    if stage in {"query", "inventory", "publication"}:
        runtime.tool_needs_correction = True
    model = create_model(runtime)
    functions = [runtime.trial_report_sql, runtime.publish_report]
    if stage in {"combined", "repair_last"}:
        functions.append(runtime.publish_query_report)
    if stage != "serial":
        functions.append(runtime.explore_sql_batch)
    tools = [runtime.wrap(fn) for fn in functions]
    agent = build_agent(settings, model, tools)
    started = time.monotonic()
    metrics = {}
    runtime.model_metrics = lambda **item: metrics.setdefault(item["call"], {}).update(item)
    try:
        await runtime._run_report_turn(
            agent,
            UserMsg(
                name="user",
                content=json.dumps(
                    {"instruction": instruction, "schema": policy.tables, "previousResult": feedback},
                    ensure_ascii=False,
                ),
            ),
        )
    finally:
        if not published:
            print(f"failedMetrics={metrics} outputLimitHit={model.output_limit_hit}")
            print(
                "failedToolTrace="
                + json.dumps(
                    [
                        block.model_dump(mode="json")
                        for message in agent.state.context
                        for block in message.get_content_blocks()
                        if block.type in {"tool_call", "tool_result"}
                    ],
                    ensure_ascii=False,
                )
            )
        await model.client.close()
    assert len(published) == 1
    args, kwargs = published[0]
    primary = args[1]
    if multiple:
        all_data = [primary, *kwargs["datasets"].values()]
        assert len(all_data) == 2 and len(args[2]) == 2
        primary = next(data for data in all_data if data["parameters"])
        assert len(next(data for data in all_data if not data["parameters"])["rows"]) == 2
        if reused_id:
            assert primary["datasetId"] == reused_id
    if stage in {"combined", "repair_last"}:
        assert runtime.model_usage == runtime.tool_usage == 1
    (category,) = [name for name, kind in primary["columns"].items() if kind == "string"]
    (count,) = [name for name, kind in primary["columns"].items() if kind == "integer"]
    assert len({row[category] for row in primary["rows"]}) == 3
    assert sorted(row[count] for row in primary["rows"]) == [1, 1, 2]
    source = scripts[primary["scriptPath"]]
    statement, parameters = prepare_sql(source, primary, primary["parameters"], policy.tables, {})
    original_samples = samples
    groups = []
    try:
        for sample in original_samples:
            samples = [sample]
            result = runtime.query.execute(statement, parameters, policy, runtime.cancelled, None, policy.tables)
            assert len(result["rows"]) == 1 and result["rows"][0][count] == 1
            groups.append(result["rows"][0][category])
    finally:
        samples = original_samples
    assert groups[1] == groups[2]
    assert len({groups[0], groups[1], groups[3]}) == 3
    if stage != "publication":
        assert filters.keys() <= primary["parameters"].keys()
        for name, value in zip(filters, samples[0][1:]):
            statement, parameters = prepare_sql(
                source, primary, primary["parameters"] | {name: value}, policy.tables, {}
            )
            result = runtime.query.execute(statement, parameters, policy, runtime.cancelled, None, policy.tables)
            assert sum(row[count] for row in result["rows"]) == 2
    else:
        assert "ship_length_band" in primary["parameters"]
        definition = dict(dataset=primary, datasets=kwargs["datasets"])
        if kwargs["filter_layout"] is not None:
            definition["filterLayout"] = kwargs["filter_layout"]
        options = refresh_options(definition)
        assert any("ship_length_band" in group["parameters"] for group in options["datasets"])
    print(
        f"stage={stage} repairError={repair_error} model={settings.model_name} modelCalls={runtime.model_usage} "
        f"toolCalls={runtime.tool_usage} executedQueries={len(executed)} elapsedSeconds={time.monotonic() - started:.2f} "
        f"inputTokens={sum(item.get('inputTokens', 0) for item in metrics.values())} "
        f"outputTokens={sum(item.get('outputTokens', 0) for item in metrics.values())} "
        f"firstChunkMs={[item.get('firstChunkMs') for item in metrics.values()]} published=True"
    )
