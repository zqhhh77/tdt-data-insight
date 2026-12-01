import json
from contextlib import nullcontext
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from agentscope.message import UserMsg
from agentscope.state import AgentState
from pymysql.err import OperationalError as DriverError
from sqlalchemy.exc import OperationalError
from test_agent import ScriptedModel

from server.agent.planner import install_direct_plan
from server.agent.runtime import PresentationReview, ReviewIssue, Runtime, build_agent
from server.config import Failure, Policy, Settings, TableMetadata
from server.query.policy import QueryDefinitionError
from server.query.service import QueryService
from server.reports.sql import prepare_sql


def runtime():
    reports = Mock()
    reports.publish.return_value = {"reportId": "fixed"}
    result = Runtime(Settings(_env_file=None), Mock(), None, reports, {"id": "repair", "payload": "{}"}, Event())
    result.consume = Mock(return_value=1)
    result.guard = Mock(return_value=({}, Policy()))
    result.datasets = {
        key: dict(
            datasetId=key,
            queryVersion=3,
            parameters={"name": None},
            filters={"name": {"type": "string"}},
            columns={"category": "string", "total": "integer"},
            rows=[{"category": "甲", "total": 5}],
            returnedRows=1,
            truncated=False,
        )
        for key in ("totals", "groups")
    }
    result.probes = {key: {"question": key} for key in result.datasets}
    return result


async def test_partial_repair_keeps_other_datasets_and_controls():
    rt = runtime()
    rt._review_presentation = AsyncMock(return_value=None)
    result = await rt.publish_report(
        "Q1",
        [
            {"kind": "metric", "y": "total"},
            {"kind": "bar", "datasetId": "Q2", "title": "分类", "y": "total"},
            {"kind": "table", "datasetId": "Q2"},
        ],
        controls={"name": "input"},
    )
    assert "第 2 项" in result["message"] and "x" in result["message"] and "category" in result["message"]
    assert len(result["candidate"]["blocks"]) == 3
    rt._review_presentation.assert_not_awaited()
    assert (await rt.inspect_dataset("Q2"))["datasetId"] == "groups"
    await rt.wrap(rt.publish_report).call(
        datasetId="Q1", blocks=[], repairBlocks={"2": {"kind": "bar", "title": "分类", "x": "category", "y": "total"}}
    )
    blocks = rt.reports.publish.call_args.args[2]
    assert [block["kind"] for block in blocks] == ["metric", "bar", "table"]
    assert blocks[1]["datasetId"] == blocks[2]["datasetId"] == "groups"
    assert rt.reports.publish.call_args.kwargs["filter_layout"]["controls"] == {"name": "input"}


async def test_missing_filter_source_is_corrected_by_same_agent_before_budget_runs_out():
    rt = runtime()
    rt.settings = Settings(_env_file=None, model_calls=12)
    rt.model_usage = 8
    rt.discovered = True
    rt._review_presentation = AsyncMock(return_value=None)

    def consume(kind, scope="parent"):
        attribute = "model_usage" if kind == "model" else "tool_usage"
        number = getattr(rt, attribute) + 1
        limit = rt.settings.model_calls if kind == "model" else rt.settings.tool_calls
        if number > limit:
            raise Failure("调用次数已达上限", 409)
        setattr(rt, attribute, number)
        return number

    rt.consume.side_effect = consume

    class CorrectingModel(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            offered = {tool["function"]["name"] for tool in payload["tools"]}
            if self.calls == 0:
                assert offered == {"publish_report"}
            elif self.calls == 1:
                assert "trial_report_sql" in offered
                context = json.dumps(payload["messages"], ensure_ascii=False)
                assert "筛选参数 name 缺少下拉候选来源，请先准备候选数据集" in context
                assert "candidate" in context
                assert "filterIssues" not in context and "将对应 controls 改为 input" not in context
            return super().respond(request)

    model = CorrectingModel(
        [
            ("publish_report", {"datasetId": "Q1", "blocks": [{"kind": "table"}], "controls": {"name": "select"}}),
            (
                "publish_report",
                {"datasetId": "Q1", "blocks": [], "repairBlocks": {}, "controls": {"name": "input"}},
            ),
            "报表已完成",
        ],
        rt,
    )
    try:
        agent = build_agent(rt.settings, model, [rt.wrap(rt.publish_report), rt.wrap(rt.trial_report_sql)])
        await agent.reply(UserMsg(name="user", content="按船长分档统计渔船数量"))
    finally:
        await model.client.close()
    rt.reports.publish.assert_called_once()
    assert rt.reports.publish.call_args.kwargs["filter_layout"]["controls"] == {"name": "input"}
    assert rt.reports.publish.call_args.args[2] == [{"kind": "table"}]
    assert rt.model_usage == 11
    rt.store.finish.assert_not_called()


async def test_missing_filter_source_returns_original_error_and_candidate():
    rt = runtime()
    rt.datasets["totals"]["scriptPath"] = "scripts/saved.sql"
    rt.store.dataset_scripts.side_effect = lambda data, **kwargs: dict(
        data, script="SELECT category, total FROM vessels"
    )
    result = await rt.publish_report(
        "Q1", [{"kind": "table"}, {"kind": "table", "datasetId": "Q2"}], controls={"name": "select"}
    )
    assert result["message"] == "筛选参数 name 缺少下拉候选来源，请先准备候选数据集"
    assert set(result) == {"message", "candidate", "repairDatasets"}
    assert set(result["repairDatasets"]) == {"totals", "groups"}
    assert result["repairDatasets"]["totals"]["script"] == "SELECT category, total FROM vessels"
    assert all("rows" not in data for data in result["repairDatasets"].values())
    assert len(result["candidate"]["blocks"]) == 2
    rt.reports.publish.assert_not_called()


async def test_publication_preserves_unclassified_error_details_for_model():
    rt = runtime()
    rt._review_presentation = AsyncMock(return_value=None)
    error = Failure("业务校验返回的新错误", details={"field": "custom_field", "actual": 3, "expected": 5})
    rt.reports.publish.side_effect = error
    result = await rt.publish_report("Q1", [{"kind": "table"}])
    assert result == {
        "message": error.message,
        **error.details,
        "candidate": rt.pending_report,
        "repairDatasets": {"totals": {k: rt.datasets["totals"][k] for k in ("filters", "parameters", "columns")}},
    }


@pytest.mark.parametrize("error_type,code", [(Failure, 400), (QueryDefinitionError, 403)])
async def test_uncaught_correctable_tool_error_reaches_same_model(error_type, code):
    rt = runtime()
    error = error_type("实际参数不符合约束", code, details={"actual": "wrong", "expected": "valid"})
    calls = []

    async def check_value(value: str) -> dict:
        """校验输入。"""
        calls.append(value)
        if value != "valid":
            raise error
        return {"accepted": True}

    class CorrectingModel(ScriptedModel):
        def respond(self, request):
            if self.calls == 1:
                context = json.dumps(json.loads(request.content)["messages"], ensure_ascii=False)
                assert error.message in context and "wrong" in context and "valid" in context
                assert rt.tool_needs_correction
                assert not rt.cancelled.is_set()
                rt.store.finish.assert_not_called()
            return super().respond(request)

    model = CorrectingModel([("check_value", {"value": "wrong"}), ("check_value", {"value": "valid"}), "完成"], rt)
    try:
        await build_agent(rt.settings, model, [rt.wrap(check_value)]).reply(UserMsg(name="user", content="校验输入"))
    finally:
        await model.client.close()
    assert calls == ["wrong", "valid"]
    assert not rt.tool_needs_correction
    rt.store.finish.assert_not_called()
    assert "实际参数不符合约束" not in str(rt.store.activities.call_args_list)


@pytest.mark.parametrize("code", [403, 409, 503])
async def test_terminal_tool_failures_still_stop_task(code):
    rt = runtime()
    error = Failure("本次操作无法继续", code)

    async def blocked() -> dict:
        raise error

    with pytest.raises(Failure) as caught:
        await rt.wrap(blocked).call()
    assert caught.value is error
    assert rt.cancelled.is_set()
    rt.store.finish.assert_called_once_with(
        rt.task_id, error.phase, failure_details=error.details, failedTool="blocked"
    )


async def test_query_problem_survives_chart_patch_and_reviewer_sees_sql():
    rt = runtime()
    rt.conversation = AgentState(session_id="review")
    rt.datasets["totals"]["scriptPath"] = "scripts/saved.sql"
    rt.store.read_script.return_value = "SELECT DATEDIFF(CURDATE(), born) AS category, COUNT(*) AS total FROM a.vessels"
    rt.store.dataset_scripts.side_effect = lambda data, **kwargs: dict(data, script=rt.store.read_script.return_value)
    rt.guard = Mock(
        return_value=({}, Policy(table_metadata={"a.vessels": TableMetadata(columns={"born": "独立核对用字段说明"})}))
    )

    class Reviewer(ScriptedModel):
        def respond(self, request):
            context = json.dumps(json.loads(request.content)["messages"], ensure_ascii=False)
            assert "DATEDIFF(CURDATE(), born)" in context and "独立核对用字段说明" in context
            return super().respond(request)

    rt.create_child_model = lambda scope: Reviewer(
        [
            (
                "GenerateStructuredOutput",
                {
                    "approved": False,
                    "rationale": "天数不能标成年数。",
                    "issues": [{"severity": "high", "message": "请统一天数和年数口径", "block": 1, "target": "query"}],
                    "blockUpdates": {"1": {"kind": "bar", "x": "category", "y": "total"}},
                },
            )
        ],
        rt,
        scope,
    )
    result = await rt.publish_report("totals", [{"kind": "table"}, {"kind": "metric", "y": "total"}])
    assert result["review"]["issues"][0]["target"] == "query"
    assert "DATEDIFF" in result["repairDatasets"]["totals"]["script"]
    assert "rows" not in result["repairDatasets"]["totals"]
    assert len(result["candidate"]["blocks"]) == 2
    rt.reports.publish.assert_not_called()


async def test_review_unavailable_does_not_mark_plan_completed():
    rt = runtime()
    rt.conversation = AgentState(session_id="review")
    install_direct_plan(rt.conversation)
    rt._review_presentation = AsyncMock(return_value=None)
    await rt.publish_report("totals", [{"kind": "table"}])
    review = next(t for t in rt.conversation.tasks_context.tasks if t.metadata["capability"] == "review")
    assert review.state == "pending"


async def test_style_only_review_keeps_publication_and_applies_text_corrections():
    rt = runtime()
    rt._review_presentation = AsyncMock(
        return_value=PresentationReview(
            approved=False,
            rationale="标题可以更简洁",
            issues=[ReviewIssue(severity="low", message="调整文字更清晰")],
            correctedSummary="本报表展示分类统计。",
            correctedColumnLabels={"total": "数量"},
        )
    )
    await rt.publish_report("totals", [{"kind": "table"}])
    assert rt.reports.publish.call_args.args[3] == "本报表展示分类统计。"
    assert rt.reports.publish.call_args.kwargs["labels"]["total"] == "数量"


@pytest.mark.parametrize("severity", [None, "low", "medium"])
async def test_review_removes_only_explicit_duplicate_and_its_unused_source(severity):
    rt = runtime()
    rt.display_reason = "保留分类展示"
    rt._review_presentation = AsyncMock(
        return_value=PresentationReview(
            approved=severity is None,
            rationale="删除重复组件",
            issues=[ReviewIssue(severity=severity, message="重复", block=1)] if severity else [],
            blockUpdates={1: None},
        )
    )
    await rt.publish_report(
        "totals",
        [
            {"kind": "table", "datasetId": "totals"},
            {"kind": "bar", "datasetId": "groups", "x": "category", "y": "total"},
        ],
    )
    call = rt.reports.publish.call_args
    assert call.args[1]["datasetId"] == "groups" and len(call.args[2]) == 1
    assert call.kwargs["datasets"] == {}
    assert [q["usedInReport"] for q in call.kwargs["analysis"]["queries"]] == [False, True]


async def test_approved_review_applies_replacement_and_addition():
    rt = runtime()
    rt._review_presentation = AsyncMock(
        return_value=PresentationReview(
            approved=True,
            rationale="修正分类标题并补充明细",
            blockUpdates={2: {"kind": "bar", "title": "实际分类", "x": "category", "y": "total"}},
            addedBlocks=[{"kind": "table", "datasetId": "groups"}],
        )
    )
    await rt.publish_report(
        "totals",
        [{"kind": "metric", "y": "total"}, {"kind": "bar", "datasetId": "groups", "x": "category", "y": "total"}],
    )
    blocks = rt.reports.publish.call_args.args[2]
    assert [block["kind"] for block in blocks] == ["metric", "bar", "table"]
    assert blocks[1]["title"] == "实际分类"
    assert blocks[1]["datasetId"] == blocks[2]["datasetId"] == "groups"


async def test_remaining_review_issue_follows_its_source_when_earlier_block_is_removed():
    rt = runtime()
    rt.datasets["groups"]["sql"] = "SELECT category, total FROM checked_source"
    rt._review_presentation = AsyncMock(
        return_value=PresentationReview(
            approved=False,
            rationale="删除重复组件，修正分类口径",
            issues=[
                ReviewIssue(severity="medium", message="重复", block=1),
                ReviewIssue(severity="high", message="分类口径有误", block=2, target="query"),
            ],
            blockUpdates={1: None},
        )
    )
    result = await rt.publish_report(
        "totals", [{"kind": "table"}, {"kind": "table", "datasetId": "groups"}, {"kind": "metric", "y": "total"}]
    )
    (issue,) = result["review"]["issues"]
    assert issue["block"] == 1 and issue["datasetId"] == "groups"
    assert set(result["repairDatasets"]) == {"groups"}
    rt.reports.publish.assert_not_called()


@pytest.mark.parametrize("clipped,expected", [(False, "high"), (True, "none")])
@pytest.mark.parametrize("last_turn", [False, True])
async def test_correction_reasoning_overrides_finishing_but_preserves_clip_recovery(clipped, expected, last_turn):
    efforts = []
    output_limits = []

    class Model(ScriptedModel):
        def respond(self, request):
            efforts.append(json.loads(request.content).get("reasoning_effort"))
            output_limits.append(json.loads(request.content)["max_completion_tokens"])
            return super().respond(request)

    rt = runtime()
    rt.consume = Mock(return_value=rt.settings.model_calls - (0 if last_turn else 1))
    rt.exploration_goal, rt.display_reason, rt.query_effort = "多维分析", "已经选图", "high"
    rt.tool_needs_correction = True
    model = Model(["完成"], rt)
    model.output_limit_hit = model.missing_tool_call = clipped
    try:
        await model([UserMsg(name="user", content="修正统计口径")])
    finally:
        await model.client.close()
    assert efforts == [expected]
    expected_limit = 8192 if last_turn else 4096 if clipped else 2048
    assert model.parameters.max_tokens == expected_limit
    assert output_limits == [expected_limit]


def test_review_budget_uses_task_configuration():
    rt = runtime()
    del rt.consume
    task = {"budget_usage": json.dumps({"parent": {}, "children": {"review-budget": {"model": 3}}})}
    rt.store.db.side_effect = lambda *a, **k: nullcontext(Mock())
    rt.store.guard.return_value = (task, Policy())
    assert rt.consume("model", "review-budget") == 4


def test_sql_syntax_feedback_identifies_case_error():
    with pytest.raises(Failure) as error:
        prepare_sql(
            "SELECT AVG(CASE WHEN value > 0 THEN value, NULL) FROM main.visits",
            {"timeBounds": []},
            {},
            {"main": {"visits": ["value"]}},
            {},
        )
    message = error.value.message
    assert "SQL 语法错误" in message and "第 1 行" in message and "CASE" in message
    assert "\x1b" not in message


async def test_all_trial_failures_reach_next_model_request_with_sql_parameters_and_schema():
    rt = runtime()
    rt.task["created"] = 0
    policy = Policy(tables={"main": {"visits": ["port", "kind"]}})
    rt.guard = Mock(return_value=({}, policy))
    rt.authorized_tables = policy.tables
    rt.query = QueryService.__new__(QueryService)
    rt.query.settings = rt.settings
    reason = "SELECT command denied to user for table 'visits'"
    rt.query.engine = Mock()
    rt.query.engine.connect.side_effect = OperationalError(None, None, DriverError(1142, reason))
    requests = []

    class Model(ScriptedModel):
        def respond(self, request):
            requests.append(json.loads(request.content))
            return super().respond(request)

    sql = "SELECT port, kind FROM main.visits WHERE (:kind IS NULL OR kind = :kind)"
    model = Model(
        [
            (
                "trial_report_sql",
                {
                    "sql": sql,
                    "filters": {"kind": {"type": "string", "label": "类别", "default": None}},
                    "trials": [{"kind": "甲"}, {"kind": "乙"}],
                },
            ),
            "需要管理员授予表的查询权限。",
        ],
        rt,
        "display-feedback",
    )
    agent = build_agent(rt.settings, model, [rt.wrap(rt.trial_report_sql, budget_scope=model.budget_scope)])
    try:
        await agent.reply(UserMsg(name="user", content="核对各组筛选结果。"))
    finally:
        await model.client.close()
    assert len(requests) == 2
    tool_messages = [m for m in requests[-1]["messages"] if m["role"] == "tool"]
    feedback = json.loads(tool_messages[-1]["content"])
    assert feedback["sql"] == sql
    assert feedback["schema"] == {"main.visits": ["port", "kind"]}
    assert [f["failedCase"] for f in feedback["failures"]] == ["第1组", "第2组", "第3组"]
    for failed, value in zip(feedback["failures"], [None, "甲", "乙"], strict=True):
        assert failed["parameters"] == failed["boundParameters"] == {"kind": value}
        assert failed["databaseError"] == {"errno": 1142, "message": reason}
        assert "main" in failed["executedSql"] and "visits" in failed["executedSql"]
        assert failed["queryRef"]
    assert requests[-1]["reasoning_effort"] == "high"
    assert rt.query.engine.connect.call_count == 3
    public_events = repr(rt.store.activities.call_args_list) + repr(rt.store.progress.call_args_list)
    assert reason not in public_events and sql not in public_events and "boundParameters" not in public_events
    assert "数据库权限或服务故障需要管理员处理" in feedback["nextStep"]
    rt.store.finish.assert_not_called()


@pytest.mark.parametrize(
    "correcting,clipped,expected", [(False, False, "none"), (True, False, "high"), (True, True, "none")]
)
async def test_display_reasoning_uses_tool_business_result(correcting, clipped, expected):
    from agentscope.message import AssistantMsg, ToolCallBlock, ToolResultBlock

    rt = runtime()
    scope = "display-feedback"
    rt.tool_corrections[scope] = correcting
    requests = []

    class Model(ScriptedModel):
        def respond(self, request):
            requests.append(json.loads(request.content))
            return super().respond(request)

    model = Model(["完成"], rt, scope)
    model.output_limit_hit = model.missing_tool_call = clipped
    result = AssistantMsg(
        name="tool",
        content=[
            ToolCallBlock(id="trial", name="trial_report_sql", input="{}"),
            ToolResultBlock(id="trial", name="trial_report_sql", output="{}", state="success"),
        ],
    )
    try:
        await model([result])
    finally:
        await model.client.close()
    assert requests[-1]["reasoning_effort"] == expected


async def test_publication_returns_all_validation_paths_reasons_and_inputs():
    rt = runtime()
    result = await rt.publish_report("totals", [{"kind": "invalid", "width": 99}, {"kind": "bar", "x": 123}])
    issues = result["validationErrors"]
    assert {(0, "kind"), (1, "x")} <= {tuple(item["loc"]) for item in issues}
    assert any(item["input"] == 99 and "width" in item["loc"] for item in issues)
    assert all(item["msg"] and item["type"] for item in issues)
    rt.reports.publish.assert_not_called()
    result = await rt.publish_query_report(
        "SELECT port FROM main.visits",
        {"kind": {"type": "bad", "label": "类别"}, "port": {"type": "bad", "label": "港口"}},
        [{"kind": "table"}],
    )
    assert {item["loc"][0] for item in result["validationErrors"]} == {"kind", "port"}


async def test_failed_validation_child_returns_its_actual_failed_attempts_to_parent():
    rt = runtime()
    rt.authorized_tables = {}
    failure = {
        "message": "Unknown column 'wrong'",
        "sql": "SELECT wrong FROM main.visits",
        "parameters": {"kind": "甲"},
        "failures": [{"failedCase": "第2组", "parameters": {"kind": "甲"}, "databaseError": {"errno": 1054}}],
    }
    rt.trial_report_sql = AsyncMock(return_value=failure)
    rt.create_child_model = lambda scope: ScriptedModel(
        [
            ("validate_sql", {"sql": failure["sql"], "filters": {}}),
            ("GenerateStructuredOutput", {"datasetId": "missing", "rationale": "未能完成查询"}),
        ],
        rt,
        scope,
    )
    result = await rt.validate_with_subagents([{"sql": failure["sql"], "purpose": "核对类别"}])
    (failed,) = result["results"]
    assert failed["status"] == "failed"
    assert failed["validation"]["sql"] == failure["sql"]
    assert failed["failedAttempts"] == [failure]
    rt.store.finish.assert_not_called()


def test_review_accepts_detailed_feedback_for_all_components():
    review = PresentationReview.model_validate(
        {
            "approved": False,
            "rationale": "具体依据" * 250,
            "issues": [{"severity": "high", "message": "字段和统计口径差异" * 80, "block": i} for i in range(1, 11)],
        }
    )
    assert len(review.issues) == 10 and len(review.issues[-1].message) > 500
    assert len(review.rationale) > 800


async def test_display_child_corrects_query_and_all_invalid_fields_in_its_own_context():
    from server.agent.display_explorer import explore_display

    rt = runtime()
    requests = []

    async def trial_report_sql(sql: str, filters: dict) -> dict:
        if sql == "broken":
            return {
                "message": "字段错误",
                "sql": sql,
                "parameters": {},
                "schema": {"main.visits": {"category": "varchar"}},
            }
        return {
            "datasetId": "groups",
            "columns": rt.datasets["groups"]["columns"],
            "returnedRows": 1,
            "truncated": False,
        }

    rt.trial_report_sql = trial_report_sql
    plan = {
        "datasets": [{"datasetId": "groups", "purpose": "分类"}],
        "blocks": [
            {"kind": "bar", "datasetId": "groups", "x": "wrong_category", "y": "total"},
            {"kind": "table", "datasetId": "groups", "columns": ["wrong_total"]},
        ],
        "layoutRationale": "展示分类统计和明细。",
    }
    repaired = plan | {
        "blocks": [
            {"kind": "bar", "datasetId": "groups", "x": "category", "y": "total"},
            {"kind": "table", "datasetId": "groups", "columns": ["category", "total"]},
        ]
    }

    class Model(ScriptedModel):
        def respond(self, request):
            requests.append(json.loads(request.content))
            return super().respond(request)

    rt.create_child_model = lambda scope: Model(
        [
            ("trial_report_sql", {"sql": "broken", "filters": {}}),
            ("trial_report_sql", {"sql": "corrected", "filters": {}}),
            ("GenerateStructuredOutput", plan),
            ("GenerateStructuredOutput", repaired),
        ],
        rt,
        scope,
    )
    result = await explore_display(rt, "展示分类")
    assert [block["kind"] for block in result["blocks"]] == ["bar", "table"]
    assert result["blocks"][0]["x"] == "category"
    assert len(requests) == 4 and requests[1]["reasoning_effort"] == requests[3]["reasoning_effort"] == "high"
    tools = [item["content"] for item in requests[3]["messages"] if item["role"] == "tool"]
    assert all(text in tools[-1] for text in ("wrong_category", "wrong_total", "availableColumns", "integer"))
    assert not rt.child_tool_failures
    assert all(call.args[1].startswith("display-") for call in rt.consume.call_args_list)
    rt.reports.publish.assert_not_called()


async def test_validation_child_corrects_its_dataset_reference_before_returning():
    rt = runtime()
    rt.authorized_tables = {}
    models = []

    def child(scope):
        model = ScriptedModel(
            [
                ("GenerateStructuredOutput", {"datasetId": "missing", "rationale": "初始引用错误"}),
                ("GenerateStructuredOutput", {"datasetId": "groups", "rationale": "沿用已验证数据"}),
            ],
            rt,
            scope,
        )
        models.append(model)
        return model

    rt.create_child_model = child
    result = await rt.validate_with_subagents([{"sql": "SELECT category, total FROM main.visits"}])
    assert result["results"][0]["status"] == "succeeded"
    assert result["results"][0]["datasetId"] == "groups"
    assert len(models) == 1 and models[0].calls == 2
    assert not rt.child_tool_failures
    rt.store.finish.assert_not_called()
