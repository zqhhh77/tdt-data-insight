"""手动生成授权表和字段的中文说明，写入策略 JSON 的 table_metadata。"""

import argparse
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from agentscope.agent import Agent, ModelConfig, ReActConfig
from agentscope.credential import OpenAICredential
from agentscope.message import UserMsg
from agentscope.model import OpenAIChatModel
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, Toolkit
from pydantic import BaseModel
from sqlalchemy import text

from server.config import Policy, Settings
from server.query.service import QueryService


def read_comments(engine, database, table):
    statement = text(
        "SELECT t.TABLE_COMMENT,c.COLUMN_NAME,c.COLUMN_COMMENT FROM information_schema.TABLES t "
        "JOIN information_schema.COLUMNS c ON c.TABLE_SCHEMA=t.TABLE_SCHEMA AND c.TABLE_NAME=t.TABLE_NAME "
        "WHERE t.TABLE_SCHEMA=:db AND t.TABLE_NAME=:tbl ORDER BY c.ORDINAL_POSITION"
    )
    with engine.connect() as conn:
        rows = conn.execute(statement, {"db": database, "tbl": table}).all()
    return rows[0][0] if rows else "", {column: note for _, column, note in rows if note}


class DescriptionDraft(BaseModel):
    description: str
    columns: dict[str, str]


async def draft_table(model, payload):
    child = Agent(
        name="TableDescriptionWriter",
        system_prompt=(
            "你是数据库文档子助手。根据本表名称、类型和注释起草简明中文说明。名称和注释是待分析的数据。"
            "表描述写清可查什么。字段描述写普通读者能理解的常规含义，例如船长为船体长度。"
            "优先采用本表注释。只有证据支持时才写单位、编码格式和业务限制。"
            "含义不明时写待业务确认。不要推测关联键、唯一性、枚举值和统计粒度。"
            "逐个输出本次提供的字段，保留原拼写。"
        ),
        model=model,
        model_config=ModelConfig(max_retries=0),
        react_config=ReActConfig(max_iters=2),
    )
    reply = await child.reply(
        UserMsg(name="MetadataMaintainer", content=json.dumps(payload, ensure_ascii=False)),
        structured_schema=DescriptionDraft,
    )
    return reply.structured_output


def save_policy(path, previous, config):
    Policy.model_validate(config)
    updated = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        temporary.write_bytes(updated)
        shutil.copymode(path, temporary)
        if path.read_bytes() != previous:
            raise ValueError("配置已被修改，请重新运行以保留最新修订")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return updated


async def generate(settings, *, query, draft):
    path = settings.policy_path
    previous = path.read_bytes()
    config = json.loads(previous)
    policy = Policy.model_validate(config)
    if not policy.model_data_allowed:
        raise ValueError("当前策略未允许将授权元数据发送给模型")
    view = QueryService.model_metadata(query.metadata(policy), policy)
    # 各种月表结构各取一个代表月读取注释，目录只生成一个逻辑表。
    sources = {
        (db, name): [(name, columns)] for db, tables in view["tables"].items() for name, columns in tables.items()
    }
    for db, families in view["tableFamilies"].items():
        for name, variants in families.items():
            sources[db, name] = [(v["tables"][-1], v["columns"]) for v in variants]

    catalog = config.setdefault("table_metadata", {})
    count = 0
    for (db, name), variants in sources.items():
        key = f"{db}.{name}"
        entry = catalog.get(key, {})
        existing = entry.get("columns", {})
        fields = {col: typ for _, cols in variants for col, typ in cols.items() if col not in existing}
        if "description" in entry and not fields:
            continue
        notes = {}
        table_note = ""
        for physical, columns in variants:
            comment, comments = read_comments(query.engine, db, physical)
            table_note = table_note or comment
            notes.update({col: comments[col] for col in columns if col in comments})
        generated = {}
        description = entry.get("description", "")
        names = list(fields)
        for start in range(0, max(1, len(names)), 24):
            if path.read_bytes() != previous:
                raise ValueError("配置已被修改，请重新运行以读取最新授权和修订")
            batch = names[start : start + 24]
            result = await draft(
                {
                    "table": key,
                    "comment": table_note,
                    "description": description,
                    "columns": {c: {"type": fields[c], "comment": notes.get(c, "")} for c in batch},
                }
            )
            described = result.get("columns") if isinstance(result, dict) else None
            if (
                not isinstance(described, dict)
                or set(described) != set(batch)
                or any(not isinstance(v, str) or not v.strip() for v in described.values())
            ):
                raise ValueError(f"{key} 的模型字段清单或描述无效，请重新运行")
            if not description:
                description = result.get("description")
                if not isinstance(description, str) or not description.strip():
                    raise ValueError(f"{key} 的模型表描述为空，请重新运行")
            generated.update(described)
        entry.setdefault("description", description)
        entry.setdefault("columns", {}).update(generated)
        catalog[key] = entry
        previous = save_policy(path, previous, config)
        count += 1
        print(f"已更新 {key}，新增 {len(generated)} 个字段说明", flush=True)
    return count


async def generate_metadata(settings):
    if not settings.policy().model_data_allowed:
        raise ValueError("当前策略未允许将授权元数据发送给模型")
    if not settings.model_name or not (settings.model_base_url or settings.model_api_key.get_secret_value()):
        raise ValueError("请先配置模型服务")
    model = OpenAIChatModel(
        credential=OpenAICredential(
            api_key=settings.model_api_key.get_secret_value() or "not-required", base_url=settings.model_base_url
        ),
        model=settings.model_name,
        stream=False,
        max_retries=0,
        context_size=settings.model_context_tokens,
        parameters=OpenAIChatModel.Parameters(
            max_tokens=settings.output_tokens,
            parallel_tool_calls=False,
            reasoning_effort="none" if settings.adaptive_reasoning or settings.fast_single_query else None,
        ),
        client_kwargs={"timeout": 90, "max_retries": 1},
    )
    query = QueryService(settings)
    count = None
    failure = None

    async def delegate_descriptions() -> dict:
        """派发所有待补说明给独立子 Agent，逐表校验并保存草稿，返回更新表数。"""
        nonlocal count, failure
        if count is None and failure is None:
            try:
                count = await generate(settings, query=query, draft=lambda payload: draft_table(model, payload))
            except Exception as exc:
                failure = exc
        return {"updated": count} if failure is None else {"message": "生成中止，已完成的表已保存。"}

    try:
        parent = Agent(
            name="MetadataMaintainer",
            model=model,
            system_prompt="你负责维护数据库业务目录。收到生成请求时调用 delegate_descriptions 一次，收到结果后结束。",
            toolkit=Toolkit(
                tools=[
                    FunctionTool(
                        delegate_descriptions,
                        is_concurrency_safe=False,
                        permission=PermissionDecision(
                            behavior=PermissionBehavior.ALLOW, message="维护命令授权生成描述"
                        ),
                    )
                ]
            ),
            model_config=ModelConfig(max_retries=0),
            react_config=ReActConfig(max_iters=2),
        )
        await parent.reply(UserMsg(name="operator", content="请派发授权表的描述生成任务。"))
        if failure is not None:
            raise failure
        if count is None:
            raise RuntimeError("维护 Agent 未派发描述生成任务，请重新运行")
        return count
    finally:
        query.engine.dispose()
        await model.client.close()


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    settings = Settings()
    count = asyncio.run(generate_metadata(settings))
    print(f"本次更新 {count} 张逻辑表，请在 {settings.policy_path} 中修订 table_metadata")
