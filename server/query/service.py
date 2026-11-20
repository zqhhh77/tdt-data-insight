import datetime
import decimal
import json
import math
import re
import time
from collections import defaultdict

from pymysql.constants import FIELD_TYPE
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ..config import Failure
from ..database import mysql_engine
from ..diagnostics import logger, operation, task_id
from ..tasks.store import dumps, uid
from .policy import FUNCTIONS, IDENTIFIER, validate


def cell(value):
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise Failure("结果包含不支持导出的字段类型")


class QueryService:
    def __init__(self, settings):
        self.settings = settings
        self.engine = mysql_engine(settings.mysql_url.get_secret_value(), settings.max_active)

    def authorized_tables(self, policy, cancelled=None):
        result = {}
        started = time.monotonic()
        with self.engine.connect() as conn:
            for database in sorted(policy.tables.keys() | policy.table_families.keys()):
                result[database] = {}
                for table, columns in sorted(policy.tables.get(database, {}).items()):
                    if (
                        cancelled is not None
                        and cancelled.is_set()
                        or time.monotonic() - started > self.settings.query_seconds
                    ):
                        raise Failure("元数据发现已停止或超时", 503)
                    rows = conn.execute(
                        text(
                            "SELECT COLUMN_NAME,DATA_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=:db AND TABLE_NAME=:tbl ORDER BY ORDINAL_POSITION"
                        ),
                        {"db": database, "tbl": table},
                    ).all()
                    actual = {row[0]: row[1] for row in rows if columns == "*" or row[0] in columns}
                    if not actual or columns != "*" and set(actual) != set(columns):
                        raise Failure("授权元数据不可用，请联系管理员", 503)
                    result[database][table] = actual
                for prefix, columns in sorted(policy.table_families.get(database, {}).items()):
                    if (
                        cancelled is not None
                        and cancelled.is_set()
                        or time.monotonic() - started > self.settings.query_seconds
                    ):
                        raise Failure("元数据发现已停止或超时", 503)
                    rows = conn.execute(
                        text(
                            "SELECT TABLE_NAME,COLUMN_NAME,DATA_TYPE FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA=:db AND LEFT(TABLE_NAME,:prefix_length)=:prefix "
                            "AND CHAR_LENGTH(TABLE_NAME)=:name_length ORDER BY TABLE_NAME,ORDINAL_POSITION"
                        ),
                        {
                            "db": database,
                            "prefix": prefix,
                            "prefix_length": len(prefix),
                            "name_length": len(prefix) + 6,
                        },
                    ).all()
                    matched = {}
                    for table, column, data_type in rows:
                        suffix = table[len(prefix) :] if table.startswith(prefix) else ""
                        if not re.fullmatch(r"\d{6}", suffix) or not 1 <= int(suffix[4:]) <= 12:
                            continue
                        matched.setdefault(table, {})
                        if columns == "*" or column in columns:
                            matched[table][column] = data_type
                    if not matched:
                        raise Failure("未发现符合表族命名规则的月分表，请联系管理员", 503)
                    for table, actual in matched.items():
                        if columns != "*" and set(actual) != set(columns):
                            raise Failure("月分表字段与授权配置不一致，请联系管理员", 503)
                        # An exact table rule overrides a broader family rule.
                        result[database].setdefault(table, actual)
        return result

    def metadata(self, policy, cancelled=None):
        result = self.authorized_tables(policy, cancelled)
        return {"dialect": "mysql", "tables": result, "context": policy.context}

    @staticmethod
    def model_metadata(metadata, policy):
        tables = {database: dict(columns) for database, columns in metadata["tables"].items()}
        families = {}
        for database, prefixes in policy.table_families.items():
            explicit = policy.tables.get(database, {})
            for prefix in prefixes:
                variants = defaultdict(list)
                for table in tuple(tables[database]):
                    if table not in explicit and re.fullmatch(rf"{prefix}[0-9]{{6}}", table):
                        columns = tables[database].pop(table)
                        variants[tuple(sorted(columns.items()))].append(table)
                if variants:
                    families.setdefault(database, {})[prefix] = [
                        {"tables": members, "columns": dict(columns)} for columns, members in variants.items()
                    ]
        return dict(metadata, tables=tables, tableFamilies=families, allowedFunctions=sorted(FUNCTIONS))

    def execute(self, sql, parameters, policy, cancelled, progress=None, authorized_tables=None):
        ref = uid()
        with operation("数据库查询", queryRef=ref) as info:
            def stage(phase):
                info["phase"] = phase
                logger.info("taskId=%s queryRef=%s 查询阶段=%s", task_id.get(), ref, phase)
                if progress:
                    progress(phase)

            result = self._execute(sql, parameters, policy, cancelled, stage, authorized_tables, ref)
            info.update(returnedRows=result["returnedRows"], truncated=result["truncated"])
            result["queryRef"] = ref
            return result

    def _execute(self, sql, parameters, policy, cancelled, progress, authorized_tables, query_ref):
        progress("validate")
        tables = authorized_tables
        if tables is None:
            tables = (
                self.authorized_tables(policy, cancelled) if getattr(policy, "table_families", {}) else policy.tables
            )
        try:
            checked = validate(sql, parameters, tables)
        except Failure as error:
            # The validator uses fixed messages. SQL and bind values may contain business data.
            logger.warning(
                "taskId=%s queryRef=%s SQL 校验拒绝 code=%s rule=%s",
                task_id.get(), query_ref, error.code, error.message,
            )
            raise
        if cancelled.is_set():
            raise Failure("任务已停止", 409)
        started = time.monotonic()
        try:
            with self.engine.connect() as conn:
                conn.exec_driver_sql(f"SET SESSION MAX_EXECUTION_TIME={self.settings.query_seconds * 1000}")
                conn.exec_driver_sql("SET SESSION TRANSACTION READ ONLY")
                conn.commit()
                conn.exec_driver_sql("START TRANSACTION READ ONLY")
                try:
                    # EXPLAIN does not execute the query; LIMIT alone cannot bound scans.
                    progress("plan")
                    plan = conn.execute(text("EXPLAIN FORMAT=JSON " + checked), parameters).scalar_one()
                    estimate = json.loads(plan).get("query_block", {}).get("cost_info", {}).get("query_cost")
                    if estimate is not None and float(estimate) > 100000:
                        raise Failure("查询成本过高，请缩小范围")
                    progress("query")
                    result = conn.execution_options(stream_results=True).execute(
                        text(f"SELECT * FROM ({checked}) AS tdt_result LIMIT {self.settings.max_rows + 1}"), parameters
                    )
                    columns = list(result.keys())
                    numeric = {
                        FIELD_TYPE.DECIMAL: "decimal",
                        FIELD_TYPE.NEWDECIMAL: "decimal",
                        FIELD_TYPE.TINY: "integer",
                        FIELD_TYPE.SHORT: "integer",
                        FIELD_TYPE.LONG: "integer",
                        FIELD_TYPE.LONGLONG: "integer",
                        FIELD_TYPE.INT24: "integer",
                        FIELD_TYPE.FLOAT: "float",
                        FIELD_TYPE.DOUBLE: "float",
                    }
                    temporal = {
                        FIELD_TYPE.DATE: "date",
                        FIELD_TYPE.DATETIME: "datetime",
                        FIELD_TYPE.TIMESTAMP: "datetime",
                        FIELD_TYPE.TIME: "time",
                    }
                    types = {item[0]: (numeric | temporal).get(item[1], "string") for item in result.cursor.description}
                    if len(set(columns)) != len(columns) or any(not IDENTIFIER.fullmatch(name) for name in columns):
                        raise Failure("查询结果字段名称不合法或重复")
                    rows, size, truncated = [], 0, False
                    exhausted = False
                    try:
                        progress("reading")
                        for row in result:
                            if cancelled.is_set() or time.monotonic() - started > self.settings.query_seconds:
                                raise Failure("查询已停止或超时", 409)
                            values = [cell(value) for value in row]
                            size += len(dumps(values).encode())
                            if len(rows) >= self.settings.max_rows or size > self.settings.max_bytes:
                                truncated = True
                                break
                            rows.append(dict(zip(columns, values)))
                        else:
                            exhausted = True
                    finally:
                        if not exhausted:
                            # Closing a live PyMySQL streaming cursor drains it; abort the socket first.
                            conn.invalidate()
                        result.close()
                finally:
                    conn.rollback()
        except DBAPIError as error:
            number = error.orig.args[0] if error.orig.args else None
            logger.warning("taskId=%s MySQL 查询错误 errno=%s", task_id.get(), number if isinstance(number, int) else "-")
            if number in (1054, 1064, 1055):
                raise Failure("查询字段、分组或语法需要调整") from None
            raise Failure("数据库查询不可用或超时，请稍后重试", 503) from None
        return dict(
            datasetId=uid(),
            sql=checked,
            parameters=parameters,
            dialect="mysql",
            queryVersion=1,
            columns=types,
            rows=rows,
            returnedRows=len(rows),
            truncated=truncated,
            generatedAt=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )
