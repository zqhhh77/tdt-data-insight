from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from .config import Failure


def mysql_engine(url, size=2, *, pool_timeout=5):
    parsed = make_url(url)
    if parsed.drivername != "mysql+pymysql" or not parsed.database:
        raise Failure("请配置 MySQL 数据库连接", 503)
    return create_engine(
        url,
        pool_size=size,
        max_overflow=0,
        pool_timeout=pool_timeout,
        pool_recycle=300,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 5,
            "read_timeout": 30,
            "write_timeout": 10,
            "charset": "utf8mb4",
            "init_command": "SET SESSION innodb_lock_wait_timeout=5",
        },
    )
