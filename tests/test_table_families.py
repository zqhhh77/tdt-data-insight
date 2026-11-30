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
            autocommit = False

            def execution_options(self, **options):
                assert options == {"isolation_level": "AUTOCOMMIT"}
                self.autocommit = True
                return self

            def exec_driver_sql(self, statement, parameters):
                assert self.autocommit
                assert statement == "HELP %s"
                return SimpleNamespace(all=lambda: [(parameters[0], "LOAD_FILE", "N"), (parameters[0], "ABS", "N")])

            def execute(self, statement, parameters):
                assert self.autocommit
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
def test_family_fails_closed_when_missing_or_schema_drifted(rows, message, caplog):
    with pytest.raises(Failure) as error:
        service(rows).authorized_tables(policy(), threading.Event())
    assert error.value.code == 503 and message in error.value.message
    assert "tracking.track_list" in caplog.text and "访问权限" in caplog.text
    if rows:
        assert "recorded_at" in caplog.text


@pytest.mark.parametrize("columns", ["*", ["id", "name"]])
def test_missing_table_metadata_logs_the_configured_table(columns, caplog):
    query = service([])
    with pytest.raises(Failure, match="授权元数据不可用"):
        query.authorized_tables(policy(tables={"business": {"orders": columns}}, table_families={}))
    assert "table=business.orders visibleColumns=0" in caplog.text
    assert "访问权限" in caplog.text
    if columns != "*":
        assert "missingColumns=['id', 'name']" in caplog.text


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


def test_current_policy_filters_cached_tables_without_hiding_saved_objects():
    cached = {
        "tracking": {
            "orders": {"id": "int", "secret": "varchar"},
            "track202601": {"id": "int", "secret": "varchar"},
            "track202613": {"id": "int"},
            "removed": {"id": "int"},
        }
    }
    configured = Policy(
        tables={"tracking": {"orders": ["id"]}},
        table_families={"tracking": {"track": ["id"]}},
    )
    assert QueryService.current_authorized_tables(cached, configured) == {
        "tracking": {"orders": {"id": "int"}, "track202601": {"id": "int"}}
    }


def test_model_function_catalog_contains_mysql_names_accepted_by_validator():
    query = service([], [("orders", "id", "int")])
    configured = policy(tables={"a": {"orders": ["id"]}}, table_families={})
    metadata = query.metadata(configured)
    assert {"DATABASE", "SCHEMA", "SPACE", "REPEAT", "DATE_FORMAT"} <= set(metadata["allowedFunctions"])
    assert not {"TIME_TO_STR", "TS_OR_DS_TO_TIMESTAMP", "DATE_DIFF", "LOAD_FILE"} & set(metadata["allowedFunctions"])
    for expression in ("SPACE(3)", "DATABASE()", "SCHEMA()"):
        checked = validate(
            f"SELECT {expression} AS value FROM a.orders",
            {},
            metadata["tables"],
            native_functions=query.native_functions,
        )
        assert validate(checked, {}, metadata["tables"], native_functions=query.native_functions)
    fallback = query.model_metadata({"tables": metadata["tables"]}, configured)
    assert fallback["allowedFunctions"] == metadata["allowedFunctions"]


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


def test_policy_rejects_removed_tenant_field():
    with pytest.raises(ValidationError):
        Policy(tenant="removed")
