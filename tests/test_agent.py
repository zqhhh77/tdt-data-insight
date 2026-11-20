import asyncio
import json
import re
from contextlib import nullcontext
from datetime import datetime
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from agentscope.credential import OpenAICredential
from agentscope.message import AssistantMsg, TextBlock, ThinkingBlock, UserMsg
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool

from server.agent.model import BudgetedModel, create_model
from server.agent.runtime import Runtime, build_agent, skill_context
from server.agent.session import conversation_checkpoint, restore_conversation
from server.config import Failure, Policy, Settings


class ScriptedModel(BudgetedModel):
    def __init__(self, steps, runtime=None):
        self.steps = iter(steps)
        self.calls = 0
        super().__init__(
            runtime=runtime or Counter(),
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

    def guard(self):
        return None

    def model_progress(self, phase="model"):
        pass

    def consume(self, kind):
        self.count += 1
        if self.count > self.limit:
            raise Failure("预算耗尽")
        return self.count


def test_report_tools_follow_the_requested_work_and_available_data():
    runtime = Runtime(Settings(_env_file=None), None, None, None, {"id": "tools"}, Event())
    names = ("discover_metadata", "request_clarification", "publish_query_report", "trial_report_script", "publish_html_report")
    tools = [{"function": {"name": name}} for name in names]

    def offered():
        return {tool["function"]["name"] for tool in runtime.report_tools(tools)}

    assert offered() == set(names[:2])
    runtime.discovered = True
    assert offered() == set(names[:4])
    runtime.multiple_datasets = True
    assert offered() == set(names[:4])
    runtime.datasets["existing"] = {}
    assert offered() == set(names)
    runtime.discovered = False
    assert "publish_html_report" in offered()  # Display-only revision can reuse its snapshot.


async def test_revision_keeps_block_order_and_dataset_bindings():
    reports = Mock()
    reports.publish.return_value = {"reportId": "r"}
    runtime = Runtime(Settings(_env_file=None), None, None, reports, {"id": "revision"}, Event())
    chart = dict(kind="bar", x="category", y="total", title="原分类图")
    detail = dict(kind="table", datasetId="details", title="原明细")
    added = dict(kind="table", title="补充统计")
    runtime.datasets = {key: dict(datasetId=key, columns={"category": "string", "total": "integer"})
                        for key in ("base", "details", "new")}
    runtime.original = dict(dataset=runtime.datasets["base"], datasets={"details": runtime.datasets["details"]},
                            blocks=[chart, detail], columnLabels={"category": "类别", "total": "数量"})
    for replace, blocks, expected in [
        (None, [added], [chart, detail, dict(added, datasetId="new")]),
        (None, [dict(chart, datasetId="base"), added], [chart, detail, dict(added, datasetId="new")]),
        ([2], [added], [chart, dict(added, datasetId="new")]),
        ([2], [], [chart]),
    ]:
        assert await runtime.publish_html_report("new", blocks, "统计结果", replaceBlocks=replace) == {"reportId": "r"}
        assert reports.publish.call_args.args[1]["datasetId"] == "base"
        assert reports.publish.call_args.args[2] == expected
        assert set(reports.publish.call_args.kwargs["datasets"]) == {b["datasetId"] for b in expected if "datasetId" in b}
    assert "序号" in (await runtime.publish_html_report("new", [added], "统计结果", replaceBlocks=[3]))["message"]


@pytest.mark.parametrize(("enabled", "kind", "multiple", "expected"), [
    (True, "generate", False, [None, "none", None]),
    (False, "generate", False, [None, None, None]),
    (True, "generate", True, [None, None, None]),
    (True, "revision", False, [None, None, None]),
])
async def test_fast_reasoning_only_on_first_single_query_request(enabled, kind, multiple, expected):
    efforts = []

    class Model(ScriptedModel):
        def respond(self, request):
            efforts.append(json.loads(request.content).get("reasoning_effort"))
            return super().respond(request)

    runtime = Runtime(Settings(_env_file=None, fast_single_query=enabled), None, None, None,
                      {"id": "probe", "kind": kind}, Event())
    runtime.consume = Mock(return_value=1)
    runtime.model_progress = Mock()
    model = Model(["ok"] * 3, runtime)
    tools = [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
             for name in ("discover_metadata", "publish_query_report")]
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
                result = payload["messages"][-1]
                assert result["role"] == "tool" and "summary" in result["content"] and "unexpected" in result["content"]
            return super().respond(request)

    settings = Settings(_env_file=None, adaptive_reasoning=True, fast_single_query=True)
    runtime = Runtime(settings, Mock(), Mock(), None, {"id": "effort", "kind": kind}, Event())
    if kind == "revision":
        runtime.datasets["existing"] = {}
    runtime.consume = Mock(return_value=1)
    runtime.guard = Mock(return_value=({}, Policy(policy_version="test")))
    runtime.query.metadata.return_value = {"tables": {}}
    model = Model([
        ("discover_metadata", {}),
        ("publish_query_report", {"query": "SELECT 1", "filters": {}, "blocks": [], "columnLabels": {}}),
        ("publish_query_report", {"query": "SELECT 1", "filters": {}, "blocks": [], "columnLabels": {}, "summary": "摘要"}),
        ("discover_metadata", {"multipleDatasets": True}),
        ("discover_metadata", {"reasoningEffort": "high"}),
        ("discover_metadata", {}),
        "完成",
    ], runtime)
    try:
        agent = build_agent(settings, model, [runtime.wrap(runtime.discover_metadata), runtime.wrap(runtime.publish_query_report)])
        await agent.reply(UserMsg(name="user", content="按每四小时统计告警"))
        assert efforts == ["low", "none", "medium", "high", "medium", "high", "none"]
        runtime.store.finish.assert_not_called()
    finally:
        await model.client.close()


async def test_report_followup_restores_agentscope_session_and_full_dialogue():
    state = AgentState(session_id="report-session", context=[UserMsg(name="user", content="按月统计已支付订单")])
    saved = conversation_checkpoint(state, "请明确时间范围、粒度与业务时区")
    resumed = AgentState.model_validate_json(json.dumps(saved))
    resumed.context.append(UserMsg(name="user", content="今年，按北京时间"))
    definition = json.dumps({"agentState": conversation_checkpoint(resumed, "已生成报表版本。按月统计支付金额。")})
    restored = restore_conversation(None, {"definition": definition}, None, None)
    requests = []

    class Model(ScriptedModel):
        def respond(self, request):
            requests.append(json.loads(request.content))
            return super().respond(request)

    model = Model(["收到"])

    async def large_context(messages, tools=None):
        return int(model.context_size * 0.8)

    model.count_tokens = large_context
    agent = build_agent(model.runtime.settings, model, [], state=restored)
    try:
        before = datetime.now().astimezone().replace(microsecond=0)
        await agent.reply(UserMsg(name="user", content="再加一列同比"))
        after = datetime.now().astimezone().replace(microsecond=0)
        assert agent.state.session_id == "report-session"
        assert len(requests) == 1
        system = next(item for item in requests[0]["messages"] if item["role"] == "system")
        prompt = "".join(block["text"] for block in system["content"])
        reference = re.search(r"当前时间（含时区偏移）为 (\S+)。", prompt)
        assert reference and before <= datetime.fromisoformat(reference[1]) <= after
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
    try:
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

    async def trial_report_script(script: str, filters: dict, trials: list[dict]) -> dict:
        """Trial a query script."""
        seen.append((script, filters, trials))
        return {"datasetId": "dataset"}

    async def publish_html_report(datasetId: str, blocks: list[dict], summary: str) -> dict:
        """Publish a dataset."""
        seen.append((datasetId, blocks, summary))
        return {"reportId": "report"}

    model = ScriptedModel(
        [
            ("discover_metadata", {}),
            ("trial_report_script", {"script": "example", "filters": {}, "trials": []}),
            (
                "publish_html_report",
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
        for fn in (discover_metadata, trial_report_script, publish_html_report)
    ]
    agent = build_agent(Settings(_env_file=None), model, tools)
    await agent.reply(UserMsg(name="user", content="统计业务"))
    assert seen == [
        "metadata",
        ("example", {}, []),
        ("dataset", [{"kind": "table"}], "汇总本次涉及的业务数据，并按业务分类统计。"),
    ]
    assert model.calls == 4
    context = skill_context()
    assert "AgentScope 2.0.12" in context
    assert "build_query(filters, available_tables)" in context and "timeBounds" in context
    assert "pi-agent" not in context


@pytest.mark.parametrize("plain_reply", [False, True])
def test_terminal_tool_stream_closes_cleanly_without_another_model_call(plain_reply):
    errors = []
    class ClarifyingModel(ScriptedModel):
        def respond(self, request):
            payload = json.loads(request.content)
            assert payload["tool_choice"] == "required"
            system = next(message for message in payload["messages"] if message["role"] == "system")
            assert "天地通-智能表哥" in system["content"][0]["text"]
            if self.calls and plain_reply:
                assert "request_clarification" in str(payload["messages"][-1]["content"])
            return super().respond(request)

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        replies = ["我需要确认渔区的展示口径。"] if plain_reply else []
        model = ClarifyingModel([*replies, ("request_clarification", {"question": "需要统计哪一项？\n到港艘次还是去重船数？"})])
        task = dict(id="trial", status="running", kind="generate", payload='{"instruction":"分析告警"}')
        db, store = Mock(), Mock()
        store.guard.return_value = (task, Policy(policy_version="test", model_data_allowed=True))
        store.db.side_effect = lambda *args: nullcontext(db)
        store.event.side_effect = lambda db, task_id, status, *args, **kwargs: task.update(status=status)
        db.exec_driver_sql.return_value.scalar_one.side_effect = lambda: task["status"]
        runtime = Runtime(Settings(_env_file=None), store, None, None, task, Event(), model)
        runtime.consume = Mock()
        try:
            await runtime.run()
            assert task["status"] == "waiting_input" and model.calls == len(replies) + 1
            event = store.event.call_args.kwargs
            assert event["clarification"] == event["assistantMessage"]["text"] == "需要统计哪一项？ 到港艘次还是去重船数？"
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
