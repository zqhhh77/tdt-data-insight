import json
import os
import re
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from server.config import Settings
from server.query.service import QueryService
from server.tasks.store import Store


@pytest.fixture
def mysql_env(request):
    url = os.environ.get("TDT_TEST_MYSQL_ADMIN_URL")
    if not url:
        pytest.skip("未配置专用 MySQL 测试管理员连接；不使用业务连接建库")
    tmp_path = request.getfixturevalue("tmp_path")
    admin = create_engine(url)
    suffix = uuid.uuid4().hex[:10]
    a, b, platform = (f"tdt_test_{part}_{suffix}" for part in ("a", "b", "p"))
    reader = f"tdt_test_ro_{suffix}"
    writer = f"tdt_test_rw_{suffix}"
    password = uuid.uuid4().hex
    names = [a, b, platform, reader, writer]
    assert all(re.fullmatch(r"tdt_test_[a-z]+_[a-f0-9]{10}", name) for name in names)
    with admin.begin() as db:
        for name in (a, b, platform):
            db.exec_driver_sql(f"CREATE DATABASE `{name}`")
        db.exec_driver_sql(
            f"CREATE TABLE `{a}`.orders (id INT PRIMARY KEY, customer_id INT, amount DECIMAL(18,2), secret VARCHAR(100))"
        )
        db.exec_driver_sql(f"CREATE TABLE `{b}`.customers (id INT PRIMARY KEY, name VARCHAR(100))")
        for table in ("track_list202409", "track_list202410", "track_list202409_backup", "track_list202413"):
            db.exec_driver_sql(f"CREATE TABLE `{a}`.`{table}` (id INT PRIMARY KEY, recorded_at DATETIME)")
        db.exec_driver_sql(
            f"INSERT INTO `{a}`.orders VALUES(1,1,12.34,'private'),(2,1,20.00,'private'),(3,2,7.66,'private')"
        )
        db.exec_driver_sql(f"INSERT INTO `{b}`.customers VALUES(1,'A'),(2,'B')")
        db.exec_driver_sql(f"INSERT INTO `{a}`.track_list202409 VALUES(1,'2024-09-30 23:59:59')")
        db.exec_driver_sql(f"INSERT INTO `{a}`.track_list202410 VALUES(2,'2024-10-01 00:00:00')")
        for user in (reader, writer):
            db.exec_driver_sql("CREATE USER %s@%s IDENTIFIED BY %s", (user, "%", password))
        for name in (a, b):
            db.exec_driver_sql(f"GRANT SELECT ON `{name}`.* TO %s@%s", (reader, "%"))
        db.exec_driver_sql(f"GRANT ALL ON `{platform}`.* TO %s@%s", (writer, "%"))
    parsed = make_url(url)
    policy_path = tmp_path / "policy.json"
    policy = {
        "policy_version": "1",
        "tables": {a: {"orders": ["id", "customer_id", "amount"]}, b: {"customers": ["id", "name"]}},
        "table_families": {a: {"track_list": "*"}},
        "download": True,
        "model_data_allowed": True,
    }
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    settings = Settings(
        _env_file=None,
        policy_path=policy_path,
        report_dir=tmp_path / "reports",
        mysql_url=parsed.set(username=reader, password=password, database=a).render_as_string(hide_password=False),
        platform_mysql_url=parsed.set(username=writer, password=password, database=platform).render_as_string(
            hide_password=False
        ),
        trusted_proxy_ips="testclient",
        max_active=2,
    )
    store = Store(settings)
    store.initialize()
    query = QueryService(settings)
    try:
        yield settings, store, query, admin, a, b, policy_path
    finally:
        store.engine.dispose()
        query.engine.dispose()
        with admin.begin() as db:
            for name in (a, b, platform):
                db.exec_driver_sql(f"DROP DATABASE `{name}`")
            for user in (reader, writer):
                db.exec_driver_sql("DROP USER %s@%s", (user, "%"))
        admin.dispose()
