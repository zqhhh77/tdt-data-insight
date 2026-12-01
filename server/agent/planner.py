from contextlib import aclosing

from agentscope.agent import Agent, InjectionConfig, ModelConfig, ReActConfig
from agentscope.event import ToolCallStartEvent, ToolResultEndEvent
from agentscope.message import UserMsg
from agentscope.state import AgentState, Task
from agentscope.tool import TaskCreate, TaskGet, TaskList, TaskUpdate, Toolkit

from ..config import Failure
from ..tasks.store import dumps, uid


def install_direct_plan(state, rationale="按用户已经明确的指标、维度或修改要求直接执行。"):
    state.tasks_context.tasks = [
        Task(
            id="1",
            subject="准备所需数据",
            description=rationale,
            metadata={"capability": "direct_query"},
            owner="parent",
            state="in_progress",
            blocks=["2"],
        ),
        Task(
            id="2",
            subject="检查最终展示",
            description="核对字段绑定、可读性和用户明确要求。",
            metadata={"capability": "review"},
            owner="reviewer",
            blocked_by=["1"],
            blocks=["3"],
        ),
        Task(
            id="3",
            subject="发布报表",
            description="保存结构化报表版本。",
            metadata={"capability": "publish"},
            owner="parent",
            blocked_by=["2"],
        ),
    ]
    return "direct"


def plan_approach(state):
    return (
        "display_exploration"
        if any(
            task.metadata.get("capability") == "display_exploration" and task.state != "completed"
            for task in state.tasks_context.tasks
        )
        else "direct"
    )


async def set_task_state(state, capability, status):
    if state is None:
        return
    for task in state.tasks_context.tasks:
        if task.metadata.get("capability") != capability:
            continue
        await TaskUpdate().call(_agent_state=state, task_id=task.id, status=status)


async def normalize_plan(state):
    tasks = state.tasks_context.tasks
    capabilities = {task.metadata.get("capability") for task in tasks}
    if not 2 <= len(tasks) <= 8 or "publish" not in capabilities:
        return install_direct_plan(state, "规划任务不完整，使用直接执行路径。")
    approach = plan_approach(state)
    if approach == "display_exploration" and "review" not in capabilities:
        return install_direct_plan(state, "展示探索计划缺少最终审阅，使用直接执行路径。")
    ids = {task.id for task in tasks}
    if any(set(task.blocked_by + task.blocks) - ids for task in tasks):
        return install_direct_plan(state, "规划任务依赖无效，使用直接执行路径。")
    owner_by_capability = {
        "display_exploration": "display_explorer",
        "filter_validation": "filter_validator",
        "review": "reviewer",
        "publish": "parent",
        "direct_query": "parent",
    }
    updater = TaskUpdate()
    for index, task in enumerate(tasks):
        capability = task.metadata.get("capability")
        await updater.call(
            _agent_state=state,
            task_id=task.id,
            owner=owner_by_capability.get(capability, "parent"),
            status="in_progress" if index == 0 else "pending",
            add_blocked_by=[tasks[index - 1].id] if index and not task.blocked_by else None,
            add_blocks=[tasks[index + 1].id]
            if index + 1 < len(tasks) and tasks[index + 1].id not in task.blocks
            else None,
        )
    return approach


async def plan_report(runtime, instruction, policy, state, *, base_report=False):
    if base_report:
        return install_direct_plan(state, "已有报表按本次明确修改直接修订，复用现有数据和布局上下文。")
    scope = f"plan-{uid()}"
    model = None
    try:
        model = runtime.create_child_model(scope)
        agent = Agent(
            name="ReportPlanner",
            system_prompt=(
                "你是报表计划助手。只使用 AgentScope 原生 TaskCreate、TaskUpdate、TaskList、TaskGet 制定计划，"
                "不查询数据、不写 SQL、不发布报表。创建二到五个任务，每个任务的 metadata 必须包含 capability。"
                "在一次回复中并行调用 TaskCreate 创建全部任务，避免逐项读取和重复更新；"
                "可用 capability：direct_query、display_exploration、filter_validation、review、publish。"
                "用户已经指定指标、维度、图表、筛选或单一结果时使用 direct_query；用户把哪些维度值得展示、"
                "如何组成多维页面的决定委托给系统时使用 display_exploration。不要按单个关键词判断。"
                "已有报表的删除、布局、顺序、标题、图表类型、筛选控件和明确新增内容使用 direct_query。"
                "最后必须包含 review 和 publish。Runtime会用原生 TaskUpdate 统一负责人、状态和依赖。"
                "任务创建完成后直接简短说明已完成规划。"
            ),
            model=model,
            state=AgentState(session_id=f"{runtime.task_id}-plan"),
            toolkit=Toolkit(tools=[TaskCreate(), TaskUpdate(), TaskList(), TaskGet()]),
            model_config=ModelConfig(max_retries=0),
            injection_config=InjectionConfig(timezone=runtime.settings.time_zone.key),
            react_config=ReActConfig(max_iters=5),
        )
        pending = set()
        async with aclosing(
            agent.reply_stream(
                UserMsg(
                    name="ReportRuntime",
                    content=dumps(
                        {
                            "instruction": instruction,
                            "availableBusinessObjects": policy.catalog(),
                            "businessContext": policy.context,
                        }
                    ),
                )
            )
        ) as stream:
            async for event in stream:
                if isinstance(event, ToolCallStartEvent):
                    pending.add(event.tool_call_id)
                elif isinstance(event, ToolResultEndEvent):
                    pending.discard(event.tool_call_id)
                    capabilities = {task.metadata.get("capability") for task in agent.state.tasks_context.tasks}
                    if (
                        not pending
                        and {"review", "publish"} <= capabilities
                        and capabilities & {"direct_query", "display_exploration"}
                    ):
                        break
        state.tasks_context.tasks = [task.model_copy(deep=True) for task in agent.state.tasks_context.tasks]
        return await normalize_plan(state)
    except Failure:
        return install_direct_plan(state, "规划子 Agent不可用，使用直接执行路径。")
    except Exception:
        return install_direct_plan(state, "规划子 Agent执行失败，使用直接执行路径。")
    finally:
        if model is not None:
            await model.client.close()
