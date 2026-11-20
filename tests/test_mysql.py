import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from server.agent.runtime import Runtime
from server.api.app import create_app
from server.config import Failure
from server.reports.service import ReportService
from server.tasks.worker import execute

pytestmark = pytest.mark.mysql


def script_args(sql):
    return dict(script=f"def build_query(filters, available_tables):\n    return {{'sql': {sql!r}, 'parameters': {{}}}}",
                filters={}, trials=[])


def submit_generation(store, policy, owner, instruction, key, category_id=None):
    if category_id is None:
        categories = store.categories(owner)
        category_id = (categories[0] if categories else store.save_category(owner, "测试类别"))["categoryId"]
    return store.submit(owner, policy, "generate", {"instruction": instruction, "categoryId": category_id}, key)


def generate(env, owner="alice", key="generate-key", category_id=None):
    settings, store, query, _, a, b, _ = env
    policy = settings.policy()
    task_id = submit_generation(store, policy, owner, "统计", key, category_id)
    task = store.claim("test-worker")
    assert task["id"] == task_id
    data = query.execute(
        f"SELECT c.name, SUM(o.amount) AS total FROM `{a}`.orders o JOIN `{b}`.customers c ON o.customer_id=c.id GROUP BY c.name ORDER BY c.name",
        {},
        policy,
        threading.Event(),
    )
    report = ReportService(store).publish(
        task_id, data, [{"kind": "bar", "x": "name", "y": "total"}], "按客户统计所选范围内的订单金额。"
    )
    return task_id, report, data


def test_mysql_cross_database_readonly_and_precision(mysql_env):
    settings, store, query, _, a, b, _ = mysql_env
    policy = settings.policy()
    with store.db() as db:
        for table in ("tasks", "reports"):
            assert not db.exec_driver_sql(
                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME='tenant'",
                (table,),
            ).scalar_one()
    meta = query.metadata(policy)
    assert a in meta["tables"] and b in meta["tables"]
    assert "secret" not in meta["tables"][a]["orders"]
    task_id, report, data = generate(mysql_env)
    snapshot = store.task(task_id, "alice", policy)
    assert snapshot["history"][-1]["eventId"] == snapshot["eventId"]
    assert snapshot["history"][-1]["status"] == "completed"
    assert snapshot["history"][0]["phase"] == "queued"
    assert "sql" not in json.dumps(snapshot)
    assert data["rows"] == [{"name": "A", "total": "32.34"}, {"name": "B", "total": "7.66"}]
    saved = store.report(report["reportId"], "alice", policy)
    html = saved["html"]
    assert "32.34" in html and "SELECT" not in html and settings.mysql_url.get_secret_value() not in html
    assert store.report_path(saved["html_path"]).is_file()
    with store.db() as db:
        columns = {
            row[0]
            for row in db.exec_driver_sql(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='versions'"
            )
        }
    assert "html_path" in columns and "html" not in columns
    with query.engine.connect() as conn:
        with pytest.raises(DBAPIError):
            conn.exec_driver_sql(f"DELETE FROM `{a}`.orders")


def test_legacy_database_html_is_migrated_to_files(mysql_env):
    settings, store, *_ = mysql_env
    report_id = "a" * 32
    with store.engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE versions DROP COLUMN html_path")
        db.exec_driver_sql("ALTER TABLE versions ADD COLUMN html MEDIUMTEXT NOT NULL AFTER definition")
        db.exec_driver_sql(
            "INSERT INTO versions(report_id,version,definition,html) VALUES(%s,1,%s,%s)",
            (report_id, "{}", "<html>历史报表</html>"),
        )
    store.initialize()
    with store.db() as db:
        row = (
            db.exec_driver_sql("SELECT html_path FROM versions WHERE report_id=%s AND version=1", (report_id,))
            .mappings()
            .one()
        )
    assert row["html_path"] == f"{report_id}/v1-legacy.html"
    assert store.read_report(row["html_path"]) == "<html>历史报表</html>"


def test_legacy_report_schema_keeps_current_version_and_assigns_category(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    _, report, _ = generate(mysql_env)
    report_id = report["reportId"]
    with store.db(True) as db:
        db.exec_driver_sql(
            "ALTER TABLE reports DROP FOREIGN KEY reports_category_fk, DROP FOREIGN KEY reports_active_version_fk"
        )
        db.exec_driver_sql("ALTER TABLE reports DROP COLUMN category_id, RENAME COLUMN active_version TO version")
        db.exec_driver_sql("ALTER TABLE versions MODIFY report_id CHAR(32) COLLATE utf8mb4_0900_ai_ci NOT NULL")
        db.exec_driver_sql("DROP TABLE report_categories")
    store.initialize()
    store.initialize()
    migrated = store.report(report_id, "alice", policy)
    assert migrated["version"] == migrated["active_version"] == 1
    assert store.categories("alice") == [{"categoryId": migrated["category_id"], "name": "未分类"}]


def test_category_crud_and_version_switch(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    alice, bob = {"X-User-Id": "alice"}, {"X-User-Id": "bob"}
    categories_url = "/api/report-categories"
    with TestClient(create_app(settings, store)) as client:
        created = client.post(categories_url, headers=alice, json={"name": " 统计 "})
        assert created.status_code == 200
        category_id = created.json()["data"]["categoryId"]
        category_url = f"{categories_url}/{category_id}"
        assert client.get(categories_url, headers=bob).json() == {"code": 200, "message": "查询成功", "rows": []}
        assert client.delete(category_url, headers=bob).status_code == 500
        assert client.post(categories_url, headers=alice, json={"name": "统计"}).status_code == 409
        updated = client.put(category_url, headers=alice, json={"name": "订单统计"})
        assert updated.json()["data"] == {"categoryId": category_id, "name": "订单统计"}

        request = {"categoryId": category_id, "instruction": "统计", "idempotencyKey": "queue-test"}
        assert client.post("/api/report-tasks", headers=bob, json=request).status_code == 500
        accepted = client.post("/api/report-tasks", headers=alice, json=request)
        assert accepted.status_code == accepted.json()["code"] == 200
        assert accepted.json()["data"]["sessionId"] == accepted.json()["data"]["taskId"]
        assert (
            client.post("/api/report-tasks", headers=alice, json=request).json()["data"]["sessionId"]
            == accepted.json()["data"]["sessionId"]
        )
        assert client.delete(category_url, headers=alice).status_code == 409
        store.cancel(accepted.json()["data"]["taskId"], "alice", policy)

        _, report, dataset = generate(mysql_env, category_id=category_id)
        report_id = report["reportId"]
        report_url, preview = f"/api/reports/{report_id}", f"/reports/{report_id}"
        assert client.get("/api/reports", headers=alice).json()["rows"][0]["categoryName"] == "订单统计"
        assert client.delete(category_url, headers=alice).status_code == 409

        def revise(base, key):
            task = store.submit("alice", policy, "revision", dict(reportId=report_id, baseVersion=base), key)
            assert store.claim("worker")["id"] == task
            return task, ReportService(store).publish(task, dataset, [{"kind": "table"}], "使用表格展示订单。")

        revision_task, revised = revise(1, "revision-key-1")
        assert revised["version"] == 2
        assert client.get(preview, headers=alice).text != client.get(preview + "?v=1", headers=alice).text
        assert client.get(preview + "?v=0", headers=alice).status_code == 400
        assert client.get(preview + "?v=3", headers=alice).status_code == 404
        assert client.get(report_url + "/versions", headers=bob).status_code == 500
        switch = report_url + "/active-version"
        assert client.put(switch, headers=alice, json={"version": 3}).status_code == 404
        assert client.put(switch, headers=bob, json={"version": 1}).status_code == 500
        assert client.put(switch, headers=alice, json={"version": 1}).status_code == 200
        assert client.get(report_url + "/versions", headers=alice).json()["rows"] == [
            {"version": 2, "active": False},
            {"version": 1, "active": True},
        ]
        assert client.get(preview, headers=alice).text == client.get(preview + "?v=1", headers=alice).text
        stream_url = f"/api/report-tasks/{revision_task}/events"
        stream = client.get(stream_url, headers=alice)
        result = next(json.loads(line[6:])["data"] for line in stream.text.splitlines() if line.startswith("data: "))
        assert result["version"] == 2 and result["reportUrl"] == preview + "?v=2"
        assert result["html"] == client.get(result["reportUrl"], headers=alice).text
        assert client.get(stream_url, headers=bob).status_code == 500
        assert revise(1, "revision-key-2")[1]["version"] == 3
        download = client.get(report_url + "/download?v=2", headers=alice)
        assert download.headers["Content-Disposition"].endswith('-v2.html"')

        new_id = client.post(categories_url, headers=alice, json={"name": "归档"}).json()["data"]["categoryId"]
        assert client.put(report_url + "/category", headers=alice, json={"categoryId": new_id}).status_code == 200
        assert client.delete(category_url, headers=alice).json() == {"code": 200, "message": "操作成功", "data": None}
        assert client.get("/api/reports", headers=alice).json()["rows"][0]["categoryId"] == new_id


def test_mysql_monthly_table_family_discovery_and_union(mysql_env):
    settings, _, query, _, database, _, _ = mysql_env
    policy = settings.policy()
    metadata = query.metadata(policy)
    family = {name for name in metadata["tables"][database] if name.startswith("track_list")}
    assert family == {"track_list202409", "track_list202410"}
    assert metadata["tables"][database]["track_list202409"] == {"id": "int", "recorded_at": "datetime"}
    data = query.execute(
        f"SELECT id,recorded_at FROM `{database}`.track_list202409 WHERE recorded_at>=:start "
        f"UNION ALL SELECT id,recorded_at FROM `{database}`.track_list202410 WHERE recorded_at<:end "
        "ORDER BY recorded_at",
        {"start": "2024-09-01", "end": "2024-11-01"},
        policy,
        threading.Event(),
        authorized_tables=metadata["tables"],
    )
    assert [row["id"] for row in data["rows"]] == [1, 2]


def test_result_limits_close_stream_without_reusing_dirty_connection(mysql_env):
    settings, _, query, _, a, _, _ = mysql_env
    settings.max_rows = 1
    policy = settings.policy()
    data = query.execute(f"SELECT id FROM `{a}`.orders ORDER BY id", {}, policy, threading.Event())
    assert data["truncated"] and data["returnedRows"] == 1
    data = query.execute(f"SELECT SUM(amount) AS total FROM `{a}`.orders", {}, policy, threading.Event())
    assert not data["truncated"] and data["rows"][0]["total"] == "40.00"


async def test_refresh_no_model_and_revision_reuses_dataset(mysql_env):
    settings, store, query, admin, a, _, _ = mysql_env
    policy = settings.policy()
    _, report, _ = generate(mysql_env)
    with admin.begin() as db:
        db.exec_driver_sql(f"UPDATE `{a}`.orders SET amount=22.34 WHERE id=1")
    payload = {"reportId": report["reportId"], "baseVersion": 1}
    task_id = store.submit("alice", policy, "refresh", payload, "refresh-key")
    assert store.submit("alice", policy, "refresh", payload, "refresh-key-2") == task_id
    claimed = store.claim("worker")

    class ForbiddenModel:
        def __getattribute__(self, key):
            raise AssertionError("Refresh must not touch model")

    await execute(settings, store, query, ReportService(store), claimed, model=ForbiddenModel())
    assert store.task(task_id, "alice", policy)["status"] == "completed"
    latest = store.report(report["reportId"], "alice", policy)
    assert latest["version"] == 2 and "42.34" in latest["html"] and "当前查询返回2行" in latest["html"]
    assert store.submit("alice", policy, "refresh", payload, "refresh-key-2") == task_id
    payload = {"reportId": report["reportId"], "baseVersion": 2, "instruction": "改为表格"}
    revision = store.submit("alice", policy, "revision", payload, "revision-key")
    store.claim("worker")
    definition = json.loads(latest["definition"])
    ReportService(store).publish(revision, definition["dataset"], [{"kind": "table"}], definition["summary"])
    assert store.report(report["reportId"], "alice", policy)["version"] == 3


def test_version_race_and_cancel_prevent_publication(mysql_env):
    settings, store, _, _, _, _, _ = mysql_env
    policy = settings.policy()
    _, report, dataset = generate(mysql_env)
    payload = {"reportId": report["reportId"], "baseVersion": 1, "instruction": "改为表格"}
    first = store.submit("alice", policy, "revision", payload, "revision-1")
    second = store.submit("alice", policy, "revision", payload, "revision-2")
    assert store.claim("worker1")["id"] == first
    assert store.claim("worker2") is None
    # Simulate a worker already running a second revision so publication still checks the base version.
    with store.db(True) as db:
        db.exec_driver_sql("UPDATE tasks SET session='parallel-test' WHERE id=%s", (second,))
    assert store.claim("worker2")["id"] == second
    ReportService(store).publish(first, dataset, [{"kind": "table"}], "按客户统计所选范围内的订单金额。")
    with pytest.raises(Failure):
        ReportService(store).publish(second, dataset, [{"kind": "table"}], "按客户统计所选范围内的订单金额。")
    assert store.report(report["reportId"], "alice", policy)["version"] == 2
    assert len(list((settings.report_dir / report["reportId"]).glob("v2-*.html"))) == 1
    store.cancel(second, "alice", policy)
    with pytest.raises(Failure):
        ReportService(store).publish(second, dataset, [{"kind": "table"}], "按客户统计所选范围内的订单金额。")
    assert len(list((settings.report_dir / report["reportId"]).glob("v2-*.html"))) == 1


def test_new_report_sessions_leases_and_idempotency(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    first = submit_generation(store, policy, "alice", "统计", "same-key")
    assert submit_generation(store, policy, "alice", "统计", "same-key") == first
    with pytest.raises(Failure):
        submit_generation(store, policy, "alice", "不同", "same-key")
    second = submit_generation(store, policy, "alice", "统计", "next-key")
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(store.claim, ["worker1", "worker2"]))
    assert {item["id"] for item in claims} == {first, second}
    assert store.task(first, "alice", policy)["sessionId"] != store.task(second, "alice", policy)["sessionId"]
    with store.db(True) as db:
        db.exec_driver_sql("UPDATE tasks SET lease=%s WHERE id=%s", (time.time() - 1, first))
        store.maintain(db)
    assert store.task(first, "alice", policy)["phase"] == "worker_lost"
    assert store.task(second, "alice", policy)["status"] == "running"


def test_wait_input_releases_slot_and_expires(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    task = submit_generation(store, policy, "alice", "统计", "wait-key")
    store.claim("worker")
    with store.db(True) as db:
        store.event(db, task, "waiting_input", "waiting_input")
    other = submit_generation(store, settings.policy(), "bob", "统计", "other-key")
    assert store.claim("worker")["id"] == other
    store.answer(task, "alice", policy, "本月")
    assert store.task(task, "alice", policy)["status"] == "queued"
    store.claim("worker")
    with store.db(True) as db:
        store.event(db, task, "waiting_input", "waiting_input")
        db.exec_driver_sql("UPDATE tasks SET updated=%s WHERE id=%s", (time.time() - settings.input_seconds - 1, task))
        store.maintain(db)
    assert store.task(task, "alice", policy)["phase"] == "expired"


def test_http_proxy_identity_origin_download_sse_and_scope_change(mysql_env):
    settings, store, _, _, _, _, policy_path = mysql_env
    task, report, _ = generate(mysql_env)
    with TestClient(create_app(settings, store), raise_server_exceptions=False) as client:
        assert client.get(f"/reports/{report['reportId']}").status_code == 401
        alice = {"X-User-Id": "alice"}
        assert client.get("/api/identity", headers=alice).json()["data"]["userId"] == "alice"
        assert client.get(f"/reports/{report['reportId']}", headers=alice).status_code == 200
        assert (
            client.post(
                f"/api/report-tasks/{task}/cancel",
                json={},
                headers=alice | {"Origin": "https://untrusted.example"},
            ).status_code
            == 401
        )
        stream = client.get(f"/api/report-tasks/{task}/events", headers=alice)
        assert "completed" in stream.text and "SELECT" not in stream.text
        assert client.get(f"/api/reports/{report['reportId']}/download", headers=alice).status_code == 200
        assert "rows" in client.get("/api/reports", headers=alice).json()
        assert client.get(f"/reports/{report['reportId']}", headers={"X-User-Id": "bob"}).status_code == 500
        policy_config = json.loads(policy_path.read_text())
        policy_config["policy_version"] = "2"
        policy_path.write_text(json.dumps(policy_config))
        assert client.get(f"/reports/{report['reportId']}", headers=alice).status_code == 500


async def test_real_runtime_uses_sdk_and_publishes(mysql_env):
    from test_agent import ScriptedModel

    settings, store, query, _, a, _, _ = mysql_env
    policy = settings.policy()
    task_id = submit_generation(store, policy, "alice", "统计订单总额", "runtime-key")
    claimed = store.claim("worker")

    class Model(ScriptedModel):
        async def _call_api(self, *args, **kwargs):
            if self.calls == 2:
                with store.db() as db:
                    dataset_id = db.exec_driver_sql("SELECT id FROM datasets WHERE task_id=%s", (task_id,)).scalar_one()
                self.steps = iter(
                    [
                        (
                            "publish_html_report",
                            {
                                "datasetId": dataset_id,
                                "blocks": [{"kind": "metric", "y": "total"}],
                                "summary": "汇总所选范围内的订单金额合计。",
                                "columnLabels": {"total": "订单金额"},
                            },
                        )
                    ]
                )
            return await super()._call_api(*args, **kwargs)

    model = Model(
        [
            ("discover_metadata", {}),
            ("trial_report_script", {
                "script": (
                    "def build_query(filters, available_tables):\n"
                    f"    sql = 'SELECT SUM(amount) AS total FROM `{a}`.orders'\n"
                    "    if filters['minimum'] is None:\n"
                    "        return {'sql': sql, 'parameters': {}}\n"
                    "    return {'sql': sql + ' WHERE amount >= :minimum', 'parameters': filters}"
                ),
                "filters": {"minimum":{"type":"integer","label":"最低金额","default":None}},
                "trials": [{"minimum":15}],
            }),
        ]
    )
    await execute(settings, store, query, ReportService(store), claimed, model)
    state = store.task(task_id, "alice", policy)
    assert state["status"] == "completed" and model.calls == 3
    published = store.report(state["reportId"], "alice", policy)
    assert "40.00" in published["html"] and "汇总订单金额" in published["html"]
    assert json.loads(published["definition"])["summary"] == "汇总所选范围内的订单金额合计"
    dataset = json.loads(published["definition"])["dataset"]
    assert dataset["queryVersion"] == 2 and "sql" not in dataset
    assert "def build_query" not in published["definition"]
    refresh = store.submit("alice", policy, "refresh", {
        "reportId": state["reportId"], "baseVersion": 1, "filters": {dataset["datasetId"]: {"minimum": 15}},
    }, "trial-refresh")
    await execute(settings, store, query, ReportService(store), store.claim("worker"), model=object())
    assert store.task(refresh, "alice", policy)["status"] == "completed"
    updated = json.loads(store.report(state["reportId"], "alice", policy)["definition"])["dataset"]
    assert updated["rows"] == [{"total":"20.00"}] and updated["scriptPath"] == dataset["scriptPath"]
    assert "script" not in updated and "script" not in dataset and store.read_script(updated["scriptPath"])


async def test_clarification_resume_preserves_model_budget(mysql_env):
    settings, store, query, *_ = mysql_env
    settings.model_calls = 1
    policy = settings.policy()
    task_id = submit_generation(store, policy, "alice", "统计", "budget-key")
    task = store.claim("worker")
    runtime = Runtime(settings, store, query, ReportService(store), task, threading.Event())
    runtime.consume("model")
    await runtime.request_clarification("业务日期采用哪个时区？")
    store.finish(task_id, "failed")
    assert store.task(task_id, "alice", policy)["status"] == "waiting_input"
    store.answer(task_id, "alice", policy, "本月")
    task = store.claim("worker")
    resumed = Runtime(settings, store, query, ReportService(store), task, threading.Event())
    with pytest.raises(Failure, match="次数上限"):
        resumed.consume("model")


async def test_report_conversation_survives_clarification_and_revision(mysql_env):
    from test_agent import ScriptedModel

    settings, store, query, *_ = mysql_env
    policy = settings.policy()
    reports = ReportService(store)
    owner = {"X-User-Id": "alice"}
    task_id = submit_generation(store, policy, "alice", "统计本年度订单", "dialogue-create")
    question = "订单跨午夜时，按哪个业务时区确定所属日期？"
    asked = ScriptedModel([("request_clarification", {"question": question})])
    try:
        await execute(settings, store, query, reports, store.claim("first-worker"), asked)
    finally:
        await asked.client.close()
    waiting = store.task(task_id, "alice", policy)
    assert waiting["status"] == "waiting_input" and waiting["clarification"] == question
    store.answer(task_id, "alice", policy, "业务日期按北京时间")

    # Complete the first turn through an actual SDK publish using an authorized dataset.
    resumed = store.claim("second-worker")
    _, _, _, _, orders_db, _, _ = mysql_env
    sql = f"SELECT SUM(amount) AS total FROM `{orders_db}`.orders"

    class Generate(ScriptedModel):
        def respond(self, request):
            if self.calls == 0:
                messages = json.dumps(json.loads(request.content), ensure_ascii=False)
                assert "统计本年度订单" in messages and "业务日期按北京时间" in messages
            if self.calls == 2:
                with store.db() as db:
                    dataset_id = db.exec_driver_sql("SELECT id FROM datasets WHERE task_id=%s", (task_id,)).scalar_one()
                self.steps = iter(
                    [
                        (
                            "publish_html_report",
                            {
                                "datasetId": dataset_id,
                                "blocks": [{"kind": "table"}],
                                "summary": "汇总本年度订单金额。",
                                "columnLabels": {"total": "订单金额"},
                            },
                        )
                    ]
                )
            return super().respond(request)

    model = Generate([("discover_metadata", {}), ("trial_report_script", script_args(sql))])
    try:
        await execute(settings, store, query, reports, resumed, model)
    finally:
        await model.client.close()
    finished = store.task(task_id, "alice", policy)
    assert finished["status"] == "completed"
    messages = [event["conversationMessage"] for event in finished["history"] if "conversationMessage" in event]
    assert [message["kind"] for message in messages] == ["instruction", "clarification", "answer", "report"]
    report_id = finished["reportId"]
    base = json.loads(store.report(report_id, "alice", policy)["definition"])
    path = f"/api/reports/{report_id}"
    with TestClient(create_app(settings, store)) as client:
        first = client.get(path + "/conversation", headers=owner).json()["data"]
        assert first["sessionId"] == task_id
        assert first["messages"] == [{key: item[key] for key in ("id", "role", "text")} for item in messages]
        assert [item["text"] for item in first["messages"]][:3] == [
            "统计本年度订单",
            question,
            "业务日期按北京时间",
        ]
        response = client.post(
            path + "/revisions",
            headers=owner,
            json={
                "instruction": "总额用指标卡展示",
                "baseVersion": 1,
                "idempotencyKey": "dialogue-revision",
            },
        )
        assert response.status_code == 200
        revision = response.json()["data"]["taskId"]
        assert revision != task_id and response.json()["data"]["sessionId"] == first["sessionId"]
        message = response.json()["data"]["conversationMessage"]
        assert message["id"] == f"{revision}-user-0" and message["kind"] == "instruction"
        pending = client.get(path + "/conversation?v=1", headers=owner).json()["data"]
        assert pending["messages"] == first["messages"] + [{key: message[key] for key in ("id", "role", "text")}]
        assert client.get(path + "/conversation", headers=owner).json()["data"] == pending

        clarify = ScriptedModel([("request_clarification", {"question": "指标卡使用哪种币种？"})])
        try:
            await execute(settings, store, query, reports, store.claim("clarifying-worker"), clarify)
        finally:
            await clarify.client.close()
        store.answer(revision, "alice", policy, "人民币")
        answered = client.get(path + "/conversation?v=1", headers=owner).json()["data"]
        assert [m["text"] for m in answered["messages"][-3:]] == ["总额用指标卡展示", "指标卡使用哪种币种？", "人民币"]

        model = ScriptedModel(
            [
                (
                    "publish_html_report",
                    {
                        "datasetId": base["dataset"]["datasetId"],
                        "blocks": [{"kind": "metric", "y": "total"}],
                        "summary": base["summary"],
                    },
                )
            ]
        )
        try:
            await execute(settings, store, query, reports, store.claim("third-worker"), model)
        finally:
            await model.client.close()
        assert store.task(revision, "alice", policy)["status"] == "completed"
        second = client.get(path + "/conversation", headers=owner).json()["data"]
        assert second["sessionId"] == first["sessionId"] and second["version"] == 2
        assert second["messages"][:-1] == answered["messages"]
        assert client.get(path + "/conversation?v=1", headers=owner).json()["data"] == first
        assert client.get(path + "/conversation", headers={"X-User-Id": "bob"}).status_code == 500


async def test_query_correction_can_continue_after_multiple_failures(mysql_env):
    settings, store, _, *_ = mysql_env

    class BrokenQuery:
        def execute(self, *args):
            raise Failure("查询字段、分组或语法需要调整")

    policy = settings.policy()
    task_id = submit_generation(store, policy, "alice", "统计", "correction-key")
    task = store.claim("worker")
    runtime = Runtime(settings, store, BrokenQuery(), ReportService(store), task, threading.Event())
    runtime.discovered = True
    runtime.authorized_tables = {}
    for sql in ("first", "first", "second", "third"):
        result = await runtime.trial_report_script(**script_args(sql))
        assert "查询字段、分组或语法需要调整" in result["message"]
    assert store.task(task_id, "alice", policy)["phase"] == "correct"


async def test_cancel_waits_for_query_and_preserves_report(mysql_env):
    settings, store, _, *_ = mysql_env
    policy = settings.policy()
    _, report, data = generate(mysql_env)
    entered = threading.Event()
    release = threading.Event()

    class SlowQuery:
        def execute(self, *args):
            entered.set()
            release.wait(3)
            return data

    task_id = store.submit("alice", policy, "refresh", {"reportId": report["reportId"], "baseVersion": 1}, "cancel-key")
    task = store.claim("worker")
    pending = asyncio.create_task(execute(settings, store, SlowQuery(), ReportService(store), task))
    await asyncio.to_thread(entered.wait, 2)
    store.cancel(task_id, "alice", policy)
    assert store.task(task_id, "alice", policy)["status"] == "running"
    release.set()
    await pending
    assert store.task(task_id, "alice", policy)["status"] == "cancelled"
    assert store.report(report["reportId"], "alice", policy)["version"] == 1


def test_long_running_task_can_publish_after_failed_render(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    _, report, data = generate(mysql_env)
    payload = {"reportId": report["reportId"], "baseVersion": 1, "instruction": "调整"}
    task_id = store.submit("alice", policy, "revision", payload, "failed-render-key")
    store.claim("worker")
    with pytest.raises(Failure):
        ReportService(store).publish(
            task_id, data, [{"kind": "metric", "y": "total"}], "按客户统计所选范围内的订单金额。"
        )
    assert store.report(report["reportId"], "alice", policy)["version"] == 1
    with store.db(True) as db:
        db.exec_driver_sql(
            "UPDATE tasks SET started=%s WHERE id=%s", (time.time() - 3600, task_id)
        )
    ReportService(store).publish(task_id, data, [{"kind": "table"}], "按客户统计所选范围内的订单金额。")
    assert store.report(report["reportId"], "alice", policy)["version"] == 2


async def test_model_text_cannot_mark_task_completed(mysql_env):
    from test_agent import ScriptedModel

    settings, store, query, *_ = mysql_env
    policy = settings.policy()
    task_id = submit_generation(store, policy, "alice", "统计", "no-publish-key")
    await execute(
        settings,
        store,
        query,
        ReportService(store),
        store.claim("worker"),
        ScriptedModel(["已完成 SELECT SECRET_INTERNAL"]),
    )
    state = store.task(task_id, "alice", policy)
    assert state["status"] == "failed" and "SECRET_INTERNAL" not in json.dumps(state)


def test_queue_capacity_and_expiry(mysql_env):
    settings, store, *_ = mysql_env
    settings.max_queue = 1
    policy = settings.policy()
    task = submit_generation(store, policy, "alice", "统计", "queue-key")
    with pytest.raises(Failure) as error:
        submit_generation(store, settings.policy(), "bob", "统计", "queue-full-key")
    assert error.value.code == 429
    with store.db(True) as db:
        db.exec_driver_sql("UPDATE tasks SET updated=%s WHERE id=%s", (time.time() - settings.queue_seconds - 1, task))
        store.maintain(db)
    assert store.task(task, "alice", policy)["phase"] == "timeout"
