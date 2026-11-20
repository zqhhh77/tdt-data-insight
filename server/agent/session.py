import json

from agentscope.message import AssistantMsg, UserMsg
from agentscope.state import AgentState

from ..tasks.store import user_message


def conversation_user(task_id, text, answer_number=0):
    message = user_message(task_id, text, answer_number)
    return UserMsg(name="user", content=message["text"], id=message["id"])


def restore_conversation(store, report, owner, policy):
    definition = json.loads(report["definition"])
    if "agentState" in definition:
        return AgentState.model_validate(definition["agentState"])

    version = report["version"]
    turns = store.completed_report_tasks(report["report_id"], owner, policy, version)
    state = AgentState(session_id=definition.get("sessionId", report["report_id"]))
    history = []
    while version in turns:
        task = turns[version]
        payload = json.loads(task["payload"])
        if task["kind"] in {"generate", "revision"} and "instruction" in payload:
            history.append((task["id"], [payload["instruction"], *payload.get("answers", [])]))
        parent = payload.get("baseVersion")
        if not isinstance(parent, int) or not 0 < parent < version:
            break
        version = parent
    for task_id, messages in reversed(history):
        state.context.extend(conversation_user(task_id, text, index) for index, text in enumerate(messages))
        state.context.append(AssistantMsg(name="TDT", content="已生成报表版本。", id=f"{task_id}-assistant"))
    return state


def conversation_checkpoint(state, reply):
    # Keep the user dialogue portable across tasks whose tool calls use different datasets.
    assistant = AssistantMsg(name="TDT", content=reply)
    return AgentState(session_id=state.session_id, context=[*state.context, assistant]).model_dump(mode="json")


def assistant_message(checkpoint, kind):
    message = checkpoint["context"][-1]
    return dict(id=message["id"], role="assistant", kind=kind, text=message["content"][0]["text"])
