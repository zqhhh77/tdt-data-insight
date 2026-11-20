import threading
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from server.agent.runtime import Runtime
from server.config import Failure, Settings
from server.query.service import QueryService
from server.tasks.store import Store


def test_old_token_reservation_does_not_block_the_next_model_call():
    db, store = Mock(), Mock()
    store.db.return_value = nullcontext(db)
    store.guard.return_value = ({"budget_usage": '{"model":9,"tokens":999999}'}, None)
    runtime = Runtime(Settings(_env_file=None), store, None, None, {"id": "task"}, threading.Event())
    assert runtime.consume("model") == 10
    assert '"model":10' in db.exec_driver_sql.call_args.args[1][0]


def test_scheduler_reports_blockers_and_refreshes_only_changed_reasons():
    store = object.__new__(Store)
    store.settings = SimpleNamespace(max_active=1)
    db = Mock()
    rows = [dict(id=i, owner="a", session=s, status="queued", previous=None)
            for i, s in (("a", "one"), ("b", "one"), ("c", "two"))]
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


@pytest.mark.parametrize(("sql", "code", "rule"), [
    ("DELETE FROM a.orders", 400, "仅允许单条只读查询"),
    ("SELECT id FROM a.private_orders", 403, "查询对象不在授权范围内，必须使用库名和表名"),
])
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


@pytest.mark.parametrize("interrupt_reading", [False, True])
def test_query_progress_follows_real_boundaries_and_closes_interrupted_result(interrupt_reading):
    trace = []

    class Result:
        cursor = SimpleNamespace(description=[("id", 3)])

        def keys(self):
            return ["id"]

        def __iter__(self):
            trace.append("row_received")
            yield (7,)

        def close(self):
            trace.append("closed")

    class Connection:
        def exec_driver_sql(self, sql):
            pass

        def commit(self):
            pass

        def rollback(self):
            trace.append("rollback")

        def invalidate(self):
            trace.append("invalidated")

        def execution_options(self, **kwargs):
            return self

        def execute(self, sql, parameters):
            if str(sql).startswith("EXPLAIN"):
                trace.append("explain")
                return SimpleNamespace(scalar_one=lambda: '{"query_block":{"cost_info":{"query_cost":"1"}}}')
            trace.append("execute")
            return Result()

    @contextmanager
    def connect():
        trace.append("connect")
        yield Connection()

    def progress(phase):
        trace.append(phase)
        if interrupt_reading and phase == "reading":
            raise Failure("任务已停止", 409)

    query = object.__new__(QueryService)
    query.settings = Settings(_env_file=None)
    query.engine = SimpleNamespace(connect=connect)
    args = (
        "SELECT id FROM a.orders",
        {},
        SimpleNamespace(tables={"a": {"orders": ["id"]}}),
        threading.Event(),
        progress,
    )
    if interrupt_reading:
        with pytest.raises(Failure):
            query.execute(*args)
        assert trace[-3:] == ["invalidated", "closed", "rollback"]
        assert "row_received" not in trace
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
