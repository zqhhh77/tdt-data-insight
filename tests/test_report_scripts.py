import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime

import pytest

from server.config import Failure, Policy, Settings
from server.contracts import Refresh
from server.query.policy import validate
from server.reports.refresh import filter_choices, refresh_options, refresh_parameters
from server.reports.scripts import build_query, execute_script, sample_trials, script_definition
from server.tasks.store import Store

POLICY = Policy(tables={"main": {"visits": ["port", "kind"]}}, policy_version="test")
FILTERS = {
    "ports": {"type": "string", "label": "港口", "multiple": True, "default": []},
    "kind": {"type": "string", "label": "船型", "default": None},
}
SCRIPT = """
def build_query(filters, available_tables):
    assert 'visits' in available_tables['main']
    sql = 'SELECT port, kind FROM main.visits'
    conditions, params = [], {}
    ports = filters['ports']
    if ports:
        keys = ['ports_' + str(i) for i in range(len(ports))]
        conditions.append('port IN (' + ','.join(':' + key for key in keys) + ')')
        params.update(dict(zip(keys, ports)))
    if filters['kind'] is not None:
        params['kind'] = filters['kind']
        conditions.append('kind = :kind')
    if conditions:
        sql += ' WHERE ' + ' AND '.join(conditions)
    return {'sql': sql, 'parameters': params}
"""


class LocalQuery:
    def execute(self, sql, params, policy, cancelled, progress, tables):
        sql = validate(sql, params, tables)
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE visits(port TEXT, kind TEXT)")
            conn.executemany("INSERT INTO visits VALUES (?,?)", [("东港", "货船"), ("西港", "渔船"), ("南港", "货船")])
            rows = [dict(row) for row in conn.execute(sql, params)]
        return dict(
            sql=sql,
            columns={"port": "string", "kind": "string"},
            rows=rows,
            datasetId="result",
            returnedRows=len(rows),
            truncated=False,
            generatedAt="2026-11-19T12:00:00+08:00",
            queryRef="ref",
        )


def run(data, values, script=SCRIPT):
    return execute_script(script, data, values, POLICY.tables, LocalQuery(), POLICY, threading.Event())


def test_filter_layout_uses_report_fields_and_refreshes_all_targets():
    data = run(script_definition(SCRIPT, FILTERS, [], "fixed"), {"ports": [], "kind": None})
    summary = dict(data, datasetId="summary", filterSources={"kind": {"scriptPath": "choices.py"}})
    definition = dict(dataset=data, datasets={"summary": summary})
    assert "controls" not in refresh_options(definition)
    definition["filterLayout"] = {"controls": {"kind": "searchSelect", "ports": "hidden"}, "only": False}
    options = refresh_options(definition)
    assert not options["onlyControls"]
    assert options["controls"] == [
        dict(parameter="kind", widget="searchSelect", datasetId="summary", targets=["result", "summary"]),
        dict(parameter="ports", widget="hidden", datasetId="result", targets=["result", "summary"]),
    ]
    params = refresh_parameters(definition, {"filters": {"summary": {"kind": "货船"}}}, datetime.now(), {})
    assert params["result"] == params["summary"] == {"kind": "货船", "ports": []}
    definition["filterLayout"] = {"controls": {"ports": "input"}, "only": True}
    assert refresh_options(definition)["controls"][0]["parameter"] == "ports"
    definition["filterLayout"]["controls"]["ports"] = "select"
    with pytest.raises(Failure, match="缺少下拉候选来源"):
        refresh_options(definition)


@pytest.fixture
def files(tmp_path):
    store = Store.__new__(Store)
    store.settings = Settings(_env_file=None, report_dir=tmp_path)
    return store


def test_script_paths_survive_revisions_and_detect_missing_or_changed_files(files):
    source = SCRIPT.replace("\n", "\r\n")
    old = {
        "queryVersion": 2,
        "script": source,
        "filterSources": {"ports": {"script": source}},
        "rows": [{"script": "业务字段"}],
    }
    saved = files.dataset_scripts(old)
    path = saved["scriptPath"]
    assert saved["filterSources"]["ports"] == {"scriptPath": path}
    assert saved["rows"] == old["rows"] and files.dataset_scripts(saved, load=True) == old
    assert files.save_script(source) == path and len(list((files.settings.report_dir / "scripts").iterdir())) == 1
    assert files.save_script(source + "\r\n") != path and files.read_script(path) == source
    files.report_path(path).write_bytes(b"changed")
    with pytest.raises(Failure, match="校验失败"):
        files.read_script(path)
    files.report_path(path).unlink()
    with pytest.raises(Failure, match="暂不可用"):
        files.dataset_scripts(saved)
    with pytest.raises(Failure, match="路径"):
        files.read_script("../test.py")


def test_migration_converts_primary_additional_and_choice_scripts(files):
    from contextlib import nullcontext
    from unittest.mock import Mock

    old = {"datasetId": "d", "script": SCRIPT, "filterSources": {"ports": {"script": SCRIPT + "\n"}}}
    records = {
        "datasets": {"id": "d", "definition": json.dumps(old)},
        "versions": {
            "report_id": "r",
            "version": 1,
            "definition": json.dumps({"dataset": old, "datasets": {"e": old}}),
        },
    }
    updates = []

    def execute(sql, args):
        table = "datasets" if "FROM datasets " in sql or sql.startswith("UPDATE datasets ") else "versions"
        record = records[table]
        if sql.startswith("SELECT"):
            result = Mock()
            result.mappings.return_value.all.return_value = [record] if '"script":' in record["definition"] else []
            return result
        assert sql.startswith("UPDATE ") and args[1:] == (("d",) if table == "datasets" else ("r", 1))
        assert '"script":' not in args[0] and "def build_query" not in args[0]
        record["definition"] = args[0]
        updates.append(table)

    db = Mock()
    db.exec_driver_sql.side_effect = execute
    files.engine = Mock()
    files.engine.begin.side_effect = lambda: nullcontext(db)
    files.migrate_inline_scripts()
    files.migrate_inline_scripts()
    assert updates == ["datasets", "versions"]
    saved = json.loads(records["versions"]["definition"])
    for data in [saved["dataset"], saved["datasets"]["e"], json.loads(records["datasets"]["definition"])]:
        assert files.dataset_scripts(data, load=True) == old


def test_sandbox_refresh_uses_inputs_not_saved_sql_and_preserves_other_filters():
    data = script_definition(SCRIPT, FILTERS, [], "fixed")
    first = run(data, data["parameters"])
    assert first["returnedRows"] == 3 and "sql" not in first and first["queryVersion"] == 2
    (options,) = refresh_options({"dataset": first})["datasets"]
    assert options["fields"]["ports"]["multiple"] and options["parameters"]["kind"] is None
    changes = {"ports": ["东港", "西港"], "kind": "货船"}
    for change, expected in [
        (changes, ["东港"]),
        ({"kind": None}, ["东港", "西港"]),
        ({"ports": []}, ["东港", "西港", "南港"]),
    ]:
        body = Refresh(baseVersion=1, idempotencyKey="test-key", filters={"result": change})
        values = refresh_parameters({"dataset": first}, body.model_dump(exclude_none=True), datetime.now(), {})[
            "result"
        ]
        first = run(first, values)
        assert [row["port"] for row in first["rows"]] == expected
    with pytest.raises(Failure, match="类型"):
        refresh_parameters({"dataset": first}, {"filters": {"result": {"ports": [1]}}}, datetime.now(), {})
    with pytest.raises(Failure, match="绑定"):
        run(
            first,
            {"ports": [], "kind": "货船"},
            SCRIPT.replace("params['kind'] = filters['kind']", "params['kind'] = '其他'"),
        )


@pytest.mark.parametrize(
    "body",
    [
        "open('pyproject.toml').read()",
        "import socket",
        "import os\n    os.getenv('PATH')",
        "while True: pass",
        "a = [0] * 100000000",
    ],
)
def test_script_isolation_and_resource_limits(body):
    with pytest.raises(Failure, match="脚本"):
        build_query("def build_query(filters, available_tables):\n    " + body, {}, {})


def test_choice_script_queries_current_authorized_tables_and_binds_search(files):
    source = "def build_query(filters, available_tables):\n    return {'sql':'SELECT port AS value, port AS label FROM main.visits','parameters':{}}"
    data = files.dataset_scripts(
        dict(datasetId="d", filterLabels={"ports": "港口"}, filterSources={"ports": {"script": source}})
    )
    assert set(data["filterSources"]["ports"]) == {"scriptPath"}
    calls = []

    def execute(sql, binds):
        calls.append((validate(sql, binds, POLICY.tables), binds))
        return {"rows": [{"value": "东港", "label": "东港"}]}

    rows = filter_choices(
        {"dataset": data},
        "d",
        "ports",
        "东",
        execute,
        lambda s: build_query(files.read_script(s["scriptPath"]), {}, POLICY.tables),
        tables=POLICY.tables,
    )
    assert rows[0]["value"] == "东港" and calls[0][1] == {"filter_search": "%东%"}


@pytest.mark.parametrize("sql", [
    "SELECT 1 AS value, port AS label FROM main.visits",
    "SELECT port AS value, CASE WHEN port IS NULL THEN 1 ELSE 2 END AS label FROM main.visits",
    "SELECT x AS value, port AS label FROM (SELECT 1 AS x, port FROM main.visits) d",
    "SELECT port AS value, port AS label FROM main.visits UNION ALL SELECT 1, 2 FROM main.visits",
])
def test_guessed_dropdown_values_are_rejected_before_query(sql):
    source = {"sql": sql, "parameters": {}}
    dataset = dict(datasetId="d", filterLabels={"kind": "类别"}, filterSources={"kind": source})
    with pytest.raises(Failure, match="实际字段"):
        filter_choices({"dataset": dataset}, "d", "kind", "", lambda *_: pytest.fail("不应查库"),
                       tables=POLICY.tables)


def test_dropdown_uses_real_dictionary_labels_through_join_and_cte():
    from server.reports.refresh import validate_choice_columns

    validate_choice_columns(
        "WITH ports AS (SELECT DISTINCT v.code, TRIM(p.name) AS title FROM main.visits v "
        "JOIN main.ports p ON p.code = v.code) SELECT code AS value, title AS label FROM ports",
        {"main": {"visits": ["code"], "ports": ["code", "name"]}},
    )


@pytest.mark.parametrize(("options", "expected_binds"), [
    ({}, [{}]),
    ({"trials": [{}, {"ports": ["西港"]}, {"ports": ["西港"]}]}, [{}, {"ports_0": "西港"}]),
    ({"trials": [{"ports": ["西港", "东港"], "kind": "渔船"}]},
     [{}, {"ports_0": "西港", "ports_1": "东港", "kind": "渔船"}]),
    ({"trials": [{"ports": [port], "kind": kind} for port in ("西港", "东港", "南港", "北港")
                 for kind in ("渔船", "货船", "客船")]},
     [{}, {"ports_0": "西港", "kind": "渔船"}, {"ports_0": "东港", "kind": "货船"}]),
])
def test_trial_tool_executes_requested_cases_and_registers_only_default(files, options, expected_binds):
    import asyncio
    from contextlib import nullcontext
    from unittest.mock import Mock

    from server.agent.runtime import Runtime
    from server.reports.service import ReportService

    store, db = files, Mock()
    store.db = lambda *args: nullcontext(db)
    store.guard = Mock(return_value=({"kind": "generate", "payload": '{"categoryId":"c"}', "owner": "test", "scope": "test"}, POLICY))
    store.progress = Mock()
    store.next_version = Mock(return_value=1)
    store.event = Mock()
    task = {"id": "t", "created": 0}
    query = Mock(wraps=LocalQuery())
    runtime = Runtime(files.settings, store, query, ReportService(store), task, threading.Event())
    runtime.discovered, runtime.authorized_tables = True, POLICY.tables
    assert "trials" not in runtime.wrap(runtime.trial_report_script).input_schema["required"]
    query.execute.side_effect = Failure("查询需要调整")
    for _ in range(3):
        attempt = asyncio.run(runtime.trial_report_script(SCRIPT, FILTERS, **options))
        assert attempt == {"message": "脚本试跑第1组失败：查询需要调整"}
    assert not runtime.datasets
    query.reset_mock(side_effect=True)
    result = asyncio.run(runtime.trial_report_script(SCRIPT, FILTERS, **options))
    assert [call.args[1] for call in query.execute.call_args_list] == expected_binds
    assert result["returnedRows"] == 3 and result["previewComplete"]
    assert runtime.datasets[result["datasetId"]]["parameters"] == {"ports": [], "kind": None}
    saved = json.loads(db.exec_driver_sql.call_args.args[1][2])
    assert "script" not in saved and store.read_script(saved["scriptPath"]) == SCRIPT
    repeat = asyncio.run(runtime.trial_report_script(SCRIPT, FILTERS, **options))
    assert repeat["datasetId"] == result["datasetId"] and query.execute.call_count == len(expected_binds)
    schema = runtime.wrap(runtime.publish_html_report).input_schema
    item_ref = schema["properties"]["blocks"]["items"]["$ref"].split("/")[-1]
    assert "kind" in schema["$defs"][item_ref]["required"]
    published = asyncio.run(
        runtime.publish_html_report(
            result["datasetId"], [{"kind": "table"}], "汇总港口船型记录", {"port": "港口", "kind": "船型"}
        )
    )
    assert published["version"] == 1
    version = next(
        params[2] for (sql, params), _ in db.exec_driver_sql.call_args_list if sql.startswith("INSERT INTO versions")
    )
    assert "def build_query" not in version
    assert json.loads(version)["dataset"]["scriptPath"] == saved["scriptPath"]


async def test_publish_parameterized_query_reuses_rows_after_layout_correction(files):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from server.agent.runtime import Runtime

    db, reports = Mock(), Mock()
    files.db = lambda *args: nullcontext(db)
    files.guard = Mock(return_value=({}, POLICY))
    files.progress = Mock()
    query = Mock(wraps=LocalQuery())
    runtime = Runtime(files.settings, files, query, reports, {"id": "t", "created": 0}, threading.Event())
    runtime.discovered, runtime.authorized_tables = True, POLICY.tables
    sql = "SELECT port, kind FROM main.visits WHERE kind = :kind"
    args = dict(query=sql, filters={"kind": FILTERS["kind"] | {"default": "渔船"}},
                trials=[{"kind": "货船"}], blocks=[{"kind": "table"}])
    rejected = await runtime.publish_query_report(**args, columnLabels={})
    assert "中文展示名称" in rejected["message"] and rejected["datasetId"] in runtime.datasets
    reports.publish.assert_not_called()
    reports.publish.return_value = {"reportId": "r", "version": 1}
    assert await runtime.publish_query_report(**args, columnLabels={"port": "港口", "kind": "船型"}) == reports.publish.return_value
    assert query.execute.call_count == 2
    published = reports.publish.call_args.args[1]
    assert published["rows"] == [{"port": "西港", "kind": "渔船"}] and "sql" not in published
    assert sql in files.read_script(published["scriptPath"])


@pytest.mark.parametrize(("mode", "expected_bounds"), [
    ("fixed", None),
    ({"kind": "rolling", "unit": "day", "count": 7}, ["start", "end"]),
])
async def test_manual_date_pickers_and_rolling_windows_use_their_own_query_rules(mode, expected_bounds):
    from unittest.mock import AsyncMock

    from server.agent.runtime import Runtime

    runtime = Runtime(None, None, None, None, {"id": "t"}, threading.Event())
    runtime.trial_report_script = AsyncMock(return_value={"message": "请先发现元数据"})
    await runtime.publish_query_report("SELECT ts FROM main.visits", {}, [{"kind": "table"}], {"ts": "日期"},
                                       timeBounds=["start", "end"], timeRange=mode)
    assert runtime.trial_report_script.await_args.args[3:] == (expected_bounds, mode)


def test_date_samples_include_default_and_distinct_single_and_cross_month_ranges():
    default = {"start": "2026-10-01", "end": "2026-10-10"}
    candidates = [dict(default, end=end) for end in (
        "2026-11-01", "2026-10-25", "2026-11-15", "2026-11-20", "2026-11-30",
    )]
    cases = sample_trials(default, candidates, [], ["start", "end"])
    assert cases == [default, candidates[0], candidates[2], candidates[3]]
    assert not sample_trials(default, candidates, cases, ["start", "end"])


def test_month_range_resolves_fresh_tables_and_rejects_missing_month():
    script = """
def build_query(filters, available_tables):
    lo = filters['start'][:7].replace('-', '')
    hi = filters['end'][:7].replace('-', '')
    refs = [t for t in available_tables['main'] if lo <= t[-6:] <= hi]
    return {'sql':' UNION ALL '.join('SELECT ts FROM main.'+t+' WHERE ts >= :start AND ts < :end' for t in refs),
            'parameters':filters}
"""
    spec = {"label": "开始时间", "type": "date", "required": True, "default": "2026-10-01"}
    data = script_definition(
        script, {"start": spec, "end": spec | {"label": "结束时间", "default": "2026-10-25"}}, ["start", "end"], "fixed"
    )
    tables = {"main": {"visits202610": ["ts"], "visits202611": ["ts"]}}
    policy = Policy(table_families={"main": {"visits": "*"}}, policy_version="test")

    class Monthly:
        def execute(self, sql, params, *args):
            with closing(sqlite3.connect(":memory:")) as db:
                for name in tables["main"]:
                    db.execute(f"CREATE TABLE {name}(ts TEXT)")
                    db.execute(f"INSERT INTO {name} VALUES (?)", ("2026-" + name[-2:] + "-03",))
                rows = db.execute(validate(sql, params, tables), params).fetchall()
            return dict(sql=sql, datasetId="d", columns={"ts": "date"}, rows=rows)

    first = execute_script(script, data, data["parameters"], tables, Monthly(), policy, threading.Event())
    assert first["rows"] == [("2026-10-03",)]
    values = refresh_parameters(
        {"dataset": first}, {"filters": {"d": {"end": "2026-11-15"}}}, datetime.now(), policy.table_families
    )["d"]
    second = execute_script(script, first, values, tables, Monthly(), policy, threading.Event())
    assert second["rows"] == [("2026-10-03",), ("2026-11-03",)]
    with pytest.raises(Failure, match="月分表"):
        execute_script(script, first, values, {"main": {"visits202610": ["ts"]}}, Monthly(), policy, threading.Event())


async def test_worker_refresh_uses_stored_script_without_model(files):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from server.config import Settings
    from server.tasks.worker import execute

    data = script_definition(SCRIPT, FILTERS, [], "fixed")
    original = run(data, data["parameters"]) | {"scriptPath": files.save_script(SCRIPT)}
    store, reports, db = files, Mock(), Mock()
    store.db = lambda *args: nullcontext(db)
    store.progress = Mock()
    store.finish = Mock()
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = {"status": "running", "cancel": False}
    store.guard = Mock(return_value=({}, POLICY))
    layout = {"controls": {"kind": "input"}, "only": True}
    store.report_snapshot = Mock(
        return_value={
            "version": 1,
            "definition": json.dumps({"dataset": original, "blocks": [{"kind": "table"}], "filterLayout": layout}),
        }
    )
    query = LocalQuery()
    query.authorized_tables = Mock(return_value=POLICY.tables)
    task = dict(
        kind="refresh",
        id="t",
        created=0,
        owner="owner",
        budget_usage="{}",
        payload=json.dumps({"reportId": "r", "baseVersion": 1, "filters": {"result": {"kind": "渔船"}}}),
    )
    await execute(Settings(_env_file=None), store, query, reports, task, model=object())
    reports.publish.assert_called_once()
    assert reports.publish.call_args.kwargs["filter_layout"] == layout
    fresh = reports.publish.call_args.args[1]
    assert fresh["rows"] == [{"port": "西港", "kind": "渔船"}] and fresh["scriptPath"] == original["scriptPath"]
    assert "sql" not in fresh and "script" not in fresh
