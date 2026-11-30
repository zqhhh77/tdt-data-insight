import sqlite3

import pytest
from pymysql.err import OperationalError as DriverError
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from server import database
from server.diagnostics import task_id


@pytest.mark.parametrize("errno", [1142, 1143, 4012])
def test_driver_error_logs_reason_without_retry_or_connection_override(errno, monkeypatch, caplog):
    reason = "SELECT command denied to user 'reader'@'%' for table 'orders'"
    attempts = []

    class Cursor(sqlite3.Cursor):
        def execute(self, statement, *args, **kwargs):
            if statement == "SELECT ?":
                attempts.append(statement)
                raise sqlite3.OperationalError(errno, reason)
            return super().execute(statement, *args, **kwargs)

    class Connection(sqlite3.Connection):
        def cursor(self, *args, **kwargs):
            return super().cursor(*args, factory=Cursor, **kwargs)

    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(":memory:", factory=Connection))
    monkeypatch.setattr(database, "create_engine", lambda *args, **kwargs: engine)
    database.mysql_engine("mysql+pymysql://reader:hidden-password@localhost/business")
    token = task_id.set("permission-check")
    try:
        with engine.connect() as db:
            with pytest.raises(OperationalError) as error:
                db.exec_driver_sql("SELECT ?", ("private-parameter",))
            assert not error.value.connection_invalidated and not db.invalidated
            assert db.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert attempts == ["SELECT ?"]
        assert f"connectionDatabase=business operation=SELECT errno={errno}" in caplog.text
        assert "taskId=permission-check" in caplog.text and reason in caplog.text
        assert "hidden-password" not in caplog.text and "private-parameter" not in caplog.text
        assert "SELECT ?" not in caplog.text
    finally:
        task_id.reset(token)
        engine.dispose()


def test_connect_permission_error_is_logged_and_propagated(monkeypatch, caplog):
    engine = database.mysql_engine("mysql+pymysql://reader:hidden-password@localhost/platform")
    attempts = []

    def denied(*args, **kwargs):
        attempts.append(True)
        raise DriverError(1044, "Access denied for user 'reader'@'%' to database 'platform'")

    monkeypatch.setattr(engine.dialect.loaded_dbapi, "connect", denied)
    try:
        with pytest.raises(OperationalError):
            engine.connect()
        assert attempts == [True]
        assert "connectionDatabase=platform operation=connect errno=1044" in caplog.text
        assert "Access denied" in caplog.text and "hidden-password" not in caplog.text
    finally:
        engine.dispose()


def test_commit_error_is_not_mislabeled_as_connection_error(monkeypatch, caplog):
    class Connection(sqlite3.Connection):
        fail_commit = False

        def commit(self):
            if self.fail_commit:
                raise sqlite3.OperationalError(4012, "Transaction result is unknown")
            return super().commit()

    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(":memory:", factory=Connection))
    monkeypatch.setattr(database, "create_engine", lambda *args, **kwargs: engine)
    database.mysql_engine("mysql+pymysql://localhost/platform")
    try:
        with engine.connect() as db:
            db.exec_driver_sql("SELECT 1")
            db.connection.driver_connection.fail_commit = True
            with pytest.raises(OperationalError):
                db.commit()
        assert "operation=transaction errno=4012 reason=Transaction result is unknown" in caplog.text
        assert "operation=connect" not in caplog.text
    finally:
        engine.dispose()
