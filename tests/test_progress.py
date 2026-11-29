import json
import threading
from contextlib import contextmanager, nullcontext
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


def test_old_token_reservation_does_not_block_the_next_model_call():
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.return_value = ({"budget_usage": '{"model":9,"tokens":999999}'}, None)
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())
    assert runtime.consume("model") == 10
    saved = db.exec_driver_sql.call_args.args[1][0]
    assert json.loads(saved)["parent"] == {"model": 10, "tool": 0}


def test_child_budget_does_not_reduce_parent_budget():
    task = {"budget_usage": '{"model":5,"tool":8}'}
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.side_effect = lambda *_: (task, None)

    def execute(sql, params):
        if sql.startswith("UPDATE tasks SET budget_usage"):
            task["budget_usage"] = params[0]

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


def test_display_explorer_has_larger_independent_budget():
    task = {"budget_usage": "{}"}
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.side_effect = lambda *_: (task, None)

    def execute(sql, params):
        if sql.startswith("UPDATE tasks SET budget_usage"):
            task["budget_usage"] = params[0]

    db.exec_driver_sql.side_effect = execute
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())
    assert [runtime.consume("model", "display-a") for _ in range(6)] == list(range(1, 7))
    with pytest.raises(Failure, match="当前 Agent"):
        runtime.consume("model", "display-a")
    assert [runtime.consume("tool", "display-a") for _ in range(12)] == list(range(1, 13))
    with pytest.raises(Failure, match="当前 Agent"):
        runtime.consume("tool", "display-a")
    assert runtime.model_usage == runtime.tool_usage == 0


def test_completed_task_accepts_the_final_activity_status():
    store = object.__new__(Store)
    db = Mock()
    db.exec_driver_sql.return_value.scalar.return_value = "completed"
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
        {"status": "failed", "cancel": 0, "lease": 101, "worker": "worker-1"},
        {"status": "running", "cancel": 1, "lease": 101, "worker": "worker-1"},
        {"status": "running", "cancel": 0, "lease": 99, "worker": "worker-1"},
    ],
    ids=["missing", "finished", "cancelled", "lease_expired"],
)
def test_task_guard_logs_state_and_lease_before_rejecting(state, monkeypatch, caplog):
    monkeypatch.setattr("server.tasks.store.time.time", lambda: 100)
    db = Mock()
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = state
    store = object.__new__(Store)
    with pytest.raises(Failure, match="任务已停止"):
        store.guard(db, "task-1")
    assert f"taskId=task-1 任务状态检查未通过 state={state} checkedAt=100" in caplog.text


def test_cancelled_query_reports_signal_before_opening_connection(caplog):
    cancelled = threading.Event()
    cancelled.set()
    query = object.__new__(QueryService)
    with pytest.raises(Failure, match="查询已取消"):
        query.execute(
            "SELECT id FROM a.orders", {}, Policy(policy_version="1", tables={"a": {"orders": ["id"]}}), cancelled
        )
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

        def commit(self):
            pass

        def rollback(self):
            trace.append("rollback")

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
        assert trace[-3:] == ["invalidated", "closed", "rollback"]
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
            "rollback",
        ]


def test_query_reports_parameter_binding_errors_as_correctable():
    class Connection:
        def exec_driver_sql(self, sql):
            pass

        def commit(self):
            pass

        def rollback(self):
            pass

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


def test_query_returns_the_database_error_reason_to_the_agent():
    class Connection:
        def exec_driver_sql(self, sql):
            pass

        def commit(self):
            pass

        def rollback(self):
            pass

        def execute(self, sql, parameters):
            raise OperationalError(
                str(sql),
                parameters,
                RuntimeError(1054, "Unknown column 'missing_field' in 'field list'"),
            )

    @contextmanager
    def connect():
        yield Connection()

    query = object.__new__(QueryService)
    query.settings = Settings(_env_file=None)
    query.engine = SimpleNamespace(connect=connect)
    with pytest.raises(Failure, match="Unknown column 'missing_field'") as error:
        query.execute(
            "SELECT id FROM a.orders",
            {},
            SimpleNamespace(tables={"a": {"orders": ["id"]}}),
            threading.Event(),
            lambda phase: None,
        )
    assert error.value.code == 400
