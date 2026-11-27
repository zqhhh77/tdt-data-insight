import json
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

import generate_table_metadata as metadata_draft
from server.agent.runtime import Runtime
from server.config import Policy, Settings
from server.query.policy import validate


async def test_catalog_select_by_meaning_expand_and_join_without_relation():
    tables = {"filings": ["recordtime", "ship_name"], "ships": ["name", "kind"]}
    tables.update({f"unrelated_{i}": ["id"] for i in range(100)})
    policy = Policy(
        policy_version="1",
        tables={"port": tables},
        table_metadata={
            "port.filings": {
                "description": "渔船办理进出港手续",
                "columns": {"recordtime": "报备时间", "private": "私有"},
            },
            "port.ships": {"description": "渔船档案"},
            "other.private": {"description": "不可见"},
        },
    )
    query = Mock()
    physical = {"port": {name: dict.fromkeys(cols, "varchar") for name, cols in tables.items()}}
    query.metadata.return_value = {"tables": physical}
    runtime = Runtime(Settings(_env_file=None), Mock(), query, None, {"id": "a"}, Event())
    runtime.guard = Mock(return_value=({}, policy))
    catalog = await runtime.discover_metadata()
    assert len(catalog["catalog"]) == 102
    assert catalog["catalog"]["port.filings"] == "渔船办理进出港手续"
    assert "recordtime" not in str(catalog) and "other.private" not in str(catalog)
    query.metadata.assert_not_called()
    detail = await runtime.discover_metadata(tables=["port.filings"])
    assert list(detail["tables"]["port"]) == ["filings"]
    assert detail["tableMetadata"]["port.filings"]["columns"] == {"recordtime": "报备时间"}
    assert "port.ships" in (await runtime.discover_metadata(tables=["port.ships"]))["tableMetadata"]
    assert "message" in await runtime.discover_metadata(tables=["other.private"])
    assert validate(
        "SELECT s.kind FROM port.filings f JOIN port.ships s ON f.ship_name=s.name", {}, runtime.authorized_tables
    )
    query.metadata.assert_called_once()


async def test_generate_resumes_preserves_edits_and_only_sends_authorized_fields(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    raw = {
        "policy_version": "1",
        "model_data_allowed": True,
        "tables": {"db": {"reports": ["id", "recordtime"]}},
        "table_families": {"db": {"track": ["x"]}},
        "table_metadata": {"db.reports": {"description": "人工口径", "columns": {"recordtime": "报备时间"}}},
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    settings = Settings(_env_file=None, policy_path=path)
    query = Mock()
    query.metadata.return_value = {
        "tables": {
            "db": {
                "reports": {"id": "int", "recordtime": "datetime"},
                "track202601": {"x": "int"},
                "track202602": {"x": "int"},
            }
        }
    }
    monkeypatch.setattr(metadata_draft, "read_comments", lambda *args: ("表注释", {"secret": "私有", "id": "编号"}))
    calls = []

    async def draft(payload):
        calls.append(payload)
        if payload["table"] == "db.track":
            raise ValueError("模拟中断")
        return {"description": "模型初稿", "columns": {"id": "编号"}}

    with pytest.raises(ValueError, match="模拟中断"):
        await metadata_draft.generate(settings, query=query, draft=draft)
    assert calls[0]["columns"] == {"id": {"type": "int", "comment": "编号"}}
    assert "私有" not in str(calls)
    assert settings.policy().table_metadata["db.reports"].model_dump() == {
        "description": "人工口径",
        "columns": {"recordtime": "报备时间", "id": "编号"},
        "relations": [],
    }
    assert settings.policy().fingerprint() == Policy.model_validate(raw).fingerprint()
    draft = AsyncMock(return_value={"description": "轨迹", "columns": {"x": "经度"}})
    assert await metadata_draft.generate(settings, query=query, draft=draft) == 1
    assert await metadata_draft.generate(settings, query=query, draft=draft) == 0
    draft.assert_called_once()


async def test_generate_keeps_concurrent_business_edit(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    raw = {"policy_version": "1", "model_data_allowed": True, "tables": {"db": {"a": ["id"]}}}
    path.write_text(json.dumps(raw), encoding="utf-8")
    settings = Settings(_env_file=None, policy_path=path)
    query = Mock()
    query.metadata.return_value = {"tables": {"db": {"a": {"id": "int"}}}}
    monkeypatch.setattr(metadata_draft, "read_comments", lambda *args: ("", {}))

    async def draft(payload):
        raw["context"] = "人工修改"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return {"description": "表", "columns": {"id": "编号"}}

    with pytest.raises(ValueError, match="配置已被修改"):
        await metadata_draft.generate(settings, query=query, draft=draft)
    assert json.loads(path.read_bytes()) == raw
