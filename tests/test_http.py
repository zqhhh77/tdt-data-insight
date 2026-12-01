import asyncio
import json
import sqlite3
from contextlib import closing, contextmanager
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from server.api.app import authenticate, create_app
from server.config import Failure, Policy, Settings
from server.tasks.store import Store, script_paths


def test_store_separates_autocommit_transactions_and_scheduler_lock():
    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execution_options(self, **options):
            calls.append(("options", options))
            return self

        def exec_driver_sql(self, statement):
            calls.append(("sql", statement))

    class Engine:
        def connect(self):
            calls.append("connect")
            return Connection()

        def begin(self):
            calls.append("begin")
            return Connection()

    store = Store.__new__(Store)
    store.engine = Engine()
    with store.db():
        pass
    with store.db(True):
        pass
    with store.db(scheduler=True):
        pass

    assert calls == [
        "connect",
        ("options", {"isolation_level": "AUTOCOMMIT"}),
        "begin",
        "begin",
        ("sql", "INSERT INTO scheduler(id) VALUES(1) ON DUPLICATE KEY UPDATE id=1"),
    ]


def test_internal_correction_details_are_not_serialized_to_http():
    app = create_app(Settings(_env_file=None), Mock())

    @app.get("/test-correction-error")
    async def fail():
        raise Failure(
            "查询失败", details={"executedSql": "SELECT private_value", "boundParameters": {"name": "内部参数"}}
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/test-correction-error")
    assert response.status_code == 400
    assert response.json() == {"code": 400, "message": "查询失败", "data": None}


def test_claim_surfaces_commit_error_without_recovering_or_retrying():
    queued = {"id": "claimed", "kind": "generate", "created": 1}
    db = Mock()
    db.exec_driver_sql.return_value.scalar.return_value = 1
    db.exec_driver_sql.return_value.scalar_one.return_value = 2
    db.exec_driver_sql.return_value.mappings.return_value.one.return_value = queued
    error = OperationalError(None, None, RuntimeError(4012, "Transaction result is unknown"))

    @contextmanager
    def connection(*, scheduler=False):
        yield db
        if scheduler:
            raise error

    store = Store.__new__(Store)
    store.settings = SimpleNamespace(lease_seconds=30)
    store.db = Mock(side_effect=connection)
    store.maintain = Mock()
    store.sync_queue = Mock(return_value="claimed")
    store.event = Mock()

    with pytest.raises(OperationalError) as raised:
        store.claim("worker")
    assert raised.value is error
    assert store.db.call_count == 2
    updates = [call for call in db.exec_driver_sql.call_args_list if call.args[0].startswith("UPDATE tasks")]
    assert len(updates) == 1
    assert not any("WHERE worker=%s" in call.args[0] for call in db.exec_driver_sql.call_args_list)


def test_idle_worker_checks_state_without_opening_transactions():
    store = Store.__new__(Store)
    store.settings = Settings(_env_file=None)
    db = Mock()
    db.exec_driver_sql.return_value.scalar.return_value = None
    db.exec_driver_sql.return_value.mappings.return_value.first.return_value = None

    @contextmanager
    def connect(*args, **kwargs):
        assert not args and not kwargs
        yield db

    store.db = connect
    assert store.claim("idle-worker") is None
    assert all(call.args[0].startswith("SELECT") for call in db.exec_driver_sql.call_args_list)


def test_validation_and_error_envelope_never_echo_input():
    app = create_app(Settings(_env_file=None), store=object())
    app.dependency_overrides[authenticate] = lambda: (
        "user",
        Policy(
            tables={},
        ),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/report-tasks",
            json={
                "sql": "SECRET_QUERY_PASSWORD",
                "instruction": "数据",
                "sessionId": "s",
                "idempotencyKey": "abcdefgh",
            },
        )
        assert response.status_code == 400
        assert response.json()["code"] == 400 and "data" in response.json()
        assert "SECRET_QUERY_PASSWORD" not in response.text
        response = client.post("/api/report-tasks", json={"instruction": "统计", "idempotencyKey": "abcdefgh"})
        assert response.status_code == response.json()["code"] == 400
        assert response.json()["data"]["fields"][0]["field"] == "body.categoryId"
        response = client.post(
            "/api/report-tasks",
            json={"instruction": "统计", "categoryId": "a" * 32, "idempotencyKey": "abcdefgh", "sessionId": "client"},
        )
        assert response.status_code == response.json()["code"] == 400
        assert response.json()["data"]["fields"][0]["field"] == "body.sessionId"
        response = client.post("/api/report-categories", json={"name": "  "})
        assert response.status_code == response.json()["code"] == 400
        response = client.put("/api/reports/demo/active-version", json={"version": 0})
        assert response.status_code == response.json()["code"] == 400
        publication = {"name": "统计", "version": 1, "expectedPublishedVersion": None}
        for field, value in (("name", "  "), ("description", "长" * 201), ("source", "user")):
            invalid = client.put("/api/reports/demo/publication", json=publication | {field: value})
            assert invalid.status_code == invalid.json()["code"] == 400
            assert invalid.json()["data"]["fields"][0]["field"] == "body." + field
        assert client.get("/missing").json() == {"code": 404, "message": "资源不存在", "data": None}
        for path in ("/", "/assets/app.js", "/embedded-test"):
            assert client.get(path).status_code == 404


def test_report_without_filters_executes_saved_sql_for_every_read(tmp_path):
    settings = Settings(_env_file=None, report_dir=tmp_path)
    store = Store.__new__(Store)
    store.settings = settings
    sql = "SELECT port FROM main.visits"
    dataset = dict(
        datasetId="k",
        dialect="mysql",
        queryVersion=3,
        scriptPath=store.save_script(sql, sql=True),
        columns={"port": "string"},
        rows=[{"port": "归档值"}],
        parameters={},
        filters={},
        timeBounds=[],
        returnedRows=1,
        truncated=False,
        generatedAt="2026-11-19T08:00:00Z",
    )
    definition = dict(dataset=dataset, blocks=[{"kind": "table"}])
    store.report_snapshot = lambda *args, version: {"version": 2, "definition": json.dumps(definition)}
    policy = Policy(tables={"main": {"visits": ["port"]}}, download=True)
    business = tmp_path / "ports.db"
    with closing(sqlite3.connect(business)) as db, db:
        db.execute("CREATE TABLE visits(port TEXT)")
        db.execute("INSERT INTO visits VALUES ('西港')")

    def execute(statement, bindings, current, _cancelled, _progress, tables):
        assert current == policy and tables == current.tables
        with closing(sqlite3.connect(business)) as db:
            rows = [{"port": port} for (port,) in db.execute(statement, bindings)]
        return dict(
            columns=dataset["columns"],
            rows=rows,
            returnedRows=len(rows),
            truncated=False,
            generatedAt="2026-11-21T08:00:00Z",
        )

    app = create_app(settings, store)
    app.dependency_overrides[authenticate] = lambda: ("alice", policy)
    with TestClient(app) as client:
        app.state.choice_query = SimpleNamespace(
            authorized_tables=lambda *_: policy.tables, execute=execute, engine=SimpleNamespace(dispose=lambda: None)
        )
        base = "/api/reports/demo"
        first = client.get(base + "/data").json()["data"]
        assert not first["filters"]["datasets"] and first["datasets"]["k"]["rows"] == [{"port": "西港"}]
        with closing(sqlite3.connect(business)) as db, db:
            db.execute("UPDATE visits SET port='东港'")
        download = client.get(base + "/download?v=2")
        assert download.headers["Content-Disposition"].endswith('v2.json"')
        for response in (
            client.get(base + "/data"),
            client.post(base + "/data", json={}),
            client.get("/reports/demo?v=2"),
            client.get(base + "/view?v=2"),
            download,
        ):
            assert response.status_code == response.json()["code"] == 200
            page = response.json()["data"]
            assert page["version"] == 2 and page["datasets"]["k"]["rows"] == [{"port": "东港"}]
        store.report_path(dataset["scriptPath"]).unlink()
        failed = client.get(base + "/data")
        assert failed.status_code == failed.json()["code"] == 500 and failed.json()["data"] is None
        definition.clear()
        assert client.get("/reports/demo?v=2").status_code == 409


def test_live_report_queries_multiple_datasets_in_parallel(tmp_path):
    settings = Settings(_env_file=None, report_dir=tmp_path)
    store = Store.__new__(Store)
    store.settings = settings
    datasets = {
        "ports": dict(
            datasetId="ports",
            dialect="mysql",
            queryVersion=3,
            scriptPath=store.save_script("SELECT port FROM main.visits", sql=True),
            columns={"port": "string"},
            rows=[],
            parameters={},
            filters={},
            timeBounds=[],
            returnedRows=0,
            truncated=False,
            generatedAt="2026-11-19T08:00:00Z",
        ),
        "kinds": dict(
            datasetId="kinds",
            dialect="mysql",
            queryVersion=3,
            scriptPath=store.save_script("SELECT kind FROM main.visits", sql=True),
            columns={"kind": "string"},
            rows=[],
            parameters={},
            filters={},
            timeBounds=[],
            returnedRows=0,
            truncated=False,
            generatedAt="2026-11-19T08:00:00Z",
        ),
    }
    definition = dict(
        dataset=datasets["ports"],
        datasets={"kinds": datasets["kinds"]},
        blocks=[{"kind": "table"}, {"kind": "table", "datasetId": "kinds"}],
        summary="本报表展示港口和船型明细。",
    )
    store.report_snapshot = lambda *args, version: {"version": 1, "definition": json.dumps(definition)}
    policy = Policy(tables={"main": {"visits": ["port", "kind"]}})
    lock, both = Lock(), Event()
    failure_mode = False
    second_started, stopped = Event(), Event()
    active = peak = 0

    def execute(sql, params, current, cancelled, progress, tables):
        nonlocal active, peak
        field = "port" if "port" in sql else "kind"
        if failure_mode:
            if field == "kind":
                second_started.set()
                assert cancelled.wait(1)
                stopped.set()
                raise Failure("任务已停止", 409)
            assert second_started.wait(1)
            raise Failure("查询失败", 500)
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                both.set()
        assert both.wait(1)
        with lock:
            active -= 1
        return dict(
            columns=datasets[field + "s"]["columns"],
            rows=[{field: "示例"}],
            returnedRows=1,
            truncated=False,
            generatedAt="2026-11-22T08:00:00Z",
        )

    query = SimpleNamespace(
        authorized_tables=lambda *_: policy.tables,
        execute=execute,
        engine=SimpleNamespace(dispose=lambda: None),
    )
    app = create_app(settings, store)
    app.dependency_overrides[authenticate] = lambda: ("alice", policy)
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.choice_query = query
        result = client.get("/api/reports/demo/data?v=1").json()["data"]
        failure_mode = True
        failed = client.get("/api/reports/demo/data?v=1")
    assert peak == 2
    assert list(result["datasets"]) == ["ports", "kinds"]
    assert result["summary"] == definition["summary"]
    assert failed.status_code == failed.json()["code"] == 500
    assert stopped.is_set()


def test_live_report_limits_dataset_query_concurrency_to_twenty(tmp_path):
    settings = Settings(_env_file=None, report_dir=tmp_path)
    store = Store.__new__(Store)
    store.settings = settings
    datasets = {}
    blocks = []
    for index in range(21):
        key = f"d{index}"
        datasets[key] = dict(
            datasetId=key,
            dialect="mysql",
            queryVersion=3,
            scriptPath=store.save_script(f"SELECT {index} AS value FROM main.visits", sql=True),
            columns={"value": "integer"},
            rows=[],
            parameters={},
            filters={},
            timeBounds=[],
            returnedRows=0,
            truncated=False,
            generatedAt="2026-11-19T08:00:00Z",
        )
        blocks.append({"kind": "table", **({} if index == 0 else {"datasetId": key})})
    definition = dict(
        dataset=datasets["d0"],
        datasets={key: value for key, value in datasets.items() if key != "d0"},
        blocks=blocks,
        summary="本报表展示多组业务数据。",
    )
    store.report_snapshot = lambda *args, version: {"version": 1, "definition": json.dumps(definition)}
    policy = Policy(tables={"main": {"visits": ["value"]}})
    lock, release = Lock(), Event()
    active = peak = 0

    def execute(sql, params, current, cancelled, progress, tables):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 20:
                release.set()
        assert release.wait(1)
        with lock:
            active -= 1
        return dict(
            columns={"value": "integer"},
            rows=[{"value": 1}],
            returnedRows=1,
            truncated=False,
            generatedAt="2026-11-22T08:00:00Z",
        )

    query = SimpleNamespace(
        authorized_tables=lambda *_: policy.tables,
        execute=execute,
        engine=SimpleNamespace(dispose=lambda: None),
    )
    app = create_app(settings, store)
    app.dependency_overrides[authenticate] = lambda: ("alice", policy)
    with TestClient(app) as client:
        app.state.choice_query = query
        result = client.get("/api/reports/demo/data?v=1").json()["data"]
    assert peak == 20
    assert list(result["datasets"]) == list(datasets)


def test_filter_choices_uses_saved_query_and_search_binding_without_frequency_limit():
    from server.query.policy import validate

    policy = Policy(
        tables={"biz": {"ports": ["id", "name"]}},
    )
    saved = {"sql": "SELECT id AS value, name AS label FROM biz.ports WHERE id >= :min_id", "parameters": {"min_id": 1}}
    dataset = dict(datasetId="k", filterLabels={"port": "港区"}, filterSources={"port": saved})

    def snapshot(report_id, owner, current, *, version):
        assert (report_id, owner, current, version) == ("r", "alice", policy, 3)
        return {
            "version": version,
            "definition": json.dumps({"dataset": dataset, "filterLayout": {"controls": {"port": "select"}}}),
        }

    def execute(sql, params, current, cancelled, *, authorized_tables):
        assert authorized_tables == policy.tables
        assert current == policy
        if "filter_search" not in params:
            assert "LIMIT 50" not in validate(sql, params, policy.tables)
            return {"rows": [{"value": i, "label": str(i)} for i in range(75)]}
        assert params == {"min_id": 1, "filter_search": "%西%"} and "LIMIT 50" in validate(sql, params, policy.tables)
        return {"rows": [{"value": 12, "label": "西港"}]}

    store = SimpleNamespace(report_snapshot=snapshot)
    app = create_app(Settings(_env_file=None), store=store)
    app.dependency_overrides[authenticate] = lambda: ("alice", policy)
    with TestClient(app) as client:
        app.state.choice_query = SimpleNamespace(execute=execute, engine=SimpleNamespace(dispose=lambda: None))
        url = "/api/reports/r/filter-choices?v=3&datasetId=k"
        for _ in range(125):
            result = client.get(url, params={"v": 3, "datasetId": "k", "parameter": "port", "search": "西"})
            assert result.json() == {"code": 200, "message": "查询成功", "rows": [{"value": 12, "label": "西港"}]}
        assert len(client.get(url + "&parameter=port").json()["rows"]) == 75
        assert client.get(url + "&parameter=unknown").status_code == 404
        assert client.get(url + "&parameter=port&search=" + "x" * 101).status_code == 400


def test_identity_accepts_user_id_from_remote_proxy():
    policy = Policy()
    app = create_app(SimpleNamespace(policy=lambda: policy), store=object())
    with TestClient(app, client=("192.168.0.99", 49412), raise_server_exceptions=False) as client:
        assert client.post("/api/login", json={}).status_code == 404
        assert client.post("/api/logout", json={}).status_code == 404
        response = client.get("/api/identity")
        assert response.status_code == response.json()["code"] == 401
        response = client.get("/api/identity", headers={"user_id": "user-42"})
        assert response.json() == {
            "code": 200,
            "message": "操作成功",
            "data": {"userId": "user-42", "canDownload": False},
        }
        assert client.get("/api/identity", headers={"user_id": "new-user"}).json()["data"]["userId"] == "new-user"
        response = client.get("/api/reports/example/download", headers={"user_id": "user-42"})
        assert response.status_code == response.json()["code"] == 401


def test_local_proxy_requires_user_id_header():
    settings = SimpleNamespace(policy=lambda: Policy())
    app = create_app(settings, store=object())
    with TestClient(app, client=("127.0.0.1", 39000)) as client:
        assert client.get("/api/identity").status_code == 401
        assert client.get("/api/identity", headers={"X-User-Id": "alice"}).status_code == 401
        assert client.get("/api/identity", headers={"user_id": "alice"}).json()["data"]["userId"] == "alice"


def test_proxied_writes_accept_gateway_origin(monkeypatch):
    submitted = []
    moved = []
    deleted = []
    store = SimpleNamespace(
        submit=lambda *args: submitted.append(args) or "task-1",
        task=lambda *args: {"id": "task-1"},
        move_report=lambda *args: moved.append(args),
        remove_category=lambda *args: deleted.append(args),
    )
    policy = Policy()
    settings = SimpleNamespace(policy=lambda: policy)
    category_id = "a" * 32
    body = {"instruction": "统计", "categoryId": category_id, "idempotencyKey": "gateway-test"}
    headers = {"user_id": "alice", "Origin": "https://portal.example"}
    with TestClient(create_app(settings, store=store), base_url="http://backend.example") as client:
        denied = client.post("/api/report-tasks", headers={"Origin": headers["Origin"]}, json=body)
        assert denied.status_code == 401
        assert denied.json()["message"] == "缺少有效的用户身份"
        assert client.post("/api/report-tasks", headers=headers, json=body).status_code == 200
        assert (
            client.put("/api/reports/demo/category", headers=headers, json={"categoryId": category_id}).status_code
            == 200
        )
        assert client.delete(f"/api/report-categories/{category_id}", headers=headers).status_code == 200
    assert submitted == [
        ("alice", policy, "generate", {"instruction": "统计", "categoryId": category_id}, "gateway-test")
    ]
    assert moved == [("demo", policy, category_id)]
    assert deleted == [("alice", category_id)]


@pytest.mark.parametrize("error", [Failure("数据库暂不可用", 503), SQLAlchemyError(), RuntimeError()])
def test_server_failures_return_500(error):
    def unavailable(*args):
        raise error

    store = SimpleNamespace(move_report=unavailable)
    settings = SimpleNamespace(policy=lambda: Policy())
    with TestClient(create_app(settings, store=store), raise_server_exceptions=False) as client:
        response = client.put("/api/reports/demo/category", headers={"user_id": "alice"}, json={"categoryId": "a" * 32})
    assert response.status_code == response.json()["code"] == 500
    assert response.json()["data"] is None


def test_delete_report_uses_identity_and_returns_empty_success():
    policy = Policy()
    deleted = []
    store = SimpleNamespace(remove_report=lambda *args: deleted.append(args))
    settings = SimpleNamespace(policy=lambda: policy)
    with TestClient(create_app(settings, store=store)) as client:
        response = client.delete("/api/reports/report-1", headers={"user_id": "alice"})
    assert response.json() == {"code": 200, "message": "删除成功", "data": None}
    assert deleted == [("report-1", "alice", policy)]


def test_script_paths_finds_only_valid_nested_script_references():
    valid = "scripts/" + "a" * 64 + ".sql"
    value = {"dataset": {"scriptPath": valid}, "nested": [{"scriptPath": "../secret.sql"}]}
    assert list(script_paths(value)) == [valid]


def test_active_report_tasks_can_be_discovered_without_a_task_id():
    policy = Policy()
    queries = []
    row = dict(
        taskId="queued-task",
        kind="generate",
        status="waiting_input",
        createdAt=0,
        categoryId="category-1",
        reportId=None,
        baseVersion=None,
        instruction="统计报警",
    )

    def active_report_tasks(*args):
        queries.append(args)
        return [row]

    settings = SimpleNamespace(policy=lambda: policy, time_zone=ZoneInfo("UTC"))
    with TestClient(create_app(settings, store=SimpleNamespace(active_report_tasks=active_report_tasks))) as client:
        assert client.get("/api/report-tasks").status_code == 401
        result = client.get("/api/report-tasks", headers={"user_id": "alice"})
    assert result.status_code == result.json()["code"] == 200
    assert result.json()["rows"] == [dict(row, createdAt="1970-01-01 00:00:00", createdAtEpoch=0)]
    assert queries == [("alice", policy)]


def test_report_creation_returns_the_server_session_id():
    policy = Policy()
    payload = dict(instruction="统计", categoryId="a" * 32)
    snapshot = dict(
        taskId="server-task", sessionId="server-session", status="queued", createdAt=0, history=[{"phaseStartedAt": 60}]
    )
    submitted = []

    def submit(owner, current_policy, kind, body, idem):
        submitted.append((owner, current_policy, kind, body, idem))
        return snapshot["taskId"]

    store = SimpleNamespace(submit=submit, task=lambda *_: snapshot)
    app = create_app(SimpleNamespace(policy=lambda: policy, time_zone=ZoneInfo("UTC")), store=store)
    with TestClient(app) as client:
        result = client.post(
            "/api/report-tasks", headers={"user_id": "alice"}, json=dict(payload, idempotencyKey="abcdefgh")
        )
    assert result.status_code == result.json()["code"] == 200
    assert result.json()["data"] == dict(
        snapshot,
        createdAt="1970-01-01 00:00:00",
        createdAtEpoch=0,
        history=[dict(phaseStartedAt="1970-01-01 00:01:00", phaseStartedAtEpoch=60)],
    )
    assert submitted == [("alice", policy, "generate", payload, "abcdefgh")]


@pytest.mark.parametrize("kind", ["generate", "revision"])
def test_task_submission_has_no_request_frequency_limit(kind):
    snapshot = {"taskId": "t", "sessionId": "s", "status": "queued"}
    store = SimpleNamespace(submit=Mock(return_value="t"), task=lambda *_: snapshot)
    url = "/api/report-tasks" if kind == "generate" else "/api/reports/" + "b" * 32 + "/revisions"
    payload = {"instruction": "统计", **({"categoryId": "a" * 32} if kind == "generate" else {"baseVersion": 1})}
    with TestClient(create_app(Settings(_env_file=None), store=store)) as client:
        for index in range(25):
            response = client.post(
                url, headers={"user_id": "alice"}, json=dict(payload, idempotencyKey=f"request-{index:02}")
            )
            assert response.status_code == response.json()["code"] == 200
    assert store.submit.call_count == 25
    assert all(call.args[2] == kind for call in store.submit.call_args_list)


async def test_same_user_can_open_five_sse_connections_without_database_registration():
    snapshot = dict(taskId="t", sessionId="s", status="completed", eventId=1, result={"reportId": "r", "version": 1})
    app = create_app(Settings(_env_file=None), SimpleNamespace(task=lambda *_: snapshot))
    opened, snapshots = [], []
    all_open = asyncio.Event()
    scope = dict(
        type="http",
        asgi={"version": "3.0", "spec_version": "2.4"},
        http_version="1.1",
        method="GET",
        scheme="http",
        path="/api/report-tasks/t/events",
        query_string=b"eventVersion=2",
        root_path="",
        headers=[(b"user_id", b"alice")],
        client=("testclient", 1),
        server=("test", 80),
    )

    async def request():
        received = asyncio.Queue()
        received.put_nowait({"type": "http.request", "body": b"", "more_body": False})

        async def send(message):
            if message["type"] == "http.response.start":
                opened.append(message["status"])
                if len(opened) == 5:
                    all_open.set()
            if message["type"] == "http.response.body" and message.get("body"):
                await all_open.wait()
                snapshots.append(message["body"])

        await app(dict(scope), received.get, send)

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(asyncio.gather(*(request() for _ in range(5))), timeout=3)
    assert opened == [200] * 5
    assert len(snapshots) == 5 and all(b"event: snapshot" in body for body in snapshots)


@pytest.mark.parametrize("mode", ["live", "snapshot", "resume_after_completion"])
@pytest.mark.parametrize("event_version", [1, 2])
async def test_report_sse_delivers_conversation_and_published_version(mode, event_version):
    connections = []
    sent_question = Event()
    if mode != "live":
        sent_question.set()
    question = {"id": "question", "role": "assistant", "kind": "clarification", "text": "请明确时间范围"}
    answer = {"id": "report", "role": "assistant", "kind": "report", "text": "已生成报表版本。"}
    instruction = {"id": "task-user-0", "role": "user", "kind": "instruction", "text": "统计告警"}
    supplement = {"id": "task-user-1", "role": "user", "kind": "answer", "text": "本月"}
    queued = dict(
        taskId="task", sessionId="server-session", status="queued", eventId=1, conversationMessage=instruction
    )
    waiting = dict(
        taskId="task", sessionId="server-session", status="waiting_input", eventId=2, assistantMessage=question
    )
    resumed = dict(queued, eventId=3, conversationMessage=supplement)
    completed = dict(
        taskId="task",
        sessionId="server-session",
        status="completed",
        eventId=4,
        assistantMessage=answer,
        conversationMessage=answer,
        reportId="report",
        version=2,
    )
    from server.reports.service import public_snapshot

    definition = dict(
        dataset=dict(
            datasetId="d",
            dialect="mysql",
            queryVersion=1,
            sql="SELECT region",
            parameters={},
            columns={"地区": "string"},
            rows=[],
            returnedRows=0,
            truncated=False,
            generatedAt="2026-11-19T08:00:00Z",
        ),
        blocks=[{"kind": "table"}],
        summary="本报表展示告警地区明细。",
    )
    fresh = definition["dataset"] | {"returnedRows": 1, "rows": [{"地区": "西港"}]}
    expected = definition | {"dataset": fresh}
    snapshot = public_snapshot(expected, "report", 2, ZoneInfo("Asia/Shanghai"))
    report_reads = []
    activity = dict(activityId="probe", kind="query", title="统计", attempt=1, status="succeeded", returnedRows=2)
    model_metrics = dict(
        call=2,
        state="streaming",
        inputTokens=1800,
        outputTokens=320,
        tokensPerSecond=42.7,
        elapsedSeconds=7.5,
        firstChunkMs=680,
        updatedAt=60,
    )
    v2_records = [
        dict(item, phase=item["status"], serverTime=60, eventId=item["eventId"] * 3)
        for item in (queued, waiting, resumed, completed)
    ]
    v2_records.insert(3, dict(type="activity.updated", activity=activity, serverTime=60, taskId="task", eventId=10))
    v2_records.insert(4, dict(type="message.upserted", item=answer, serverTime=60, taskId="task", eventId=11))

    class EventStore(Store):
        def __init__(self):
            pass

        def task(self, task_id, owner, current_policy, version=1):
            state = completed if sent_question.is_set() else waiting
            state = dict(state, phase=state["status"], modelMetrics=model_metrics)
            if event_version == 2:
                state = dict(state, eventId=state["eventId"] * 3)
            if version == 2:
                state.update(
                    schemaVersion=2,
                    activities=[activity] if sent_question.is_set() else [],
                    messages=[answer] if sent_question.is_set() else [question],
                )
                if state["status"] == "completed":
                    state["result"] = {"reportId": "report", "version": 2}
            return state

        def report_snapshot(self, report_id, owner, policy, *, version=None):
            report_reads.append((report_id, owner, version))
            return {"version": 2, "definition": json.dumps(definition)}

        @contextmanager
        def db(self, write=False, *, scheduler=False):
            connections.append((write, scheduler))
            yield self

        def exec_driver_sql(self, sql, params):
            assert sql.startswith("SELECT seq")
            if sql.startswith("SELECT seq"):
                available = [queued, waiting, resumed, completed] if sent_question.is_set() else [queued, waiting]
                if event_version == 2:
                    available = v2_records if sent_question.is_set() else v2_records[:2]
                rows = [
                    dict(seq=item["eventId"], body=json.dumps(item))
                    for item in available
                    if item["eventId"] > params[1]
                ]
                return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    policy = Policy()
    app = create_app(SimpleNamespace(policy=lambda: policy), EventStore())
    headers = [(b"user_id", b"alice")]
    if mode != "snapshot":
        headers.append((b"last-event-id", b"0" if mode == "live" else b"12" if event_version == 2 else b"4"))
    scope = dict(
        type="http",
        asgi={"version": "3.0", "spec_version": "2.4"},
        http_version="1.1",
        method="GET",
        scheme="http",
        path="/api/report-tasks/task/events",
        query_string=f"eventVersion={event_version}".encode() + (b"&cursor=99" if mode == "live" else b""),
        root_path="",
        headers=headers,
        client=("testclient", 1),
        server=("test", 80),
    )
    received = asyncio.Queue()
    received.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    frames = []

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert dict(message["headers"])[b"content-type"].startswith(b"text/event-stream")
        if message["type"] != "http.response.body" or not message.get("body"):
            return
        lines = message["body"].decode().splitlines()
        frame = dict(line.split(": ", 1) for line in lines if line)
        frames.append(frame)
        if frame.get("id") == ("6" if event_version == 2 else "2"):
            assert message["more_body"]
            sent_question.set()

    async with app.router.lifespan_context(app):
        app.state.choice_query = SimpleNamespace(execute=lambda *_: fresh, engine=SimpleNamespace(dispose=lambda: None))
        await asyncio.wait_for(app(scope, received.get, send), timeout=5)
    assert all(not write and not scheduler for write, scheduler in connections)
    data = [json.loads(frame["data"])["data"] for frame in frames]
    assert {item["sessionId"] for item in data} == {"server-session"}
    if mode == "live":
        heartbeat = next(item for frame, item in zip(frames, data) if frame["event"] == "heartbeat")
        assert heartbeat["phase"] == "waiting_input" and heartbeat["modelMetrics"] == model_metrics
    if event_version == 2:
        assert report_reads == [] and all("report" not in item for item in data)
        assert frames[-1]["event"] == "snapshot" and data[-1]["result"] == {"reportId": "report", "version": 2}
        assert data[-1]["activities"] == [activity] and data[-1]["messages"] == [answer]
        if mode == "live":
            deltas = [item for item in data if "type" in item]
            assert [item["eventId"] for item in deltas] == [3, 6, 9, 10, 11, 12]
            assert deltas[3]["type"] == "activity.updated" and deltas[3]["activity"] == activity
            assert deltas[4]["type"] == "message.upserted" and deltas[4]["item"] == answer
            assert deltas[-1]["result"] == data[-1]["result"]
        else:
            assert len(frames) == 1
        return
    assert report_reads == [("report", "alice", 2)]
    assert [item["report"] for item in data if "report" in item] == [snapshot]
    assert all("html" not in item for item in data)
    assert [item["reportUrl"] for item in data if "reportUrl" in item] == ["/reports/report?v=2"]
    if mode != "live":
        assert [(item.get("id"), item["event"]) for item in frames] == [("4", "snapshot")]
        return
    assert [(item.get("id"), item["event"]) for item in frames] == [
        ("1", "progress"),
        ("2", "progress"),
        (None, "heartbeat"),
        ("3", "progress"),
        ("4", "progress"),
        ("4", "snapshot"),
    ]
    assert data[4]["report"] == snapshot and "report" not in data[5]
    assert [item["conversationMessage"] for item in data if "conversationMessage" in item] == [
        instruction,
        question,
        supplement,
        answer,
        answer,
    ]
