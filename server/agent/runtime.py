import asyncio
import functools
import json
import re
import time
import traceback
from contextlib import aclosing
from datetime import datetime
from typing import Annotated, Literal

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ModelConfig, ReActConfig
from agentscope.event import ToolResultTextDeltaEvent
from agentscope.message import UserMsg
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool, Toolkit
from pydantic import Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from ..config import QUERY_CONCURRENCY, ROOT, Failure
from ..contracts import Block, ReportFilter, Strict, TimeRange
from ..diagnostics import logger, operation
from ..query.policy import MYSQL_ANALYTIC_FUNCTIONS, QueryDefinitionError
from ..query.service import QueryService
from ..reports.refresh import (
    query_filters,
    refresh_options,
    refresh_parameters,
    report_datasets,
    validate_choice_columns,
)
from ..reports.scripts import sample_trials, script_definition
from ..reports.service import column_labels, refresh_summary, validate_blocks, validate_summary
from ..reports.sql import execute_sql
from ..tasks.store import dumps, query_activity, uid, work_activity
from .display_explorer import explore_display
from .model import create_model
from .planner import plan_approach, plan_report, set_task_state
from .schema_explorer import explore
from .session import assistant_message, conversation_checkpoint, conversation_user, restore_conversation

FilterWidget = Literal["input", "select", "searchSelect", "hidden"]
TimePreset = Literal["yesterday", "last3Days", "last7Days", "lastWeek", "thisMonth", "lastMonth", "lastQuarter"]
BlockNumber = Annotated[int, Field(ge=1)]


class Probe(Strict):
    purpose: str = ""
    sql: str


class BatchProbe(Probe):
    baseDatasetId: str | None = None
    resultUse: Literal["report", "diagnostic"] = "report"
    filters: dict[str, ReportFilter | Literal["current"]] | None = None
    trials: list[dict] | None = None
    timeBounds: list[str] | None = None
    timeRange: TimeRange | None = None
    filterSources: dict[str, str] | None = None


class ValidationProbe(Probe):
    filters: dict[str, ReportFilter | Literal["current"]] = Field(default_factory=dict)
    trials: list[dict] = Field(default_factory=list)
    timeBounds: list[str] | None = None
    timeRange: TimeRange | None = None


class ValidationFinding(Strict):
    datasetId: str
    rationale: str = Field(min_length=1, max_length=800)


class ReviewIssue(Strict):
    severity: Literal["high", "medium", "low"]
    message: str = Field(min_length=1)
    block: int | None = Field(default=None, ge=1)
    target: Literal["query", "presentation"] = "presentation"
    datasetId: str | None = None


class PresentationReview(Strict):
    approved: bool
    rationale: str = Field(min_length=1)
    issues: list[ReviewIssue] = Field(default_factory=list)
    correctedSummary: str | None = None
    blockUpdates: dict[BlockNumber, Block | None] = Field(default_factory=dict)
    addedBlocks: list[Block] = Field(default_factory=list)
    correctedColumnLabels: dict[str, str] | None = None


CHILD_LIMITS = {
    "default": {"model": 3, "tool": 6},
    "plan": {"model": 5, "tool": 8},
}

PLAN_TITLES = {
    "direct_query": "准备并验证报表数据",
    "display_exploration": "探索多维展示方案",
    "filter_validation": "验证筛选条件",
    "review": "审阅最终展示",
    "publish": "保存报表版本",
}
PLAN_DETAILS = {
    "direct_query": "主 Agent 将准备所需数据并核对查询结果。",
    "display_exploration": "展示探索 Agent 将验证互补维度和组件选择。",
    "filter_validation": "筛选验证 Agent 将检查筛选条件和结果结构。",
    "review": "最终审阅 Agent 将核对字段绑定、可读性和用户要求。",
    "publish": "主 Agent 将保存通过检查的结构化报表版本。",
}
AGENT_NAMES = {
    "parent": "主报表 Agent",
    "planner": "报表规划 Agent",
    "schema": "选表 Agent",
    "display": "展示探索 Agent",
    "validation": "筛选验证 Agent",
    "review": "最终展示审阅 Agent",
}


def skill_context():
    return (ROOT / "skills/database-report/SKILL.md").read_text(encoding="utf-8")


class PreserveConversation(MiddlewareBase):
    async def on_compress_context(self, agent, input_kwargs, next_handler):
        # Follow-up requests can refer to the exact wording of an earlier message.
        return None


def build_agent(settings, model, tools, *, state=None):
    middlewares = []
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
            trigger_ratio=0.7,
            reserve_ratio=0.15,
            compression_fallback_to_truncation=False,
            compression_prompt=(
                "生成简短交接摘要以继续本次报表任务。保留用户要求、筛选口径、已确认的时间范围和待办。"
                "对成功查询仅记录实际 datasetId、需要展示的字段和已核实的关键数值；脚本已保存，无需重抄代码或工具轨迹。"
                "保留最近失败的 SQL、实际参数、具体错误、预期与实际字段差异和未解决的审阅问题，"
                "以及候选方案中仍需修正的组件序号与 datasetId，不要把错误缩写成执行失败。"
                "直接使用中文，每项只写一次。当前时间为 {current_time}。"
            ),
            summary_schema={
                "type": "object",
                "properties": {"handoff": {"type": "string"}},
                "required": ["handoff"],
                "additionalProperties": False,
            },
            summary_template="<system-info>{handoff}</system-info>",
        ),
        model_config=ModelConfig(max_retries=0),
        injection_config=InjectionConfig(timezone=settings.time_zone.key),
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
        self.exploration_goal = ""
        self.display_reason = ""
        self.display_attempted = False
        self.display_plan = None
        self.display_child_running = False
        self.display_fallback_active = False
        self.probes = {}
        self.failed_activities = {}
        self.tool_needs_correction = False
        self.query_retry_ready = False
        self.tool_corrections = {}
        self.child_tool_failures = {}
        self.tool_usage = 0
        self.model_usage = 0
        self.original = None
        self.conversation = None
        self.authorized_tables = None
        self.metadata_result = None
        self.metadata_lock = asyncio.Lock()
        self.query_slots = asyncio.Semaphore(QUERY_CONCURRENCY)
        self.agent_activities = {}
        self.active_tool_activities = {}
        self.plan_activities = {}
        self.pending_report = None
        self.review_cache = None

    def guard(self):
        with self.store.db() as db:
            return self.store.guard(db, self.task_id)

    def start_activity(self, kind, title, *, parent=None, detail=None, **public):
        item = work_activity(
            kind,
            title,
            parent,
            status="running",
            detail=detail,
            startedAt=time.time(),
            **public,
        )
        self.store.activities(self.task_id, item)
        return item

    def finish_activity(self, item, status="succeeded", detail=None):
        finished = item | {"status": status, "finishedAt": time.time()}
        if detail:
            finished["detail"] = detail
        self.store.activities(self.task_id, finished)
        return finished

    def start_agent(self, agent, *, key=None, parent=None, detail=None):
        item = self.start_activity(
            "agent",
            AGENT_NAMES[agent],
            parent=parent,
            detail=detail,
            agent=agent,
        )
        self.agent_activities[key or agent] = item
        return item

    def finish_agent(self, agent, status="succeeded", detail=None, *, key=None):
        item = self.agent_activities.pop(key or agent, None)
        if item is not None:
            self.finish_activity(item, status, detail)

    def sync_plan_activities(self):
        if self.conversation is None:
            return
        statuses = {"pending": "queued", "in_progress": "running", "completed": "succeeded"}
        for task in self.conversation.tasks_context.tasks:
            capability = task.metadata.get("capability", "direct_query")
            item = work_activity(
                "plan",
                PLAN_TITLES.get(capability, "执行报表计划"),
                activity_id=f"plan-{task.id}",
                status=statuses.get(task.state, "queued"),
                detail=PLAN_DETAILS.get(capability, "按已确认的计划继续处理报表。"),
                capability=capability,
                agent=task.owner or "parent",
            )
            if previous := self.plan_activities.get(task.id):
                if previous["status"] == item["status"]:
                    continue
                if item["status"] == "running":
                    item["startedAt"] = time.time()
                elif item["status"] in {"succeeded", "failed", "cancelled"}:
                    item["startedAt"] = previous.get("startedAt", time.time())
                    item["finishedAt"] = time.time()
            self.plan_activities[task.id] = item
            self.store.activities(self.task_id, item)

    def model_metrics(self, **metrics):
        if self.store is None or not hasattr(self.store, "model_metrics"):
            return
        try:
            self.store.model_metrics(self.task_id, metrics)
        except Failure:
            pass

    def model_progress(self, phase="model", budget_scope="parent"):
        if budget_scope == "parent":
            self.store.progress(self.task_id, phase)

    def consume(self, kind, budget_scope="parent"):
        with self.store.db() as db:
            task, _ = self.store.guard(db, self.task_id)
            budget_usage = json.loads(task["budget_usage"] or "{}")
            patch = {}
            if "parent" not in budget_usage:
                parent = {name: budget_usage.pop(name, 0) for name in ("model", "tool")}
                budget_usage["parent"] = parent
                patch["parent"] = parent
            children = budget_usage.setdefault("children", {})
            account = budget_usage["parent"] if budget_scope == "parent" else children.setdefault(budget_scope, {})
            number = account.get(kind, 0) + 1
            scope = budget_scope.split("-", 1)[0]
            if budget_scope == "parent" or scope in {"display", "review"}:
                limit = self.settings.model_calls if kind == "model" else self.settings.tool_calls
                if scope in {"display", "review"} and kind == "model":
                    limit += 1  # AgentScope 可能需要最后一次调用生成结构化结果。
            else:
                limit = CHILD_LIMITS.get(scope, CHILD_LIMITS["default"])[kind]
            if number > limit:
                logger.warning(
                    "taskId=%s 调用次数已达上限 scope=%s kind=%s limit=%s",
                    self.task_id,
                    budget_scope,
                    kind,
                    limit,
                )
                phase = "model_limit" if kind == "model" else "tool_limit"
                details = {"budgetScope": budget_scope, "modelCallLimit": limit} if kind == "model" else None
                raise Failure("已达到当前 Agent 调用次数上限", 409, phase=phase, details=details)
            if budget_scope == "parent":
                patch.setdefault("parent", {})[kind] = number
            else:
                patch["children"] = {budget_scope: {kind: number}}
            db.exec_driver_sql(
                "UPDATE tasks SET budget_usage=JSON_MERGE_PATCH(COALESCE(budget_usage,JSON_OBJECT()),%s) "
                "WHERE id=%s AND status='running'",
                (dumps(patch), self.task_id),
            )
        if budget_scope == "parent":
            if kind == "tool":
                self.tool_usage = number
            else:
                self.model_usage = number
        return number

    def create_child_model(self, budget_scope):
        return create_model(self, budget_scope)

    @property
    def allowed_functions(self):
        return (self.metadata_result or {}).get("allowedFunctions", sorted(MYSQL_ANALYTIC_FUNCTIONS))

    async def blocking(self, fn, *args):
        pending = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # Batch cleanup can cancel a child; only the task owner cancels the whole report.
            try:
                await pending
            except Exception:
                pass
            raise

    def wrap(self, fn, *, budget_scope="parent", finish_task=True):
        @functools.wraps(fn)
        async def controlled(*args, **kwargs):
            parent = self.agent_activities.get(budget_scope) or self.agent_activities.get(budget_scope.split("-", 1)[0])
            activity = self.start_activity(
                "tool",
                f"调用工具：{fn.__name__}",
                parent=parent["activityId"] if parent else None,
                detail="工具正在处理当前步骤。",
                tool=fn.__name__,
            )
            self.active_tool_activities[budget_scope] = activity
            try:
                number = self.consume("tool", budget_scope)
                with operation("工具调用", tool=fn.__name__, call=number, budgetScope=budget_scope) as info:
                    try:
                        result = await fn(*args, **kwargs)
                    except Failure as error:
                        if error.code != 400 and not isinstance(error, QueryDefinitionError):
                            raise
                        result = {"message": error.message, **error.details}
                    needs_correction = (
                        "message" in result
                        and "reportId" not in result
                        or any("message" in item for item in result.get("results", []))
                    )
                    self.tool_corrections[budget_scope] = needs_correction
                    if needs_correction and budget_scope in self.child_tool_failures:
                        self.child_tool_failures[budget_scope].append(result)
                    if budget_scope == "parent":
                        self.tool_needs_correction = needs_correction
                        self.query_retry_ready = needs_correction and bool(result.get("retry"))
                    if needs_correction:
                        info["outcome"] = "需调整"
                        if "message" in result and fn.__name__ in {
                            "trial_report_sql",
                            "publish_report",
                            "publish_query_report",
                        }:
                            info["reason"] = result["message"][:300]
                    self.finish_activity(
                        activity,
                        "failed" if needs_correction else "succeeded",
                        "工具返回的结果需要调整。" if needs_correction else "工具调用已完成。",
                    )
                    return result
            except Failure as error:
                self.finish_activity(activity, "failed", "工具调用未完成。")
                if finish_task:
                    self.cancelled.set()
                    self.store.finish(self.task_id, error.phase, failure_details=error.details, failedTool=fn.__name__)
                raise
            except Exception as error:
                self.finish_activity(activity, "failed", "工具调用发生异常。")
                frame = traceback.extract_tb(error.__traceback__)[-1]
                logger.error(
                    "taskId=%s 工具异常 tool=%s error=%s location=%s:%s",
                    self.task_id,
                    fn.__name__,
                    type(error).__name__,
                    frame.name,
                    frame.lineno,
                )
                if finish_task:
                    self.cancelled.set()
                    self.store.finish(
                        self.task_id, "tool_error", failedTool=fn.__name__, exceptionType=type(error).__name__
                    )
                raise Failure("报表工具执行异常", 500, phase="tool_error") from None
            finally:
                if self.active_tool_activities.get(budget_scope) is activity:
                    self.active_tool_activities.pop(budget_scope, None)

        tool = FunctionTool(
            controlled,
            is_concurrency_safe=False,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="宿主批准的受控工具"),
        )
        # These bound methods accept named parameters only. Let the SDK return unknown names to the model for correction.
        tool.input_schema["additionalProperties"] = False
        hidden = [
            name for name in tool.input_schema.get("properties", {}) if name.startswith("_") or name == "skipReview"
        ]
        for name in hidden:
            tool.input_schema["properties"].pop(name)
        tool.input_schema["required"] = [name for name in tool.input_schema.get("required", []) if name not in hidden]
        return tool

    def report_tools(self, tools):
        remaining_tools = self.settings.tool_calls - self.tool_usage
        # 首次发布提前到预算末段，为候选查询、重新绑定和再次发布留出调用。
        publication_due = (
            self.datasets
            and self.pending_report is None
            and (self.model_usage >= max(2, self.settings.model_calls - 3) or remaining_tools <= 4)
        )
        display_task_active = (
            self.conversation is not None and plan_approach(self.conversation) == "display_exploration"
        )
        allowed = None
        if publication_due or remaining_tools <= 1 or self.model_usage >= self.settings.model_calls:
            allowed = {"request_clarification", "publish_query_report", "publish_report"}
            if self.original:
                allowed.add("revise_filter_controls")
        elif self.pending_report is not None:
            allowed = None
        elif display_task_active and not self.original and not self.display_attempted and not self.datasets:
            allowed = {"explore_display", "request_clarification"}
        elif self.display_fallback_active:
            allowed = {"explore_sql_batch", "request_clarification"}
            if self.datasets:
                allowed.add("publish_report")
        offered = []
        for tool in tools:
            fn = tool["function"]
            if allowed is not None and fn["name"] not in allowed:
                continue
            if fn["name"] == "explore_display" and (self.original or not display_task_active or self.display_attempted):
                continue
            if fn["name"] in {"explore_schema", "explore_display", "validate_with_subagents"} and (
                self.settings.model_calls - self.model_usage < 2 or self.settings.tool_calls - self.tool_usage < 1
            ):
                continue
            if fn["name"] == "inspect_dataset" and not self.datasets:
                continue
            if fn["name"] == "revise_filter_controls" and not self.original:
                continue
            if fn["name"] in {"choose_visuals", "publish_report"} and not self.datasets:
                continue
            offered.append(tool)
        return offered

    async def load_authorized_metadata(self):
        _, policy = self.guard()
        async with self.metadata_lock:
            if self.metadata_result is None:
                self.metadata_result = await self.blocking(self.query.metadata, policy, self.cancelled)
                self.authorized_tables = self.metadata_result["tables"]
        self.discovered = True
        return self.metadata_result

    async def discover_metadata(
        self,
        multipleDatasets: bool = False,
        reasoningEffort: Literal["none", "low", "medium", "high"] | None = None,
        explorationGoal: str = "",
        tables: list[str] | None = None,
    ) -> dict:
        """省略 tables 查看授权表目录；传完整库表名列表展开字段、业务说明和关联，可继续补选。探索分析可提供 explorationGoal。"""
        _, policy = self.guard()
        self.store.progress(self.task_id, "metadata")
        self.discovered = True
        self.multiple_datasets = multipleDatasets
        self.exploration_goal = explorationGoal.strip()[:240] or self.exploration_goal
        self.query_effort = "high" if self.exploration_goal else reasoningEffort
        if self.exploration_goal:
            self.store.progress(self.task_id, "scope_analysis", detail=self.exploration_goal)
        if not tables:
            return {
                "catalog": policy.catalog(),
                "context": policy.context,
                "allowedFunctions": self.allowed_functions,
                "nextStep": "按业务含义选表，传 tables 展开所需表或月表族的字段。",
            }
        result = await self.load_authorized_metadata()
        view = QueryService.describe_tables(result, policy, tables)
        if "message" in view:
            return view
        if self.exploration_goal:
            return dict(view, nextStep="围绕用户要求验证问题，所需数据齐备即可发布。用户委托自由探索时可再选择维度。")
        next_step = (
            "查询和组件已明确时可用 publish_query_report 一次验证并发布，query 支持独立查询列表。"
            "需要先检查数据形态时用 explore_sql_batch，再复用 datasetId 发布。"
        )
        return dict(view, nextStep=next_step)

    async def explore_schema(self, question: str) -> dict:
        """复杂跨表、同名字段或多业务口径时，委派独立子 Agent 核实表与关键字段。传入业务问题和已确定口径。"""
        parent = self.active_tool_activities.get("parent")
        self.start_agent(
            "schema",
            parent=parent["activityId"] if parent else None,
            detail="正在核实候选表和所需字段。",
        )
        try:
            result = await explore(self, question)
        except Exception:
            self.finish_agent("schema", "failed", "选表 Agent执行未完成。")
            raise
        self.finish_agent(
            "schema",
            "failed" if "message" in result else "succeeded",
            "选表 Agent已返回核实结果。",
        )
        return result

    async def explore_display(self, question: str) -> dict:
        """仅在用户委托开放式多维设计时，派发展示探索子 Agent。已有报表的删除、布局和明确修改直接复用现有数据。"""
        await set_task_state(self.conversation, "display_exploration", "in_progress")
        self.sync_plan_activities()
        self.display_attempted = True
        self.display_child_running = True
        parent = self.active_tool_activities.get("parent")
        self.start_agent(
            "display",
            parent=parent["activityId"] if parent else None,
            detail="正在验证互补维度、图表选择和页面布局。",
        )
        try:
            result = await explore_display(self, question)
        except Exception:
            self.finish_agent("display", "failed", "展示探索 Agent执行未完成。")
            raise
        finally:
            self.display_child_running = False
        self.finish_agent(
            "display",
            "failed" if "message" in result else "succeeded",
            "展示探索 Agent已返回候选方案。",
        )
        if "datasets" in result and "blocks" in result:
            self.display_plan = result
            self.display_reason = result.get("layoutRationale", "")
            plan = result
        elif fallback := self._fallback_display_plan():
            logger.warning(
                "taskId=%s 展示探索未返回完整方案，改用已验证数据生成降级布局 message=%s",
                self.task_id,
                result.get("message", "未知错误"),
            )
            self.display_plan = fallback
            self.display_reason = fallback["layoutRationale"]
            plan = fallback
        else:
            self.display_fallback_active = True
            result["nextStep"] = (
                "展示探索未形成完整方案。可根据失败信息继续补查必要维度；已有正式数据集时也可直接发布。"
            )
            return result
        await set_task_state(self.conversation, "display_exploration", "completed")
        self.sync_plan_activities()
        published = await self.publish_report(
            plan["datasets"][0]["datasetId"],
            plan["blocks"],
            plan.get("summary"),
            plan.get("columnLabels"),
            displayReason=plan.get("layoutRationale", ""),
        )
        if "reportId" in published:
            return published
        self.tool_needs_correction = True
        return (
            plan
            | published
            | {"nextStep": "保留已验证的数据和候选组件，按具体问题修正 SQL 或用 repairBlocks 局部修正展示。"}
        )

    def _fallback_display_plan(self):
        candidates = [(key, self.datasets[key], probe) for key, probe in self.probes.items() if key in self.datasets]
        nonempty = [item for item in candidates if item[1].get("returnedRows")]
        candidates = nonempty or candidates
        metric_blocks, visual_blocks, detail_blocks = [], [], []
        purposes = {}
        numeric_types = {"integer", "number", "float", "decimal"}
        for key, data, probe in candidates:
            columns = data.get("columns", {})
            if not columns:
                continue
            purpose = probe.get("question") or "数据明细"
            purposes[key] = purpose
            numeric = [name for name, kind in columns.items() if kind in numeric_types]
            dimensions = [name for name in columns if name not in numeric]
            detail = len(columns) >= 6 or any(word in purpose for word in ("明细", "列表", "清单"))
            if data.get("returnedRows") == 1:
                if len(columns) == 1 and numeric:
                    metric_blocks.append(
                        dict(
                            kind="metric",
                            datasetId=key,
                            title=purpose,
                            y=numeric[0],
                            width="quarter",
                        )
                    )
                else:
                    detail_blocks.append(
                        dict(kind="table", datasetId=key, title=purpose, columns=list(columns)[:10], width="full")
                    )
            elif detail:
                detail_blocks.append(
                    dict(kind="table", datasetId=key, title=purpose, columns=list(columns)[:10], width="full")
                )
            elif numeric and dimensions:
                temporal = next((name for name in dimensions if columns[name] in {"date", "datetime"}), None)
                if len(numeric) >= 2 and any(word in purpose for word in ("散点", "关系", "相关")):
                    visual_blocks.append(
                        dict(
                            kind="scatter",
                            datasetId=key,
                            title=purpose,
                            x=numeric[0],
                            y=numeric[1],
                            width="half",
                        )
                    )
                else:
                    x = temporal or dimensions[0]
                    kind = (
                        "line"
                        if temporal or "趋势" in purpose
                        else "horizontalBar"
                        if data.get("returnedRows", 0) > 12
                        else "bar"
                    )
                    visual_blocks.append(dict(kind=kind, datasetId=key, title=purpose, x=x, y=numeric[0], width="half"))
            else:
                detail_blocks.append(
                    dict(kind="table", datasetId=key, title=purpose, columns=list(columns)[:8], width="full")
                )
        blocks = metric_blocks + visual_blocks + detail_blocks
        if not blocks:
            return None
        selected = list(dict.fromkeys(block["datasetId"] for block in blocks))
        datasets = [{"datasetId": key, "purpose": purposes[key]} for key in selected]
        subjects = list(dict.fromkeys(purposes[key] for key in selected))
        summary = "本报表展示" + "、".join(subjects[:5])
        if len(subjects) > 5:
            summary += "等内容"
        return {
            "datasets": datasets,
            "blocks": blocks,
            "summary": summary + "。",
            "columnLabels": {},
            "layoutRationale": "使用展示探索中已经验证成功的数据，先展示核心指标和趋势，再展示分类与明细。",
            "omittedDimensions": [],
        }

    def dataset_id(self, value):
        return {f"Q{i}": key for i, key in enumerate(self.probes, 1)}.get(value, value)

    async def inspect_dataset(
        self, datasetId: str, offset: int = 0, limit: int = 50, includeDefinition: bool = False
    ) -> dict:
        """分页读取已验证的数据集。修改查询时传 includeDefinition=true，获取完整查询和筛选定义。"""
        if offset < 0 or not 1 <= limit <= 50:
            return {"message": "offset 必须大于等于0，limit 必须在1至50之间。"}
        datasetId = self.dataset_id(datasetId)
        data = self.datasets.get(datasetId)
        if data is None:
            return {"message": "只能读取当前任务已经验证的数据集。"}
        rows = data.get("rows", [])
        page = rows[offset : offset + limit]
        result = {
            "datasetId": datasetId,
            "columns": data["columns"],
            "offset": offset,
            "returned": len(page),
            "totalRows": len(rows),
            "truncated": data.get("truncated", False),
            "rows": page,
        }
        if includeDefinition:
            source = self.store.dataset_scripts(data, load=True) if data.get("scriptPath") else data
            result["definition"] = {
                key: value for key, value in source.items() if key not in {"rows", "queryRef", "generatedAt"}
            }
        return result

    async def validate_with_subagents(self, validations: list[ValidationProbe]) -> dict:
        """最多派发两个独立子 Agent，并行验证各自的 SQL、筛选定义和代表性样例。"""
        if not 1 <= len(validations) <= 2:
            return {"message": "每次请提交一到两项独立验证。"}
        try:
            validations = TypeAdapter(list[ValidationProbe]).validate_python(validations)
        except ValidationError as error:
            return {
                "message": "每项验证需要 purpose、sql，可附 filters、trials 和时间范围。",
                "validationErrors": json.loads(error.json(include_url=False, include_context=False)),
            }
        if len({item.sql for item in validations}) != len(validations):
            return {"message": "并行子 Agent须验证不同 SQL；同一 SQL 的筛选样例由一次验证自动抽样。"}
        if self.authorized_tables is None:
            await self.load_authorized_metadata()
        _, policy = self.guard()

        async def validate(index, item):
            scope = f"validation-{uid()}"
            failed_attempts = self.child_tool_failures[scope] = []

            def failed(message, **details):
                return {
                    "status": "failed",
                    "purpose": item.purpose,
                    "message": message,
                    "validation": item.model_dump(mode="json", exclude_none=True),
                    "failedAttempts": failed_attempts,
                    **details,
                }

            parent = self.active_tool_activities.get("parent")
            self.start_agent(
                "validation",
                key=scope,
                parent=parent["activityId"] if parent else None,
                detail=f"正在验证筛选方案 {index + 1}。",
            )
            agent_status = "failed"

            async def read_table_details(tables: list[str]) -> dict:
                """读取本项验证需要的授权表字段、业务说明和关系。"""
                return QueryService.describe_tables(await self.load_authorized_metadata(), policy, tables)

            async def validate_sql(
                sql: str,
                filters: dict[str, ReportFilter | Literal["current"]],
                trials: list[dict] | None = None,
                timeBounds: list[str] | None = None,
                timeRange: TimeRange | None = None,
            ) -> dict:
                """试跑并保存本项只读 SQL，校验默认条件及代表性筛选样例。"""
                return await self.trial_report_sql(sql, filters, trials, timeBounds, timeRange, purpose=item.purpose)

            model = None
            runtime = self

            class CheckedFinding(ValidationFinding):
                @model_validator(mode="after")
                def check_dataset(self):
                    if self.datasetId not in runtime.datasets:
                        raise ValueError(
                            dumps(
                                {
                                    "message": "验证结果引用了不存在的数据集，请使用 validate_sql 成功返回的 datasetId。",
                                    "invalidDatasetId": self.datasetId,
                                    "availableDatasetIds": list(runtime.datasets),
                                    "failedAttempts": failed_attempts,
                                }
                            )
                        )
                    return self

            try:
                model = self.create_child_model(scope)
                child = Agent(
                    name=f"FilterValidator{index + 1}",
                    system_prompt=(
                        "你是报表筛选验证子助手。只处理收到的一项独立查询。先用 validate_sql 验证候选 SQL、"
                        "默认条件和代表性 trials；失败时依据完整错误和实际参数修正，必要时用 read_table_details 核对字段。"
                        "成功后返回实际 datasetId 和简短核实依据。不要发布报表、追加分析维度或询问用户。"
                    ),
                    model=model,
                    toolkit=Toolkit(
                        tools=[
                            self.wrap(read_table_details, budget_scope=scope, finish_task=False),
                            self.wrap(validate_sql, budget_scope=scope, finish_task=False),
                        ]
                    ),
                    model_config=ModelConfig(max_retries=0),
                    injection_config=InjectionConfig(timezone=self.settings.time_zone.key),
                    react_config=ReActConfig(max_iters=3, structured_output_grace_iters=1),
                )
                reply = await child.reply(
                    UserMsg(
                        name="ReportAgent",
                        content=dumps(
                            {
                                "validation": item.model_dump(exclude_none=True),
                                "catalog": policy.catalog(),
                                "context": policy.context,
                                "allowedFunctions": self.allowed_functions,
                                "currentFilters": dict.fromkeys(self._current_filters(), "current"),
                            }
                        ),
                    ),
                    structured_schema=CheckedFinding,
                )
                self.guard()
                if not reply.structured_output:
                    return failed("验证子 Agent未返回结果。")
                finding = ValidationFinding.model_validate(reply.structured_output)
                dataset = self.datasets.get(finding.datasetId)
                if dataset is None:
                    return failed("验证结果引用了不存在的数据集。", invalidDatasetId=finding.datasetId)
                agent_status = "succeeded"
                return {
                    "status": "succeeded",
                    "purpose": item.purpose,
                    "datasetId": finding.datasetId,
                    "columns": list(dataset["columns"]),
                    "returnedRows": dataset["returnedRows"],
                    "truncated": dataset["truncated"],
                    "rationale": finding.rationale,
                }
            except Failure as error:
                self.guard()
                return failed(error.message, **error.details)
            except Exception as error:
                self.guard()
                logger.warning(
                    "taskId=%s 子 Agent验证失败 index=%s error=%s", self.task_id, index + 1, type(error).__name__
                )
                return failed("验证子 Agent执行失败。", exceptionType=type(error).__name__)
            finally:
                self.child_tool_failures.pop(scope, None)
                self.finish_agent(
                    "validation",
                    agent_status,
                    f"筛选方案 {index + 1} 验证完成。"
                    if agent_status == "succeeded"
                    else f"筛选方案 {index + 1} 验证未完成。",
                    key=scope,
                )
                if model is not None:
                    await model.client.close()

        results = await asyncio.gather(*(validate(index, item) for index, item in enumerate(validations)))
        self.guard()
        result_ids = [result["datasetId"] for result in results if "datasetId" in result]
        ordered = {key: value for key, value in self.probes.items() if key not in result_ids}
        ordered.update((key, self.probes[key]) for key in result_ids if key in self.probes)
        self.probes = ordered
        aliases = {key: f"Q{i}" for i, key in enumerate(self.probes, 1)}
        for result in results:
            if result.get("datasetId") in aliases:
                result["publishAs"] = aliases[result["datasetId"]]
        return {
            "results": results,
            "nextStep": "使用成功项的 datasetId 或 publishAs 发布；失败项只在影响用户要求时修正。",
        }

    async def explore_sql_batch(
        self,
        probes: list[BatchProbe],
        filters: dict[str, ReportFilter | Literal["current"]] | None = None,
        trials: list[dict] | None = None,
        timeBounds: list[str] | None = None,
        timeRange: TimeRange | None = None,
    ) -> dict:
        """一次并行试跑多条独立 SQL。顶层参数是共享默认值；每项可用 filters、trials、timeBounds、timeRange 覆盖，空字典或空数组明确清空。候选查询可用 filters={}、trials=[]、timeBounds=[]、timeRange="fixed"。filterSources 只能引用此前成功的数据集。有依赖的查询分批提交。续改可传 baseDatasetId，返回 replaceDatasets。"""
        if not probes:
            return {"message": "请提交至少一条查询。"}
        try:
            probes = TypeAdapter(list[BatchProbe]).validate_python(probes)
        except ValidationError as error:
            return {
                "message": "每个探查项需要 sql 文本，可附 purpose。",
                "validationErrors": json.loads(error.json(include_url=False, include_context=False)),
            }
        replacements = [probe.baseDatasetId for probe in probes if probe.baseDatasetId]
        if replacements and (
            not self.original
            or len(replacements) != len(set(replacements))
            or set(replacements) - report_datasets(self.original).keys()
        ):
            return {"message": "baseDatasetId 须引用基础版本中互不重复的数据集。"}

        def probe_key(probe):
            return json.dumps(probe.model_dump(exclude={"purpose", "baseDatasetId"}), sort_keys=True)

        unique = {probe_key(probe): probe for probe in probes}
        if self.authorized_tables is None:
            await self.load_authorized_metadata()

        batch_id = uid()
        activities = {key: query_activity(item.purpose, parent=batch_id) for key, item in unique.items()}
        self.store.progress(self.task_id, "explore", detail=f"本批共 {len(unique)} 项查询，各项结果将分别更新。")
        self.store.activities(self.task_id, *activities.values())
        pending = iter(unique.items())
        by_sql = {}

        async def run_queries():
            for key, item in pending:
                options = {"purpose": item.purpose}
                for name, default in (("trials", trials), ("timeBounds", timeBounds), ("timeRange", timeRange)):
                    value = getattr(item, name)
                    value = default if value is None else value
                    if value is not None:
                        options[name] = value
                if item.filterSources is not None:
                    options["filterSources"] = item.filterSources
                if item.resultUse == "diagnostic":
                    options["resultUse"] = "diagnostic"
                specs = (
                    filters or {}
                    if item.filters is None
                    else {name: spec if spec == "current" else spec.model_dump() for name, spec in item.filters.items()}
                )
                result = await self._run_trial(activities[key], item.sql, specs, **options)
                compact = {k: v for k, v in result.items() if k != "nextStep"}
                if item.baseDatasetId:
                    compact.pop("preview", None)
                    compact.pop("previewComplete", None)
                by_sql[key] = compact

        tasks = [asyncio.create_task(run_queries()) for _ in range(min(QUERY_CONCURRENCY, len(unique)))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        aliases = {key: f"Q{i}" for i, key in enumerate(self.probes, 1)}
        for result in by_sql.values():
            if result.get("datasetId") in aliases:
                result["publishAs"] = aliases[result["datasetId"]]
        replacement_map = {
            probe.baseDatasetId: by_sql[probe_key(probe)]["datasetId"]
            for probe in probes
            if probe.baseDatasetId and "datasetId" in by_sql[probe_key(probe)]
        }
        return {
            "results": [{**by_sql[probe_key(probe)], "purpose": probe.purpose} for probe in probes],
            **({"replaceDatasets": replacement_map} if replacement_map else {}),
            "nextStep": "指定对比所需的结果齐备即可直接发布。仅在口径仍待核实或用户要求进一步探索时补查。",
        }

    async def choose_visuals(self, displayReason: str = "", missingEvidence: str = "") -> dict:
        """评估现有数据并选图。证据足够时用 displayReason 简述每张图及其依据，进入发布。仅当缺少会改变结论的证据时，用 missingEvidence 写出待核实的具体问题继续探查。"""
        if missingEvidence.strip() and not displayReason.strip() and self.probes:
            return {"nextStep": "可继续核实这个问题。", "question": missingEvidence.strip()[:240]}
        if not displayReason.strip():
            return {"message": "请根据已验证结果简述展示依据。"}
        self.display_reason = displayReason.strip()[:1000]
        self.store.progress(self.task_id, "choose_visuals", detail=self.display_reason)
        return {"nextStep": "选图依据已保存。调用 publish_report 提交组件和字段绑定，省略 displayReason。"}

    async def trial_report_sql(
        self,
        sql: str,
        filters: dict[str, ReportFilter | Literal["current"]],
        trials: list[dict] | None = None,
        timeBounds: list[str] | None = None,
        timeRange: TimeRange | None = None,
        filterSources: dict[str, str] | None = None,
        purpose: str = "",
        retryActivityId: str = "",
        resultUse: Literal["report", "diagnostic"] = "report",
    ) -> dict:
        """试跑只读 SQL。filters 可复用 baseReport.currentFilters。沿用原时间边界时可省略 timeRange，改用固定日期时传 fixed。filterSources 引用候选数据集。仅检查格式或取值、不用于报表时传 resultUse=diagnostic。修正同一问题时可沿用失败结果的 retryActivityId。"""
        if self.authorized_tables is None:
            await self.load_authorized_metadata()
        activity = self.failed_activities.pop(retryActivityId, None) or query_activity(purpose)
        self.store.progress(self.task_id, "explore", detail=activity["title"])
        options = {"resultUse": "diagnostic"} if resultUse == "diagnostic" else {}
        return await self._run_trial(
            activity,
            sql,
            filters,
            trials,
            timeBounds,
            timeRange,
            filterSources,
            purpose,
            **options,
        )

    async def _run_trial(self, activity, sql, filters, *args, **kwargs):
        running = activity | {"status": "running", "startedAt": time.time()}
        self.store.activities(self.task_id, running)
        try:
            result = await self._trial_report_sql(sql, filters, *args, **kwargs, activity_id=activity["activityId"])
        except Failure as error:
            if error.code == 409 and error.phase != "query_timeout":
                raise
            self.guard()
            result = {"message": error.message, "phase": error.phase, **error.details}
        except PoolTimeout:
            result = {"message": "数据库连接繁忙，本项未完成，可稍后重试。"}
        except TimeoutError:
            result = {"message": "本项查询执行超时，请缩小查询范围或稍后重试。"}
        done = running | {"finishedAt": time.time()}
        if "message" in result:
            result.setdefault("sql", sql)
            result.setdefault("filters", filters)
            try:
                references = {(table.db, table.name) for table in parse_one(sql, read="mysql").find_all(exp.Table)}
            except SqlglotError:
                references = set()
            schema = {
                f"{database}.{table}": (self.authorized_tables or {})[database][table]
                for database, table in sorted(references)
                if table in (self.authorized_tables or {}).get(database, {})
            }
            if schema:
                result["schema"] = schema
            result.setdefault(
                "nextStep",
                "对照 sql、实际参数、failures 和授权字段修正失败项，保留成功数据集。"
                "数据库权限或服务故障需要管理员处理，不要用改写业务 SQL 掩盖。",
            )
            logger.warning(
                "taskId=%s activityId=%s 查询需修正 failedCase=%s reason=%s sql=%s",
                self.task_id,
                activity["activityId"],
                result.get("failedCase"),
                result["message"],
                sql,
            )
            done.update(status="failed", detail="本次查询需要调整，可修正后继续。")
            key = activity["activityId"]
            self.failed_activities[key] = activity | {"attempt": activity["attempt"] + 1}
            result["retryActivityId"] = key
        else:
            done.update(status="succeeded", returnedRows=result["returnedRows"], truncated=result["truncated"])
        self.store.activities(self.task_id, done)
        return result

    async def _trial_report_sql(
        self,
        sql,
        filters,
        trials=None,
        timeBounds=None,
        timeRange=None,
        filterSources=None,
        purpose="",
        *,
        activity_id,
        resultUse="report",
    ):
        _, policy = self.guard()
        purpose = purpose.strip()[:240]
        now = datetime.fromtimestamp(self.task["created"], self.settings.time_zone)
        case = "定义"
        values = None
        data = None
        try:
            if not re.match(r"\s*(SELECT|WITH)\b", sql, re.I):
                raise Failure("请直接提供单条只读 SELECT 或 WITH 查询")
            specs = dict(filters)
            current = {}
            for name, value in filters.items():
                if value != "current":
                    continue
                source = self._current_filters().get(name)
                if source is None:
                    raise Failure(f"基础版本没有可沿用的共享筛选 {name}")
                specs[name] = source["filters"][name]
                current[name] = source["parameters"][name]
            bounds, mode = self._trial_time_window(timeBounds, timeRange, current)
            data = script_definition(sql, specs, bounds, mode) | {"queryVersion": 3}
            data["parameters"].update(current)
            column_labels(filters, data["filterLabels"])
            for name, source_id in (filterSources or {}).items():
                source_id = self.dataset_id(source_id)
                source = self.datasets.get(source_id)
                if name not in filters or not source:
                    raise Failure("候选来源须对应本次筛选参数和可用数据集")
                existing = source.get("filterSources", {}).get(name, {})
                if existing.get("scriptPath") and self.original and source_id in report_datasets(self.original):
                    path = existing["scriptPath"]
                elif (
                    source.get("queryVersion") == 3
                    and not source["filters"]
                    and set(source["columns"]) == {"value", "label"}
                ):
                    path = self.store.dataset_scripts(source)["scriptPath"]
                else:
                    raise Failure("请引用已试跑的 value、label 候选数据集，或已有同名候选来源的基础版本数据集")
                validate_choice_columns(self.store.read_script(path), self.authorized_tables)
                data.setdefault("filterSources", {})[name] = {"scriptPath": path}

            def resolve(payload):
                return refresh_parameters({"dataset": data}, payload, now, policy.table_families)["trial"]

            default = resolve({})
            key = (sql, json.dumps(data, sort_keys=True))
            saved_id, previous = self.trial_results.get(key, (None, []))
            dataset = self.datasets.get(saved_id)
            if dataset is not None:
                data["columns"] = dataset["columns"]
            candidates = []
            for index, overrides in enumerate(trials or []):
                case, values = f"筛选样例{index + 1}", default | overrides
                candidates.append(resolve({"timeRange": "fixed", "filters": {"trial": values}}))
            cases = sample_trials(default, candidates, previous, data["timeBounds"])
            logger.info(
                "taskId=%s 筛选抽样 supplied=%s selected=%s reusedDefault=%s",
                self.task_id,
                len(candidates),
                len(cases),
                dataset is not None,
            )

            async def execute_case(index, values):
                async with self.query_slots:
                    with operation("脚本试跑", case=index + 1, cases=len(cases)):
                        return await self.blocking(
                            execute_sql,
                            sql,
                            data,
                            values,
                            self.authorized_tables,
                            self.query,
                            policy,
                            self.cancelled,
                            functools.partial(self.store.progress, self.task_id, activity_id=activity_id),
                        )

            outcomes = await asyncio.gather(
                *(execute_case(index, values) for index, values in enumerate(cases)),
                return_exceptions=True,
            )
            reference = dataset or next((result for result in outcomes if not isinstance(result, BaseException)), None)
            failures = []
            for index, result in enumerate(outcomes):
                case, values = f"第{index + 1}组", cases[index]
                if not isinstance(result, BaseException) and list(result["columns"].items()) != list(
                    reference["columns"].items()
                ):
                    result = Failure(
                        "不同筛选条件下的查询结果列或类型发生变化",
                        details={"expectedColumns": reference["columns"], "actualColumns": result["columns"]},
                    )
                if isinstance(result, BaseException):
                    if (
                        not isinstance(result, Failure)
                        or result.code != 400
                        and not isinstance(result, QueryDefinitionError)
                    ):
                        raise result
                    failures.append(
                        {"failedCase": case, "parameters": values, "message": result.message, **result.details}
                    )
            if failures:
                case, values = failures[0]["failedCase"], failures[0]["parameters"]
                raise Failure(failures[0]["message"], details={"failures": failures})
            if dataset is None and outcomes:
                dataset = outcomes[0]
                data["columns"] = dataset["columns"]
        except Failure as error:
            if error.code != 400 and not isinstance(error, QueryDefinitionError):
                raise
            self.store.progress(self.task_id, "correct")
            return {
                "message": error.message,
                "failedCase": case,
                "parameters": values,
                "filters": data["filters"] if data else filters,
                "timeBounds": data["timeBounds"] if data else timeBounds,
                "timeRange": data["timeRange"] if data else timeRange,
                **error.details,
            }
        self.guard()
        result = {
            key: dataset[key]
            for key in ("queryRef", "datasetId", "columns", "returnedRows", "truncated", "generatedAt")
        } | {
            "preview": dataset["rows"][:5],
            "previewComplete": not dataset["truncated"] and dataset["returnedRows"] <= 5,
        }
        if resultUse == "diagnostic":
            result.pop("datasetId")
            return result | {
                "resultUse": "diagnostic",
                "nextStep": "该结果只用于核对格式或取值，请继续准备正式报表查询。",
            }
        if saved_id is None:
            dataset["scriptPath"] = self.store.save_script(sql, sql=True)
            with self.store.db() as db:
                self.store.guard(db, self.task_id)
                db.exec_driver_sql(
                    "INSERT INTO datasets(id,task_id,definition) VALUES(%s,%s,%s)",
                    (dataset["datasetId"], self.task_id, dumps(dataset)),
                )
            self.datasets[dataset["datasetId"]] = dataset
        self.trial_results[key] = (dataset["datasetId"], previous + cases)
        if self.exploration_goal or purpose:
            self.probes[dataset["datasetId"]] = dict(
                question=purpose, returnedRows=dataset["returnedRows"], truncated=dataset["truncated"]
            )
        if cases:
            self.store.progress(
                self.task_id, "check", returned_rows=dataset["returnedRows"], truncated=dataset["truncated"]
            )
        if self.exploration_goal:
            result["nextStep"] = "可按已查结果直接发布，或记录选图依据并继续探索。"
        return result

    async def publish_query_report(
        self,
        query: str | list[BatchProbe],
        filters: dict[str, ReportFilter | Literal["current"]],
        blocks: list[Block],
        columnLabels: dict[str, str] | None = None,
        trials: list[dict] | None = None,
        timeBounds: list[str] | None = None,
        timeRange: TimeRange | None = None,
        controls: dict[str, FilterWidget] | None = None,
        only: bool = False,
        replaceBlocks: list[BlockNumber] | None = None,
        filterSources: dict[str, str] | None = None,
        additionalTimePresets: list[TimePreset] | None = None,
        summary: str | None = None,
        displayReason: str = "",
    ) -> dict:
        """验证新 SQL 并发布。query 为字符串时组件省略 datasetId；多条独立查询传列表（每项 sql，可覆盖 filters/trials/timeBounds/timeRange/filterSources），组件用 datasetId=query:1、query:2 绑定本批第1、2条，也可保留已有 datasetId。所有查询成功才发布；失败时返回 retry 参数草稿，保留成功数据集及全部组件，仅需修正失败项后提交。全部数据已有时用 publish_report。filterSources 只引用此前成功的数据集。additionalTimePresets 只填写用户明确追加项。"""
        try:
            parsed = TypeAdapter(list[Block]).validate_python(blocks)
            specs = TypeAdapter(dict[str, ReportFilter | Literal["current"]]).validate_python(filters)
            specs = {name: spec if spec == "current" else spec.model_dump() for name, spec in specs.items()}
            if not isinstance(query, str):
                query = TypeAdapter(list[BatchProbe]).validate_python(query)
        except ValidationError as error:
            return {
                "message": "请按工具定义修正筛选项或图表的字段。",
                "validationErrors": json.loads(error.json(include_url=False, include_context=False)),
            }
        if not parsed or (isinstance(query, str) and any(block.datasetId is not None for block in parsed)):
            return {
                "message": "此工具只发布一条新查询的组件。已有 datasetId 的组件请保留绑定，改用 publish_report；不要删除已验证的数据集引用或重跑查询。单条新查询需提交非空 blocks，并省略其 datasetId。"
            }
        if isinstance(query, str):
            trial = await self.trial_report_sql(query, specs, trials, timeBounds, timeRange, filterSources)
            if "datasetId" not in trial:
                return trial
            dataset_id = trial["datasetId"]
            summary = refresh_summary(
                summary,
                {},
                {dataset_id: self.datasets[dataset_id]},
                definition={
                    "dataset": self.datasets[dataset_id],
                    "blocks": [b.model_dump(exclude_none=True) for b in parsed],
                    "columnLabels": columnLabels or {},
                },
            )
        else:
            references = {f"query:{index}" for index in range(1, len(query) + 1)}
            if not query or any(item.resultUse != "report" or item.baseDatasetId for item in query):
                return {"message": "发布批次须包含新报表查询；诊断或基础版本换源请先用 explore_sql_batch。"}
            if any(
                block.datasetId not in references and self.dataset_id(block.datasetId) not in self.datasets
                for block in parsed
            ):
                return {"message": "批量发布的每个组件须绑定 query:1、query:2 等本批查询序号，或已有 datasetId。"}
            query = [
                item.model_copy(update={"filterSources": filterSources})
                if item.filterSources is None and filterSources is not None
                else item
                for item in query
            ]
            trial = await self.explore_sql_batch(query, specs, trials, timeBounds, timeRange)
            results = trial.get("results", [])
            if len(results) != len(query):
                return trial
            if any("datasetId" not in item or "message" in item for item in results):
                retry_queries, bindings = [], {}
                for index, (probe, item) in enumerate(zip(query, results), 1):
                    if "datasetId" in item and "message" not in item:
                        bindings[f"query:{index}"] = item["datasetId"]
                    else:
                        retry_queries.append(probe.model_dump(mode="json", exclude_none=True, exclude_defaults=True))
                        bindings[f"query:{index}"] = f"query:{len(retry_queries)}"
                retry = dict(
                    query=retry_queries,
                    filters=specs,
                    blocks=[
                        block.model_copy(
                            update={"datasetId": bindings.get(block.datasetId, block.datasetId)}
                        ).model_dump(exclude_none=True, exclude_unset=True)
                        for block in parsed
                    ],
                    **{
                        name: value
                        for name, value in dict(
                            columnLabels=columnLabels,
                            trials=trials,
                            timeBounds=timeBounds,
                            timeRange=timeRange,
                            controls=controls,
                            only=only,
                            replaceBlocks=replaceBlocks,
                            additionalTimePresets=additionalTimePresets,
                            summary=summary,
                            displayReason=displayReason,
                        ).items()
                        if value is not None
                    },
                )
                return {
                    **trial,
                    "retry": retry,
                    "nextStep": "本批未发布。retry 已保留成功数据集和全部组件，只包含失败查询；依据原始错误修正 retry.query 后，直接作为 publish_query_report 参数提交。",
                }
            bindings = {f"query:{index}": item["datasetId"] for index, item in enumerate(results, 1)}
            parsed = [
                block.model_copy(update={"datasetId": bindings.get(block.datasetId, block.datasetId)})
                for block in parsed
            ]
            dataset_id = results[0]["datasetId"]
        result = await self.publish_report(
            dataset_id,
            parsed,
            summary,
            columnLabels,
            controls,
            only,
            replaceBlocks,
            displayReason=displayReason,
            additionalTimePresets=additionalTimePresets,
        )
        if "reportId" not in result:
            return {**trial, **result, "nextStep": "数据集已就绪。保留 datasetId，用 publish_report 修正展示。"}
        return result

    def _current_filters(self):
        if not self.original:
            return {}
        sources = {}
        ambiguous = set()
        for data in report_datasets(self.original).values():
            for name, spec in data.get("filters", {}).items():
                previous = sources.setdefault(name, data)
                if previous["filters"][name] != spec or previous["parameters"][name] != data["parameters"][name]:
                    ambiguous.add(name)
        return {name: data for name, data in sources.items() if name not in ambiguous}

    def _trial_time_window(self, bounds, mode, current):
        if self.original and (bounds or current) and (bounds is None or mode is None):
            matches = []
            for source in report_datasets(self.original).values():
                editable, pair, _ = query_filters(source)
                if not pair or not set(pair).issubset(editable):
                    continue
                if pair == bounds or (bounds is None and set(pair).issubset(current)):
                    rule = self.original.get("timeRange", source.get("timeRange", "fixed"))
                    matches.append((pair, mode if mode is not None else rule))
            if matches:
                if any(match != matches[0] for match in matches[1:]):
                    raise Failure("基础版本有多组匹配的时间条件，请指定 timeBounds 和 timeRange")
                return matches[0]
        return bounds or [], mode if mode is not None else "fixed"

    def _filter_layout(self, controls, only, datasets=None):
        previous = (self.original or {}).get("filterLayout")
        if previous and datasets is not None:
            old_names = {name for data in report_datasets(self.original).values() for name in query_filters(data)[0]}
            current = {name for data in datasets.values() for name in query_filters(data)[0]}
            widgets = {k: v for k, v in previous["controls"].items() if k in current}
            for name, widget in widgets.items():
                if widget in {"select", "searchSelect"} and not any(
                    name in d.get("filterSources", {}) for d in datasets.values()
                ):
                    widgets[name] = "input"
            if previous["only"]:
                for name in current - old_names:
                    has_choices = any(name in data.get("filterSources", {}) for data in datasets.values())
                    widgets[name] = "searchSelect" if has_choices else "input"
            previous = {**previous, "controls": widgets}
        if controls is None:
            return previous
        if not controls:
            return dict(controls={}, only=only)
        previous = previous or {}
        return dict(
            controls=controls if only else {**previous.get("controls", {}), **controls},
            only=only or previous.get("only", False),
        )

    async def revise_filter_controls(self, controls: dict[str, FilterWidget], only: bool = False) -> dict:
        """修改当前报表的筛选栏并发布。controls 键为真实参数名。input 为输入框，select 为普通下拉框，searchSelect 在同一个下拉框内搜索候选，hidden 为隐藏。用户要求列出候选时用 select，要求按关键词查找候选时用 searchSelect。默认只改点名字段，only=true 只显示列出的控件。controls={} 且 only=false 恢复自动布局。"""
        if not self.original:
            return {"message": "请在已有报表的修订任务中调整筛选控件。"}
        try:
            return self.reports.publish(
                self.task_id,
                self.original["dataset"],
                self.original["blocks"],
                self.original.get("summary"),
                conversation=self.conversation,
                labels=self.original.get("columnLabels"),
                datasets=self.original.get("datasets"),
                date_format=self.original.get("dateFormat", "original"),
                time_range=self.original.get("timeRange", "fixed"),
                time_presets=self.original.get("timePresets"),
                filter_layout=self._filter_layout(controls, only),
                controls_revision=True,
                analysis=self.original.get("analysis"),
            )
        except Failure as error:
            if error.code != 400:
                raise
            return {"message": error.message}

    def _revision_blocks(self, incoming, dataset_id, replace, replacements):
        base = self.original or {}
        original = [Block.model_validate(item) for item in base.get("blocks", [])]
        removed = set(replace or [])
        if any(index < 1 or index > len(original) for index in removed):
            raise Failure("替换组件的序号须对应基础版本中的组件，从 1 开始")

        def bind(block, default):
            return block if block.datasetId is not None else block.model_copy(update={"datasetId": default})

        base_id = base["dataset"]["datasetId"] if original else dataset_id
        retained = [bind(block, base_id) for i, block in enumerate(original, 1) if i not in removed]
        retained = [
            b.model_copy(update={"datasetId": replacements[b.datasetId]}) if b.datasetId in replacements else b
            for b in retained
        ]
        incoming = [bind(block, dataset_id) for block in incoming]
        # A model may resubmit an existing named panel with a newly filtered source.
        # Preserve an explicitly supplied pair when both old and new sources are requested.
        if self.original and not replace and not replacements:
            old_sources = report_datasets(self.original)
            for block in incoming:
                if not block.title or block.datasetId in old_sources or block.datasetId not in self.datasets:
                    continue
                matches = [
                    i
                    for i, old in enumerate(retained)
                    if old not in incoming
                    and old.datasetId in old_sources
                    and old.model_copy(update={"datasetId": block.datasetId}) == block
                ]
                if len(matches) == 1:
                    pos = matches[0]
                    old = old_sources[retained[pos].datasetId]
                    if set(old.get("parameters", {})) != set(self.datasets[block.datasetId].get("parameters", {})):
                        retained[pos] = block
        additions = [block for block in incoming if block not in retained]
        position = min(removed) - 1 if removed else len(retained)
        return retained[:position] + additions + retained[position:]

    async def _review_presentation(self, summary, blocks, labels, datasets, filter_layout, analysis):
        if self.conversation is None:
            return None
        _, policy = self.guard()
        review_key = dumps(
            [
                self.task.get("payload"),
                self.original,
                policy.model_dump(mode="json"),
                summary,
                blocks,
                labels,
                datasets,
                filter_layout,
                analysis,
            ]
        )
        if self.review_cache is not None and self.review_cache[0] == review_key:
            return self.review_cache[1].model_copy(deep=True)
        scope = f"review-{self.task_id}"

        async def read_dataset(datasetId: str, offset: int = 0, limit: int = 50) -> dict:
            """分页读取当前任务已验证的数据集，用于核实最终图表和表格展示。"""
            return await self.inspect_dataset(datasetId, offset, limit)

        try:
            model = self.create_child_model(scope)
        except Failure:
            return None
        parent = self.active_tool_activities.get("parent")
        self.start_agent(
            "review",
            parent=parent["activityId"] if parent else None,
            detail="正在核对字段绑定、组件选择、筛选范围和页面可读性。",
        )
        agent_status = "failed"
        try:
            sources = {
                key: self.store.dataset_scripts(data, load=True) if data.get("scriptPath") else data
                for key, data in datasets.items()
            }
            tables = set()
            for data in sources.values():
                sql = data.get("script") or data.get("sql") or ""
                if not isinstance(sql, str) or not re.match(r"\s*(SELECT|WITH)\b", sql, re.I):
                    continue
                try:
                    tables.update(
                        f"{table.db}.{table.name}" if table.db else table.name
                        for table in parse_one(sql, read="mysql").find_all(exp.Table)
                    )
                except SqlglotError:
                    pass
            child = Agent(
                name="ReportPresentationReviewer",
                system_prompt=(
                    "你是最终报表展示审阅子助手。检查候选报表是否覆盖用户明确要求，多个维度是否互补，"
                    "图表类型、字段绑定、排序、单位、筛选范围和页面布局是否清楚，概述是否只说明报表"
                    "展示内容。需要时用 read_dataset 查看完整结果。不要分析数据形成原因，不要求因果解释，"
                    "不追加与用户目标无关的维度。只有影响正确性、完整性或明显可读性的问题使用 high 或"
                    "medium；普通样式偏好使用 low，且不应阻止发布。"
                    "请求中包含实际 SQL、字段、筛选定义、行数和五行预览，必要时用 read_dataset 核对其他结果。"
                    "检查 SQL 的时间单位、区间边界与标签、分母和空值口径是否一致，不能把可执行当作口径正确。"
                    "同一指标出现于分档、汇总和明细时，逐个对比实际计算表达式；只修一个数据集后，"
                    "仍须核实其他数据集采用相同口径，尤其是近似折算与满周期计算不能混用。"
                    "核对用户点名的业务维度，不能把相似字段改名冒充所需维度。发现 SQL 口径问题须在 issues 中"
                    "将 target 设为 query 并填写 datasetId，说明错误表达式、修正依据和需要核实的样例，交回主助手修正查询；不能靠删除组件处理。"
                    "用户用例如等方式列举参考维度时，授权数据确实缺少其中某个维度的依据，可以用 correctedSummary"
                    "说明缺口并交付其余分析，不把缺失字段归成 SQL 错误或强制追问。已经如实说明的缺口不要反复要求补齐。"
                    "改用其他已有业务维度时，图表标题、展示列名与概述都必须使用来源字段的真实含义；"
                    "不能仅在括号中解释替代来源，却继续使用原来维度的名称。可直接用展示修正改名。"
                    "输入框能完成用户所需筛选时就是有效控件；有候选数据不代表必须改为下拉框。"
                    "用户没有要求的下拉框、额外筛选或布局偏好最多记为 low，不阻止发布。"
                    "必须检查单行汇总是否使用 metric、多列业务明细是否使用 table、时间序列是否使用 line 或 area，"
                    "并删除含义和数据高度重复的组件。概述和标题不得包含 SQL 字段名、英文内部别名或用于验证"
                    "字段格式的样例描述，应使用用户能理解的业务名称。"
                    "概述只说明展示范围和筛选能力，不写当前总数、平均值、排名等随筛选变化的统计值。"
                    "展示问题能用现有数据修复时，用 blockUpdates 按从 1 开始的组件序号返回替换组件，"
                    "省略未修改的组件。确需删除重复组件才将该序号设为 null，新增组件放 addedBlocks。"
                    "可按需返回 correctedSummary 和 correctedColumnLabels。仅使用候选数据集和实际字段。"
                    "缺少数据或统计口径错误时只返回具体 issues，不用展示修正掩盖数据问题。"
                ),
                model=model,
                toolkit=Toolkit(
                    tools=[
                        self.wrap(read_dataset, budget_scope=scope, finish_task=False),
                    ]
                ),
                model_config=ModelConfig(max_retries=0),
                injection_config=InjectionConfig(timezone=self.settings.time_zone.key),
                react_config=ReActConfig(max_iters=self.settings.model_calls, structured_output_grace_iters=1),
            )
            payload = json.loads(self.task.get("payload") or "{}")
            request = payload.get("instruction") or (payload.get("answers") or [""])[-1]
            base = None
            if self.original:
                base = {
                    "summary": self.original.get("summary"),
                    "blocks": self.original.get("blocks", []),
                    "columnLabels": self.original.get("columnLabels", {}),
                    "currentFilters": dict.fromkeys(self._current_filters(), "current"),
                }
            reply = await child.reply(
                UserMsg(
                    name="ReportAgent",
                    content=dumps(
                        {
                            "request": request,
                            "tableMetadata": {
                                name: policy.table_metadata[name].model_dump()
                                for name in tables
                                if name in policy.table_metadata
                            },
                            "baseReport": base,
                            "candidate": {
                                "summary": summary,
                                "blocks": {str(index): block for index, block in enumerate(blocks, 1)},
                                "columnLabels": labels,
                                "filterLayout": filter_layout,
                                "analysis": analysis,
                            },
                            "datasets": {
                                key: {
                                    "sql": sources[key].get("script") or sources[key].get("sql"),
                                    "purpose": self.probes.get(key, {}).get("question"),
                                    "columns": data["columns"],
                                    "returnedRows": data.get("returnedRows"),
                                    "truncated": data.get("truncated"),
                                    "parameters": data.get("parameters", {}),
                                    "filters": data.get("filters", {}),
                                    "preview": data.get("rows", [])[:5],
                                }
                                for key, data in datasets.items()
                            },
                        }
                    ),
                ),
                structured_schema=PresentationReview,
            )
            self.guard()
            if reply.structured_output:
                agent_status = "succeeded"
                review = PresentationReview.model_validate(reply.structured_output)
                self.review_cache = (review_key, review.model_copy(deep=True))
                return review
        except Failure as error:
            self.guard()
            logger.warning("taskId=%s 最终展示审阅不可用 error=%s", self.task_id, error.message)
        except Exception as error:
            self.guard()
            logger.warning("taskId=%s 最终展示审阅异常 error=%s", self.task_id, type(error).__name__)
        finally:
            self.finish_agent(
                "review",
                agent_status,
                "最终展示审阅已完成。" if agent_status == "succeeded" else "最终展示审阅未返回有效结果。",
            )
            await model.client.close()
        return None

    @staticmethod
    def _update_blocks(blocks, updates):
        updates = TypeAdapter(dict[BlockNumber, Block | None]).validate_python(updates)
        invalid = [index for index in updates if index > len(blocks)]
        if invalid:
            raise Failure(
                f"修正组件序号 {invalid} 不存在；候选方案共 {len(blocks)} 项，序号为 1 至 {len(blocks)}。"
                "主助手新增组件放 blocks，审阅助手新增组件放 addedBlocks；保留其他组件。"
            )
        result = []
        for index, block in enumerate(blocks, 1):
            replacement = updates.get(index, block)
            if replacement is None:
                continue
            replacement = Block.model_validate(replacement)
            if replacement.datasetId is None:
                replacement = replacement.model_copy(update={"datasetId": Block.model_validate(block).datasetId})
            result.append(replacement)
        return result

    def _publication_feedback(self, message, **details):
        logger.warning("taskId=%s 发布需修正 reason=%s", self.task_id, message)
        query_issues = [item for item in details.get("review", {}).get("issues", []) if item.get("target") == "query"]
        blocks = (self.pending_report or {}).get("blocks", [])
        affected = set()
        for issue in query_issues:
            key = issue.get("datasetId")
            index = issue.get("block")
            if key is None and index and 1 <= index <= len(blocks):
                key = blocks[index - 1].get("datasetId")
            if key in self.datasets:
                affected.add(key)
        if not affected:
            affected.update(block.get("datasetId") for block in blocks)
        definitions = {}
        for key in affected:
            if key not in self.datasets:
                continue
            data = self.datasets[key]
            data = self.store.dataset_scripts(data, load=True) if data.get("scriptPath") else data
            definitions[key] = {
                name: data[name]
                for name in (
                    "script",
                    "sql",
                    "filters",
                    "parameters",
                    "timeBounds",
                    "timeRange",
                    "filterSources",
                    "columns",
                )
                if name in data
            }
        if definitions:
            details["repairDatasets"] = definitions
        return {
            "message": message,
            **details,
            "candidate": self.pending_report,
        }

    async def publish_report(
        self,
        datasetId: str,
        blocks: list[Block],
        summary: str | None = None,
        columnLabels: dict[str, str] | None = None,
        controls: dict[str, FilterWidget] | None = None,
        only: bool = False,
        replaceBlocks: list[BlockNumber] | None = None,
        displayReason: str = "",
        replaceDatasets: dict[str, str] | None = None,
        skipReview: bool = False,
        additionalTimePresets: list[TimePreset] | None = None,
        repairBlocks: dict[BlockNumber, Block | None] | None = None,
    ) -> dict:
        """发布报表。发布失败后优先用 repairBlocks 按返回 candidate 中从1开始的序号替换组件，null明确删除，blocks=[]保留其余组件，新增放blocks。replaceBlocks仅用于替换已发布基础版本的组件。replaceDatasets将基础版本旧datasetId换为已试跑的新datasetId。controls默认使用输入框，用户要求候选下拉才选择select/searchSelect。"""
        replacements = replaceDatasets or {}
        try:
            parsed = TypeAdapter(list[Block]).validate_python(blocks)
            if repairBlocks is not None:
                if not self.pending_report:
                    raise Failure("当前没有待修正的候选方案，请先提交完整 blocks")
                if replaceBlocks or replacements:
                    raise Failure("repairBlocks 修改候选方案，不与基础版本的 replaceBlocks/replaceDatasets 混用")
                candidate = self.pending_report
                datasetId = candidate["datasetId"]
                parsed = self._update_blocks(candidate["blocks"], repairBlocks) + parsed
                summary = summary if summary is not None else candidate.get("summary")
                columnLabels = columnLabels if columnLabels is not None else candidate.get("columnLabels")
                if controls is None:
                    controls, only = candidate.get("controls"), candidate.get("only", False)
                if additionalTimePresets is None:
                    additionalTimePresets = candidate.get("additionalTimePresets")
            if self.probes:
                aliases = {f"Q{i}": key for i, key in enumerate(self.probes, 1)}
                datasetId = aliases.get(datasetId, datasetId)
                parsed = [
                    b.model_copy(update={"datasetId": aliases[b.datasetId]}) if b.datasetId in aliases else b
                    for b in parsed
                ]
                replacements = {old: aliases.get(new, new) for old, new in replacements.items()}
            if replacements and (
                not self.original
                or replacements.keys() - report_datasets(self.original).keys()
                or any(key not in self.datasets for key in replacements.values())
            ):
                raise Failure("换源请用基础版本的 datasetId 对应当前可用的数据集")
            if repairBlocks is None and (self.original or replaceBlocks):
                parsed = self._revision_blocks(parsed, datasetId, replaceBlocks, replacements)
            if not parsed:
                raise Failure("请至少选择一个报表组件")
            summary = validate_summary(summary)
            if summary is None and self.original:
                summary = validate_summary(self.original.get("summary"))
        except ValidationError as error:
            return self._publication_feedback(
                "请按组件结构修正字段。每项必须有 kind，且仅使用工具声明的字段。",
                validationErrors=json.loads(error.json(include_url=False, include_context=False)),
            )
        except Failure as error:
            return self._publication_feedback(error.message, **error.details)
        self.pending_report = dict(
            datasetId=datasetId,
            blocks=[
                b.model_copy(update={"datasetId": b.datasetId or datasetId}).model_dump(
                    exclude_none=True, exclude_unset=True
                )
                for b in parsed
            ],
            summary=summary,
            columnLabels=columnLabels,
            controls=controls,
            only=only,
            additionalTimePresets=additionalTimePresets,
        )
        dataset_ids = dict.fromkeys(block.datasetId if block.datasetId is not None else datasetId for block in parsed)
        if any(key not in self.datasets for key in dataset_ids):
            return self._publication_feedback("请使用当前报表已有或本次已试跑的 datasetId。")
        preferred = self.original["dataset"]["datasetId"] if self.original else datasetId
        preferred = replacements.get(preferred, preferred)
        primary_id = preferred if preferred in dataset_ids else next(iter(dataset_ids))
        selected = {key: self.datasets[key] for key in dataset_ids}
        time_presets = additionalTimePresets
        if time_presets is None and self.original:
            time_presets = self.original.get("timePresets")
        time_range = (self.original or {}).get("timeRange", "fixed")
        if time_range != "fixed":
            original = report_datasets(self.original)
            if original.keys() != selected.keys():
                # Keep the report-wide rule on retained sources. New sources carry the rule used for their trial.
                for key in selected.keys() & original.keys():
                    if query_filters(original[key])[1]:
                        selected[key] = dict(selected[key], timeRange=time_range)
                time_range = "fixed"
        analysis = (self.original or {}).get("analysis")
        if (self.exploration_goal or self.display_reason or displayReason) and (
            not self.original or self.display_reason or displayReason or self.probes
        ):
            reason = self.display_reason or displayReason.strip()[:1000]
            analysis = dict(
                goal=self.exploration_goal,
                queries=[{**probe, "usedInReport": key in selected} for key, probe in self.probes.items()],
                displayReason=reason,
            )
            if reason and not self.display_reason:
                self.store.progress(self.task_id, "choose_visuals", detail=reason)
        fields = {name: kind for data in selected.values() for name, kind in data["columns"].items()}
        inherited = self.original.get("columnLabels", {}) if self.original else {}
        inherited = {name: label for name, label in inherited.items() if name in fields}
        try:
            parsed = validate_blocks(self.pending_report["blocks"], selected, primary_id)
            labels = column_labels(fields, inherited | (columnLabels or {}))
            filter_layout = self._filter_layout(controls, only, selected)
            if filter_layout is not None:
                refresh_options(dict(dataset=selected[primary_id], datasets=selected, filterLayout=filter_layout))
            primary = selected.pop(primary_id)
            layout = [block.model_dump(exclude_unset=True) for block in parsed]
            if not summary:
                summary = refresh_summary(
                    None,
                    {},
                    {primary_id: primary, **selected},
                    definition={"dataset": primary, "blocks": layout, "columnLabels": labels},
                )
            await set_task_state(self.conversation, "direct_query", "completed")
            self.sync_plan_activities()
            review_datasets = {primary_id: primary, **selected}
            await set_task_state(self.conversation, "review", "in_progress")
            self.sync_plan_activities()
            review = (
                None
                if skipReview
                else await self._review_presentation(summary, layout, labels, review_datasets, filter_layout, analysis)
            )
            if review is not None:
                if review.correctedSummary:
                    summary = validate_summary(review.correctedSummary)
                if review.correctedColumnLabels:
                    labels = column_labels(fields, labels | review.correctedColumnLabels)
                self.pending_report.update(summary=summary, columnLabels=labels)
            blocking = [] if review is None else [issue for issue in review.issues if issue.severity != "low"]
            blocking = [
                issue.model_copy(update={"datasetId": parsed[issue.block - 1].datasetId or primary_id})
                if issue.datasetId is None and issue.block and 1 <= issue.block <= len(parsed)
                else issue
                for issue in blocking
            ]
            for issue in blocking:
                logger.warning(
                    "taskId=%s 审阅需修正 target=%s dataset=%s block=%s reason=%s",
                    self.task_id,
                    issue.target,
                    issue.datasetId,
                    issue.block,
                    issue.message,
                )
            if review is not None and (review.blockUpdates or review.addedBlocks):
                positions = {
                    old: new
                    for new, old in enumerate(
                        (
                            index
                            for index in range(1, len(parsed) + 1)
                            if review.blockUpdates.get(index, True) is not None
                        ),
                        1,
                    )
                }
                corrected = [
                    block.model_copy(update={"seriesField": None})
                    if block.seriesField
                    and (
                        block.kind not in {"bar", "horizontalBar", "line", "area"}
                        or block.seriesField in {block.x, block.y}
                    )
                    else block
                    for block in self._update_blocks(parsed, review.blockUpdates) + review.addedBlocks
                ]
                parsed = validate_blocks(corrected, review_datasets, primary_id)
                layout = [block.model_dump(exclude_unset=True) for block in parsed]
                self.pending_report.update(blocks=[dict(item) for item in layout], summary=summary, columnLabels=labels)
                blocking = [
                    issue.model_copy(update={"block": positions.get(issue.block)})
                    for issue in blocking
                    if issue.target == "query" or issue.block not in review.blockUpdates
                ]
                logger.info("taskId=%s 最终展示审阅已局部修正 blocks=%s", self.task_id, list(review.blockUpdates))
            if (
                blocking
                or review is not None
                and not review.approved
                and not review.issues
                and not (review.blockUpdates or review.addedBlocks)
            ):
                return self._publication_feedback(
                    "最终展示审阅发现报表仍有需要修正的问题。",
                    review=review.model_copy(update={"issues": blocking}).model_dump(exclude_none=True),
                )
            used = dict.fromkeys(item.get("datasetId") or primary_id for item in layout)
            primary_id = primary_id if primary_id in used else next(iter(used))
            primary = review_datasets[primary_id]
            selected = {key: review_datasets[key] for key in used if key != primary_id}
            if analysis and self.probes:
                analysis["queries"] = [{**probe, "usedInReport": key in used} for key, probe in self.probes.items()]
            await set_task_state(self.conversation, "review", "completed" if review is not None else "pending")
            self.sync_plan_activities()
            await set_task_state(self.conversation, "publish", "in_progress")
            self.sync_plan_activities()
            for item in layout:
                if item.get("datasetId") == primary_id:
                    item.pop("datasetId")
            result = self.reports.publish(
                self.task_id,
                primary,
                layout,
                summary,
                conversation=self.conversation,
                labels=labels,
                datasets=selected,
                analysis=analysis,
                filter_layout=filter_layout,
                date_format=(self.original or {}).get("dateFormat", "original"),
                time_range=time_range,
                time_presets=time_presets,
            )
            if "reportId" in result:
                await set_task_state(self.conversation, "publish", "completed")
                self.sync_plan_activities()
            return result
        except Failure as error:
            if error.code != 400:
                raise
            return self._publication_feedback(error.message, **error.details)

    async def request_clarification(self, question: str) -> dict:
        """现有信息不足以确定业务口径时，可向用户提问并等待回答。"""
        question = " ".join(question.split())
        if not 1 <= len(question) <= 500 or any(c in "<>" or not c.isprintable() for c in question):
            return {"message": "请用五百字以内的单行纯文本向用户提问"}
        with self.store.db(scheduler=True) as db:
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
            report = self.store.report_snapshot(payload["reportId"], task["owner"], policy)
            if report["version"] != payload["baseVersion"]:
                raise Failure("报表版本已变化", 409)
            self.original = json.loads(report["definition"])
            if "agentState" not in payload:
                base_conversation = restore_conversation(self.store, report, policy)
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
        if "agentState" not in payload or not self.conversation.tasks_context.tasks:
            self.store.progress(self.task_id, "planning")
            planner_started = not self.original
            if planner_started:
                self.start_agent("planner", detail="正在把本次需求拆分为可执行步骤。")
            try:
                await plan_report(self, instruction, policy, self.conversation, base_report=bool(self.original))
            except Exception:
                if planner_started:
                    self.finish_agent("planner", "failed", "报表规划 Agent执行未完成。")
                raise
            if planner_started:
                self.finish_agent("planner", "succeeded", "报表规划已经生成。")
        self.sync_plan_activities()
        approach = plan_approach(self.conversation)
        if approach == "display_exploration":
            self.exploration_goal = instruction.strip()[:240]
            self.query_effort = "high"
            self.store.progress(self.task_id, "scope_analysis", detail="按计划委派展示探索子 Agent验证多维展示方案。")
            result = await self.explore_display(instruction)
            if "reportId" in result or result.get("status") == "waiting_input":
                return
            context["candidateReport"] = result
        owns_model = self.model is None
        if owns_model:
            self.model = create_model(self)
        else:
            self.model.runtime = self
        agent = build_agent(
            self.settings,
            self.model,
            [
                self.wrap(fn)
                for fn in (
                    self.discover_metadata,
                    self.explore_schema,
                    self.explore_display,
                    self.validate_with_subagents,
                    self.publish_query_report,
                    self.trial_report_sql,
                    self.explore_sql_batch,
                    self.inspect_dataset,
                    self.choose_visuals,
                    self.publish_report,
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
                summary=validate_summary(self.original.get("summary")),
                columnLabels=self.original.get("columnLabels", {}),
                filterLayout=self.original.get("filterLayout", {"controls": {}, "only": False}),
                currentFilters=dict.fromkeys(self._current_filters(), "current"),
                dataset={k: v for k, v in original.items() if k != "rows"},
                preview=self.original["dataset"]["rows"][:5],
                datasets={
                    key: {
                        **{k: v for k, v in self.store.dataset_scripts(data, load=True).items() if k != "rows"},
                        "preview": data["rows"][:5],
                    }
                    for key, data in self.original.get("datasets", {}).items()
                },
            )
            if "timeRange" in self.original:
                context["baseReport"]["timeRange"] = self.original["timeRange"]
            if "timePresets" in self.original:
                context["baseReport"]["timePresets"] = self.original["timePresets"]
        context.update(catalog=policy.catalog(), context=policy.context, allowedFunctions=self.allowed_functions)
        turn = UserMsg(name="user", content=dumps(context))
        try:
            while True:
                if await self._run_report_turn(agent, turn):
                    return
                self.store.progress(self.task_id, "action_required")
                self.tool_needs_correction = True
                turn = UserMsg(
                    name="user",
                    content=(
                        "宿主提示：刚才的回复已结束，报表尚未发布，也没有提交追问。请继续使用可用工具。"
                        "能按现有口径制作时调用发布工具；缺少业务口径时用 request_clarification 向用户提出具体问题。"
                    ),
                )
        finally:
            if owns_model:
                await self.model.client.close()
                self.model = None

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
