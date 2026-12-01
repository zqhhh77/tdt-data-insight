import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from server.agent.runtime import Runtime
from server.api.app import create_app
from server.config import Failure
from server.database import database_time
from server.reports.service import ReportService, public_snapshot
from server.tasks.store import query_activity
from server.tasks.worker import execute

pytestmark = pytest.mark.mysql


def script_args(sql):
    return dict(sql=sql, filters={}, trials=[])


def submit_generation(store, policy, owner, instruction, key, category_id=None):
    if category_id is None:
        categories = store.categories()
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
    saved = store.report_snapshot(report["reportId"], "alice", policy)
    public = json.dumps(public_snapshot(json.loads(saved["definition"]), report["reportId"], 1, settings.time_zone))
    assert "32.34" in public and "SELECT" not in public and settings.mysql_url.get_secret_value() not in public
    with store.db() as db:
        columns = {
            row[0]
            for row in db.exec_driver_sql(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='versions'"
            )
        }
    assert columns == {"version", "report_id", "definition"}
    with query.engine.connect() as conn:
        with pytest.raises(DBAPIError):
            conn.exec_driver_sql(f"DELETE FROM `{a}`.orders")


@pytest.mark.parametrize("cancel", [True, False])
def test_activity_snapshot_closes_unfinished_queries_and_keeps_earlier_results(mysql_env, cancel):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    task = submit_generation(store, policy, "alice", "统计", "activities-key")
    assert store.claim("test-worker")["id"] == task
    first, second, third = [query_activity("同名查询", "batch") for _ in range(3)]
    store.activities(task, first, second, third)
    store.activities(task, first | {"status": "succeeded", "returnedRows": 1}, second | {"status": "running"})
    metrics = {"call": 2, "state": "completed", "outputTokens": 120, "tokensPerSecond": 30.0}
    store.model_metrics(task, metrics)
    for _ in range(21):
        store.progress(task, "explore")
    if cancel:
        store.cancel(task, "alice", policy)
    store.finish(task)
    state = store.task(task, "alice", policy, 2)
    assert len(state["history"]) == 20 and len(state["messages"]) == 1
    cards = state["activities"]
    assert [c["activityId"] for c in cards] == [c["activityId"] for c in (first, second, third)]
    assert [c["status"] for c in cards] == ["succeeded", "cancelled" if cancel else "failed", "cancelled"]
    assert cards[0]["returnedRows"] == 1
    assert state["modelMetrics"] == metrics
    assert "activities" not in store.task(task, "alice", policy)


@pytest.mark.parametrize("column", ["html", "html_path"])
def test_migration_drops_html_fields_and_preserves_saved_version(mysql_env, column):
    settings, store, *_ = mysql_env
    _, report, _ = generate(mysql_env)
    args = report["reportId"], "alice", settings.policy()
    before = store.report_snapshot(*args)
    with store.engine.begin() as db:
        db.exec_driver_sql(f"ALTER TABLE versions ADD COLUMN {column} TEXT")
        db.exec_driver_sql(f"UPDATE versions SET {column}=%s", ("历史产物",))
    store.initialize()
    store.initialize()
    assert store.report_snapshot(*args) == before


def test_legacy_report_schema_keeps_current_version_and_assigns_category(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    _, report, _ = generate(mysql_env)
    report_id = report["reportId"]
    with store.db(True) as db:
        db.exec_driver_sql(
            "ALTER TABLE reports DROP FOREIGN KEY reports_shared_category_fk, DROP FOREIGN KEY reports_active_version_fk, "
            "DROP FOREIGN KEY reports_published_version_fk"
        )
        db.exec_driver_sql(
            "ALTER TABLE reports DROP COLUMN category_id, DROP COLUMN name, DROP COLUMN description, "
            "DROP COLUMN published_version, RENAME COLUMN active_version TO version"
        )
        db.exec_driver_sql("ALTER TABLE versions MODIFY report_id CHAR(32) COLLATE utf8mb4_0900_ai_ci NOT NULL")
        db.exec_driver_sql("DROP TABLE report_categories")
    store.initialize()
    store.initialize()
    migrated = store.report_snapshot(report_id, "alice", policy)
    assert migrated["version"] == migrated["active_version"] == 1
    assert store.publication(report_id, policy) == dict(
        reportId=report_id, name=None, description="", publishedVersion=None
    )
    assert store.categories() == [{"categoryId": migrated["category_id"], "name": "未分类"}]


def test_manual_publication_keeps_name_and_pins_version(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    _, report, dataset = generate(mysql_env)
    rid = report["reportId"]
    url, listing = f"/api/reports/{rid}/publication", "/api/report-publications"
    first = dict(name="  订单看板  ", description="金额_%", version=1, expectedPublishedVersion=None)
    card = dict(reportId=rid, name="订单看板", description="金额_%", publishedVersion=1)
    with TestClient(create_app(settings, store), headers={"user_id": "alice"}) as client:
        assert client.get(url).json()["data"]["publishedVersion"] is None
        assert client.get(listing).json()["rows"] == []
        assert client.get("/api/reports", params={"keyword": "  "}).json()["rows"][0]["name"] is None
        assert client.get("/api/reports", params={"keyword": "订单"}).json()["rows"] == []
        for _ in range(2):
            assert client.put(url, json=first).json()["data"] == card
        revision = store.submit("alice", policy, "revision", dict(reportId=rid, baseVersion=1), "revise-order")
        assert store.claim("worker")["id"] == revision
        assert ReportService(store).publish(revision, dataset, [{"kind": "table"}], "查看订单。")["version"] == 2
        assert client.get(listing, params={"keyword": "_%"}).json()["rows"][0]["reports"] == [card]
        assert client.get(listing, params={"keyword": "%_"}).json()["rows"] == []
        assert client.get(listing, headers={"user_id": "bob"}).json()["rows"][0]["reports"] == [card]
        assert client.put(url, json=first, headers={"user_id": "bob"}).json()["data"] == card
        editing = client.get("/api/reports").json()["rows"][0]
        assert (editing["version"], editing["publishedVersion"]) == (2, 1)
        assert client.get("/api/reports", params={"keyword": "  单看  "}).json()["rows"] == [editing]
        assert client.get(listing, params={"keyword": "  单看  "}).json()["rows"][0]["reports"] == [card]
        assert client.get("/api/reports", params={"keyword": "金额"}).json()["rows"] == []
        assert client.get("/api/reports", params={"keyword": "%"}).json()["rows"] == []
        next_version = dict(name="新名称", version=2, expectedPublishedVersion=1)
        assert client.put(url, json=next_version | {"version": 3}).status_code == 404
        assert client.put(url, json=next_version).json()["data"] == card | dict(name="新名称", publishedVersion=2)
        assert client.put(url, json=first).status_code == 409
        rename = next_version | dict(name="正式订单", description="", expectedPublishedVersion=2)
        saved = card | dict(name="正式订单", description="", publishedVersion=2)
        assert client.put(url, json=rename).json()["data"] == saved
        store.initialize()
        assert client.get(url).json()["data"] == saved
        assert client.get(listing).json()["rows"][0]["reports"] == [saved]
        with store.db() as db:
            assert db.exec_driver_sql("SELECT COUNT(*) FROM tasks").scalar_one() == 2
            assert db.exec_driver_sql("SELECT COUNT(*) FROM versions").scalar_one() == 2


def test_category_crud_and_version_switch(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    alice, bob = {"user_id": "alice"}, {"user_id": "bob"}
    categories_url = "/api/report-categories"
    with TestClient(create_app(settings, store)) as client:
        created = client.post(categories_url, headers=alice, json={"name": " 统计 "})
        assert created.status_code == 200
        category_id = created.json()["data"]["categoryId"]
        category_url = f"{categories_url}/{category_id}"
        assert client.get(categories_url, headers=bob).json()["rows"] == [{"categoryId": category_id, "name": "统计"}]
        assert client.delete(category_url, headers=bob).status_code == 500
        assert client.post(categories_url, headers=bob, json={"name": "统计"}).status_code == 409
        updated = client.put(category_url, headers=bob, json={"name": "订单统计"})
        assert updated.json()["data"] == {"categoryId": category_id, "name": "订单统计"}

        request = {"categoryId": category_id, "instruction": "统计", "idempotencyKey": "queue-test"}
        accepted = client.post("/api/report-tasks", headers=bob, json=request)
        assert accepted.status_code == accepted.json()["code"] == 200
        assert accepted.json()["data"]["sessionId"] == accepted.json()["data"]["taskId"]
        assert (
            client.post("/api/report-tasks", headers=bob, json=request).json()["data"]["sessionId"]
            == accepted.json()["data"]["sessionId"]
        )
        bob_task = accepted.json()["data"]["taskId"]
        assert client.get("/api/report-tasks", headers=alice).json()["rows"] == []
        assert client.get("/api/report-tasks", headers=bob).json()["rows"][0]["taskId"] == bob_task
        assert client.get(f"/api/report-tasks/{bob_task}", headers=alice).status_code == 500
        assert client.post(f"/api/report-tasks/{bob_task}/cancel", headers=alice).status_code == 500
        assert client.delete(category_url, headers=alice).status_code == 409
        store.cancel(bob_task, "bob", policy)

        _, report, dataset = generate(mysql_env, owner="bob", category_id=category_id)
        report_id = report["reportId"]
        report_url, preview = f"/api/reports/{report_id}", f"/reports/{report_id}"
        assert client.get("/api/reports", headers=alice).json()["rows"][0]["categoryName"] == "订单统计"
        assert client.delete(category_url, headers=alice).status_code == 409
        assert client.delete(report_url, headers=alice).status_code == 500

        def revise(base, key):
            task = store.submit("alice", policy, "revision", dict(reportId=report_id, baseVersion=base), key)
            assert store.claim("worker")["id"] == task
            return task, ReportService(store).publish(task, dataset, [{"kind": "table"}], "使用表格展示订单。")

        revision_task, revised = revise(1, "revision-key-1")
        assert revised["version"] == 2
        assert client.get(report_url + "/view", headers=alice).json()["data"]["version"] == 2
        assert client.get(report_url + "/view?v=1", headers=alice).json()["data"]["version"] == 1
        assert client.get(preview + "?v=0", headers=alice).status_code == 400
        assert client.get(preview + "?v=3", headers=alice).status_code == 404
        assert client.get(report_url + "/versions", headers=bob).json()["rows"][0]["version"] == 2
        switch = report_url + "/active-version"
        assert client.put(switch, headers=alice, json={"version": 3}).status_code == 404
        assert client.put(switch, headers=bob, json={"version": 1}).status_code == 200
        assert client.put(switch, headers=alice, json={"version": 1}).status_code == 200
        assert client.get(report_url + "/versions", headers=alice).json()["rows"] == [
            {"version": 2, "active": False},
            {"version": 1, "active": True},
        ]
        active = client.get(report_url + "/data", headers=alice).json()["data"]
        assert active["version"] == 1 and active["datasets"][dataset["datasetId"]]["rows"] == dataset["rows"]
        stream_url = f"/api/report-tasks/{revision_task}/events"
        stream = client.get(stream_url, headers=alice)
        result = next(json.loads(line[6:])["data"] for line in stream.text.splitlines() if line.startswith("data: "))
        assert result["version"] == 2 and result["reportUrl"] == preview + "?v=2"
        assert (
            result["report"]["datasets"]
            == client.get(report_url + "/data?v=2", headers=alice).json()["data"]["datasets"]
        )
        assert client.get(stream_url, headers=bob).status_code == 500
        assert revise(1, "revision-key-2")[1]["version"] == 3
        download = client.get(report_url + "/download?v=2", headers=alice)
        assert download.headers["Content-Disposition"].endswith('-v2.json"')
        assert download.json()["data"]["datasets"] == result["report"]["datasets"]

        new_id = client.post(categories_url, headers=alice, json={"name": "归档"}).json()["data"]["categoryId"]
        assert client.put(report_url + "/category", headers=bob, json={"categoryId": new_id}).status_code == 200
        assert client.delete(category_url, headers=alice).json() == {"code": 200, "message": "操作成功", "data": None}
        assert client.get("/api/reports", headers=alice).json()["rows"][0]["categoryId"] == new_id


def test_delete_report_removes_versions_tasks_conversation_and_unshared_scripts(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    first_task, first_report, dataset = generate(mysql_env, key="delete-first")
    report_id = first_report["reportId"]
    shared_path = store.save_script("SELECT 1 AS shared_value", sql=True)
    task_path = store.save_script("SELECT 2 AS task_value", sql=True)
    dataset_path = store.save_script("SELECT 3 AS dataset_value", sql=True)

    revision = store.submit(
        "alice",
        policy,
        "revision",
        {"reportId": report_id, "baseVersion": 1, "instruction": "改为表格"},
        "delete-revision",
    )
    assert store.claim("delete-worker")["id"] == revision
    revised_dataset = dict(dataset, scriptPath=shared_path)
    ReportService(store).publish(revision, revised_dataset, [{"kind": "table"}], "查看订单。")

    _, second_report, _ = generate(mysql_env, key="delete-second")
    second_id = second_report["reportId"]
    with store.db(True) as db:
        definition = json.loads(
            db.exec_driver_sql(
                "SELECT definition FROM versions WHERE report_id=%s AND version=1", (second_id,)
            ).scalar_one()
        )
        definition["sharedScript"] = {"scriptPath": shared_path}
        db.exec_driver_sql(
            "UPDATE versions SET definition=%s WHERE report_id=%s AND version=1",
            (json.dumps(definition), second_id),
        )

    pending = store.submit(
        "alice",
        policy,
        "revision",
        {"reportId": report_id, "baseVersion": 2, "instruction": "增加指标"},
        "delete-pending",
    )
    with store.db(True) as db:
        payload = json.loads(db.exec_driver_sql("SELECT payload FROM tasks WHERE id=%s", (pending,)).scalar_one())
        payload["agentState"] = {"nested": {"scriptPath": task_path}}
        db.exec_driver_sql("UPDATE tasks SET payload=%s WHERE id=%s", (json.dumps(payload), pending))
        db.exec_driver_sql(
            "INSERT INTO datasets(id,task_id,definition) VALUES(%s,%s,%s)",
            ("delete-dataset", pending, json.dumps({"nested": [{"scriptPath": dataset_path}]})),
        )

    url = f"/api/reports/{report_id}"
    with TestClient(create_app(settings, store), headers={"user_id": "alice"}) as client:
        assert client.delete(url).status_code == 409
        store.cancel(pending, "alice", policy)
        response = client.delete(url)
        assert response.json() == {"code": 200, "message": "删除成功", "data": None}
        assert client.get(url + "/versions").status_code == 500
        assert client.get(url + "/conversation").status_code == 500

    task_ids = (first_task, revision, pending)
    placeholders = ",".join(["%s"] * len(task_ids))
    with store.db() as db:
        assert db.exec_driver_sql("SELECT COUNT(*) FROM reports WHERE id=%s", (report_id,)).scalar_one() == 0
        assert db.exec_driver_sql("SELECT COUNT(*) FROM versions WHERE report_id=%s", (report_id,)).scalar_one() == 0
        for table in ("tasks", "events", "datasets", "request_keys"):
            column = "id" if table == "tasks" else "task_id"
            assert (
                db.exec_driver_sql(
                    f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({placeholders})", task_ids
                ).scalar_one()
                == 0
            )
    assert store.report_path(shared_path).is_file()
    assert not store.report_path(task_path).exists()
    assert not store.report_path(dataset_path).exists()

    store.remove_report(second_id, "alice", policy)
    assert not store.report_path(shared_path).exists()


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


def test_live_reads_reflect_database_changes_without_saving_versions(mysql_env):
    settings, store, _, admin, a, _, _ = mysql_env
    _, report, dataset = generate(mysql_env)
    rid = report["reportId"]
    args = rid, "alice", settings.policy()
    store.publication(rid, settings.policy(), {"name": "订单", "version": 1, "expectedPublishedVersion": None})
    before = store.report_snapshot(*args, with_conversation=True)
    with TestClient(create_app(settings, store), headers={"user_id": "alice"}) as client:
        url = f"/api/reports/{rid}/data"
        assert client.get(url).json()["data"]["datasets"][dataset["datasetId"]]["rows"] == dataset["rows"]
        with admin.begin() as db:
            db.exec_driver_sql(f"UPDATE `{a}`.orders SET amount=22.34 WHERE id=1")
        for response in (client.get(url), client.post(url, json={"baseVersion": 1})):
            result = response.json()["data"]
            assert result["version"] == 1
            assert result["datasets"][dataset["datasetId"]]["rows"][0]["total"] == "42.34"
    assert store.report_versions(rid, settings.policy()) == [{"version": 1, "active": True}]
    assert store.report_snapshot(*args, with_conversation=True) == before
    with store.db() as db:
        assert db.exec_driver_sql("SELECT COUNT(*) FROM tasks").scalar_one() == 1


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
    assert store.report_snapshot(report["reportId"], "alice", policy)["version"] == 2
    assert len(store.report_versions(report["reportId"], policy)) == 2
    store.cancel(second, "alice", policy)
    with pytest.raises(Failure):
        ReportService(store).publish(second, dataset, [{"kind": "table"}], "按客户统计所选范围内的订单金额。")
    assert len(store.report_versions(report["reportId"], policy)) == 2


def test_new_report_sessions_leases_and_idempotency(mysql_env):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    first = submit_generation(store, policy, "alice", "统计", "same-key")
    assert submit_generation(store, policy, "alice", "统计", "same-key") == first
    with pytest.raises(Failure):
        submit_generation(store, policy, "alice", "不同", "same-key")
    second = submit_generation(store, policy, "alice", "统计", "next-key")
    with store.engine.begin() as db:
        db.exec_driver_sql("DELETE FROM scheduler")
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(store.claim, ["worker1", "worker2"]))
    assert {item["id"] for item in claims} == {first, second}
    with store.db() as db:
        assert db.exec_driver_sql("SELECT id FROM scheduler").scalars().all() == [1]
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


@pytest.mark.parametrize("host_offset", [-2466, 2466])
def test_task_lifecycle_uses_shared_clock_across_hosts(mysql_env, monkeypatch, host_offset):
    settings, store, *_ = mysql_env
    policy = settings.policy()
    with store.db() as db:
        before = database_time(db)
    host_clock = SimpleNamespace(time=lambda: before + host_offset)
    monkeypatch.setattr("server.tasks.store.time", host_clock)
    task_id = submit_generation(store, policy, "alice", "统计", "clock-key")
    host_clock.time = lambda: before - host_offset
    with store.db(True) as db:
        store.maintain(db)
    assert store.claim("clock-worker")["id"] == task_id
    host_clock.time = lambda: before + host_offset
    with store.db(True) as db:
        store.maintain(db)
        task, _ = store.guard(db, task_id)
        assert before <= task["created"] <= task["started"] <= database_time(db)
        assert task["lease"] == task["started"] + settings.lease_seconds
    store.finish(task_id)
    with store.db() as db:
        row = db.exec_driver_sql("SELECT * FROM tasks WHERE id=%s", (task_id,)).mappings().one()
        assert row["updated"] <= database_time(db)
        assert json.loads(row["budget_usage"])["seconds"] == pytest.approx(row["updated"] - row["started"])


def test_http_proxy_identity_and_config_changes_do_not_hide_saved_work(mysql_env):
    settings, store, _, _, orders_db, _, policy_path = mysql_env
    task, report, _ = generate(mysql_env)
    with TestClient(create_app(settings, store), raise_server_exceptions=False) as client:
        assert client.get(f"/reports/{report['reportId']}").status_code == 401
        alice = {"user_id": "alice"}
        assert client.get("/api/identity", headers=alice).json()["data"]["userId"] == "alice"
        assert client.get(f"/reports/{report['reportId']}", headers=alice).status_code == 200
        stream = client.get(f"/api/report-tasks/{task}/events", headers=alice)
        assert "completed" in stream.text and "SELECT" not in stream.text
        assert client.get(f"/api/reports/{report['reportId']}/download", headers=alice).status_code == 200
        assert "rows" in client.get("/api/reports", headers=alice).json()
        assert client.get(f"/reports/{report['reportId']}", headers={"user_id": "bob"}).status_code == 200
        policy_config = json.loads(policy_path.read_text())
        policy_config["tables"][orders_db]["orders"].append("secret")
        policy_path.write_text(json.dumps(policy_config))
        assert client.get(f"/reports/{report['reportId']}", headers=alice).status_code == 200
        assert client.get(f"/api/report-tasks/{task}", headers=alice).status_code == 200
        policy_config["context"] = "更新后的业务口径"
        policy_path.write_text(json.dumps(policy_config))
        assert client.get(f"/reports/{report['reportId']}", headers=alice).status_code == 200
        assert client.get(f"/api/report-tasks/{task}", headers=alice).status_code == 200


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
                            "publish_report",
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
            (
                "trial_report_sql",
                {
                    "sql": f"SELECT SUM(amount) AS total FROM `{a}`.orders WHERE :minimum IS NULL OR amount >= :minimum",
                    "filters": {"minimum": {"type": "integer", "label": "最低金额", "default": None}},
                    "trials": [{"minimum": 15}],
                },
            ),
        ]
    )
    await execute(settings, store, query, ReportService(store), claimed, model)
    state = store.task(task_id, "alice", policy)
    assert state["status"] == "completed" and model.calls == 3
    published = store.report_snapshot(state["reportId"], "alice", policy)
    snapshot = public_snapshot(json.loads(published["definition"]), state["reportId"], 1, settings.time_zone)
    assert "40.00" in json.dumps(snapshot) and snapshot["columnLabels"]["total"] == "订单金额"
    assert json.loads(published["definition"])["summary"] == "汇总所选范围内的订单金额合计"
    dataset = json.loads(published["definition"])["dataset"]
    assert dataset["queryVersion"] == 3 and dataset["scriptPath"].endswith(".sql")
    assert "def build_query" not in published["definition"]
    key = dataset["datasetId"]
    with TestClient(create_app(settings, store), headers={"user_id": "alice"}) as client:
        response = client.post(
            f"/api/reports/{state['reportId']}/data", json={"baseVersion": 1, "filters": {key: {"minimum": 15}}}
        )
        assert response.json()["data"]["datasets"][key]["rows"] == [{"total": "20.00"}]
    assert store.report_snapshot(state["reportId"], "alice", policy)["definition"] == published["definition"]


async def test_clarification_resume_preserves_model_budget(mysql_env, monkeypatch):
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

    async def resume(runtime):
        runtime.consume("model")

    monkeypatch.setattr(Runtime, "run", resume)
    await execute(settings, store, query, ReportService(store), task)
    store.finish(task_id, "model_limit")

    state = store.task(task_id, "alice", policy)
    assert (state["status"], state["phase"]) == ("failed", "model_limit")
    with store.db() as db:
        sample = (
            db.exec_driver_sql("SELECT * FROM report_model_limit_cases WHERE task_id=%s", (task_id,)).mappings().one()
        )
    assert sample["instruction"] == "统计" and json.loads(sample["answers"]) == ["本月"]
    assert sample["budget_scope"] == "parent" and sample["model_call_limit"] == 1
    assert json.loads(sample["budget_usage"])["parent"]["model"] == 1
    assert sample["kind"] == "generate" and sample["report_id"] is None and sample["base_version"] is None


async def test_report_conversation_survives_clarification_and_revision(mysql_env):
    from test_agent import ScriptedModel

    settings, store, query, *_ = mysql_env
    policy = settings.policy()
    reports = ReportService(store)
    owner = {"user_id": "alice"}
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
                            "publish_report",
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

    model = Generate([("discover_metadata", {}), ("trial_report_sql", script_args(sql))])
    try:
        await execute(settings, store, query, reports, resumed, model)
    finally:
        await model.client.close()
    finished = store.task(task_id, "alice", policy)
    assert finished["status"] == "completed"
    messages = [event["conversationMessage"] for event in finished["history"] if "conversationMessage" in event]
    assert [message["kind"] for message in messages] == ["instruction", "clarification", "answer", "report"]
    report_id = finished["reportId"]
    base = json.loads(store.report_snapshot(report_id, "alice", policy)["definition"])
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
        assert client.get(path + "/conversation?v=1", headers={"user_id": "bob"}).json()["data"] == first

        model = ScriptedModel(
            [
                (
                    "publish_report",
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
        assert client.get(path + "/conversation", headers={"user_id": "bob"}).json()["data"] == second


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
        result = await runtime.trial_report_sql(**script_args(sql))
        assert "查询字段、分组或语法需要调整" in result["message"]
    assert store.task(task_id, "alice", policy)["phase"] == "correct"


async def test_cancel_waits_for_query_and_preserves_report(mysql_env, monkeypatch):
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

    async def run_query(runtime):
        await runtime.blocking(runtime.query.execute)
        runtime.guard()

    monkeypatch.setattr(Runtime, "run", run_query)
    task_id = store.submit(
        "alice",
        policy,
        "revision",
        {"reportId": report["reportId"], "baseVersion": 1, "instruction": "更新统计口径"},
        "cancel-key",
    )
    task = store.claim("worker")
    pending = asyncio.create_task(execute(settings, store, SlowQuery(), ReportService(store), task))
    await asyncio.to_thread(entered.wait, 2)
    store.cancel(task_id, "alice", policy)
    assert store.task(task_id, "alice", policy)["status"] == "running"
    release.set()
    await pending
    assert store.task(task_id, "alice", policy)["status"] == "cancelled"
    assert store.report_snapshot(report["reportId"], "alice", policy)["version"] == 1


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
    assert store.report_snapshot(report["reportId"], "alice", policy)["version"] == 1
    with store.db(True) as db:
        db.exec_driver_sql("UPDATE tasks SET started=%s WHERE id=%s", (time.time() - 3600, task_id))
    ReportService(store).publish(task_id, data, [{"kind": "table"}], "按客户统计所选范围内的订单金额。")
    assert store.report_snapshot(report["reportId"], "alice", policy)["version"] == 2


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
