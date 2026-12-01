import asyncio
import json
import re
from contextlib import nullcontext
from datetime import datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from agentscope.credential import OpenAICredential
from agentscope.message import AssistantMsg, TextBlock, ThinkingBlock, UserMsg
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState, Task
from agentscope.tool import FunctionTool, TaskGet, TaskList
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from server.agent.model import BudgetedModel, create_model
from server.agent.planner import plan_report
from server.agent.runtime import PresentationReview, ReviewIssue, Runtime, build_agent, skill_context
from server.agent.session import conversation_checkpoint, restore_conversation
from server.config import Failure, Policy, Settings
from server.tasks import worker


class ScriptedModel(BudgetedModel):
    def __init__(self, steps, runtime=None, budget_scope="parent"):
        self.steps = iter(steps)
        self.calls = 0
        super().__init__(
            runtime=runtime or Counter(),
            budget_scope=budget_scope,
            credential=OpenAICredential(api_key="test-only"),
            model="scripted",
            stream=False,
            max_retries=0,
            parameters=self.Parameters(max_tokens=2048, parallel_tool_calls=False),
            client_kwargs={
                "max_retries": 0,
                "http_client": httpx.AsyncClient(transport=httpx.MockTransport(self.respond)),
            },
        )

    def respond(self, request):
        self.calls += 1
        item = next(self.steps)
        message = {"role": "assistant", "content": item if isinstance(item, str) else None}
        if not isinstance(item, str):
            message["tool_calls"] = [
                {
                    "id": f"c{self.calls}",
                    "type": "function",
                    "function": {"name": item[0], "arguments": json.dumps(item[1])},
                }
            ]
        return httpx.Response(
            200,
            json={
                "id": f"r{self.calls}",
                "object": "chat.completion",
                "created": 1,
                "model": "scripted",
                "choices": [
                    {"index": 0, "message": message, "finish_reason": "stop" if isinstance(item, str) else "tool_calls"}
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )


class Counter:
    def __init__(self, limit=10):
        self.settings = Settings(_env_file=None)
        self.count = 0
        self.limit = limit
        self.metrics = []

    def guard(self):
        return None

    def model_progress(self, phase="model", budget_scope="parent"):
        pass

    def model_metrics(self, **metrics):
        self.metrics.append(metrics)

    def consume(self, kind, budget_scope="parent"):
        self.count += 1
        if self.count > self.limit:
            raise Failure("预算耗尽")
        return self.count


async def test_model_usage_reports_real_average_tokens_per_second():
    runtime = Counter()
    model = ScriptedModel(["完成"], runtime)
    try:
        await model([UserMsg(name="user", content="生成报表")])
    finally:
        await model.client.close()

    assert runtime.metrics[0]["state"] == "waiting"
    completed = runtime.metrics[-1]
    assert completed["state"] == "completed"
    assert completed["inputTokens"] == 20 and completed["outputTokens"] == 10
    assert completed["tokensPerSecond"] > 0 and completed["elapsedSeconds"] > 0


async def test_tool_activity_exposes_only_name_and_status():
    store = Mock()
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "tool-events"}, Event())
    runtime.consume = Mock(return_value=1)

    async def execute_report_query(sql: str, password: str):
        return {"datasetId": "safe"}

    await runtime.wrap(execute_report_query).call(
        sql="SELECT secret_value FROM private_table",
        password="do-not-publish",
    )

    activities = [call.args[1] for call in store.activities.call_args_list]
    assert [item["status"] for item in activities] == ["running", "succeeded"]
    assert all(item["kind"] == "tool" and item["tool"] == "execute_report_query" for item in activities)
    public = json.dumps(activities, ensure_ascii=False)
    assert "SELECT secret_value" not in public
    assert "private_table" not in public
    assert "do-not-publish" not in public


def test_plan_activities_use_safe_fixed_descriptions():
    store = Mock()
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "plan-events"}, Event())
    runtime.conversation = AgentState(session_id="plan-events")
    runtime.conversation.tasks_context.tasks = [
        Task(
            id="1",
            subject="SELECT secret FROM private_table",
            description="执行 SQL SELECT password FROM users",
            metadata={"capability": "direct_query"},
            owner="parent",
            state="in_progress",
        )
    ]

    runtime.sync_plan_activities()

    activity = store.activities.call_args.args[1]
    assert activity["kind"] == "plan" and activity["status"] == "running"
    assert activity["title"] == "准备并验证报表数据"
    public = json.dumps(activity, ensure_ascii=False)
    assert "SELECT" not in public and "password" not in public and "private_table" not in public


@pytest.mark.parametrize(
    "results,failed",
    [
        ([{"message": "时间参数格式错误"}], True),
        ([{"datasetId": "ok"}, {"message": "筛选条件错误"}], True),
        ([{"datasetId": "ok"}], False),
    ],
)
@pytest.mark.parametrize("tool_name", ["explore_sql_batch", "publish_query_report"])
async def test_batch_failures_trigger_correction_reasoning(results, failed, tool_name):
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "batch-errors"}, Event())
    runtime.consume = Mock(return_value=1)
    runtime.discovered = True

    async def explore_sql_batch():
        return {"results": results}

    explore_sql_batch.__name__ = tool_name
    model = ScriptedModel([], runtime)
    try:
        await runtime.wrap(explore_sql_batch).call()
        assert runtime.tool_needs_correction is failed
        assert model._report_effort(None) == ("medium" if failed else "none")
        assert model._report_effort(None) == ("high" if failed else "none")
        activity = runtime.store.activities.call_args.args[1]
        assert activity["status"] == ("failed" if failed else "succeeded")
    finally:
        await model.client.close()


@pytest.mark.parametrize("with_data", [True, False])
def test_last_model_turn_reserves_publish_opportunity(with_data):
    runtime = Runtime(Settings(_env_file=None), None, None, None, {"id": "last-turn"}, Event())
    runtime.model_usage = runtime.settings.model_calls
    runtime.display_fallback_active = True
    if with_data:
        runtime.datasets["d"] = {}
    tools = [
        {"function": {"name": name}}
        for name in (
            "choose_visuals",
            "trial_report_sql",
            "explore_sql_batch",
            "publish_report",
            "publish_query_report",
            "request_clarification",
        )
    ]
    expected = {"publish_query_report", "request_clarification"}
    if with_data:
        expected.add("publish_report")
    assert {tool["function"]["name"] for tool in runtime.report_tools(tools)} == expected


@pytest.mark.parametrize("budget", ["model", "tool"])
def test_first_publication_leaves_room_for_repair_tools(budget):
    runtime = Runtime(Settings(_env_file=None, model_calls=12), None, None, None, {"id": "repair-turns"}, Event())
    runtime.datasets["d"] = {}
    runtime.display_fallback_active = True
    if budget == "model":
        runtime.model_usage = 9
    else:
        runtime.tool_usage = runtime.settings.tool_calls - 4
    names = {"publish_report", "publish_query_report", "trial_report_sql", "explore_sql_batch", "request_clarification"}
    tools = [{"function": {"name": name}} for name in names]
    assert {t["function"]["name"] for t in runtime.report_tools(tools)} == {
        "publish_report",
        "publish_query_report",
        "request_clarification",
    }
    runtime.pending_report = {"datasetId": "d", "blocks": []}
    assert {t["function"]["name"] for t in runtime.report_tools(tools)} == names
    runtime.model_usage = 12
    assert {t["function"]["name"] for t in runtime.report_tools(tools)} == {
        "publish_report",
        "publish_query_report",
        "request_clarification",
    }


async def test_failed_trial_logs_original_error_without_publishing_sql(caplog):
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "diagnostic"}, Event())
    error = "数据库执行失败：Unknown column 'bad_field' in 'field list'"
    runtime._trial_report_sql = AsyncMock(return_value={"message": error, "failedCase": "第1组"})
    sql = "SELECT bad_field FROM biz.events"
    result = await runtime._run_trial({"activityId": "a", "attempt": 1}, sql, {})
    assert result["message"] == error
    assert error in caplog.text and sql in caplog.text and "activityId=a" in caplog.text
    public = json.dumps(runtime.store.activities.call_args.args[1])
    assert sql not in public and "bad_field" not in public


async def test_metadata_catalog_includes_native_function_names_before_sql_generation():
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "catalog"}, Event())
    runtime.guard = Mock(return_value=({}, Policy(tables={"a": {"orders": ["id"]}})))
    catalog = await runtime.discover_metadata()
    assert {"SPACE", "REPEAT", "DATABASE", "SCHEMA", "DATE_FORMAT"} <= set(catalog["allowedFunctions"])
    assert not {"TIME_TO_STR", "CURRENT_SCHEMA", "SLEEP"} & set(catalog["allowedFunctions"])
    runtime.metadata_result = {"allowedFunctions": catalog["allowedFunctions"] + ["REPLACE"]}
    assert "REPLACE" in (await runtime.discover_metadata())["allowedFunctions"]


@pytest.mark.parametrize("tool_name", ["trial_report_sql", "explore_sql_batch", "publish_query_report"])
def test_sql_tools_expose_shared_filter_and_time_contracts(tool_name):
    runtime = Runtime(Settings(_env_file=None), None, None, None, {"id": "schema"}, Event())
    schema = runtime.wrap(getattr(runtime, tool_name)).input_schema
    definitions = schema["$defs"]
    assert definitions["ReportFilter"]["required"] == ["label", "type", "default"]
    assert definitions["RollingRange"]["properties"]["count"]["minimum"] == 1
    assert "month" in definitions["CalendarRange"]["properties"]["unit"]["enum"]
    assert any(item.get("enum") == ["fixed", "last7Days"] for item in schema["properties"]["timeRange"]["anyOf"])


def test_sql_tools_expose_diagnostic_result_use_without_a_publishable_dataset():
    runtime = Runtime(Settings(_env_file=None), None, None, None, {"id": "schema"}, Event())
    trial = runtime.wrap(runtime.trial_report_sql).input_schema
    assert trial["properties"]["resultUse"]["enum"] == ["report", "diagnostic"]
    batch = runtime.wrap(runtime.explore_sql_batch).input_schema
    item = batch["$defs"][batch["properties"]["probes"]["items"]["$ref"].split("/")[-1]]
    assert item["properties"]["resultUse"]["enum"] == ["report", "diagnostic"]


@pytest.mark.parametrize("column", ["recordtime", "not_authorized"])
async def test_delegated_schema_checks_actual_fields_and_uses_child_budget(column):
    policy = Policy(
        tables={"port": {"filings": ["recordtime"]}},
        table_metadata={"port.filings": {"description": "进出港报备", "columns": {"recordtime": "报备时间"}}},
    )
    runtime = Runtime(Settings(_env_file=None), Mock(), Mock(), None, {"id": "select"}, Event())
    runtime.guard = Mock(return_value=({}, policy))
    runtime.consume = Mock(return_value=1)
    runtime.query.metadata.return_value = {"tables": {"port": {"filings": {"recordtime": "datetime"}}}}
    scopes = []

    def child_model(scope):
        scopes.append(scope)
        return ScriptedModel(
            [
                ("read_table_details", {"tables": ["port.filings"]}),
                (
                    "GenerateStructuredOutput",
                    {
                        "tables": [{"table": "port.filings", "columns": [column]}],
                        "rationale": "按报备时间统计",
                        "checks": "",
                    },
                ),
            ],
            runtime,
            scope,
        )

    runtime.create_child_model = child_model
    result = await runtime.explore_schema("按报备日期统计")
    if column == "recordtime":
        assert result["tables"] == {"port.filings": {"recordtime": {"types": ["datetime"], "description": "报备时间"}}}
    else:
        assert "message" in result and "tables" not in result
    assert len(scopes) == 1 and scopes[0].startswith("schema-")
    assert [call.args for call in runtime.consume.call_args_list] == [
        ("model", scopes[0]),
        ("tool", scopes[0]),
        ("model", scopes[0]),
    ]
    runtime.model_usage = runtime.settings.model_calls - 1
    assert runtime.report_tools([{"function": {"name": "explore_schema"}}]) == []


def test_report_tools_follow_the_requested_work_and_available_data():
    runtime = Runtime(Settings(_env_file=None), None, None, None, {"id": "tools"}, Event())
    names = (
        "discover_metadata",
        "request_clarification",
        "publish_query_report",
        "trial_report_sql",
        "publish_report",
        "explore_display",
    )
    tools = [{"function": {"name": name}} for name in names]

    def offered():
        return {tool["function"]["name"] for tool in runtime.report_tools(tools)}

    assert offered() == set(names[:4])
    runtime.discovered = True
    assert offered() == set(names[:4])
    runtime.multiple_datasets = True
    assert offered() == set(names[:4])
    runtime.datasets["existing"] = {}
    assert offered() == set(names) - {"explore_display"}
    runtime.discovered = False
    assert "publish_report" in offered()  # Display-only revision can reuse its snapshot.
    runtime.original = {"dataset": {"datasetId": "existing"}, "blocks": [{"kind": "table"}]}
    assert "explore_display" not in offered()
    publish_schema = runtime.wrap(runtime.publish_report).input_schema
    assert '"minimum": 1' in json.dumps(publish_schema["properties"]["replaceBlocks"])

    runtime.original = None
    runtime.datasets.clear()
    runtime.exploration_goal = "开放式多维展示"
    runtime.conversation = AgentState(session_id="tools")
    runtime.conversation.tasks_context.tasks = [
        Task(subject="探索展示方案", description="验证互补维度。", metadata={"capability": "display_exploration"})
    ]
    assert offered() == {"explore_display", "request_clarification"}
    runtime.display_attempted = True
    assert offered() == set(names[:4])

    runtime.display_attempted = False
    runtime.conversation.tasks_context.tasks[0].state = "completed"
    assert offered() == set(names[:4])

    runtime.tool_usage = runtime.settings.tool_calls - 1
    assert offered() == {"publish_query_report", "request_clarification"}
    runtime.datasets["existing"] = {}
    assert offered() == {"publish_report", "publish_query_report", "request_clarification"}

    runtime.tool_usage = 0
    runtime.datasets.clear()
    runtime.display_fallback_active = True
    fallback_tools = [
        {"function": {"name": name}}
        for name in (
            "explore_sql_batch",
            "publish_report",
            "request_clarification",
        )
    ]

    def fallback_offered():
        return {tool["function"]["name"] for tool in runtime.report_tools(fallback_tools)}

    assert fallback_offered() == {"explore_sql_batch", "request_clarification"}
    runtime.datasets.update({str(index): {} for index in range(4)})
    assert fallback_offered() == {"explore_sql_batch", "publish_report", "request_clarification"}


async def test_structured_report_plan_routes_semantics_without_keyword_matching():
    policy = Policy(tables={"main": {"alarms": ["time", "type"]}})
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "plan"}, Event())
    runtime.consume = Mock(return_value=1)
    scopes = []

    def child_model(scope):
        scopes.append(scope)
        return ScriptedModel(
            [
                (
                    "TaskCreate",
                    {
                        "subject": "探索展示方案",
                        "description": "验证互补维度。",
                        "metadata": {"capability": "display_exploration"},
                    },
                ),
                (
                    "TaskCreate",
                    {"subject": "审阅页面", "description": "检查组件和字段。", "metadata": {"capability": "review"}},
                ),
                (
                    "TaskCreate",
                    {"subject": "发布报表", "description": "保存结构化结果。", "metadata": {"capability": "publish"}},
                ),
                "已完成规划。",
            ],
            runtime,
            scope,
        )

    runtime.create_child_model = child_model
    state = AgentState(session_id="plan")
    approach = await plan_report(runtime, "哪些内容放在一起更适合业务人员查看", policy, state)

    assert approach == "display_exploration"
    assert [task.owner for task in state.tasks_context.tasks] == ["display_explorer", "reviewer", "parent"]
    assert [task.blocked_by for task in state.tasks_context.tasks] == [[], ["1"], ["2"]]
    assert len(scopes) == 1 and scopes[0].startswith("plan-")
    assert sum(call.args == ("model", scopes[0]) for call in runtime.consume.call_args_list) == 3


async def test_existing_report_uses_direct_plan_without_model_call():
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "revision-plan"}, Event())
    runtime.create_child_model = Mock()

    state = AgentState(session_id="revision-plan")
    approach = await plan_report(runtime, "把第二张图移到前面", Policy(), state, base_report=True)

    assert approach == "direct"
    assert [task.metadata["capability"] for task in state.tasks_context.tasks] == [
        "direct_query",
        "review",
        "publish",
    ]
    runtime.create_child_model.assert_not_called()


async def test_batch_overlaps_independent_probes_and_keeps_results_in_request_order():
    runtime = Runtime(Settings(_env_file=None, max_active=2), Mock(), None, None, {"id": "batch"}, Event())
    runtime.authorized_tables = {}
    runtime.discovered, runtime.exploration_goal = True, "分析分布"
    runtime.consume = Mock()
    release = asyncio.Event()
    active = peak = 0

    async def trial(sql, filters, purpose, activity_id):
        nonlocal active, peak
        assert filters == {"area": "shared"}
        active += 1
        peak = max(peak, active)
        if active == 20:
            release.set()
        await asyncio.wait_for(release.wait(), 1)
        await asyncio.sleep(0.01)
        active -= 1
        if sql == "c":
            return {"message": "字段需要调整"}
        runtime.probes[sql] = {"question": purpose}
        return {"datasetId": sql, "returnedRows": 2, "truncated": False}

    runtime._trial_report_sql = trial
    probes = [dict(purpose=f"查询{i}", sql=f"sql{i}") for i in range(21)]
    probes[2] = dict(purpose="失败查询", sql="c")
    runtime.tool_usage = runtime.settings.tool_calls - 1
    reply = await runtime.explore_sql_batch(probes, {"area": "shared"})
    assert peak == 20
    assert [r["purpose"] for r in reply["results"]] == [probe["purpose"] for probe in probes]
    assert [r.get("datasetId") for r in reply["results"]] == [
        probe["sql"] if probe["sql"] != "c" else None for probe in probes
    ]
    assert {r["publishAs"] for r in reply["results"] if "datasetId" in r} == {f"Q{i}" for i in range(1, 21)}
    assert "message" in reply["results"][2]
    updates = [item for call in runtime.store.activities.call_args_list for item in call.args[1:]]
    assert [a["title"] for a in updates[:21]] == [probe["purpose"] for probe in probes]
    assert len({a["parentActivityId"] for a in updates}) == 1
    for queued in updates[:21]:
        states = [a["status"] for a in updates if a["activityId"] == queued["activityId"]]
        assert states == ["queued", "running", "failed" if queued["title"] == "失败查询" else "succeeded"]
    assert "message" in await runtime.explore_sql_batch([])
    repeated = await runtime.explore_sql_batch(probes[:1] * 2, {"area": "shared"})
    assert [item["datasetId"] for item in repeated["results"]] == ["sql0", "sql0"]
    runtime.consume.assert_not_called()  # The batch is charged once by the tool wrapper.


async def test_batch_fatal_error_waits_for_sibling_cleanup():
    runtime = Runtime(Settings(_env_file=None, max_active=2), Mock(), None, None, {"id": "batch"}, Event())
    runtime.authorized_tables = {}
    runtime.discovered, runtime.exploration_goal = True, "分析分布"
    runtime.consume = Mock()
    started, stopped = asyncio.Event(), asyncio.Event()

    async def trial(sql, filters, purpose, activity_id):
        if sql == "a":
            await asyncio.wait_for(started.wait(), 1)
            raise Failure("任务已停止", 409)
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    runtime._trial_report_sql = trial
    with pytest.raises(Failure, match="任务已停止"):
        await runtime.explore_sql_batch([dict(purpose=name, sql=name) for name in "ab"])
    assert stopped.is_set()


async def test_batch_keeps_report_and_diagnostic_uses_separate_for_the_same_sql():
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "batch-use"}, Event())
    runtime.authorized_tables = {}
    calls = []

    async def trial(activity, sql, filters, **options):
        calls.append(options.get("resultUse", "report"))
        if options.get("resultUse") == "diagnostic":
            return {"resultUse": "diagnostic", "returnedRows": 1, "truncated": False}
        return {"datasetId": "report", "returnedRows": 1, "truncated": False}

    runtime._run_trial = trial
    result = await runtime.explore_sql_batch(
        [
            {"purpose": "确认格式", "sql": "SELECT 1", "resultUse": "diagnostic"},
            {"purpose": "正式指标", "sql": "SELECT 1"},
        ]
    )

    assert sorted(calls) == ["diagnostic", "report"]
    assert "datasetId" not in result["results"][0]
    assert result["results"][1]["datasetId"] == "report"


async def test_child_batch_failure_keeps_successful_sibling_results():
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "batch"}, Event())
    runtime.authorized_tables = {}
    runtime.guard = Mock()
    entered = asyncio.Event()
    release, finished = Event(), Event()
    loop = asyncio.get_running_loop()

    def query():
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(3)
            if runtime.cancelled.is_set():
                raise Failure("任务已停止", 409)
            return {"datasetId": "next", "returnedRows": 1, "truncated": False}
        finally:
            finished.set()

    async def trial(sql, filters, purpose, activity_id):
        if sql == "failed":
            await entered.wait()
            raise Failure("子查询不可用", 503)
        return await runtime.blocking(query)

    runtime._trial_report_sql = trial
    batch = asyncio.create_task(runtime.explore_sql_batch([{"sql": "failed"}, {"sql": "slow"}]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not batch.done()
        assert not finished.is_set()
    finally:
        release.set()
    batch_result = await batch
    assert batch_result["results"][0]["message"] == "子查询不可用"
    assert batch_result["results"][1]["datasetId"] == "next"
    assert finished.is_set()
    assert not runtime.cancelled.is_set()
    result = await runtime.explore_sql_batch([{"sql": "next"}])
    assert result["results"][0]["datasetId"] == "next"
    runtime.store.finish.assert_not_called()


@pytest.mark.parametrize(
    "error", [PoolTimeout("pool busy"), TimeoutError(), Failure("查询执行超时", 409, "query_timeout")]
)
async def test_batch_timeout_is_returned_for_correction(error):
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "batch"}, Event())
    runtime.authorized_tables = {}
    runtime.guard = Mock()

    async def trial(sql, *args, **kwargs):
        if sql == "slow":
            raise error
        return {"datasetId": "ready", "returnedRows": 1, "truncated": False}

    runtime._trial_report_sql = trial
    result = await runtime.explore_sql_batch([{"sql": "slow"}, {"sql": "ready"}])

    assert "message" in result["results"][0]
    assert result["results"][1]["datasetId"] == "ready"
    assert not runtime.cancelled.is_set()
    runtime.store.finish.assert_not_called()


@pytest.mark.parametrize("stop_source", ["user", "shutdown", "failed"])
async def test_worker_cancels_whole_task_and_waits_for_query_cleanup(stop_source, monkeypatch, caplog):
    caplog.set_level("INFO", logger="server.report")
    observed = asyncio.Event()
    release, finished, shutdown = Event(), Event(), Event()
    loop = asyncio.get_running_loop()
    if stop_source == "shutdown":
        shutdown.set()
    store, db = Mock(), Mock()
    store.db.side_effect = lambda *args, **kwargs: nullcontext(db)
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = {
        "status": "failed" if stop_source == "failed" else "running",
        "phase": "timeout" if stop_source == "failed" else "query",
        "cancel": stop_source == "user",
    }

    async def run(runtime):
        def query():
            try:
                assert runtime.cancelled.wait(3)
                loop.call_soon_threadsafe(observed.set)
                assert release.wait(3)
            finally:
                finished.set()

        await runtime.blocking(query)

    monkeypatch.setattr(Runtime, "run", run)
    pending = asyncio.create_task(
        worker.execute(
            Settings(_env_file=None), store, None, None, {"id": "stop", "kind": "generate"}, shutdown=shutdown
        )
    )
    try:
        await asyncio.wait_for(observed.wait(), 2)
        assert not pending.done()
        assert not finished.is_set()
    finally:
        release.set()
    await asyncio.wait_for(pending, 2)
    assert finished.is_set()
    if stop_source == "failed":
        store.finish.assert_not_called()
        assert "status=failed phase=timeout" in caplog.text
    else:
        store.finish.assert_called_once_with("stop", "cancelled" if stop_source == "user" else "worker_lost")
    assert "Worker 请求停止" in caplog.text


@pytest.mark.parametrize("errno", [4012, 6002])
@pytest.mark.parametrize("failure_phase", ["read", "update"])
async def test_worker_stops_task_on_heartbeat_error_without_retrying(errno, failure_phase, monkeypatch, caplog):
    store, db = Mock(), Mock()
    store.db.side_effect = lambda *args, **kwargs: nullcontext(db)
    release = asyncio.Event()
    calls = 0
    finished = False
    reads = 0
    writes = 0

    async def run(runtime):
        nonlocal calls, finished
        calls += 1
        try:
            await release.wait()
        finally:
            finished = True

    def execute(sql, _params):
        nonlocal reads, writes
        if sql.startswith("SELECT"):
            reads += 1
            if failure_phase == "read":
                raise OperationalError(None, None, RuntimeError(errno, "Transaction failed"))
            row = {
                "status": "running",
                "phase": "model",
                "cancel": 0,
            }
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))
        writes += 1
        raise OperationalError(None, None, RuntimeError(errno, "Transaction failed"))

    db.exec_driver_sql.side_effect = execute
    monkeypatch.setattr(Runtime, "run", run)
    await asyncio.wait_for(
        worker.execute(Settings(_env_file=None), store, None, None, {"id": "t", "kind": "generate"}), 4
    )

    assert calls == 1 and finished and reads == 1
    assert writes == int(failure_phase == "update")
    store.engine.dispose.assert_not_called()
    store.finish.assert_called_once_with("t")
    assert f"errno={errno}" in caplog.text


async def test_worker_surfaces_claim_error_without_polling_again(monkeypatch):
    store, query, executor = Mock(), Mock(), Mock()
    error = OperationalError(None, None, RuntimeError(6325, "ob clog disk hang"))
    store.claim.side_effect = error
    settings = Settings(_env_file=None)
    monkeypatch.setattr(worker, "Settings", lambda: settings)
    monkeypatch.setattr(worker, "Store", lambda *_: store)
    monkeypatch.setattr(worker, "QueryService", lambda *_: query)
    monkeypatch.setattr(worker, "ThreadPoolExecutor", lambda **_: executor)

    with pytest.raises(OperationalError) as raised:
        await worker.run()

    assert raised.value is error
    store.claim.assert_called_once()
    executor.shutdown.assert_called_once_with(wait=True)
    store.engine.dispose.assert_called_once()
    query.engine.dispose.assert_called_once()


async def test_worker_keeps_polling_when_one_task_cannot_persist_its_final_state(monkeypatch, caplog):
    store, query, executor = Mock(), Mock(), Mock()
    store.claim.side_effect = [{"id": "failed-task", "kind": "generate"}, None]
    settings = Settings(_env_file=None, max_active=1)
    monkeypatch.setattr(worker, "Settings", lambda: settings)
    monkeypatch.setattr(worker, "Store", lambda *_: store)
    monkeypatch.setattr(worker, "QueryService", lambda *_: query)
    monkeypatch.setattr(worker, "ThreadPoolExecutor", lambda **_: executor)
    loop = asyncio.get_running_loop()
    failed = loop.create_future()
    failed.set_exception(OperationalError(None, None, RuntimeError(4012, "Transaction result is unknown")))
    monkeypatch.setattr(loop, "run_in_executor", lambda *_: failed)

    async def call(function, *args):
        return function(*args)

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(worker.asyncio, "to_thread", call)
    monkeypatch.setattr(worker.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await worker.run()

    assert store.claim.call_count == 2
    assert "taskId=failed-task" in caplog.text and "errno=4012" in caplog.text
    executor.shutdown.assert_called_once_with(wait=True)


async def test_filter_revision_batch_validates_shared_trials_and_returns_replacements():
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "batch-revision"}, Event())
    runtime.authorized_tables = {}
    runtime.original = {
        "dataset": {"datasetId": "old-a"},
        "datasets": {"old-b": {"datasetId": "old-b"}},
    }
    calls = []

    async def trial(activity, sql, filters, trials, timeBounds, timeRange, purpose):
        calls.append((sql, filters, trials, timeBounds, timeRange, purpose))
        return {
            "datasetId": f"new-{sql}",
            "returnedRows": 1,
            "truncated": False,
            "preview": [{"value": 1}],
            "previewComplete": True,
        }

    runtime._run_trial = trial
    probes = [
        {"purpose": "指标", "sql": "a", "baseDatasetId": "old-a"},
        {"purpose": "分布", "sql": "b", "baseDatasetId": "old-b"},
    ]
    filters = {
        "build_year": {"label": "建造年份", "type": "string", "default": None},
        "ship_name": {"label": "船名", "type": "string", "default": None},
    }
    trials = [{"build_year": "2022"}, {"ship_name": "鲁荣远渔运"}]
    result = await runtime.explore_sql_batch(probes, filters, trials, [], "fixed")

    assert result["replaceDatasets"] == {"old-a": "new-a", "old-b": "new-b"}
    assert [item["datasetId"] for item in result["results"]] == ["new-a", "new-b"]
    assert all("preview" not in item and "previewComplete" not in item for item in result["results"])
    assert calls == [
        ("a", filters, trials, [], "fixed", "指标"),
        ("b", filters, trials, [], "fixed", "分布"),
    ]
    invalid = await runtime.explore_sql_batch(
        [{"purpose": "错误映射", "sql": "c", "baseDatasetId": "missing"}], filters, trials
    )
    assert "baseDatasetId" in invalid["message"]


async def test_filter_revision_finishes_in_two_parent_model_calls_after_batch_validation():
    task = {"id": "fast-revision", "status": "running"}
    db, store = Mock(), Mock()
    store.db.side_effect = lambda *args, **kwargs: nullcontext(db)
    db.exec_driver_sql.return_value.scalar_one.side_effect = lambda: task["status"]
    runtime = Runtime(Settings(_env_file=None), store, None, None, task, Event())
    runtime.guard = Mock()
    runtime.consume = Mock(side_effect=[1, 2])
    seen = []

    async def explore_sql_batch(probes: list[dict], filters: dict, trials: list[dict]) -> dict:
        seen.append(("batch", probes, filters, trials))
        return {"replaceDatasets": {"old": "new"}}

    async def publish_report(datasetId: str, blocks: list[dict], replaceDatasets: dict[str, str]) -> dict:
        seen.append(("publish", datasetId, blocks, replaceDatasets))
        task["status"] = "completed"
        return {"reportId": "report", "version": 2}

    model = ScriptedModel(
        [
            (
                "explore_sql_batch",
                {
                    "probes": [{"sql": "SELECT 1", "baseDatasetId": "old"}],
                    "filters": {"year": {"label": "年份", "type": "string", "default": None}},
                    "trials": [{"year": "2022"}],
                },
            ),
            (
                "publish_report",
                {"datasetId": "new", "blocks": [], "replaceDatasets": {"old": "new"}},
            ),
        ],
        runtime,
    )
    tools = [
        FunctionTool(
            fn,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="宿主批准的受控工具"),
            is_concurrency_safe=False,
        )
        for fn in (explore_sql_batch, publish_report)
    ]
    agent = build_agent(Settings(_env_file=None), model, tools)
    try:
        assert await runtime._run_report_turn(agent, UserMsg(name="user", content="增加共享筛选"))
    finally:
        await model.client.close()

    assert model.calls == 2
    assert [item[0] for item in seen] == ["batch", "publish"]


async def test_component_deletion_uses_one_parent_call_without_querying_data():
    task = {
        "id": "delete-component",
        "status": "running",
        "kind": "revision",
        "payload": json.dumps({"instruction": "删除船体材质分布组件"}),
    }
    policy = Policy(model_data_allowed=True)
    db, store, reports = Mock(), Mock(), Mock()
    store.db.side_effect = lambda *args, **kwargs: nullcontext(db)
    store.guard.return_value = (task, policy)
    db.exec_driver_sql.return_value.scalar_one.side_effect = lambda: task["status"]
    runtime = Runtime(Settings(_env_file=None), store, None, reports, task, Event())
    runtime.consume = Mock(return_value=1)
    base = {
        "datasetId": "base",
        "columns": {"total": "integer", "name": "string"},
        "rows": [{"total": 10, "name": "A"}],
        "returnedRows": 1,
        "truncated": False,
        "parameters": {},
    }
    material = {
        "datasetId": "material",
        "columns": {"material": "string", "total": "integer"},
        "rows": [{"material": "钢质", "total": 6}],
        "returnedRows": 1,
        "truncated": False,
        "parameters": {},
    }
    runtime.datasets = {"base": base, "material": material}
    runtime.original = {
        "dataset": base,
        "datasets": {"material": material},
        "blocks": [
            {"kind": "metric", "title": "渔船总量", "y": "total"},
            {
                "kind": "bar",
                "datasetId": "material",
                "title": "船体材质分布",
                "x": "material",
                "y": "total",
            },
            {"kind": "table", "title": "基础信息明细", "columns": ["name"]},
        ],
        "summary": "本报表展示渔船总量、船体材质分布和基础信息明细。",
        "columnLabels": {"total": "数量", "name": "船名", "material": "船体材质"},
    }
    runtime.conversation = AgentState(session_id="delete-component")
    await plan_report(runtime, task["payload"], policy, runtime.conversation, base_report=True)

    review_scope = None

    def child_model(scope):
        nonlocal review_scope
        review_scope = scope
        return ScriptedModel(
            [("GenerateStructuredOutput", {"approved": True, "rationale": "指定组件已删除。", "issues": []})],
            runtime,
            scope,
        )

    runtime.create_child_model = child_model

    def publish(*args, **kwargs):
        task["status"] = "completed"
        return {"reportId": "report", "version": 2}

    reports.publish.side_effect = publish
    parent = ScriptedModel(
        [
            (
                "publish_report",
                {
                    "datasetId": "base",
                    "blocks": [],
                    "summary": "本报表展示渔船总量和基础信息明细。",
                    "replaceBlocks": [2],
                },
            )
        ],
        runtime,
    )
    agent = build_agent(
        Settings(_env_file=None),
        parent,
        [
            runtime.wrap(runtime.discover_metadata),
            runtime.wrap(runtime.explore_display),
            runtime.wrap(runtime.trial_report_sql),
            runtime.wrap(runtime.explore_sql_batch),
            runtime.wrap(runtime.publish_report),
        ],
        state=runtime.conversation.model_copy(deep=True),
    )
    try:
        assert await runtime._run_report_turn(agent, UserMsg(name="user", content=task["payload"]))
    finally:
        await parent.client.close()

    assert parent.calls == 1
    assert review_scope == "review-delete-component"
    assert [block["title"] for block in reports.publish.call_args.args[2]] == ["渔船总量", "基础信息明细"]
    assert reports.publish.call_args.args[3] == "本报表展示渔船总量和基础信息明细。"
    parent_calls = [call.args for call in runtime.consume.call_args_list if call.args[-1] == "parent"]
    assert parent_calls == [("model", "parent"), ("tool", "parent")]


async def test_validation_subagents_overlap_and_keep_separate_budgets():
    policy = Policy(tables={})
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "validation"}, Event())
    runtime.authorized_tables = {}
    runtime.guard = Mock(return_value=({}, policy))
    runtime.consume = Mock(return_value=1)
    schema = runtime.wrap(runtime.validate_with_subagents).input_schema
    item = schema["$defs"][schema["properties"]["validations"]["items"]["$ref"].split("/")[-1]]
    assert set(item["properties"]) == {"purpose", "sql", "filters", "trials", "timeBounds", "timeRange"}
    assert item["required"] == ["sql"]
    second = asyncio.Event()
    active = peak = 0

    async def trial(sql, filters, trials, time_bounds, time_range, purpose="", **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if sql == "a":
            await asyncio.wait_for(second.wait(), 1)
        else:
            second.set()
        active -= 1
        runtime.datasets[sql] = {
            "datasetId": sql,
            "columns": {"value": "integer"},
            "returnedRows": 1,
            "truncated": False,
        }
        runtime.probes[sql] = {"question": purpose}
        return {"datasetId": sql, "returnedRows": 1, "truncated": False}

    runtime.trial_report_sql = trial
    scopes = []

    def child_model(scope):
        index = len(scopes)
        scopes.append(scope)
        sql = "ab"[index]
        return ScriptedModel(
            [
                ("validate_sql", {"sql": sql, "filters": {}, "trials": []}),
                ("GenerateStructuredOutput", {"datasetId": sql, "rationale": f"已核实{sql}"}),
            ],
            runtime,
            scope,
        )

    runtime.create_child_model = child_model
    result = await runtime.validate_with_subagents(
        [
            {"purpose": "总量", "sql": "a"},
            {"purpose": "趋势", "sql": "b"},
        ]
    )
    assert peak == 2
    assert [item["datasetId"] for item in result["results"]] == ["a", "b"]
    assert [item["publishAs"] for item in result["results"]] == ["Q1", "Q2"]
    assert len(scopes) == 2 and all(scope.startswith("validation-") for scope in scopes)
    calls = [call.args for call in runtime.consume.call_args_list]
    for scope in scopes:
        assert calls.count(("model", scope)) == 2
        assert calls.count(("tool", scope)) == 1
    assert all(call[1] != "parent" for call in calls)
    runtime.store.finish.assert_not_called()
    assert not runtime.cancelled.is_set()


async def test_failed_validation_child_does_not_finish_parent_task():
    policy = Policy(tables={})
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "validation"}, Event())
    runtime.authorized_tables = {}
    runtime.guard = Mock(return_value=({}, policy))
    runtime.consume = Mock(return_value=1)

    async def trial(sql, *args, purpose="", **kwargs):
        if sql == "a":
            runtime.datasets[sql] = {
                "datasetId": sql,
                "columns": {"value": "integer"},
                "returnedRows": 1,
                "truncated": False,
            }
            runtime.probes[sql] = {"question": purpose}
        return {"datasetId": sql, "returnedRows": 1, "truncated": False}

    runtime.trial_report_sql = trial
    models = iter(
        [
            [
                ("validate_sql", {"sql": "a", "filters": {}}),
                ("GenerateStructuredOutput", {"datasetId": "a", "rationale": "成功"}),
            ],
            [
                ("validate_sql", {"sql": "b", "filters": {}}),
                ("GenerateStructuredOutput", {"datasetId": "missing", "rationale": "失败"}),
            ],
        ]
    )
    runtime.create_child_model = lambda scope: ScriptedModel(next(models), runtime, scope)
    result = await runtime.validate_with_subagents(
        [
            {"purpose": "总量", "sql": "a"},
            {"purpose": "趋势", "sql": "b"},
        ]
    )
    assert [item["status"] for item in result["results"]] == ["succeeded", "failed"]
    runtime.store.finish.assert_not_called()
    assert not runtime.cancelled.is_set()


async def test_display_explorer_uses_child_budget_and_returns_verified_plan():
    policy = Policy(tables={})
    reports = Mock()
    reports.publish.return_value = {"reportId": "report"}
    runtime = Runtime(
        Settings(_env_file=None),
        Mock(),
        None,
        reports,
        {"id": "display", "payload": json.dumps({"instruction": "多维展示报警数据"})},
        Event(),
    )
    runtime.authorized_tables = {}
    runtime.guard = Mock(return_value=({}, policy))
    runtime.consume = Mock(return_value=1)

    async def explore_sql_batch(probes, filters=None):
        assert [probe["purpose"] for probe in probes] == ["每日趋势", "类型分布", "功率分布", "设备概况"]
        runtime.datasets.update(
            {
                "daily": {
                    "datasetId": "daily",
                    "columns": {"date": "date", "total": "integer"},
                    "rows": [{"date": "2026-11-21", "total": 7}, {"date": "2026-11-22", "total": 8}],
                    "returnedRows": 2,
                    "truncated": False,
                },
                "types": {
                    "datasetId": "types",
                    "columns": {"type": "string", "total": "integer"},
                    "rows": [{"type": "越界", "total": 5}, {"type": "超速", "total": 3}],
                    "returnedRows": 2,
                    "truncated": False,
                },
                "nullable": {
                    "datasetId": "nullable",
                    "columns": {"name": "string", "power": "number"},
                    "rows": [{"name": "A", "power": None}, {"name": "B", "power": None}],
                    "returnedRows": 2,
                    "truncated": False,
                },
                "single": {
                    "datasetId": "single",
                    "columns": {"name": "string", "age": "integer", "status": "string"},
                    "rows": [{"name": "设备A", "age": 3, "status": "正常"}],
                    "returnedRows": 1,
                    "truncated": False,
                },
            }
        )
        runtime.probes.update(
            {
                "daily": {"question": "每日趋势", "returnedRows": 2},
                "types": {"question": "类型分布", "returnedRows": 2},
                "nullable": {"question": "功率分布", "returnedRows": 2},
                "single": {"question": "设备概况", "returnedRows": 1},
            }
        )
        return {
            "results": [
                {"datasetId": "daily"},
                {"datasetId": "types"},
                {"datasetId": "nullable"},
                {"datasetId": "single"},
            ]
        }

    runtime.explore_sql_batch = explore_sql_batch
    scopes = []

    def child_model(scope):
        scopes.append(scope)
        return ScriptedModel(
            [
                (
                    "explore_sql_batch",
                    {
                        "probes": [
                            {"purpose": "每日趋势", "sql": "SELECT date,total"},
                            {"purpose": "类型分布", "sql": "SELECT type,total"},
                            {"purpose": "功率分布", "sql": "SELECT name,power"},
                            {"purpose": "设备概况", "sql": "SELECT name,age,status"},
                        ],
                        "filters": {},
                    },
                ),
                ("inspect_dataset", {"datasetId": "types", "offset": 0, "limit": 50}),
                (
                    "GenerateStructuredOutput",
                    {
                        "datasets": [
                            {"datasetId": "Q1", "purpose": "展示每日趋势"},
                            {"datasetId": "Q2", "purpose": "展示类型分布"},
                            {"datasetId": "Q3", "purpose": "展示功率分布"},
                            {"datasetId": "Q4", "purpose": "展示设备概况"},
                        ],
                        "blocks": [
                            {"kind": "line", "datasetId": "Q1", "title": "每日趋势", "x": "date", "y": "total"},
                            {"kind": "bar", "datasetId": "Q2", "title": "类型分布", "x": "type", "y": "total"},
                            {
                                "kind": "bar",
                                "datasetId": "Q3",
                                "title": "功率分布",
                                "x": "name",
                                "y": "power",
                            },
                            {
                                "kind": "table",
                                "datasetId": "Q4",
                                "title": "设备概况",
                                "columns": ["name", "age", "status"],
                            },
                        ],
                        "summary": "本报表展示每日变化趋势和报警类型分布。",
                        "columnLabels": {"date": "日期", "type": "报警类型", "total": "数量"},
                        "layoutRationale": "先展示趋势，再展示分类。",
                        "omittedDimensions": [],
                    },
                ),
            ],
            runtime,
            scope,
        )

    runtime.create_child_model = child_model
    result = await runtime.explore_display("多维展示报警数据")
    assert result == {"reportId": "report"}
    assert [block["kind"] for block in reports.publish.call_args.args[2]] == ["line", "bar", "table", "table"]
    assert reports.publish.call_args.args[2][-1]["columns"] == ["name", "age", "status"]
    assert reports.publish.call_args.args[3] == "本报表展示每日变化趋势和报警类型分布。"
    assert len(scopes) == 1 and scopes[0].startswith("display-")
    calls = [call.args for call in runtime.consume.call_args_list]
    assert calls.count(("model", scopes[0])) == 3
    assert calls.count(("tool", scopes[0])) == 2
    assert all(call[1] != "parent" for call in calls)
    assert [item["datasetId"] for item in runtime.display_plan["datasets"]] == [
        "daily",
        "types",
        "nullable",
        "single",
    ]
    assert runtime.display_reason == "先展示趋势，再展示分类。"
    tools = [
        {"function": {"name": name}}
        for name in (
            "explore_sql_batch",
            "inspect_dataset",
            "publish_report",
            "request_clarification",
        )
    ]
    assert {tool["function"]["name"] for tool in runtime.report_tools(tools)} == {
        "explore_sql_batch",
        "inspect_dataset",
        "publish_report",
        "request_clarification",
    }


async def test_display_explorer_reserves_a_turn_for_batch_correction(monkeypatch):
    seen = {}

    class Child:
        def __init__(self, **kwargs):
            seen["maxIters"] = kwargs["react_config"].max_iters
            seen["systemPrompt"] = kwargs["system_prompt"]

        async def reply(self, *_args, **_kwargs):
            return SimpleNamespace(structured_output=None)

    model = SimpleNamespace(client=SimpleNamespace(close=AsyncMock()))
    runtime = Runtime(
        Settings(_env_file=None, model_calls=30, tool_calls=40),
        Mock(),
        None,
        Mock(),
        {"id": "display-correction", "payload": json.dumps({"instruction": "多维展示"})},
        Event(),
    )
    runtime.guard = Mock(return_value=({}, Policy()))
    runtime.create_child_model = Mock(return_value=model)
    monkeypatch.setattr("server.agent.display_explorer.Agent", Child)

    result = await runtime.explore_display("多维展示")
    assert result["message"] == "展示探索子 Agent未返回候选报表方案。"
    assert seen["maxIters"] == 30
    assert "可选文本筛选的 default 必须为 null" in seen["systemPrompt"]
    assert ":name_filter" in seen["systemPrompt"] and "ship_name" not in seen["systemPrompt"]
    assert "filters 键使用英文字母开头" in seen["systemPrompt"]
    assert "`库名`.`表名`" in seen["systemPrompt"]
    assert "resultUse=diagnostic" in seen["systemPrompt"]
    assert "不写当前总数" in seen["systemPrompt"]
    model.client.close.assert_awaited_once()


async def test_display_review_returns_candidate_without_bypassing_review(monkeypatch):
    reports = Mock()
    reports.publish.return_value = {"reportId": "fallback-report"}
    runtime = Runtime(
        Settings(_env_file=None),
        Mock(),
        None,
        reports,
        {"id": "review-fallback", "payload": json.dumps({"instruction": "多维展示"})},
        Event(),
    )
    runtime.conversation = AgentState(session_id="review-fallback")
    runtime.datasets["daily"] = {
        "datasetId": "daily",
        "columns": {"date": "date", "total": "integer"},
        "rows": [{"date": "2026-11-22", "total": 8}],
        "returnedRows": 1,
        "truncated": False,
    }
    runtime.probes["daily"] = {"question": "每日趋势", "returnedRows": 1, "truncated": False}

    async def plan(runtime, question):
        return {
            "datasets": [{"datasetId": "daily", "purpose": "每日趋势"}],
            "blocks": [{"kind": "table", "datasetId": "daily", "title": "每日数据"}],
            "columnLabels": {},
            "layoutRationale": "展示每日数据。",
            "omittedDimensions": [],
        }

    monkeypatch.setattr("server.agent.runtime.explore_display", plan)
    runtime._review_presentation = AsyncMock(
        return_value=PresentationReview(
            approved=False,
            rationale="需要趋势图。",
            issues=[ReviewIssue(severity="medium", message="表格不适合趋势。", block=1)],
        )
    )

    result = await runtime.explore_display("多维展示")
    assert "review" in result and result["candidate"]["blocks"][0]["title"] == "每日数据"
    runtime._review_presentation.assert_awaited_once()
    reports.publish.assert_not_called()


async def test_display_validation_failure_retains_candidate_for_repair(monkeypatch):
    reports = Mock()
    reports.publish.side_effect = [Failure("组件字段错误"), {"reportId": "fallback-report"}]
    runtime = Runtime(
        Settings(_env_file=None),
        Mock(),
        None,
        reports,
        {"id": "validation-fallback", "payload": json.dumps({"instruction": "多维展示"})},
        Event(),
    )
    runtime.conversation = AgentState(session_id="validation-fallback")
    runtime.datasets["daily"] = {
        "datasetId": "daily",
        "columns": {"date": "date", "total": "integer"},
        "rows": [{"date": "2026-11-22", "total": 8}],
        "returnedRows": 1,
        "truncated": False,
    }
    runtime.probes["daily"] = {"question": "每日趋势", "returnedRows": 1, "truncated": False}

    async def plan(runtime, question):
        return {
            "datasets": [{"datasetId": "daily", "purpose": "每日趋势"}],
            "blocks": [{"kind": "line", "datasetId": "daily", "title": "每日趋势", "x": "date", "y": "total"}],
            "columnLabels": {},
            "layoutRationale": "展示每日趋势。",
            "omittedDimensions": [],
        }

    monkeypatch.setattr("server.agent.runtime.explore_display", plan)
    runtime._review_presentation = AsyncMock(
        return_value=PresentationReview(approved=True, rationale="展示清楚。", issues=[])
    )

    result = await runtime.explore_display("多维展示")
    assert result["message"] == "组件字段错误"
    assert result["candidate"]["blocks"][0]["kind"] == "line"
    runtime._review_presentation.assert_awaited_once()
    assert reports.publish.call_count == 1


async def test_display_plan_dispatches_directly_without_parent_agent(monkeypatch):
    task = {
        "id": "direct-display-dispatch",
        "kind": "generate",
        "payload": json.dumps({"instruction": "生成多维报警报表"}),
    }
    policy = Policy(model_data_allowed=True)
    store = Mock()
    store.db.side_effect = lambda *args, **kwargs: nullcontext(Mock())
    store.guard.return_value = (task, policy)
    runtime = Runtime(Settings(_env_file=None), store, None, None, task, Event())
    runtime.explore_display = AsyncMock(return_value={"reportId": "report"})
    monkeypatch.setattr("server.agent.runtime.plan_report", AsyncMock())
    monkeypatch.setattr("server.agent.runtime.plan_approach", lambda state: "display_exploration")
    monkeypatch.setattr("server.agent.runtime.create_model", Mock(side_effect=AssertionError("不应创建父 Agent模型")))

    await runtime.run()

    runtime.explore_display.assert_awaited_once_with("生成多维报警报表")
    assert runtime.model is None


async def test_open_display_exploration_keeps_high_parent_reasoning():
    runtime = Runtime(Settings(_env_file=None), Mock(), Mock(), None, {"id": "display-effort"}, Event())
    runtime.guard = Mock(return_value=({}, Policy()))
    runtime.query.metadata.return_value = {"tables": {}}

    await runtime.discover_metadata(explorationGoal="寻找互补展示维度")

    assert runtime.query_effort == "high"


@pytest.mark.parametrize(("scope", "effort"), [("display-test", "high"), ("review-test", "medium")])
async def test_specialized_children_use_scoped_reasoning(scope, effort):
    efforts = []

    class Model(ScriptedModel):
        def respond(self, request):
            efforts.append(json.loads(request.content)["reasoning_effort"])
            return super().respond(request)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": scope}, Event())
    runtime.consume = Mock(return_value=1)
    model = Model(["完成"], runtime, scope)
    tools = [{"type": "function", "function": {"name": "read_table_details", "parameters": {"type": "object"}}}]
    try:
        await model([UserMsg(name="user", content="检查报表")], tools=tools)
    finally:
        await model.client.close()

    assert efforts == [effort]


async def test_parent_tool_filter_applies_after_agentscope_shrinks_tool_list():
    offered = []

    class Model(ScriptedModel):
        def respond(self, request):
            offered.append({tool["function"]["name"] for tool in json.loads(request.content)["tools"]})
            return super().respond(request)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "filtered-parent"}, Event())
    runtime.consume = Mock(return_value=1)
    runtime.datasets["d"] = {"columns": {}}
    runtime.display_plan = {"blocks": [{"kind": "table", "datasetId": "d"}]}
    model = Model(["完成"], runtime)
    tools = [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in ("trial_report_sql", "publish_report", "request_clarification")
    ]
    try:
        await model([UserMsg(name="user", content="发布报表")], tools=tools)
    finally:
        await model.client.close()

    assert offered == [{"trial_report_sql", "publish_report", "request_clarification"}]


async def test_child_model_creation_failure_stays_isolated():
    policy = Policy(tables={})
    runtime = Runtime(
        Settings(_env_file=None),
        Mock(),
        None,
        None,
        {"id": "child-failure", "payload": json.dumps({"instruction": "生成报表"})},
        Event(),
    )
    runtime.authorized_tables = {}
    runtime.guard = Mock(return_value=({}, policy))
    runtime.create_child_model = Mock(side_effect=Failure("子模型不可用", 503))

    assert "message" in await runtime.explore_schema("选择业务表")
    assert "message" in await runtime.explore_display("设计多维展示")
    validation = await runtime.validate_with_subagents([{"purpose": "核对趋势", "sql": "SELECT 1"}])
    assert validation["results"][0]["status"] == "failed"
    runtime.store.finish.assert_not_called()
    assert not runtime.cancelled.is_set()


async def test_failed_display_plan_uses_verified_datasets_without_parent_reexploration(monkeypatch):
    reports = Mock()
    reports.publish.return_value = {"reportId": "fallback-report"}
    runtime = Runtime(
        Settings(_env_file=None),
        Mock(),
        None,
        reports,
        {"id": "display-fallback", "payload": json.dumps({"instruction": "多维展示"})},
        Event(),
    )
    runtime.datasets.update(
        {
            "metrics": {
                "datasetId": "metrics",
                "columns": {"total": "integer"},
                "rows": [{"total": 8}],
                "returnedRows": 1,
                "truncated": False,
            },
            "trend": {
                "datasetId": "trend",
                "columns": {"date": "date", "total": "integer"},
                "rows": [{"date": "2026-11-22", "total": 8}],
                "returnedRows": 2,
                "truncated": False,
            },
            "details": {
                "datasetId": "details",
                "columns": {"name": "string", "time": "datetime", "power": "integer"},
                "rows": [
                    {"name": "A", "time": "2026-11-22 10:00:00", "power": 120},
                    {"name": "B", "time": "2026-11-22 11:00:00", "power": 150},
                ],
                "returnedRows": 2,
                "truncated": False,
            },
            "single": {
                "datasetId": "single",
                "columns": {"name": "string", "age": "integer", "status": "string"},
                "rows": [{"name": "设备A", "age": 3, "status": "正常"}],
                "returnedRows": 1,
                "truncated": False,
            },
        }
    )
    runtime.probes.update(
        {
            "metrics": {"question": "核心指标"},
            "trend": {"question": "每日趋势"},
            "details": {"question": "最近明细"},
            "single": {"question": "设备概况"},
        }
    )

    async def failed(runtime, question):
        return {"message": "子 Agent方案字段需要修正。"}

    monkeypatch.setattr("server.agent.runtime.explore_display", failed)
    result = await runtime.explore_display("多维展示")

    assert result == {"reportId": "fallback-report"}
    assert [block["kind"] for block in reports.publish.call_args.args[2]] == ["metric", "line", "table", "table"]
    assert [block["kind"] for block in runtime.display_plan["blocks"]] == ["metric", "line", "table", "table"]
    assert not runtime.display_fallback_active


def test_fallback_display_plan_keeps_all_validated_dimensions():
    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "fallback-dimensions"}, Event())
    for index in range(9):
        dataset_id = f"dimension-{index}"
        runtime.datasets[dataset_id] = {
            "columns": {"category": "string", "total": "integer"},
            "returnedRows": 2,
        }
        runtime.probes[dataset_id] = {"question": f"维度{index}"}

    plan = runtime._fallback_display_plan()

    assert len(plan["blocks"]) == 9
    assert {block["datasetId"] for block in plan["blocks"]} == set(runtime.datasets)


async def test_dataset_inspection_and_final_presentation_review():
    policy = Policy(tables={})
    reports = Mock()
    reports.publish.return_value = {"reportId": "r"}
    runtime = Runtime(
        Settings(_env_file=None),
        Mock(),
        None,
        reports,
        {"id": "review", "payload": json.dumps({"instruction": "展示每日趋势"})},
        Event(),
    )
    runtime.guard = Mock(return_value=({}, policy))
    runtime.consume = Mock(return_value=1)
    runtime.conversation = AgentState(session_id="review")
    runtime.datasets["daily"] = {
        "datasetId": "daily",
        "columns": {"date": "date", "total": "integer"},
        "rows": [{"date": f"2026-11-{day:02d}", "total": day} for day in range(1, 23)],
        "returnedRows": 22,
        "truncated": False,
        "parameters": {},
    }
    page = await runtime.inspect_dataset("daily", 20, 50)
    assert page["returned"] == 2 and page["totalRows"] == 22
    assert "message" in await runtime.inspect_dataset("missing")
    assert "message" in await runtime.inspect_dataset("daily", -1, 50)
    inspect_dataset = runtime.inspect_dataset
    runtime.inspect_dataset = AsyncMock(side_effect=inspect_dataset)

    scopes = []

    def rejected(scope):
        scopes.append(scope)
        return ScriptedModel(
            [
                ("read_dataset", {"datasetId": "daily", "offset": 0, "limit": 50}),
                ("read_dataset", {"datasetId": "daily", "offset": 10, "limit": 10}),
                (
                    "GenerateStructuredOutput",
                    {
                        "approved": False,
                        "rationale": "缺少趋势图。",
                        "issues": [{"severity": "high", "message": "用户要求每日趋势，当前只有表格。"}],
                    },
                ),
            ],
            runtime,
            scope,
        )

    runtime.create_child_model = rejected
    result = await runtime.publish_report("daily", [{"kind": "table", "title": "每日数据"}], "本报表展示每日数据。")
    assert "最终展示审阅" in result["message"]
    reports.publish.assert_not_called()
    runtime.store.finish.assert_not_called()
    assert not runtime.cancelled.is_set()
    assert scopes == ["review-review"]
    assert runtime.inspect_dataset.await_count == 2

    reports.publish.reset_mock()
    runtime.review_cache = None
    runtime.create_child_model = lambda scope: ScriptedModel(
        [
            (
                "GenerateStructuredOutput",
                {
                    "approved": False,
                    "rationale": "表格不适合表达趋势，已一次性修正。",
                    "issues": [{"severity": "medium", "message": "每日变化应使用趋势图。", "block": 1}],
                    "correctedSummary": "本报表展示每日变化趋势。",
                    "blockUpdates": {
                        "1": {
                            "kind": "line",
                            "datasetId": "daily",
                            "title": "每日趋势",
                            "x": "date",
                            "y": "total",
                            "seriesField": "date",
                        }
                    },
                    "correctedColumnLabels": {"date": "日期", "total": "数量"},
                },
            ),
        ],
        runtime,
        scope,
    )
    assert await runtime.publish_report("daily", [{"kind": "table", "title": "每日数据"}], "本报表展示每日数据。") == {
        "reportId": "r"
    }
    assert reports.publish.call_args.args[2][0]["kind"] == "line"
    assert reports.publish.call_args.args[2][0].get("seriesField") is None
    assert reports.publish.call_args.args[3] == "本报表展示每日变化趋势。"

    reports.publish.reset_mock()
    runtime.create_child_model = lambda scope: ScriptedModel(
        [
            ("GenerateStructuredOutput", {"approved": True, "rationale": "展示清楚。", "issues": []}),
        ],
        runtime,
        scope,
    )
    assert await runtime.publish_report(
        "daily",
        [{"kind": "line", "title": "每日趋势", "x": "date", "y": "total"}],
        "本报表展示每日变化趋势。",
    ) == {"reportId": "r"}
    reports.publish.assert_called_once()

    reports.publish.reset_mock()
    runtime.create_child_model = Mock(side_effect=Failure("审阅模型不可用", 503))
    runtime.review_cache = None
    assert await runtime.publish_report(
        "daily",
        [{"kind": "line", "title": "每日趋势", "x": "date", "y": "total"}],
        "本报表展示每日变化趋势。",
    ) == {"reportId": "r"}
    reports.publish.assert_called_once()


async def test_revision_keeps_block_order_and_dataset_bindings():
    reports = Mock()
    reports.publish.return_value = {"reportId": "r"}
    runtime = Runtime(Settings(_env_file=None), None, None, reports, {"id": "revision"}, Event())
    chart = dict(kind="bar", x="category", y="total", title="原分类图")
    detail = dict(kind="table", datasetId="details", title="原明细")
    added = dict(kind="table", title="补充统计")
    runtime.datasets = {
        key: dict(datasetId=key, columns={"category": "string", "total": "integer"})
        for key in ("base", "details", "new")
    }
    runtime.original = dict(
        dataset=runtime.datasets["base"],
        datasets={"details": runtime.datasets["details"]},
        blocks=[chart, detail],
        summary="本报表展示原分类图和原明细。",
        columnLabels={"category": "类别", "total": "数量"},
    )
    for replace, blocks, expected in [
        (None, [added], [chart, detail, dict(added, datasetId="new")]),
        (None, [dict(chart, datasetId="base"), added], [chart, detail, dict(added, datasetId="new")]),
        ([2], [added], [chart, dict(added, datasetId="new")]),
        ([2], [], [chart]),
    ]:
        assert await runtime.publish_report("new", blocks, "统计结果", replaceBlocks=replace) == {"reportId": "r"}
        assert reports.publish.call_args.args[1]["datasetId"] == "base"
        assert reports.publish.call_args.args[2] == expected
        assert set(reports.publish.call_args.kwargs["datasets"]) == {
            b["datasetId"] for b in expected if "datasetId" in b
        }
    assert "序号" in (await runtime.publish_report("new", [added], "统计结果", replaceBlocks=[3]))["message"]
    line = dict(chart, kind="line")
    assert await runtime.publish_report("base", [line], replaceBlocks=[1]) == {"reportId": "r"}
    assert reports.publish.call_args.args[2] == [line, detail]
    assert reports.publish.call_args.args[3] == "本报表展示原分类图和原明细。"


async def test_revision_rebinds_shared_data_and_updates_only_visible_filters():
    reports = Mock()
    reports.publish.return_value = {"reportId": "r"}
    runtime = Runtime(Settings(_env_file=None), None, None, reports, {"id": "revision"}, Event())
    chart = dict(kind="bar", x="category", y="total")
    base = dict(
        datasetId="base",
        queryVersion=3,
        columns={"category": "string", "total": "integer"},
        parameters={"old": None, "internal": None},
        filters={name: {"type": "string"} for name in ("old", "internal")},
    )
    new = dict(
        base,
        datasetId="new",
        parameters={"region": None, "internal": None},
        filters={name: {"type": "string"} for name in ("region", "internal")},
    )
    runtime.datasets = {"base": base, "new": new}
    runtime.original = dict(
        dataset=base,
        blocks=[chart, dict(kind="table")],
        columnLabels={"category": "分类", "total": "数量"},
        filterLayout={"only": True, "controls": {"old": "input"}},
    )
    added = dict(kind="horizontalBar", x="category", y="total")
    result = await runtime.publish_report("new", [added], "按地区筛选", replaceDatasets={"base": "new"})
    assert result == {"reportId": "r"}
    call = reports.publish.call_args
    assert call.args[1]["datasetId"] == "new" and call.args[2] == [chart, dict(kind="table"), added]
    assert call.kwargs["filter_layout"] == {"controls": {"region": "input"}, "only": True}
    assert runtime.original["filterLayout"]["controls"] == {"old": "input"}
    assert "message" in await runtime.publish_report("new", [], "修订", replaceDatasets={"unknown": "new"})

    runtime.original["blocks"] = [dict(kind="metric", title="总数", y="total")]
    metric = runtime.original["blocks"][0]
    await runtime.publish_report("new", [metric, added], "按地区筛选")
    call = reports.publish.call_args
    assert call.args[1]["datasetId"] == "new" and call.args[2] == [metric, added]
    await runtime.publish_report("new", [dict(metric, datasetId="base"), metric], "两种口径")
    assert len(reports.publish.call_args.args[2]) == 2


@pytest.mark.parametrize(
    ("kind", "multiple", "expected"),
    [
        ("generate", False, ["low", "none", "none"]),
        ("generate", True, ["low", "medium", "medium"]),
        ("revision", False, ["low", "none", "none"]),
        ("revision", True, ["low", "medium", "medium"]),
    ],
)
async def test_reasoning_is_selected_automatically_with_default_settings(kind, multiple, expected):
    efforts = []

    class Model(ScriptedModel):
        def respond(self, request):
            efforts.append(json.loads(request.content).get("reasoning_effort"))
            return super().respond(request)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "probe", "kind": kind}, Event())
    runtime.consume = Mock(return_value=1)
    runtime.model_progress = Mock()
    model = Model(["ok"] * 3, runtime)
    tools = [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in ("discover_metadata", "publish_query_report")
    ]
    try:
        for discovered in (False, True, True):
            runtime.discovered, runtime.multiple_datasets = discovered, multiple
            await model([UserMsg(name="user", content="制作报表")], tools=tools)
        assert efforts == expected
    finally:
        await model.client.close()


@pytest.mark.parametrize("kind", ["generate", "revision"])
async def test_report_effort_follows_agent_choices_and_tool_corrections(kind):
    efforts = []

    class Model(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            efforts.append(payload["reasoning_effort"])
            if self.calls == 3:
                result = payload["messages"][-2]
                assert (
                    result["role"] == "tool"
                    and "unknownOption" in result["content"]
                    and "unexpected" in result["content"]
                )
            return super().respond(request)

    settings = Settings(_env_file=None)
    runtime = Runtime(settings, Mock(), Mock(), None, {"id": "effort", "kind": kind}, Event())
    if kind == "revision":
        runtime.datasets["existing"] = {}
    runtime.consume = Mock(return_value=1)
    runtime.guard = Mock(return_value=({}, Policy()))
    runtime.query.metadata.return_value = {"tables": {}}
    model = Model(
        [
            ("discover_metadata", {}),
            ("publish_query_report", {"query": "SELECT 1", "filters": {}, "blocks": [], "columnLabels": {}}),
            (
                "publish_query_report",
                {"query": "SELECT 1", "filters": {}, "blocks": [], "columnLabels": {}, "unknownOption": "摘要"},
            ),
            ("discover_metadata", {"multipleDatasets": True}),
            ("discover_metadata", {"reasoningEffort": "high"}),
            ("discover_metadata", {}),
            "完成",
        ],
        runtime,
    )
    try:
        agent = build_agent(
            settings, model, [runtime.wrap(runtime.discover_metadata), runtime.wrap(runtime.publish_query_report)]
        )
        await agent.reply(UserMsg(name="user", content="按每四小时统计告警"))
        assert efforts == ["low", "none", "medium", "high", "medium", "high", "none"]
        runtime.store.finish.assert_not_called()
    finally:
        await model.client.close()


async def test_exploration_keeps_query_and_publish_tools_near_budget():
    class Model(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            assert payload["reasoning_effort"] == "low"
            assert {t["function"]["name"] for t in payload["tools"]} == {
                "trial_report_sql",
                "publish_query_report",
                "publish_report",
            }
            return super().respond(request)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "t"}, Event())
    runtime.discovered = True
    runtime.exploration_goal = "验证地区分布"
    runtime.datasets["d"] = {"columns": {"region": "string"}}
    runtime.probes["d"] = {"question": "地区分布", "returnedRows": 3}
    runtime.consume = Mock(return_value=runtime.settings.model_calls - 1)
    model = Model(["ok"], runtime)
    tools = [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in ("trial_report_sql", "publish_query_report", "publish_report")
    ]
    try:
        await model([UserMsg(name="user", content="生成大屏")], tools=tools)
    finally:
        await model.client.close()


async def test_clipped_exploration_turn_retries_without_extended_reasoning():
    efforts = []

    class Model(ScriptedModel):
        def respond(self, request):
            efforts.append(json.loads(request.content)["reasoning_effort"])
            result = super().respond(request).json()
            result["usage"]["completion_tokens"] = self.runtime.settings.output_tokens if self.calls == 1 else 10
            return httpx.Response(200, json=result)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "t"}, Event())
    runtime.discovered, runtime.query_effort, runtime.exploration_goal = True, "high", "分析分布"
    runtime.datasets["d"], runtime.probes["d"] = {"columns": {}}, {"question": "规模"}
    runtime.consume = Mock(return_value=2)
    model = Model(["ok"] * 3, runtime)
    tools = [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in ("trial_report_sql", "publish_query_report", "publish_report")
    ]
    try:
        for _ in range(3):
            await model([UserMsg(name="user", content="生成大屏")], tools=tools)
        assert efforts == ["high", "none", "high"]
    finally:
        await model.client.close()


@pytest.mark.parametrize(
    ("scope", "output_tokens", "next_effort"),
    [("parent", 2048, "none"), ("display-test", 4096, "none"), ("display-test", 3000, "high")],
)
async def test_clipped_agent_turn_retries_without_extended_reasoning(scope, output_tokens, next_effort):
    efforts = []

    class Model(ScriptedModel):
        def respond(self, request):
            efforts.append(json.loads(request.content)["reasoning_effort"])
            result = super().respond(request).json()
            result["usage"]["completion_tokens"] = output_tokens if self.calls == 1 else 10
            return httpx.Response(200, json=result)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "t"}, Event())
    runtime.discovered, runtime.query_effort = True, "high"
    runtime.consume = Mock(return_value=2)
    model = Model(["ok"] * 3, runtime, scope)
    if scope.startswith("display-"):
        model.parameters.max_tokens = 4096
    tools = [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in ("trial_report_sql", "publish_query_report", "publish_report")
    ]
    try:
        for _ in range(3):
            await model([UserMsg(name="user", content="生成大屏")], tools=tools)
        assert efforts == ["high", next_effort, "high"]
    finally:
        await model.client.close()


async def test_evidence_review_can_request_more_data_or_finish():
    offers = []

    class Model(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            offers.append(({t["function"]["name"] for t in payload["tools"]}, payload["reasoning_effort"]))
            return super().respond(request)

    runtime = Runtime(Settings(_env_file=None), Mock(), None, None, {"id": "t"}, Event())
    runtime.discovered, runtime.query_effort, runtime.exploration_goal = True, "high", "分析分布"
    for i in range(6):
        runtime.datasets[i] = {"columns": {}}
        runtime.probes[i] = {"question": "覆盖", "returnedRows": 1}
    runtime.consume = Mock(return_value=2)
    model = Model(["ok"] * 3, runtime)
    names = ("choose_visuals", "explore_sql_batch", "publish_query_report", "publish_report")
    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in names]
    try:
        message = [UserMsg(name="user", content="生成大屏")]
        await model(message, tools=tools)
        await runtime.choose_visuals(missingEvidence="核实地区覆盖差异")
        await model(message, tools=tools)
        await runtime.choose_visuals(displayReason="用条形图比较已核实的地区差异")
        await model(message, tools=tools)
        assert offers == [(set(names), "high"), (set(names), "high"), (set(names), "none")]
    finally:
        await model.client.close()


async def test_report_followup_restores_agentscope_session_and_full_dialogue():
    state = AgentState(session_id="report-session", context=[UserMsg(name="user", content="按月统计已支付订单")])
    state.tasks_context.tasks = [
        Task(
            id="1",
            subject="探索展示方案",
            description="验证互补维度。",
            metadata={"capability": "display_exploration"},
            state="in_progress",
            owner="display_explorer",
            blocks=["2"],
        ),
        Task(
            id="2",
            subject="发布报表",
            description="保存结构化报表。",
            metadata={"capability": "publish"},
            owner="parent",
            blocked_by=["1"],
        ),
    ]
    saved = conversation_checkpoint(state, "请明确时间范围、粒度与业务时区")
    resumed = AgentState.model_validate_json(json.dumps(saved))
    resumed.context.append(UserMsg(name="user", content="今年，按北京时间"))
    definition = json.dumps({"agentState": conversation_checkpoint(resumed, "已生成报表版本。按月统计支付金额。")})
    restored = restore_conversation(None, {"definition": definition}, None)
    assert [task.model_dump(mode="json") for task in restored.tasks_context.tasks] == [
        task.model_dump(mode="json") for task in state.tasks_context.tasks
    ]
    requests = []

    class Model(ScriptedModel):
        def respond(self, request):
            requests.append(json.loads(request.content))
            return super().respond(request)

    model = Model(["收到"])

    async def large_context(messages, tools=None):
        return int(model.context_size * 0.8)

    model.count_tokens = large_context
    agent = build_agent(model.runtime.settings, model, [TaskList(), TaskGet()], state=restored)
    try:
        before = datetime.now(model.runtime.settings.time_zone).replace(microsecond=0)
        await agent.reply(UserMsg(name="user", content="再加一列同比"))
        after = datetime.now(model.runtime.settings.time_zone).replace(microsecond=0)
        assert agent.state.session_id == "report-session"
        assert len(requests) == 1
        payload = json.dumps(requests[0]["messages"], ensure_ascii=False)
        reference = re.search(r"<current-time>([^<]+)</current-time>", payload)
        assert reference
        injected = datetime.fromisoformat(reference[1]).replace(tzinfo=model.runtime.settings.time_zone)
        assert before <= injected <= after
        assert "<timezone>Asia/Shanghai</timezone>" in payload
        assert "<tasks>" in payload and "TaskList" in payload
        assert {tool["function"]["name"] for tool in requests[0]["tools"]} == {"TaskList", "TaskGet"}
        dialogue = [
            item["content"][0]["text"] for item in requests[0]["messages"] if item["role"] in {"user", "assistant"}
        ]
        assert dialogue[:5] == [
            "按月统计已支付订单",
            "请明确时间范围、粒度与业务时区",
            "今年，按北京时间",
            "已生成报表版本。按月统计支付金额。",
            "再加一列同比",
        ]
    finally:
        await model.client.close()


@pytest.mark.parametrize("key", ["", "configured-test-key"])
async def test_configured_model_reaches_explicit_endpoint_with_optional_key(key, monkeypatch, caplog):
    import openai

    runtime = Counter()
    caplog.set_level("INFO", logger="server.report")
    runtime.settings = Settings(
        _env_file=None, model_name="local-model", model_base_url="http://127.0.0.1:1234/v1", model_api_key=key
    )
    requests = []

    def respond(request):
        requests.append(request)
        chunks = [
            {"delta": {"role": "assistant", "content": "完"}, "finish_reason": None},
            {"delta": {"content": "成"}, "finish_reason": "stop"},
        ]
        events = [
            {
                "id": "r1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "local-model",
                "choices": [dict(choice, index=0)],
            }
            for choice in chunks
        ]
        stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=stream)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    original_client = openai.AsyncClient
    monkeypatch.setattr(openai, "AsyncClient", lambda **kwargs: original_client(**kwargs, http_client=client))
    model = create_model(runtime)
    plan_model = create_model(runtime, "plan-test")
    display_model = create_model(runtime, "display-test")
    review_model = create_model(runtime, "review-test")
    try:
        assert model.parameters.parallel_tool_calls is False
        assert plan_model.parameters.parallel_tool_calls is True
        assert model.parameters.max_tokens == runtime.settings.output_tokens
        assert display_model.parameters.max_tokens == 4096
        assert review_model.parameters.max_tokens == 8192
        response = await model([UserMsg(name="user", content="统计")])
        assert "已建立响应流" in caplog.text and "firstChunkMs=" not in caplog.text
        chunks = [chunk async for chunk in response]
        assert len(chunks) == 3 and chunks[-1].is_last and chunks[-1].content[0].text == "完成"
        assert str(requests[0].url) == "http://127.0.0.1:1234/v1/chat/completions"
        assert requests[0].headers["authorization"] == f"Bearer {key or 'not-required'}"
        assert json.loads(requests[0].content)["stream"] is True
        visible = AssistantMsg(name="assistant", content=[TextBlock(text="完成")])
        internal = AssistantMsg(name="assistant", content=[ThinkingBlock(thinking="推理" * 3000), *visible.content])
        assert await model.count_tokens([internal]) == await model.count_tokens([visible])
        assert runtime.count == 1
        assert "firstChunkMs=" in caplog.text and "configured-test-key" not in caplog.text
    finally:
        await plan_model.client.close()
        await display_model.client.close()
        await review_model.client.close()
        await client.aclose()


@pytest.mark.parametrize(
    "settings",
    [
        {"model_name": "model", "model_api_key": "", "model_base_url": None},
        {"model_name": "", "model_api_key": "", "model_base_url": "http://127.0.0.1:1234/v1"},
    ],
)
def test_incomplete_model_configuration_stops_before_provider(settings):
    runtime = Counter()
    runtime.settings = Settings(_env_file=None, **settings)
    with pytest.raises(Failure) as error:
        create_model(runtime)
    assert error.value.code == 503 and runtime.count == 0


async def test_real_agentscope_2_tool_loop_loads_skill_and_references():
    seen = []

    async def discover_metadata() -> dict:
        """Return authorized metadata."""
        seen.append("metadata")
        return {"tables": {"a": {"orders": ["id"]}}}

    async def trial_report_sql(sql: str, filters: dict, trials: list[dict]) -> dict:
        """Trial a read-only query."""
        seen.append((sql, filters, trials))
        return {"datasetId": "dataset"}

    async def publish_report(datasetId: str, blocks: list[dict], summary: str) -> dict:
        """Publish a dataset."""
        seen.append((datasetId, blocks, summary))
        return {"reportId": "report"}

    model = ScriptedModel(
        [
            ("discover_metadata", {}),
            ("trial_report_sql", {"sql": "SELECT id FROM a.orders", "filters": {}, "trials": []}),
            (
                "publish_report",
                {
                    "datasetId": "dataset",
                    "blocks": [{"kind": "table"}],
                    "summary": "汇总本次涉及的业务数据，并按业务分类统计。",
                },
            ),
            "完成",
        ]
    )
    tools = [
        FunctionTool(
            fn,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="宿主批准的受控工具"),
            is_concurrency_safe=False,
        )
        for fn in (discover_metadata, trial_report_sql, publish_report)
    ]
    agent = build_agent(Settings(_env_file=None), model, tools)
    await agent.reply(UserMsg(name="user", content="统计业务"))
    assert seen == [
        "metadata",
        ("SELECT id FROM a.orders", {}, []),
        ("dataset", [{"kind": "table"}], "汇总本次涉及的业务数据，并按业务分类统计。"),
    ]
    assert model.calls == 4
    context = skill_context()
    assert "AgentScope 2.0.12" in context
    assert "build_query" not in context and "trial_report_sql" in context and "timeBounds" in context
    assert "pi-agent" not in context


@pytest.mark.parametrize("plain_reply", [False, True])
def test_terminal_tool_stream_closes_cleanly_without_another_model_call(plain_reply):
    errors = []

    class ClarifyingModel(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            assert payload.get("tool_choice") in {None, "auto"}
            system = next(message for message in payload["messages"] if message["role"] == "system")
            assert "天地通-智能表哥" in system["content"][0]["text"]
            if self.calls and plain_reply:
                assert "request_clarification" in str(payload["messages"][-2]["content"])
            return super().respond(request)

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        replies = ["我需要确认渔区的展示口径。"] if plain_reply else []
        model = ClarifyingModel(
            [*replies, ("request_clarification", {"question": "需要统计哪一项？\n到港艘次还是去重船数？"})]
        )
        task = dict(id="trial", status="running", kind="generate", payload='{"instruction":"分析告警"}')
        db, store = Mock(), Mock()
        store.guard.return_value = (task, Policy(model_data_allowed=True))
        store.db.side_effect = lambda *args, **kwargs: nullcontext(db)
        store.event.side_effect = lambda db, task_id, status, *args, **kwargs: task.update(status=status)
        db.exec_driver_sql.return_value.scalar_one.side_effect = lambda: task["status"]
        runtime = Runtime(Settings(_env_file=None), store, None, None, task, Event(), model)
        runtime.consume = Mock(return_value=1)
        try:
            await runtime.run()
            assert task["status"] == "waiting_input" and model.calls == len(replies) + 1
            event = store.event.call_args.kwargs
            assert (
                event["clarification"] == event["assistantMessage"]["text"] == "需要统计哪一项？ 到港艘次还是去重船数？"
            )
        finally:
            await model.client.close()

    asyncio.run(run())
    assert not errors


async def test_budget_blocks_provider_call():
    model = ScriptedModel(["ok", "unused"], Counter(limit=1))
    await model([UserMsg(name="user", content="分析")])
    with pytest.raises(Failure):
        await model.generate_structured_output(
            [UserMsg(name="user", content="压缩")],
            {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
        )
    assert model.calls == 1


async def test_sdk_iteration_limit():
    calls = []

    async def ping() -> dict:
        """Return metadata."""
        calls.append(1)
        return {}

    settings = Settings(_env_file=None, model_calls=2)
    model = ScriptedModel([("ping", {})] * 10, Counter(limit=2))
    agent = build_agent(
        settings,
        model,
        [
            FunctionTool(
                ping, permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="宿主批准的受控工具")
            )
        ],
    )
    with pytest.raises(Failure):
        await agent.reply(UserMsg(name="user", content="继续"))
    assert model.calls <= 2 and len(calls) <= 2


async def test_actual_context_compression_uses_same_budget():
    summary = {"handoff": "已核实数据集 abc123 的告警数量 继续制作趋势图"}
    model = ScriptedModel([("generate_structured_output", summary), "完成"], Counter(limit=2))
    model.context_size = 32768
    agent = build_agent(Settings(_env_file=None), model, [])
    for _ in range(12):
        agent.state.context.append(UserMsg(name="user", content="业务数据" * 600))
    await agent.compress_context()
    assert "abc123" in agent.state.summary and model.calls == 1 and model.runtime.count == 1
    await agent.reply(UserMsg(name="user", content="继续"))
    assert model.calls == 2 and model.runtime.count == 2


async def test_compression_fallback_attempts_are_counted():
    model = ScriptedModel(["invalid structured response", "must not reach provider"], Counter(limit=1))
    with pytest.raises(Failure):
        await model.generate_structured_output(
            [UserMsg(name="user", content="压缩")],
            {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
        )
    assert model.calls == 1
