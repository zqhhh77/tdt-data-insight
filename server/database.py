from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url

from .config import Failure
from .diagnostics import logger, task_id


def database_error_reason(error):
    original = getattr(error, "orig", None) or error
    values = getattr(original, "args", ())
    return next(
        (value.strip() for value in reversed(values) if isinstance(value, str) and value.strip()),
        type(original).__name__,
    )


def database_time(db):
    # API 和 Worker 共用数据库时钟，避免主机时差影响任务超时和租约。
    return float(db.exec_driver_sql("SELECT UNIX_TIMESTAMP(NOW(6))").scalar_one())


def mysql_engine(url, size=2, *, pool_timeout=5):
    parsed = make_url(url)
    if parsed.drivername != "mysql+pymysql" or not parsed.database:
        raise Failure("请配置 MySQL 数据库连接", 503)
    engine = create_engine(
        url,
        pool_size=size,
        max_overflow=0,
        pool_timeout=pool_timeout,
        pool_recycle=300,
        pool_pre_ping=True,
        skip_autocommit_rollback=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 5,
            "read_timeout": 30,
            "write_timeout": 10,
            "charset": "utf8mb4",
            "init_command": "SET SESSION innodb_lock_wait_timeout=5",
        },
    )

    @event.listens_for(engine, "handle_error")
    def log_database_error(context):
        original = context.original_exception
        values = getattr(original, "args", ())
        number = values[0] if values and isinstance(values[0], int) else "-"
        statement = (context.statement or "").strip()
        if context.is_pre_ping:
            operation = "ping"
        elif statement:
            operation = statement.split(None, 1)[0]
        else:
            operation = "connect" if context.connection is None else "transaction"
        logger.error(
            "taskId=%s 数据库操作失败 connectionDatabase=%s operation=%s errno=%s reason=%s",
            task_id.get(),
            parsed.database,
            operation,
            number,
            database_error_reason(original),
        )

    return engine
