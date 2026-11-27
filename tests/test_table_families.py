import hashlib
import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from server.config import Failure, Policy, Settings
from server.query.policy import validate
from server.query.service import QueryService


def policy(**overrides):
    values = dict(
        policy_version="1",
        table_families={"tracking": {"track_list": ["id", "recorded_at"]}},
    )
    return Policy(**(values | overrides))


class MetadataEngine:
    def __init__(self, rows, exact_rows=None):
        self.rows = rows
        self.exact_rows = exact_rows or []
        self.calls = []

    @contextmanager
    def connect(self):
        engine = self

        class Connection:
            def exec_driver_sql(self, statement, parameters):
                assert statement == "HELP %s"
                return SimpleNamespace(all=lambda: [(parameters[0], "LOAD_FILE", "N"), (parameters[0], "ABS", "N")])

            def execute(self, statement, parameters):
                sql = str(statement)
                engine.calls.append((sql, parameters))
                rows = engine.rows if "prefix" in parameters else engine.exact_rows
                return SimpleNamespace(all=lambda: rows)

        yield Connection()


def service(rows, exact_rows=None):
    query = object.__new__(QueryService)
    query.settings = Settings(_env_file=None)
    query.native_functions = None
    query.engine = MetadataEngine(rows, exact_rows)
    return query


def test_family_discovers_only_strict_year_month_names_and_common_columns():
    query = service(
        [
            ("track_list202409", "id", "bigint"),
            ("track_list202409", "recorded_at", "datetime"),
            ("track_list202410", "id", "bigint"),
            ("track_list202410", "recorded_at", "datetime"),
            ("track_list202413", "id", "bigint"),
            ("track_list202409_backup", "id", "bigint"),
            ("TRACK_LIST202411", "id", "bigint"),
        ]
    )
    tables = query.authorized_tables(policy(), threading.Event())
    assert tables == {
        "tracking": {
            "track_list202409": {"id": "bigint", "recorded_at": "datetime"},
            "track_list202410": {"id": "bigint", "recorded_at": "datetime"},
        }
    }
    assert query.engine.calls[0][1] == {
        "db": "tracking",
        "prefix": "track_list",
        "prefix_length": 10,
        "name_length": 16,
    }
    assert validate(
        "SELECT id FROM tracking.track_list202409 UNION ALL SELECT id FROM tracking.track_list202410",
        {},
        tables,
    )
    with pytest.raises(Failure):
        validate("SELECT id FROM tracking.track_list202411", {}, tables)


def test_star_rule_discovers_all_visible_fields_without_per_column_configuration():
    query = service(
        [
            ("track_list202409", "id", "bigint"),
            ("track_list202409", "recorded_at", "datetime"),
            ("track_list202409", "longitude", "decimal"),
            ("track_list202410", "id", "bigint"),
            ("track_list202410", "recorded_at", "datetime"),
            ("track_list202410", "latitude", "decimal"),
        ]
    )
    configured = policy(table_families={"tracking": {"track_list": "*"}})
    tables = query.authorized_tables(configured, threading.Event())
    assert tables["tracking"]["track_list202409"] == {
        "id": "bigint",
        "recorded_at": "datetime",
        "longitude": "decimal",
    }
    assert tables["tracking"]["track_list202410"] == {
        "id": "bigint",
        "recorded_at": "datetime",
        "latitude": "decimal",
    }
    metadata = query.model_metadata({"tables": tables}, configured)
    assert metadata["tables"] == {"tracking": {}}
    assert metadata["tableFamilies"]["tracking"]["track_list"] == [
        {"tables": [name], "columns": columns} for name, columns in tables["tracking"].items()
    ]
    assert validate("SELECT longitude FROM tracking.track_list202409", {}, tables)
    with pytest.raises(Failure):
        validate("SELECT longitude FROM tracking.track_list202410", {}, tables)


def test_star_rule_also_discovers_all_fields_for_exact_tables():
    query = service([], [("vessel", "id", "bigint"), ("vessel", "payload", "json")])
    configured = policy(tables={"tracking": {"vessel": "*"}}, table_families={})
    assert query.authorized_tables(configured, threading.Event()) == {
        "tracking": {"vessel": {"id": "bigint", "payload": "json"}}
    }


@pytest.mark.parametrize(
    "rows,message",
    [
        ([], "未发现符合表族命名规则的月分表"),
        ([("track_list202409", "id", "bigint")], "月分表字段与授权配置不一致"),
    ],
)
def test_family_fails_closed_when_missing_or_schema_drifted(rows, message):
    with pytest.raises(Failure) as error:
        service(rows).authorized_tables(policy(), threading.Event())
    assert error.value.code == 503 and message in error.value.message


def test_exact_table_rule_overrides_family_columns_for_same_table():
    query = service(
        [
            ("track_list202409", "id", "bigint"),
            ("track_list202409", "recorded_at", "datetime"),
        ],
        [("track_list202409", "id", "bigint"), ("track_list202409", "recorded_at", "datetime")],
    )
    configured = policy(tables={"tracking": {"track_list202409": ["id"]}})
    # The fake returns rows for both metadata queries. Exact metadata only consumes configured columns.
    tables = query.authorized_tables(configured, threading.Event())
    assert tables["tracking"]["track_list202409"] == {"id": "bigint"}
    metadata = query.model_metadata({"tables": tables}, configured)
    assert metadata["tables"] == tables and metadata["tableFamilies"] == {}
    assert {"COUNT", "GROUP_CONCAT"} <= set(metadata["allowedFunctions"])
    assert "LOAD_FILE" not in query.native_functions


@pytest.mark.parametrize(
    "kwargs",
    [
        {"table_families": {"tracking": {"track-list": ["id"]}}},
        {"table_families": {"tracking": {"track_list": []}}},
        {"table_families": {"tracking": {"track_list": ["id", "id"]}}},
        {"table_families": {"tracking": {"track_list": ["bad-column"]}}},
        {"table_families": {"tracking": {"track_list": "all"}}},
    ],
)
def test_family_configuration_rejects_ambiguous_or_invalid_identifiers(kwargs):
    with pytest.raises(ValidationError):
        policy(**kwargs)


def test_empty_family_configuration_keeps_existing_policy_fingerprint():
    configured = Policy(
        policy_version="1",
        tables={"a": {"orders": ["id"]}},
    )
    previous = {
        "policy_version": "1",
        "tables": {"a": {"orders": ["id"]}},
        "download": False,
        "model_data_allowed": False,
        "context": "",
    }
    assert configured.fingerprint() == hashlib.sha256(json.dumps(previous, sort_keys=True).encode()).hexdigest()


def test_policy_rejects_removed_tenant_field():
    with pytest.raises(ValidationError):
        Policy(policy_version="1", tenant="removed")
