import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from agentscope.message import AssistantMsg, ToolCallBlock, ToolResultBlock, UserMsg
from agentscope.state import AgentState
from test_agent import ScriptedModel
from test_correction import runtime

from server.agent.planner import plan_report
from server.agent.runtime import build_agent
from server.config import Failure, Policy, Settings


async def test_batch_overrides_are_independent_and_part_of_deduplication():
    rt = runtime()
    rt.authorized_tables = {}
    rt._trial_report_sql = AsyncMock(return_value={"datasetId": "d", "returnedRows": 1, "truncated": False})
    shared = {"area": {"label": "区域", "type": "string", "default": None}}
    await rt.explore_sql_batch(
        [
            {"sql": "SELECT :area", "purpose": "共享"},
            {"sql": "SELECT :area", "filters": {}, "trials": [], "timeBounds": [], "timeRange": "fixed"},
            {"sql": "SELECT :area", "purpose": "共享复用"},
            {"sql": "SELECT :area", "filters": shared, "filterSources": {"area": "choices"}},
        ],
        filters=shared,
        trials=[{"area": "东"}],
        timeBounds=["start", "end"],
        timeRange="last7Days",
    )
    assert rt._trial_report_sql.await_count == 3
    calls = rt._trial_report_sql.await_args_list
    assert calls[0].args[1] == shared and calls[0].kwargs["trials"] == [{"area": "东"}]
    assert calls[1].args[1] == {}
    assert calls[1].kwargs["trials"] == calls[1].kwargs["timeBounds"] == []
    assert calls[1].kwargs["timeRange"] == "fixed"
    assert calls[2].kwargs["filterSources"] == {"area": "choices"}


async def test_query_history_compaction_preserves_errors_latest_result_and_saved_conversation():
    rt = runtime()
    model = ScriptedModel([], rt)
    old_query = "SELECT category, total " + " " * 5000 + "FROM vessels"
    success = {
        "datasetId": "totals",
        "columns": rt.datasets["totals"]["columns"],
        "preview": [{"category": "甲", "total": 5}],
    }
    failure = {"message": "原始错误", "sql": "SELECT invalid", "parameters": {"name": "乙"}}

    def turn(key, output, query):
        return AssistantMsg(
            name="TDT",
            content=[
                ToolCallBlock(id=key, name="trial_report_sql", input=json.dumps({"sql": query})),
                ToolResultBlock(
                    id=key, name="trial_report_sql", state="success", output=json.dumps(output, ensure_ascii=False)
                ),
            ],
        )

    messages = [
        UserMsg(name="user", content="保留原始业务约束"),
        turn("old", success, old_query),
        turn("error", failure, "SELECT invalid"),
        turn("last", success, "SELECT current"),
    ]
    before = [message.model_dump() for message in messages]
    try:
        compact = model.request_messages(messages)
        payload = json.dumps(await model.formatter.format(compact), ensure_ascii=False)
        original = json.dumps(await model.formatter.format(messages), ensure_ascii=False)
        assert len(payload) < len(original) - 4000
        assert old_query not in payload
        assert "原始错误" in payload and "SELECT invalid" in payload and "SELECT current" in payload
        assert "totals" in payload and "includeDefinition" in payload and "保留原始业务约束" in payload
        assert [message.model_dump() for message in messages] == before
    finally:
        await model.client.close()


async def test_mixed_batch_failure_is_never_compacted():
    rt = runtime()
    model = ScriptedModel([], rt)
    block = ToolResultBlock(
        id="mixed",
        name="explore_sql_batch",
        state="success",
        output=json.dumps({"results": [{"datasetId": "totals"}, {"message": "失败"}]}),
    )
    messages = [
        AssistantMsg(name="TDT", content=[block]),
        AssistantMsg(
            name="TDT", content=[ToolResultBlock(id="last", name="inspect_dataset", state="success", output="{}")]
        ),
    ]
    try:
        assert model._compact_query_messages(messages) is messages
    finally:
        await model.client.close()


async def test_saved_query_definition_can_be_retrieved_without_returning_all_rows():
    rt = runtime()
    rt.datasets["totals"]["sql"] = "SELECT category, total FROM vessels"
    result = await rt.inspect_dataset("totals", limit=1, includeDefinition=True)
    assert result["definition"]["sql"] == "SELECT category, total FROM vessels"
    assert "rows" not in result["definition"]
    assert result["definition"]["filters"] == rt.datasets["totals"]["filters"]


def test_dataset_changes_do_not_rewrite_tool_schemas():
    rt = runtime()
    tools = [{"function": {"name": "publish_report", "description": "发布报表"}}]
    before = rt.report_tools(tools)
    rt.datasets["another"] = rt.datasets["totals"]
    rt.probes["another"] = {"question": "新增维度"}
    assert rt.report_tools(tools) == before == tools


async def test_identical_review_is_reused_but_changed_data_is_reviewed_again():
    rt = runtime()
    rt.conversation = AgentState(session_id="review-cache")
    models = []

    def create(scope):
        model = ScriptedModel(
            [("GenerateStructuredOutput", {"approved": True, "rationale": "符合要求", "issues": []})], rt, scope
        )
        models.append(model)
        return model

    rt.create_child_model = create
    arguments = ("分类统计", [{"kind": "table", "datasetId": "totals"}], {}, rt.datasets, None, None)
    first = await rt._review_presentation(*arguments)
    first.rationale = "外部修改"
    second = await rt._review_presentation(*arguments)
    assert second.rationale == "符合要求" and len(models) == 1
    rt.datasets["totals"]["rows"][0]["total"] = 10
    await rt._review_presentation(*arguments)
    assert len(models) == 2 and all(model.calls == 1 for model in models)


async def test_planner_finishes_all_parallel_tasks_without_a_summary_model_call():
    rt = runtime()

    class Planner(ScriptedModel):
        def respond(self, request):
            self.calls += 1
            assert self.calls == 1
            capabilities = ["direct_query", "review", "publish", "filter_validation"]
            return httpx.Response(
                200,
                json={
                    "id": "plan",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "scripted",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": f"p{index}",
                                        "type": "function",
                                        "function": {
                                            "name": "TaskCreate",
                                            "arguments": json.dumps(
                                                {
                                                    "subject": capability,
                                                    "description": "验证规划",
                                                    "metadata": {"capability": capability},
                                                }
                                            ),
                                        },
                                    }
                                    for index, capability in enumerate(capabilities)
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )

    model = Planner([], rt, "plan-parallel")
    rt.create_child_model = lambda scope: model
    state = AgentState(session_id="plan-parallel")
    assert await plan_report(rt, "按分类统计", Policy(), state) == "direct"
    assert len(state.tasks_context.tasks) == 4
    assert model.calls == 1


async def test_budget_hint_uses_actual_remaining_calls_without_changing_history():
    rt = runtime()
    rt.model_usage = rt.settings.model_calls - 1
    rt.tool_usage = rt.settings.tool_calls - 2
    messages = [UserMsg(name="user", content="保留全部指标和筛选")]
    original = messages[0].model_dump()
    model = ScriptedModel([], rt)
    try:
        outbound = model.request_messages(messages)
        hint = outbound[-1].get_content_blocks("text")[0].text
        assert "模型调用 1 次（包含本轮）" in hint and "工具调用 2 次" in hint
        assert len(messages) == 1 and messages[0].model_dump() == original
        model.budget_scope = "review-test"
        assert model.request_messages(messages) is messages
    finally:
        await model.client.close()


@pytest.mark.parametrize("explicit_high", [False, True])
async def test_prepared_retry_skips_first_reasoning_but_escalates_repeated_failure(explicit_high):
    rt = runtime()
    rt.discovered = True
    rt.tool_needs_correction = rt.query_retry_ready = True
    rt.query_effort = "high" if explicit_high else None
    model = ScriptedModel([], rt)
    try:
        assert model._report_effort(None) == ("high" if explicit_high else "none")
        assert model._report_effort(None) == "high"
        rt.tool_needs_correction = rt.query_retry_ready = False
        rt.query_effort = None
        assert model._report_effort(None) == "none"
        rt.tool_needs_correction = True
        assert model._report_effort(None) == "medium"
    finally:
        await model.client.close()


async def test_batch_publication_binds_by_input_order_and_keeps_existing_results():
    rt = runtime()
    rt.authorized_tables = {}
    rt._review_presentation = AsyncMock(return_value=None)

    async def query(sql, *args, **kwargs):
        return {"datasetId": "groups" if sql == "SELECT groups" else "totals", "returnedRows": 1, "truncated": False}

    rt._trial_report_sql = AsyncMock(side_effect=query)
    result = await rt.publish_query_report(
        [{"sql": "SELECT groups"}, {"sql": "SELECT totals", "filters": {}}],
        {},
        [
            {"kind": "table", "datasetId": "query:2"},
            {"kind": "table", "datasetId": "query:1"},
            {"kind": "table", "datasetId": "totals"},
        ],
    )
    assert result["reportId"] == "fixed"
    args = rt.reports.publish.call_args.args
    assert [block.get("datasetId", args[1]["datasetId"]) for block in args[2]] == ["totals", "groups", "totals"]
    rt._review_presentation.assert_awaited_once()


async def test_batch_publication_failure_preserves_success_and_does_not_publish_partial_report():
    rt = runtime()
    rt.authorized_tables = {}
    raw_error = {"message": "Unknown column 'bad'", "sql": "SELECT bad", "failedCase": {"area": "东"}}
    rt._trial_report_sql = AsyncMock(
        side_effect=[{"datasetId": "totals", "returnedRows": 1, "truncated": False}, raw_error.copy()]
    )
    result = await rt.publish_query_report(
        [{"sql": "SELECT total"}, {"sql": "SELECT bad"}],
        {},
        [{"kind": "table", "datasetId": "query:1"}, {"kind": "table", "datasetId": "query:2"}],
    )
    assert result["results"][0]["datasetId"] == "totals"
    assert {key: result["results"][1][key] for key in raw_error} == raw_error
    retry = result["retry"]
    assert retry["query"] == [{"sql": "SELECT bad"}]
    assert [block["datasetId"] for block in retry["blocks"]] == ["totals", "query:1"]
    rt.reports.publish.assert_not_called()
    rt._trial_report_sql.reset_mock(side_effect=True)
    rt._trial_report_sql.return_value = {"datasetId": "groups", "returnedRows": 1, "truncated": False}
    rt._review_presentation = AsyncMock(return_value=None)
    retry["query"][0]["sql"] = "SELECT corrected"
    result = await rt.publish_query_report(**retry)
    assert result["reportId"] == "fixed"
    rt._trial_report_sql.assert_awaited_once()
    args = rt.reports.publish.call_args.args
    assert [block.get("datasetId", args[1]["datasetId"]) for block in args[2]] == ["totals", "groups"]


async def test_retry_preserves_query_overrides_controls_and_all_component_bindings():
    rt = runtime()
    rt.authorized_tables = {}
    rt._trial_report_sql = AsyncMock(
        side_effect=[
            {"message": "第一项错误"},
            {"datasetId": "totals", "returnedRows": 1, "truncated": False},
            {"message": "第三项错误"},
        ]
    )
    probes = [
        {"sql": "SELECT first", "filters": {}, "trials": [], "timeBounds": [], "timeRange": "fixed"},
        {"sql": "SELECT second"},
        {"sql": "SELECT third", "filterSources": {"name": "groups"}},
    ]
    blocks = [{"kind": "table", "datasetId": key} for key in ("query:3", "groups", "query:1", "query:2")]
    options = dict(
        columnLabels={"total": "数量"},
        trials=[{"name": "甲"}],
        timeBounds=["start", "end"],
        timeRange="last7Days",
        controls={"name": "input"},
        only=True,
        replaceBlocks=[1],
        additionalTimePresets=["lastMonth"],
        summary="按分类统计数量。",
        displayReason="按用户要求展示分类数量。",
    )
    original = json.dumps([probes, blocks, options], ensure_ascii=False)
    result = await rt.publish_query_report(
        probes, {"name": {"label": "名称", "type": "string", "default": None}}, blocks, **options
    )
    retry = result["retry"]
    assert retry["query"] == [probes[0], probes[2]]
    assert [block["datasetId"] for block in retry["blocks"]] == ["query:2", "groups", "query:1", "totals"]
    assert {key: retry[key] for key in options} == options
    assert retry["filters"]["name"]["default"] is None
    assert json.dumps([probes, blocks, options], ensure_ascii=False) == original
    rt.reports.publish.assert_not_called()


@pytest.mark.parametrize("reference", [None, "query:0", "query:2", "unknown"])
async def test_invalid_batch_binding_is_rejected_before_queries_run(reference):
    rt = runtime()
    rt.explore_sql_batch = AsyncMock()
    result = await rt.publish_query_report([{"sql": "SELECT total"}], {}, [{"kind": "table", "datasetId": reference}])
    assert "message" in result
    rt.explore_sql_batch.assert_not_awaited()
    rt.reports.publish.assert_not_called()


async def test_two_turns_cover_partial_query_failure_repair_and_complete_publication():
    rt = runtime()
    rt.settings = Settings(_env_file=None, model_calls=2, tool_calls=2)
    rt.authorized_tables = {}
    rt.discovered = True
    rt._review_presentation = AsyncMock(return_value=None)
    rt._trial_report_sql = AsyncMock(
        side_effect=[
            {"datasetId": "totals", "returnedRows": 1, "truncated": False},
            {"message": "Unknown column 'bad'", "sql": "SELECT bad"},
            {"datasetId": "groups", "returnedRows": 1, "truncated": False},
        ]
    )
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.side_effect = lambda: (
        "completed" if rt.reports.publish.called else "running"
    )
    rt.store.db.side_effect = lambda: nullcontext(db)

    def consume(kind, scope="parent"):
        attr = "model_usage" if kind == "model" else "tool_usage"
        value = getattr(rt, attr) + 1
        if value > getattr(rt.settings, f"{kind}_calls"):
            raise Failure("调用次数已达上限", 409)
        setattr(rt, attr, value)
        return value

    rt.consume.side_effect = consume

    class CheckedModel(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            if self.calls == 1:
                assert rt.tool_needs_correction
                assert rt.query_retry_ready and payload["reasoning_effort"] == "none"
                assert payload["max_completion_tokens"] == 8192
                assert "Unknown column 'bad'" in json.dumps(payload["messages"])
                assert "publish_query_report" in {item["function"]["name"] for item in payload["tools"]}
            return super().respond(request)

    model = CheckedModel(
        [
            (
                "publish_query_report",
                {
                    "query": [{"sql": "SELECT total"}, {"sql": "SELECT bad"}],
                    "filters": {},
                    "blocks": [{"kind": "table", "datasetId": "query:1"}, {"kind": "table", "datasetId": "query:2"}],
                },
            ),
            (
                "publish_query_report",
                {
                    "query": [{"sql": "SELECT corrected"}],
                    "filters": {},
                    "blocks": [{"kind": "table", "datasetId": "totals"}, {"kind": "table", "datasetId": "query:1"}],
                },
            ),
        ],
        rt,
    )
    try:
        agent = build_agent(rt.settings, model, [rt.wrap(rt.publish_query_report), rt.wrap(rt.publish_report)])
        assert await rt._run_report_turn(agent, UserMsg(name="user", content="发布两个表格"))
    finally:
        await model.client.close()
    assert rt.model_usage == rt.tool_usage == 2
    assert [call.args[0] for call in rt._trial_report_sql.await_args_list] == [
        "SELECT total",
        "SELECT bad",
        "SELECT corrected",
    ]
    rt.reports.publish.assert_called_once()
    assert len(rt.reports.publish.call_args.args[2]) == 2
    rt.store.finish.assert_not_called()
    assert not rt.query_retry_ready
