import json
import sqlite3
import threading
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from agentscope.state import AgentState, Task
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from server.agent.runtime import Runtime
from server.api.app import create_app
from server.config import Failure, Policy, Settings
from server.query.policy import validate
from server.reports.refresh import refresh_options, refresh_parameters
from server.reports.scripts import execute_saved, script_definition
from server.reports.service import ReportService, public_snapshot
from server.reports.sql import prepare_sql
from server.security.auth import authenticate
from server.tasks.store import Store, uid


@pytest.mark.parametrize("errno", [4012, 6002])
def test_publication_surfaces_commit_error_without_recovering_or_retrying(errno, monkeypatch):
    store, db = Mock(), Mock()
    store.settings = Settings(_env_file=None)
    store.guard.return_value = (
        {"kind": "generate", "owner": "u", "payload": '{"categoryId":"c"}'},
        Policy(),
    )
    store.next_version.return_value = 1
    store.dataset_scripts.side_effect = lambda value: value
    error = OperationalError(None, None, RuntimeError(errno, "Transaction failed"))

    @contextmanager
    def connection(write=False, *, scheduler=False):
        yield db
        if write or scheduler:
            raise error

    store.db.side_effect = connection
    monkeypatch.setattr("server.reports.service.refresh_options", lambda *_: {})
    monkeypatch.setattr("server.reports.service.public_snapshot", lambda *_: {})
    reports = ReportService(store)
    with pytest.raises(OperationalError) as raised:
        reports.publish("task", {"columns": {}}, [])

    assert raised.value is error
    store.engine.dispose.assert_not_called()
    assert store.db.call_count == 2
    writes = [call for call in db.exec_driver_sql.call_args_list if call.args[0].startswith("INSERT INTO versions")]
    assert len(writes) == 1
    assert not any("JOIN versions" in call.args[0] for call in db.exec_driver_sql.call_args_list)


def test_sql_parameter_errors_identify_missing_and_unused_names():
    with pytest.raises(Failure, match="缺少绑定值的参数：expected；传入但 SQL 未使用的参数：extra"):
        validate("SELECT port FROM main.visits WHERE port = :expected", {"extra": None}, {"main": {"visits": ["port"]}})


@pytest.mark.parametrize("mode", [None, "fixed", {"kind": "rolling", "unit": "day", "count": 3}])
async def test_revision_time_window_from_trial_through_next_day_refresh(mode):
    now = datetime(2026, 11, 21, 12, tzinfo=timezone.utc)
    settings = Settings(_env_file=None, time_zone="UTC")
    rolling = {"kind": "rolling", "unit": "day", "count": 7}
    policy = Policy(tables={"main": {"visits": ["ts", "region"]}})
    dates = {
        k: dict(type="date", label=k, required=True, default=d) for k, d in (("lo", "2026-11-01"), ("hi", "2026-11-08"))
    }
    sql = "SELECT ts FROM main.visits WHERE ts >= :lo AND ts < :hi"
    original = script_definition(sql, dates, ["lo", "hi"], "fixed") | dict(
        datasetId="base",
        queryVersion=3,
        columns={"ts": "datetime"},
        rows=[],
        returnedRows=0,
        truncated=False,
        generatedAt=now.isoformat(),
    )
    other = dict(original, datasetId="other")
    store, db, query = Mock(), Mock(), Mock()
    store.settings = settings
    store.db.side_effect = lambda *args, **kwargs: nullcontext(db)
    store.guard.return_value = (
        dict(kind="revision", owner="u", payload='{"reportId":"r","baseVersion":1}'),
        policy,
    )
    store.next_version.return_value = 2
    store.report_record.return_value = {"active_version": 1}
    store.dataset_scripts.side_effect = lambda data: data
    store.save_script.return_value = "new.sql"
    query.native_functions = None

    def execute_query(statement, binds, *_args):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE visits(ts TEXT, region TEXT)")
            db.executemany(
                "INSERT INTO visits VALUES (?,?)",
                [
                    ("2026-11-03", "东区"),
                    ("2026-11-15 09:00:00", "东区"),
                    ("2026-11-21 15:00:00", "东区"),
                    ("2026-11-21 15:00:00", "西区"),
                ],
            )
            rows = [{"ts": ts} for (ts,) in db.execute(statement, binds)]
        return dict(
            datasetId="new",
            columns=original["columns"],
            rows=rows,
            returnedRows=len(rows),
            truncated=False,
            generatedAt=now.isoformat(),
            queryRef="ref",
        )

    query.execute.side_effect = execute_query
    runtime = Runtime(
        settings, store, query, ReportService(store), {"id": "t", "created": now.timestamp()}, threading.Event()
    )
    runtime.authorized_tables = policy.tables
    runtime.datasets = {"base": original, "other": other}
    runtime.original = dict(
        dataset=original,
        datasets={"other": other},
        timeRange=rolling,
        blocks=[{"kind": "table"}, {"kind": "table", "datasetId": "other"}],
    )
    filters = {"lo": "current", "hi": "current", "region": {"type": "string", "label": "地区", "default": "东区"}}
    revised_sql = sql + " AND region = :region"
    store.read_script.return_value = revised_sql
    result = await runtime.trial_report_sql(revised_sql, filters, timeRange=mode)
    assert result["datasetId"] == "new"
    assert (await runtime.publish_report("new", [], "汇总", replaceDatasets={"base": "new"}))["version"] == 2
    definition = next(
        json.loads(args[1][2])
        for args, _ in db.exec_driver_sql.call_args_list
        if args[0].startswith("INSERT INTO versions")
    )
    snapshot = public_snapshot(definition, "r", 2, settings.time_zone)
    expected_filters = refresh_options(definition)
    expected_filters["timeControl"]["timeZone"] = "UTC"
    assert snapshot["filters"] == expected_filters
    assert [g["timeRange"] for g in snapshot["filters"]["datasets"]] == [mode or rolling, rolling]
    trial = query.execute.call_args.args[1]
    today = refresh_parameters(definition, {}, now, {})
    tomorrow = refresh_parameters(definition, {}, now + timedelta(days=1), {})
    assert trial == today["new"] and tomorrow["new"]["region"] == "东区"
    assert tomorrow["other"]["lo"] == "2026-11-15 12:00:00"
    refreshed = execute_saved(
        store, query, definition["dataset"], tomorrow["new"], policy.tables, policy, threading.Event()
    )
    if mode == "fixed":
        assert tomorrow["new"] == today["new"] and trial["lo"] == "2026-11-01"
        assert result["preview"] == refreshed["rows"] == [{"ts": "2026-11-03"}]
    else:
        count = (mode or rolling)["count"]
        assert trial["lo"] == (now - timedelta(days=count)).strftime("%Y-%m-%d %H:%M:%S")
        assert tomorrow["new"]["lo"] == (now + timedelta(days=1 - count)).strftime("%Y-%m-%d %H:%M:%S")
        assert tomorrow["new"]["hi"] == "2026-11-22 12:00:00"
        assert result["preview"] == ([{"ts": "2026-11-15 09:00:00"}] if mode is None else [])
        assert refreshed["rows"] == [{"ts": "2026-11-21 15:00:00"}]


def test_revision_matches_ordered_time_bounds_and_requires_a_rule_for_conflicting_sources():
    runtime = Runtime(None, None, None, None, {"id": "revision"}, threading.Event())
    bounds = ["lo", "hi"]
    legacy = dict(
        datasetId="a",
        sql="SELECT ts FROM main.visits WHERE ts >= :lo AND ts < :hi",
        parameters={"lo": "2026-11-01", "hi": "2026-11-08"},
        timeRange="last7Days",
    )
    runtime.original = {"dataset": legacy}
    assert runtime._trial_time_window(bounds, None, {}) == (bounds, "last7Days")
    assert runtime._trial_time_window(["start", "end"], None, {}) == (["start", "end"], "fixed")
    assert runtime._trial_time_window(None, None, {"lo": "2026-11-01"}) == ([], "fixed")
    runtime.original["datasets"] = {"b": dict(legacy, datasetId="b", timeRange="fixed")}
    with pytest.raises(Failure, match="请指定 timeBounds 和 timeRange"):
        runtime._trial_time_window(bounds, None, {})
    assert runtime._trial_time_window(bounds, "fixed", {}) == (bounds, "fixed")


def test_monthly_relation_covers_half_open_range_and_revalidates_columns():
    tables = {"main": {"visits202610": ["ts", "private_oct"], "visits202611": ["ts"]}}
    families = {"main": {"visits": "*"}}
    sql = "SELECT v.ts FROM main.visits v WHERE v.ts >= :start AND v.ts < :end ORDER BY v.ts"

    def compile_sql(source, end):
        statement, binds = prepare_sql(
            source, {"timeBounds": ["start", "end"]}, {"start": "2026-10-01", "end": end}, tables, families
        )
        return validate(statement, binds, tables), binds

    with closing(sqlite3.connect(":memory:")) as db:
        for month in ("10", "11"):
            db.execute(f"CREATE TABLE visits2026{month}(ts TEXT, private_oct INT)")
            db.execute(f"INSERT INTO visits2026{month}(ts) VALUES (?)", (f"2026-{month}-01",))
        assert db.execute(*compile_sql(sql, "2026-11-01")).fetchall() == [("2026-10-01",)]
        assert db.execute(*compile_sql(sql, "2026-12-01")).fetchall() == [("2026-10-01",), ("2026-11-01",)]
    with pytest.raises(Failure, match="缺少"):
        compile_sql(sql, "2026-12-02")
    with pytest.raises(Failure, match="字段"):
        compile_sql(sql.replace("SELECT v.ts", "SELECT v.private_oct"), "2026-12-01")


def test_prepare_sql_normalizes_only_exact_authorized_quoted_table_names():
    tables = {"main": {"visits": ["ts"]}}
    statement, binds = prepare_sql("SELECT ts FROM `main.visits`", {"timeBounds": []}, {}, tables, {})
    assert "`main`.`visits`" in statement and binds == {}
    with pytest.raises(Failure, match="查询对象不在授权范围内"):
        prepare_sql("SELECT ts FROM `other.visits`", {"timeBounds": []}, {}, tables, {})


async def test_two_sql_dropdown_sources_publish_search_and_refresh_independently(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, report_dir=tmp_path)
    policy = Policy(tables={"main": {"visits": ["port", "kind"]}}, download=True)
    store = Store.__new__(Store)
    store.settings = settings
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.return_value = 100
    store.db = lambda *args, **kwargs: nullcontext(db)
    store.guard = Mock(return_value=({"kind": "generate", "owner": "u", "payload": '{"categoryId":"c"}'}, policy))
    store.progress, store.event, store.next_version = Mock(), Mock(), Mock(return_value=1)
    calls = []
    business = tmp_path / "business.db"
    with closing(sqlite3.connect(business)) as conn, conn:
        conn.execute("CREATE TABLE visits(port TEXT, kind TEXT)")
        conn.executemany("INSERT INTO visits VALUES (?,?)", [("东港", "货船"), ("西港", "渔船")])

    class Query:
        engine = Mock()

        def execute(self, sql, parameters, policy, cancelled, progress=None, authorized_tables=None):
            checked = validate(sql, parameters, authorized_tables)
            calls.append(checked)
            with closing(sqlite3.connect(business)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(checked, parameters)
                rows = list(map(dict, cursor))
                return dict(
                    sql=checked,
                    columns={c[0]: "string" for c in cursor.description},
                    rows=rows,
                    returnedRows=len(rows),
                    datasetId=uid(),
                    truncated=False,
                    generatedAt="2026-11-20T12:00:00",
                    queryRef=uid(),
                )

    query = Query()
    query.authorized_tables = Mock(return_value=policy.tables)
    runtime = Runtime(settings, store, query, ReportService(store), {"id": "task", "created": 0}, threading.Event())
    runtime.discovered, runtime.authorized_tables = True, policy.tables
    rejected = await runtime.trial_report_sql("SELECT missing_field FROM main.visits", {})
    assert "字段" in rejected["message"] and not runtime.cancelled.is_set()
    assert calls == []
    sources, specs = {}, {}
    for name, caption in (("port", "港口"), ("kind", "船型")):
        result = await runtime.trial_report_sql(
            f"SELECT DISTINCT {name} AS value, {name} AS label FROM main.visits", {}
        )
        sources[name] = result["datasetId"]
        specs[name] = {"type": "string", "label": caption, "default": None}
    published = await runtime.publish_query_report(
        "SELECT port, kind FROM main.visits WHERE (:port IS NULL OR port = :port) AND (:kind IS NULL OR kind = :kind)",
        specs,
        [{"kind": "table"}],
        {"port": "港口", "kind": "船型"},
        filterSources=sources,
    )
    assert published["version"] == 1
    ((_, _, definition),) = [
        args[1] for args, _ in db.exec_driver_sql.call_args_list if args[0].startswith("INSERT INTO versions")
    ]
    dataset = json.loads(definition)["dataset"]
    files = {dataset["scriptPath"], *(src["scriptPath"] for src in dataset["filterSources"].values())}
    assert len(files) == 3 and all(
        name.endswith(".sql") and store.read_script(name).startswith("SELECT") for name in files
    )
    store.report_snapshot = Mock(return_value={"version": 1, "definition": definition})
    store.submit = Mock(side_effect=AssertionError("筛选不应提交任务"))
    app = create_app(settings, store)
    app.dependency_overrides[authenticate] = lambda: ("u", policy)
    with TestClient(app) as client:
        app.state.choice_query = query
        url = f"/api/reports/{published['reportId']}"
        public = client.get(url + "/view?v=1").json()["data"]
        assert public["filters"]["datasets"][0]["choiceParameters"] == ["port", "kind"]
        assert "scriptPath" not in str(public) and "SELECT" not in str(public)
        for name, search, expected in (("port", "西", "西港"), ("kind", "货", "货船")):
            result = client.get(
                url + "/filter-choices",
                params={"v": 1, "datasetId": dataset["datasetId"], "parameter": name, "search": search},
            )
            assert result.json()["rows"] == [{"value": expected, "label": expected}]
        assert client.get(url + "/download?v=1").json()["data"] == public
        key = dataset["datasetId"]
        assert client.get(url + "/data").json()["data"]["datasets"] == public["datasets"]
        store.report_snapshot.assert_called_with(published["reportId"], "u", policy, version=None)
        with closing(sqlite3.connect(business)) as conn, conn:
            conn.execute("INSERT INTO visits VALUES ('西港', '客船')")
        assert client.get(url + "/data?v=1").json()["data"]["datasets"][key]["returnedRows"] == 3
        response = client.post(url + "/data", json={"baseVersion": 1, "filters": {key: {"port": "西港"}}})
        assert response.status_code == response.json()["code"] == 200
        result = response.json()["data"]
        assert result["datasets"][key]["rows"] == [{"port": "西港", "kind": "渔船"}, {"port": "西港", "kind": "客船"}]
        assert result["version"] == 1 and result["blocks"][0]["datasetId"] == key
        assert client.get(url + "/view?v=1").json()["data"]["datasets"][key]["returnedRows"] == 3
        assert client.post(url + "/data", json={"baseVersion": 1, "sql": "SELECT 1"}).status_code == 400
        assert client.post(url + "/refresh", json={"baseVersion": 1}).status_code == 404
    assert (
        len([args for args, _ in db.exec_driver_sql.call_args_list if args[0].startswith("INSERT INTO versions")]) == 1
    )
    store.submit.assert_not_called()


async def test_exploration_selects_high_effort_and_keeps_questions_with_data():
    policy = Policy(tables={"main": {"visits": ["port"]}})
    store, query, reports = Mock(), Mock(), Mock()
    reports.publish.return_value = {"reportId": "r"}
    store.db.side_effect = lambda *args, **kwargs: nullcontext(Mock())
    store.guard.return_value = ({}, policy)
    query.metadata.return_value = {"tables": {"main": {"visits": {"port": "string"}}}}
    runtime = Runtime(Settings(_env_file=None), store, query, reports, {"id": "t", "created": 0}, threading.Event())
    await runtime.discover_metadata(explorationGoal="哪些港口更集中")
    assert runtime.query_effort == "high"
    runtime.conversation = AgentState(session_id="t")
    runtime.conversation.tasks_context.tasks = [
        Task(subject="探索展示方案", description="验证互补维度。", metadata={"capability": "display_exploration"})
    ]
    actions = [
        {"function": {"name": n}}
        for n in (
            "trial_report_sql",
            "publish_query_report",
            "explore_display",
            "request_clarification",
        )
    ]
    assert {item["function"]["name"] for item in runtime.report_tools(actions)} == {
        "explore_display",
        "request_clarification",
    }
    runtime.datasets["d"] = {"datasetId": "d", "columns": {"port": "string"}}
    runtime.probes["d"] = {"question": "港口分布", "returnedRows": 3, "truncated": False}
    runtime.probes["sample"] = {"question": "检查覆盖", "returnedRows": 1, "truncated": False}
    await runtime.publish_report("d", [{"kind": "table"}], "Port KPI")
    assert reports.publish.call_args.kwargs["analysis"]["displayReason"] == ""
    await runtime.choose_visuals("三类港口可逐项比较")
    await runtime.publish_report("d", [{"kind": "table"}], "港口分布", {"port": "港口"})
    record = reports.publish.call_args.kwargs["analysis"]
    assert record["goal"] == runtime.exploration_goal
    assert record["displayReason"] == "三类港口可逐项比较"
    assert [q["usedInReport"] for q in record["queries"]] == [True, False]
