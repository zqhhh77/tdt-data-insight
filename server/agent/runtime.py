import asyncio
import functools
import json
import re
import time
import traceback
from contextlib import aclosing
from datetime import datetime
from typing import Literal

from agentscope.agent import Agent, ContextConfig, ModelConfig, ReActConfig
from agentscope.event import ToolResultTextDeltaEvent
from agentscope.message import UserMsg
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool, Toolkit
from pydantic import ValidationError

from ..config import ROOT, Failure
from ..contracts import Block, ReportFilter
from ..diagnostics import logger, operation
from ..query.service import QueryService
from ..reports.page import revise_page, without_observations
from ..reports.refresh import refresh_parameters, report_datasets, validate_choice_columns
from ..reports.scripts import build_query, execute_script, sample_trials, script_definition
from ..reports.service import column_labels, refresh_summary, validate_summary
from ..tasks.store import dumps
from .model import create_model
from .session import assistant_message, conversation_checkpoint, conversation_user, restore_conversation


FilterWidget = Literal["input", "select", "searchSelect", "hidden"]


def skill_context():
    return (ROOT / "skills/database-report/SKILL.md").read_text(encoding="utf-8")


class CurrentTime(MiddlewareBase):
    async def on_system_prompt(self, agent, current_prompt):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        return f"{current_prompt}\n\n当前时间（含时区偏移）为 {now}。"


class PreserveConversation(MiddlewareBase):
    async def on_compress_context(self, agent, input_kwargs, next_handler):
        # Follow-up requests can refer to the exact wording of an earlier message.
        return None


def build_agent(settings, model, tools, *, state=None):
    middlewares = [CurrentTime()]
    if state and state.context:
        middlewares.append(PreserveConversation())
    return Agent(
        name="TDT",
        system_prompt=skill_context(),
        model=model,
        state=state,
        middlewares=middlewares,
        toolkit=Toolkit(tools=tools),
        context_config=ContextConfig(
            trigger_ratio=0.7, reserve_ratio=0.15, compression_fallback_to_truncation=False,
            compression_prompt=(
                "生成简短交接摘要以继续本次报表任务。保留用户要求、筛选口径、已确认的时间范围和待办。"
                "对成功查询仅记录实际 datasetId、需要展示的字段和已核实的关键数值；脚本已保存，无需重抄代码或工具轨迹。"
                "直接使用中文，每项只写一次。当前时间为 {current_time}。"
            ),
            summary_schema={"type": "object", "properties": {"handoff": {"type": "string"}},
                            "required": ["handoff"], "additionalProperties": False},
            summary_template="<system-info>{handoff}</system-info>",
        ),
        model_config=ModelConfig(max_retries=0),
        react_config=ReActConfig(
            max_iters=settings.model_calls, stop_on_reject=True, interruption_raise_cancelled_error=True
        ),
    )


class Runtime:
    def __init__(self, settings, store, query, reports, task, cancelled, model=None):
        self.settings, self.store, self.query, self.reports = settings, store, query, reports
        self.task, self.cancelled, self.model = task, cancelled, model
        self.task_id = task["id"]
        self.datasets = {}
        self.trial_results = {}
        self.discovered = False
        self.multiple_datasets = False
        self.query_effort = None
        self.tool_needs_correction = False
        self.original = None
        self.conversation = None
        self.authorized_tables = None

    def guard(self):
        with self.store.db() as db:
            return self.store.guard(db, self.task_id)

    def model_progress(self, phase="model"):
        self.store.progress(self.task_id, phase)

    def consume(self, kind):
        with self.store.db(True) as db:
            task, _ = self.store.guard(db, self.task_id)
            budget_usage = json.loads(task["budget_usage"] or "{}")
            budget_usage[kind] = budget_usage.get(kind, 0) + 1
            limit = self.settings.model_calls if kind == "model" else self.settings.tool_calls
            if budget_usage[kind] > limit:
                logger.warning("taskId=%s 调用次数已达上限 kind=%s limit=%s", self.task_id, kind, limit)
                phase = "model_limit" if kind == "model" else "tool_limit"
                raise Failure("已达到单任务调用次数上限", 409, phase=phase)
            db.exec_driver_sql("UPDATE tasks SET budget_usage=%s WHERE id=%s", (dumps(budget_usage), self.task_id))
            return budget_usage[kind]

    async def blocking(self, fn, *args):
        pending = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            self.cancelled.set()
            # Keep the Worker slot until the bounded database operation actually returns.
            try:
                await pending
            except Exception:
                pass
            raise

    def wrap(self, fn):
        @functools.wraps(fn)
        async def controlled(*args, **kwargs):
            try:
                number = self.consume("tool")
                with operation("工具调用", tool=fn.__name__, call=number) as info:
                    result = await fn(*args, **kwargs)
                    self.tool_needs_correction = "message" in result and "reportId" not in result
                    if self.tool_needs_correction:
                        info["outcome"] = "需调整"
                        if fn.__name__ in {"publish_html_report", "publish_query_report"}:
                            info["reason"] = result["message"][:300]
                    return result
            except Failure as error:
                self.cancelled.set()
                self.store.finish(self.task_id, error.phase, failedTool=fn.__name__)
                raise
            except Exception as error:
                self.cancelled.set()
                frame = traceback.extract_tb(error.__traceback__)[-1]
                logger.error("taskId=%s 工具异常 tool=%s error=%s location=%s:%s",
                             self.task_id, fn.__name__, type(error).__name__, frame.name, frame.lineno)
                self.store.finish(self.task_id, "tool_error", failedTool=fn.__name__, exceptionType=type(error).__name__)
                raise Failure("报表工具执行异常", 500, phase="tool_error") from None

        tool = FunctionTool(
            controlled,
            is_concurrency_safe=False,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="宿主批准的受控工具"),
        )
        # These bound methods accept named parameters only. Let the SDK return unknown names to the model for correction.
        tool.input_schema["additionalProperties"] = False
        return tool

    def report_tools(self, tools):
        available = {"request_clarification", "discover_metadata"}
        if self.discovered:
            available.update(("publish_query_report", "trial_report_script"))
        if self.datasets:
            available.add("publish_html_report")
        if self.original:
            available.add("revise_filter_controls")
        return [tool for tool in tools if tool["function"]["name"] in available]

    async def discover_metadata(
        self, multipleDatasets: bool = False, reasoningEffort: Literal["none", "low", "medium", "high"] | None = None,
    ) -> dict:
        """读取授权表和字段，随后可自由试查和发布。multipleDatasets 表示预计涉及多个数据集，供自动选择思考等级。可用 reasoningEffort 为后续查询选档：复杂关联用 medium，推导复杂口径用 high。"""
        _, policy = self.guard()
        self.store.progress(self.task_id, "metadata")
        result = await self.blocking(self.query.metadata, policy, self.cancelled)
        if self.authorized_tables != result["tables"]:
            self.trial_results.clear()
        self.authorized_tables = result["tables"]
        self.discovered = True
        self.multiple_datasets = multipleDatasets
        self.query_effort = reasoningEffort
        next_step = ("口径明确的单次统计可直接 publish_query_report。分析或探索问题可用 trial_report_script "
                     "提交只读 SQL，依据实际结果比较、细分或核实异常，再复用 datasetId 发布。")
        return dict(QueryService.model_metadata(result, policy), nextStep=next_step)

    async def trial_report_script(
        self, script: str, filters: dict, trials: list[dict] | None = None, timeBounds: list[str] | None = None,
        timeRange: dict | None = None, filterSources: dict[str, str] | None = None,
    ) -> dict:
        """探索数据或准备报表。script 可写只读参数化 SQL 或 build_query 脚本，filters 无条件时传 {}。返回五行真实预览及可直接发布的 datasetId。按 label/type/default/multiple/required 声明筛选，用 trials 抽样。filterSources 引用已试跑的无筛选数据集，value、label 来自授权业务表或字典表。"""
        if not self.discovered:
            return {"message": "请先调用 discover_metadata 读取授权字段，再提交查询。"}
        _, policy = self.guard()
        now = datetime.fromtimestamp(self.task["created"], self.settings.time_zone)
        case = "定义"
        try:
            if re.match(r"\s*(SELECT|WITH)\b", script, re.I):
                script = f"def build_query(filters, available_tables):\n    return {{'sql': {script!r}, 'parameters': filters}}"
            data = script_definition(script, filters, timeBounds or [], timeRange or "fixed")
            column_labels(filters, data["filterLabels"])
            for name, source_id in (filterSources or {}).items():
                source = self.datasets.get(source_id)
                if (name not in filters or not source or source.get("queryVersion") != 2 or source["filters"]
                        or set(source["columns"]) != {"value", "label"}):
                    raise Failure("候选来源须引用已试跑的无筛选脚本，返回 value 和 label 两列")
                path = self.store.dataset_scripts(source)["scriptPath"]
                candidate = build_query(self.store.read_script(path), {}, self.authorized_tables)
                validate_choice_columns(candidate["sql"], self.authorized_tables)
                data.setdefault("filterSources", {})[name] = {"scriptPath": path}
            def resolve(payload):
                return refresh_parameters({"dataset": data}, payload, now, policy.table_families)["trial"]

            default = resolve({})
            key = (script, json.dumps(data, sort_keys=True))
            saved_id, previous = self.trial_results.get(key, (None, []))
            dataset = self.datasets.get(saved_id)
            if dataset is not None:
                data["columns"] = dataset["columns"]
            candidates = [resolve({"timeRange": "fixed", "filters": {"trial": default | overrides}})
                          for overrides in trials or []]
            cases = sample_trials(default, candidates, previous, data["timeBounds"])
            logger.info("taskId=%s 筛选抽样 supplied=%s selected=%s reusedDefault=%s",
                        self.task_id, len(candidates), len(cases), dataset is not None)
            for index, values in enumerate(cases):
                case = f"第{index + 1}组"
                with operation("脚本试跑", case=index + 1, cases=len(cases)):
                    result = await self.blocking(
                        execute_script, script, data, values, self.authorized_tables, self.query, policy, self.cancelled,
                        functools.partial(self.store.progress, self.task_id),
                    )
                if dataset is None:
                    dataset = result
                    data["columns"] = result["columns"]
        except Failure as error:
            if error.code != 400:
                raise
            self.store.progress(self.task_id, "correct")
            return {"message": f"脚本试跑{case}失败：{error.message}"}
        self.guard()
        if saved_id is None:
            dataset["scriptPath"] = self.store.save_script(script)
            with self.store.db(True) as db:
                self.store.guard(db, self.task_id)
                db.exec_driver_sql(
                    "INSERT INTO datasets(id,task_id,definition) VALUES(%s,%s,%s)",
                    (dataset["datasetId"], self.task_id, dumps(dataset)),
                )
            self.datasets[dataset["datasetId"]] = dataset
        self.trial_results[key] = (dataset["datasetId"], previous + cases)
        if cases:
            self.store.progress(
                self.task_id, "check", returned_rows=dataset["returnedRows"], truncated=dataset["truncated"]
            )
        return {
            key: dataset[key]
            for key in ("queryRef", "datasetId", "columns", "returnedRows", "truncated", "generatedAt")
        } | {"preview": dataset["rows"][:5], "previewComplete": not dataset["truncated"] and dataset["returnedRows"] <= 5}

    async def publish_query_report(
        self, query: str, filters: dict[str, ReportFilter], blocks: list[Block], columnLabels: dict[str, str],
        trials: list[dict] | None = None, timeBounds: list[str] | None = None, timeRange: dict | str | None = None,
        controls: dict[str, FilterWidget] | None = None, only: bool = False,
        replaceBlocks: list[int] | None = None, page: str | None = None,
    ) -> dict:
        """发布已回答用户需求的查询和图表。修订时默认追加，替换指定旧组件时传 replaceBlocks（从1起的序号）。探查样例用 trial_report_script。SQL 参数 :名称 对应 filters 的键，动态选表或多选可提交 build_query 脚本。"""
        try:
            parsed = [Block.model_validate(block) for block in blocks]
            specs = {name: ReportFilter.model_validate(spec).model_dump() for name, spec in filters.items()}
        except ValidationError as error:
            field = ".".join(map(str, error.errors()[0]["loc"]))
            return {"message": f"请按工具定义修正筛选项或图表的 {field} 字段。"}
        if not parsed or any(block.datasetId is not None for block in parsed):
            return {"message": "请提交本次查询的图表或表格，blocks 省略 datasetId。"}
        # Manual date pickers can use inclusive dates or an encoded time column.
        relative_bounds = timeBounds if timeRange and timeRange != "fixed" else None
        trial = await self.trial_report_script(query, specs, trials, relative_bounds, timeRange)
        if "datasetId" not in trial:
            return trial
        dataset_id = trial["datasetId"]
        dataset = self.datasets[dataset_id]
        summary = refresh_summary(None, {}, {dataset_id: dataset})
        result = await self.publish_html_report(dataset_id, parsed, summary, columnLabels, controls, only, replaceBlocks, page)
        if "reportId" not in result:
            return {**trial, **result, "nextStep": "数据集已就绪。用此 datasetId 调用 publish_html_report 修正展示。"}
        return result

    def _filter_layout(self, controls, only):
        previous = (self.original or {}).get("filterLayout")
        if controls is None:
            return previous
        if not controls:
            return dict(controls={}, only=only)
        previous = previous or {}
        return dict(controls=controls if only else {**previous.get("controls", {}), **controls},
                    only=only or previous.get("only", False))

    async def revise_filter_controls(self, controls: dict[str, FilterWidget], only: bool = False) -> dict:
        """修改当前报表的筛选栏并发布。controls 键为真实参数名。input 为输入框，select 为普通下拉框，searchSelect 在同一个下拉框内搜索候选，hidden 为隐藏。用户要求列出候选时用 select，要求按关键词查找候选时用 searchSelect。默认只改点名字段，only=true 只显示列出的控件。controls={} 且 only=false 恢复自动布局。"""
        if not self.original:
            return {"message": "请在已有报表的修订任务中调整筛选控件。"}
        try:
            return self.reports.publish(
                self.task_id, self.original["dataset"], self.original["blocks"], self.original.get("summary"),
                conversation=self.conversation, labels=self.original.get("columnLabels"),
                datasets=self.original.get("datasets"), date_format=self.original.get("dateFormat", "original"),
                time_range=self.original.get("timeRange", "fixed"), filter_layout=self._filter_layout(controls, only),
                controls_revision=True,
                page=self.original.get("page"),
            )
        except Failure as error:
            if error.code != 400:
                raise
            return {"message": error.message}

    def _revision_blocks(self, incoming, dataset_id, replace):
        base = self.original or {}
        original = [Block.model_validate(item) for item in base.get("blocks", [])]
        removed = set(replace or [])
        if any(index < 1 or index > len(original) for index in removed):
            raise Failure("替换组件的序号须对应基础版本中的组件，从 1 开始")

        def bind(block, default):
            return block if block.datasetId is not None else block.model_copy(update={"datasetId": default})

        base_id = base["dataset"]["datasetId"] if original else dataset_id
        retained = [bind(block, base_id) for i, block in enumerate(original, 1) if i not in removed]
        incoming = [bind(block, dataset_id) for block in incoming]
        additions = [block for block in incoming if block not in retained]
        position = min(removed) - 1 if removed else len(retained)
        return retained[:position] + additions + retained[position:]

    async def publish_html_report(
        self, datasetId: str, blocks: list[Block], summary: str, columnLabels: dict[str, str] | None = None,
        controls: dict[str, FilterWidget] | None = None, only: bool = False,
        replaceBlocks: list[int] | None = None, page: str | None = None,
    ) -> dict:
        """发布图表和数据。page 可编写页面片段，用 section、div、details、summary、h2、h3、p 排版，以 <block ref="1"/> 嵌入最终有序组件。修订默认追加，replaceBlocks 指定被替换的旧序号。只重排页面时传空 blocks 和完整 page。"""
        try:
            parsed = [Block.model_validate(block) for block in blocks]
            if self.original or replaceBlocks:
                parsed = self._revision_blocks(parsed, datasetId, replaceBlocks)
            if not parsed:
                raise Failure("请至少选择一个报表组件")
            if page is None and self.original:
                page = revise_page(self.original.get("page"), len(self.original["blocks"]), len(parsed), replaceBlocks)
                original_ids = report_datasets(self.original)
                if page and any((block.datasetId or datasetId) not in original_ids for block in parsed):
                    page = without_observations(page)
            summary = validate_summary(summary)
        except ValidationError as error:
            fields = "、".join(".".join(map(str, item["loc"])) for item in error.errors()[:3])
            return {"message": f"请按组件结构修正字段 {fields}。每项必须有 kind，且仅使用工具声明的字段。"}
        except Failure as error:
            return {"message": error.message}
        dataset_ids = dict.fromkeys(block.datasetId if block.datasetId is not None else datasetId for block in parsed)
        if any(key not in self.datasets for key in dataset_ids):
            raise Failure("数据集不存在或无权使用", 403)
        preferred = self.original["dataset"]["datasetId"] if self.original else datasetId
        primary_id = preferred if preferred in dataset_ids else next(iter(dataset_ids))
        selected = {key: self.datasets[key] for key in dataset_ids}
        fields = {name: kind for data in selected.values() for name, kind in data["columns"].items()}
        inherited = self.original.get("columnLabels", {}) if self.original else {}
        inherited = {name: label for name, label in inherited.items() if name in fields}
        try:
            visible = set()
            for block in parsed:
                if block.kind == "table":
                    visible.update(block.columns or selected[block.datasetId or datasetId]["columns"])
                else:
                    visible.update(name for name in (block.x, block.y, block.z, block.seriesField, block.noteField) if name)
            supplied = inherited | (columnLabels or {})
            labels = column_labels(fields, supplied)
            required = {name: fields[name] for name in visible if name in fields}
            labels.update(column_labels(required, {k: v for k, v in supplied.items() if k in required}, require_chinese=True))
            primary = selected.pop(primary_id)
            layout = [block.model_dump(exclude_unset=True) for block in parsed]
            for item in layout:
                if item.get("datasetId") == primary_id:
                    item.pop("datasetId")
            return self.reports.publish(
                self.task_id, primary, layout, summary,
                conversation=self.conversation, labels=labels, datasets=selected,
                filter_layout=self._filter_layout(controls, only),
                page=page,
                date_format=(self.original or {}).get("dateFormat", "original"),
                time_range=(self.original or {}).get("timeRange", "fixed")
                if self.original and set(report_datasets(self.original)).issubset(dataset_ids) else "fixed",
            )
        except Failure as error:
            if error.code != 400:
                raise
            return {"message": error.message}

    async def request_clarification(self, question: str) -> dict:
        """统计对象、范围或算法需要用户选择时，立即用具体中文问题追问并等待回答。可一并询问默认范围和可调筛选项。"""
        question = " ".join(question.split())
        if not 1 <= len(question) <= 500 or any(c in "<>" or not c.isprintable() for c in question):
            return {"message": "请用五百字以内的单行纯文本向用户提问"}
        with self.store.db(True) as db:
            task, _ = self.store.guard(db, self.task_id)
            payload = json.loads(task["payload"])
            output = dict(clarification=question)
            if self.conversation is not None:
                checkpoint = conversation_checkpoint(self.conversation, question)
                payload["agentState"] = checkpoint
                output.update(
                    sessionId=checkpoint["session_id"], assistantMessage=assistant_message(checkpoint, "clarification")
                )
            db.exec_driver_sql(
                "UPDATE tasks SET clarification=NULL,payload=%s WHERE id=%s", (dumps(payload), self.task_id)
            )
            self.store.event(db, self.task_id, "waiting_input", "waiting_input", **output)
        return {"status": "waiting_input"}

    async def run(self):
        task, policy = self.guard()
        if not policy.model_data_allowed:
            raise Failure("尚未授权向模型发送业务结构和必要预览", 403)
        payload = json.loads(task["payload"])
        base_conversation = AgentState(session_id=self.task_id)
        if task["kind"] == "revision":
            report = self.store.report(payload["reportId"], task["owner"], policy)
            if report["version"] != payload["baseVersion"]:
                raise Failure("报表版本已变化", 409)
            self.original = json.loads(report["definition"])
            if "agentState" not in payload:
                base_conversation = restore_conversation(self.store, report, task["owner"], policy)
            self.datasets.update(report_datasets(self.original))
            self.store.progress(self.task_id, "reuse")
        answers = payload.get("answers", [])
        if "agentState" in payload:
            self.conversation = AgentState.model_validate(payload["agentState"])
            instruction = answers[-1]
            context = {"answer": instruction}
            user_turns = [(len(answers), instruction)]
        else:
            self.conversation = base_conversation
            instruction = payload["instruction"]
            context = {"instruction": instruction, "answers": answers}
            user_turns = enumerate([instruction, *answers])
        model = self.model
        if model is None:
            model = create_model(self)
        else:
            model.runtime = self
        agent = build_agent(
            self.settings,
            model,
            [
                self.wrap(fn)
                for fn in (
                    self.discover_metadata,
                    self.publish_query_report,
                    self.trial_report_script,
                    self.publish_html_report,
                    self.revise_filter_controls,
                    self.request_clarification,
                )
            ],
            state=self.conversation.model_copy(deep=True),
        )
        self.conversation.context.extend(conversation_user(self.task_id, text, index) for index, text in user_turns)
        if self.original:
            # Only the model's transient request needs the source for revising an existing query.
            original = self.store.dataset_scripts(self.original["dataset"], load=True)
            context["baseReport"] = dict(
                blocks=self.original["blocks"],
                page=self.original.get("page"),
                summary=validate_summary(self.original.get("summary"), truncate=True),
                columnLabels=self.original.get("columnLabels", {}),
                filterLayout=self.original.get("filterLayout", {"controls": {}, "only": False}),
                dataset={k: v for k, v in original.items() if k != "rows"},
                preview=self.original["dataset"]["rows"][:5],
                datasets={
                    key: {**{k: v for k, v in self.store.dataset_scripts(data, load=True).items() if k != "rows"},
                          "preview": data["rows"][:5]}
                    for key, data in self.original.get("datasets", {}).items()
                },
            )
        turn = UserMsg(name="user", content=dumps(context))
        try:
            while True:
                if await self._run_report_turn(agent, turn):
                    return
                self.store.progress(self.task_id, "action_required")
                self.tool_needs_correction = True
                turn = UserMsg(name="user", content=(
                    "宿主提示：刚才的回复已结束，报表尚未发布，也没有提交追问。请继续使用可用工具。"
                    "能按现有口径制作时调用发布工具；缺少业务口径时用 request_clarification 向用户提出具体问题。"
                ))
        finally:
            if self.model is None:
                await model.client.close()

    async def _run_report_turn(self, agent, turn):
        next_check = 0
        stopped = False
        async with aclosing(agent.reply_stream(turn)) as stream:
            async for event in stream:
                tool_result = isinstance(event, ToolResultTextDeltaEvent)
                if stopped:
                    if tool_result:
                        continue
                    return True
                # A token delta should not trigger synchronous database and policy reads.
                if not tool_result and time.monotonic() < next_check:
                    continue
                next_check = time.monotonic() + 1
                with self.store.db() as db:
                    status = db.exec_driver_sql("SELECT status FROM tasks WHERE id=%s", (self.task_id,)).scalar_one()
                if status in {"completed", "waiting_input", "failed", "cancelled"}:
                    stopped = True
                    if tool_result:
                        continue
                    return True
                self.guard()
        with self.store.db() as db:
            status = db.exec_driver_sql("SELECT status FROM tasks WHERE id=%s", (self.task_id,)).scalar_one()
        return status != "running"
