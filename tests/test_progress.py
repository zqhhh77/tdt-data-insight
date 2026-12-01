import json
import sqlite3
import threading
from contextlib import closing, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pymysql.connections import Connection as PyMySQLConnection
from pymysql.connections import MySQLResult
from pymysql.cursors import SSCursor
from sqlalchemy.exc import OperationalError, StatementError

from server.agent.runtime import Runtime
from server.config import Failure, Policy, Settings
from server.query.service import QueryService
from server.tasks.store import Store, public_event
from server.tasks.worker import execute as execute_task


def merge_budget_usage(task, patch):
    usage = json.loads(task["budget_usage"] or "{}")
    for name, values in json.loads(patch).items():
        target = usage.setdefault(name, {})
        if name == "children":
            for scope, counts in values.items():
                target.setdefault(scope, {}).update(counts)
        else:
            target.update(values)
    task["budget_usage"] = json.dumps(usage)


def test_old_token_reservation_does_not_block_the_next_model_call():
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.return_value = ({"budget_usage": '{"model":9,"tokens":999999}'}, None)
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())
    assert runtime.consume("model") == 10
    saved = db.exec_driver_sql.call_args.args[1][0]
    assert json.loads(saved)["parent"] == {"model": 10, "tool": 0}


@pytest.mark.parametrize(
    ("status", "cancel", "kind", "final_phase"),
    [
        ("running", False, "model", "model_limit"),
        ("running", False, "tool", "tool_limit"),
        ("running", True, "model", "cancelled"),
        ("completed", False, "model", None),
        ("waiting_input", False, "model", None),
    ],
)
async def test_worker_records_only_terminal_model_limits(status, cancel, kind, final_phase, monkeypatch):
    settings = Settings(_env_file=None, model_name="test-model", model_calls=1, tool_calls=1)
    db = Mock()
    store = Store.__new__(Store)
    store.settings = settings
    store.db = Mock(return_value=nullcontext(db))
    store.event = Mock()
    store.guard = Mock(return_value=({"budget_usage": '{"parent":{"model":1,"tool":1}}'}, None))
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = {
        "status": status,
        "cancel": cancel,
        "phase": "action_required",
    }

    async def exhausted(runtime):
        runtime.consume(kind)

    monkeypatch.setattr(Runtime, "run", exhausted)
    await execute_task(settings, store, None, None, {"id": "task", "kind": "generate"})

    inserts = [
        call for call in db.exec_driver_sql.call_args_list if "INSERT INTO report_model_limit_cases" in call.args[0]
    ]
    if final_phase is None:
        store.event.assert_not_called()
    else:
        store.event.assert_called_once_with(
            db, "task", final_phase, "cancelled" if final_phase == "cancelled" else "failed"
        )
    if final_phase == "model_limit":
        assert len(inserts) == 1
        assert inserts[0].args[1] == ("action_required", "test-model", "parent", 1, "task")
        store.db.assert_called_with(scheduler=True)
    else:
        assert not inserts


def test_child_budget_does_not_reduce_parent_budget():
    task = {"budget_usage": '{"model":5,"tool":8}'}
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.side_effect = lambda *_: (task, None)

    def execute(sql, params):
        if sql.startswith("UPDATE tasks SET budget_usage"):
            merge_budget_usage(task, params[0])

    db.exec_driver_sql.side_effect = execute
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())
    assert runtime.consume("model", "validation-a") == 1
    usage = json.loads(task["budget_usage"])
    assert usage["parent"] == {"model": 5, "tool": 8}
    assert usage["children"]["validation-a"] == {"model": 1}
    assert runtime.model_usage == runtime.tool_usage == 0
    assert [runtime.consume("model", "validation-a") for _ in range(2)] == [2, 3]
    with pytest.raises(Failure, match="当前 Agent"):
        runtime.consume("model", "validation-a")
    assert [runtime.consume("tool", "validation-b") for _ in range(6)] == list(range(1, 7))
    with pytest.raises(Failure, match="当前 Agent"):
        runtime.consume("tool", "validation-b")
    runtime.consume("model")
    assert runtime.model_usage == 6


def test_display_explorer_uses_configured_independent_budget():
    task = {"budget_usage": "{}"}
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.side_effect = lambda *_: (task, None)

    def execute(sql, params):
        if sql.startswith("UPDATE tasks SET budget_usage"):
            merge_budget_usage(task, params[0])

    db.exec_driver_sql.side_effect = execute
    runtime = Runtime(
        Settings(_env_file=None, model_calls=5, tool_calls=7),
        store,
        None,
        None,
        {"id": "task"},
        threading.Event(),
    )
    assert [runtime.consume("model", "display-a") for _ in range(6)] == list(range(1, 7))
    with pytest.raises(Failure, match="当前 Agent"):
        runtime.consume("model", "display-a")
    assert [runtime.consume("tool", "display-a") for _ in range(7)] == list(range(1, 8))
    with pytest.raises(Failure, match="当前 Agent"):
        runtime.consume("tool", "display-a")
    assert runtime.model_usage == runtime.tool_usage == 0


@pytest.mark.parametrize("committed", [False, True])
def test_budget_count_surfaces_unknown_result_without_recovering_or_retrying(committed):
    task = {"budget_usage": "{}"}
    db, store = Mock(), Mock()
    store.engine.dispose = Mock()
    store.guard.side_effect = lambda *_: (task, None)
    writes = 0

    def execute(sql, params):
        nonlocal writes
        if sql.startswith("UPDATE tasks SET budget_usage"):
            writes += 1
            if committed:
                merge_budget_usage(task, params[0])
            raise OperationalError(None, None, RuntimeError(4012, "Transaction result is unknown"))

    db.exec_driver_sql.side_effect = execute
    store.db.side_effect = lambda *_: nullcontext(db)
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())

    with pytest.raises(OperationalError):
        runtime.consume("model")
    assert runtime.model_usage == 0
    assert writes == 1
    assert store.guard.call_count == store.db.call_count == 1
    assert json.loads(task["budget_usage"]) == ({"parent": {"model": 1, "tool": 0}} if committed else {})
    store.engine.dispose.assert_not_called()
    assert all(not call.args for call in store.db.call_args_list)


def test_budget_update_only_merges_the_current_counter():
    task = {
        "budget_usage": json.dumps(
            {
                "parent": {"model": 2, "tool": 1},
                "children": {"display-a": {"model": 2}, "review-b": {"model": 1}},
                "modelMetrics": {"call": 1},
            }
        )
    }
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.return_value = (task, None)
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())

    assert runtime.consume("model", "display-a") == 3

    sql, params = db.exec_driver_sql.call_args.args
    assert "JSON_MERGE_PATCH" in sql
    assert json.loads(params[0]) == {"children": {"display-a": {"model": 3}}}


def test_model_metrics_updates_only_its_json_field_without_a_transaction():
    store = object.__new__(Store)
    db = Mock()
    store.db = Mock(return_value=nullcontext(db))
    store.guard = Mock()

    store.model_metrics("task", {"call": 2, "state": "completed"})

    store.db.assert_called_once_with()
    sql, params = db.exec_driver_sql.call_args.args
    assert "JSON_SET" in sql and "'$.modelMetrics'" in sql
    assert json.loads(params[0]) == {"call": 2, "state": "completed"}


def test_query_progress_uses_autocommit_connection():
    store = object.__new__(Store)
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.return_value = 1
    store.db = Mock(return_value=nullcontext(db))
    store.guard = Mock()
    store.record_event = Mock()

    store.progress("task", "validate")

    store.db.assert_called_once_with()
    store.guard.assert_called_once_with(db, "task")
    store.record_event.assert_called_once()


@pytest.mark.parametrize("phase", ["completed", "cancelled", "worker_lost"])
def test_late_progress_preserves_terminal_phase(phase):
    store = object.__new__(Store)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE tasks(id TEXT, status TEXT, phase TEXT, updated REAL, cancel INT)")
        connection.execute("CREATE TABLE events(task_id TEXT, body TEXT)")
        connection.execute("INSERT INTO tasks VALUES ('task','running','query',1,0)")

        def execute(sql, params=()):
            if sql.startswith("SELECT UNIX_TIMESTAMP"):
                return SimpleNamespace(scalar_one=lambda: 100)
            return connection.execute(sql.replace("%s", "?"), params)

        db = SimpleNamespace(exec_driver_sql=execute)
        store.db = Mock(return_value=nullcontext(db))
        # 模拟状态检查通过后，另一个连接先完成任务。
        store.guard = Mock(
            side_effect=lambda *_: connection.execute(
                "UPDATE tasks SET status=?,phase=?", ("failed" if phase == "worker_lost" else phase, phase)
            )
        )
        with pytest.raises(Failure, match="任务已停止"):
            store.progress("task", "explore")
        store.record_event(db, "task", "validate", "running", 100)

        assert connection.execute("SELECT phase FROM tasks").fetchone()[0] == phase
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_completed_task_accepts_the_final_activity_status():
    store = object.__new__(Store)
    db = Mock()
    db.exec_driver_sql.return_value.scalar.return_value = "completed"
    db.exec_driver_sql.return_value.scalar_one.return_value = 100
    store.db = Mock(return_value=nullcontext(db))
    store.guard = Mock()
    store.write_public_events = Mock()
    activity = {"activityId": "publish", "kind": "tool", "status": "succeeded"}

    store.activities("task", activity)

    store.guard.assert_not_called()
    written = store.write_public_events.call_args.args[2][0]
    assert written == {"type": "activity.updated", "activity": activity}


def test_clarification_finishes_its_tool_while_waiting_for_input():
    store = object.__new__(Store)
    db = Mock()
    db.exec_driver_sql.return_value.scalar.return_value = "waiting_input"
    db.exec_driver_sql.return_value.scalar_one.return_value = 100
    store.db = Mock(return_value=nullcontext(db))
    store.guard = Mock()
    store.write_public_events = Mock()
    activity = {
        "activityId": "clarify",
        "kind": "tool",
        "tool": "request_clarification",
        "status": "succeeded",
    }

    store.activities("task", activity)
    store.guard.assert_not_called()
    assert store.write_public_events.call_args.args[2] == [{"type": "activity.updated", "activity": activity}]

    store.activities("task", activity | {"status": "running"})
    store.guard.assert_called_once_with(db, "task")


def test_technical_phase_event_does_not_publish_sql_or_tool_arguments():
    row = {
        "seq": 9,
        "body": json.dumps(
            {
                "taskId": "task",
                "status": "running",
                "phase": "query",
                "message": "正在查询数据",
                "detail": "查询已进入执行阶段，结果尚未返回。",
                "serverTime": 60,
                "phaseStartedAt": 60,
                "sql": "SELECT password FROM users",
                "arguments": {"password": "secret"},
            }
        ),
    }

    event = public_event(row, "session")

    assert event["type"] == "task.updated" and event["phase"] == "query"
    assert "sql" not in event and "arguments" not in event
    assert "SELECT" not in json.dumps(event) and "secret" not in json.dumps(event)


def test_scheduler_reports_blockers_and_refreshes_only_changed_reasons():
    store = object.__new__(Store)
    store.settings = SimpleNamespace(max_active=1)
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.return_value = 100
    rows = [
        dict(id=i, owner="a", session=s, status="queued", previous=None)
        for i, s in (("a", "one"), ("b", "one"), ("c", "two"))
    ]
    db.exec_driver_sql.return_value.mappings.return_value.all.return_value = rows
    changes = []

    def record(db, task_id, phase, status, now, queueReason, **extra):
        changes.append((task_id, queueReason))
        next(r for r in rows if r["id"] == task_id)["previous"] = queueReason

    store.record_event = record
    assert store.sync_queue(db) == "a"
    assert changes == [("a", "ready"), ("b", "queued"), ("c", "ready")]
    changes.clear()
    rows[0]["status"] = "running"
    assert store.sync_queue(db) is None
    assert changes == [("b", "running"), ("c", "capacity")]
    changes.clear()
    rows[0]["status"] = "waiting_input"
    assert store.sync_queue(db) == "c"
    assert changes == [("b", "waiting_input"), ("c", "ready")]
    changes.clear()
    assert store.sync_queue(db) == "c" and not changes


def test_model_wait_reports_the_current_work_instead_of_previous_tool():
    phases = []
    runtime = Runtime(
        Settings(_env_file=None),
        SimpleNamespace(progress=lambda task, phase: phases.append(phase)),
        None,
        None,
        {"id": "task"},
        threading.Event(),
    )
    runtime.model_progress()
    runtime.discovered = True
    runtime.model_progress()
    runtime.datasets["dataset"] = {}
    runtime.model_progress()
    assert phases == ["model", "model", "model"]


@pytest.mark.parametrize(
    ("sql", "code", "rule"),
    [
        ("DELETE FROM a.orders", 400, "仅允许单条只读查询"),
        ("SELECT id FROM a.private_orders", 403, "查询对象不在授权范围内，必须使用库名和表名"),
    ],
)
def test_rejected_query_never_reports_execution_or_opens_connection(caplog, sql, code, rule):
    caplog.set_level("INFO", logger="server.report")
    phases = []
    query = object.__new__(QueryService)
    # No engine: a rejected query must fail before touching a database connection.
    with pytest.raises(Failure):
        query.execute(
            sql,
            {},
            SimpleNamespace(tables={"a": {"orders": ["id"]}}),
            threading.Event(),
            phases.append,
        )
    assert phases == ["validate"]
    assert "数据库查询" in caplog.text and "中止" in caplog.text and "phase=validate" in caplog.text
    assert f"SQL 校验拒绝 code={code} rule={rule}" in caplog.text
    assert sql not in caplog.text and sql.split()[-1] not in caplog.text


@pytest.mark.parametrize(
    "state",
    [
        None,
        {"status": "failed", "phase": "timeout", "cancel": 0, "lease": 101, "worker": "worker-1"},
        {"status": "running", "phase": "query", "cancel": 1, "lease": 101, "worker": "worker-1"},
        {"status": "running", "phase": "query", "cancel": 0, "lease": 99, "worker": "worker-1"},
    ],
    ids=["missing", "finished", "cancelled", "lease_expired"],
)
def test_task_guard_logs_state_and_lease_before_rejecting(state, monkeypatch, caplog):
    monkeypatch.setattr("server.tasks.store.time", SimpleNamespace(time=lambda: 2566))
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.return_value = 100
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = state
    store = object.__new__(Store)
    with pytest.raises(Failure, match="任务已停止"):
        store.guard(db, "task-1")
    assert f"taskId=task-1 任务状态检查未通过 state={state} checkedAt=100.0" in caplog.text


@pytest.mark.parametrize("host_offset", [-2466, 2466])
def test_task_maintenance_uses_database_time_for_all_expirations(host_offset, monkeypatch):
    monkeypatch.setattr("server.tasks.store.time", SimpleNamespace(time=lambda: 10000 + host_offset))
    store = object.__new__(Store)
    store.settings = Settings(_env_file=None)
    store.event = Mock()
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.return_value = 10000
    rows = [
        dict(id="queued", status="queued", updated=9999, cancel=0),
        dict(id="running", status="running", lease=10029, cancel=0),
        dict(id="waiting", status="waiting_input", updated=9999, cancel=0),
    ]
    db.exec_driver_sql.return_value.mappings.return_value.all.return_value = rows
    store.maintain(db)
    store.event.assert_not_called()

    rows[0]["updated"] = 10000 - store.settings.queue_seconds - 1
    rows[1]["lease"] = 9999
    rows[2]["updated"] = 10000 - store.settings.input_seconds - 1
    store.maintain(db)
    assert [call.args[1:] for call in store.event.call_args_list] == [
        ("queued", "timeout", "failed"),
        ("running", "worker_lost", "failed"),
        ("waiting", "expired", "failed"),
    ]


def test_valid_lease_and_terminal_event_ignore_host_clock_skew(monkeypatch):
    monkeypatch.setattr("server.tasks.store.time", SimpleNamespace(time=lambda: 12466))
    policy = Policy()
    store = object.__new__(Store)
    store.settings = SimpleNamespace(policy=lambda: policy)
    store.record_event = Mock()
    store.sync_queue = Mock()
    db = Mock()
    db.exec_driver_sql.return_value.scalar_one.return_value = 10000
    task = dict(status="running", cancel=0, lease=10029, started=9990, budget_usage=None)
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = task
    assert store.guard(db, "task") == (task, policy)
    store.event(db, "task", "completed", "completed")
    store.record_event.assert_called_once_with(db, "task", "completed", "completed", 10000)
    saved = [
        call.args[1][0]
        for call in db.exec_driver_sql.call_args_list
        if call.args[0].startswith("UPDATE tasks SET budget_usage")
    ]
    assert json.loads(saved[0])["seconds"] == 10


def test_cancelled_query_reports_signal_before_opening_connection(caplog):
    cancelled = threading.Event()
    cancelled.set()
    query = object.__new__(QueryService)
    with pytest.raises(Failure, match="查询已取消"):
        query.execute("SELECT id FROM a.orders", {}, Policy(tables={"a": {"orders": ["id"]}}), cancelled)
    assert "查询收到取消信号 phase=validate" in caplog.text


@pytest.mark.parametrize("interrupt_reading", ["none", "progress", "cancelled", "timeout"])
@pytest.mark.parametrize(
    "plan_lines",
    [
        ['{"query_block":{"cost_info":{"query_cost":"1"}}}'],
        ["{", '  "ID":0,', '  "OPERATOR":"TABLE FULL SCAN",', '  "EST.TIME(us)":3', "}"],
    ],
    ids=["mysql", "oceanbase"],
)
def test_query_progress_follows_real_boundaries_and_closes_interrupted_result(
    interrupt_reading, plan_lines, monkeypatch, caplog
):
    trace = []
    driver = PyMySQLConnection(defer_connect=True)
    cancelled = threading.Event()
    clock = [0.0]
    monkeypatch.setattr("server.query.service.time.monotonic", lambda: clock[0])

    class Result:
        def __init__(self):
            self.cursor = SSCursor(driver)
            self.cursor.description = [("id", 3)]
            driver._result = self.cursor._result = MySQLResult(driver)
            driver._result.unbuffered_active = True

        def keys(self):
            return ["id"]

        def __iter__(self):
            trace.append("row_received")
            yield (7,)
            driver._result.unbuffered_active = False

        def close(self):
            self.cursor.close()
            trace.append("closed")

    class Connection:
        def exec_driver_sql(self, sql):
            pass

        def invalidate(self):
            driver.close()
            trace.append("invalidated")

        def execution_options(self, **kwargs):
            return self

        def execute(self, sql, parameters):
            if str(sql).startswith("EXPLAIN"):
                trace.append("explain")
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: plan_lines))
            trace.append("execute")
            return Result()

    @contextmanager
    def connect():
        trace.append("connect")
        yield Connection()

    def progress(phase):
        trace.append(phase)
        if phase == "reading":
            if interrupt_reading == "progress":
                raise Failure("任务已停止", 409)
            if interrupt_reading == "cancelled":
                cancelled.set()
            if interrupt_reading == "timeout":
                clock[0] = 16

    query = object.__new__(QueryService)
    query.settings = Settings(_env_file=None)
    query.engine = SimpleNamespace(connect=connect)
    args = (
        "SELECT id FROM a.orders",
        {},
        SimpleNamespace(tables={"a": {"orders": ["id"]}}),
        cancelled,
        progress,
    )
    if interrupt_reading != "none":
        with pytest.raises(Failure) as error:
            query.execute(*args)
        assert trace[-2:] == ["invalidated", "closed"]
        if interrupt_reading == "progress":
            assert "row_received" not in trace
        elif interrupt_reading == "cancelled":
            assert error.value.message == "查询已取消"
            assert "查询收到取消信号 phase=reading" in caplog.text
        else:
            assert error.value.message == "查询执行超时"
            assert "查询超时 elapsedMs=16000 limitSeconds=15" in caplog.text
    else:
        result = query.execute(*args)
        assert result["returnedRows"] == 1 and result["rows"] == [{"id": 7}]
        assert trace == [
            "validate",
            "connect",
            "plan",
            "explain",
            "query",
            "execute",
            "reading",
            "row_received",
            "closed",
        ]


def test_query_reports_parameter_binding_errors_as_correctable():
    class Connection:
        def exec_driver_sql(self, sql):
            pass

        def execution_options(self, **kwargs):
            return self

        def execute(self, sql, parameters):
            raise StatementError(
                "missing bind",
                str(sql),
                parameters,
                ValueError("A value is required for bind parameter 'area'"),
            )

    @contextmanager
    def connect():
        yield Connection()

    query = object.__new__(QueryService)
    query.settings = Settings(_env_file=None)
    query.engine = SimpleNamespace(connect=connect)
    with pytest.raises(Failure, match="bind parameter 'area'") as error:
        query.execute(
            "SELECT id FROM a.orders",
            {},
            SimpleNamespace(tables={"a": {"orders": ["id"]}}),
            threading.Event(),
            lambda phase: None,
        )
    assert error.value.code == 400


@pytest.mark.parametrize(
    "errno,reason",
    [
        (1054, "Unknown column 'missing_field' in 'field list'"),
        (1142, "SELECT command denied to user 'reader'@'%' for table 'orders'"),
    ],
)
def test_query_returns_the_database_error_reason_to_the_agent(errno, reason, caplog):
    class Connection:
        def exec_driver_sql(self, sql):
            pass

        def execution_options(self, **kwargs):
            return self

        def execute(self, sql, parameters):
            raise OperationalError(
                str(sql),
                parameters,
                RuntimeError(errno, reason),
            )

    @contextmanager
    def connect():
        yield Connection()

    query = object.__new__(QueryService)
    query.settings = Settings(_env_file=None)
    query.engine = SimpleNamespace(connect=connect)
    with pytest.raises(Failure) as error:
        query.execute(
            "SELECT id FROM a.orders",
            {},
            SimpleNamespace(tables={"a": {"orders": ["id"]}}),
            threading.Event(),
            lambda phase: None,
        )
    assert error.value.code == 400
    assert error.value.message == reason
    assert f"MySQL 查询错误 errno={errno}" in caplog.text
    assert reason in caplog.text and "参数绑定失败" not in caplog.text
