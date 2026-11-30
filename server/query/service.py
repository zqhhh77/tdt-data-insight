import datetime
import decimal
import json
import math
import re
import time
from collections import defaultdict

from pymysql.constants import FIELD_TYPE
from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from ..config import QUERY_CONCURRENCY, Failure
from ..database import database_error_reason, mysql_engine
from ..diagnostics import logger, operation, task_id
from ..tasks.store import dumps, uid
from .policy import BLOCKED_FUNCTIONS, IDENTIFIER, MYSQL_ANALYTIC_FUNCTIONS, validate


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
        self.engine = mysql_engine(
            settings.mysql_url.get_secret_value(), QUERY_CONCURRENCY, pool_timeout=settings.query_seconds + 5
        )
        self.native_functions = None

    def authorized_tables(self, policy, cancelled=None):
        result = {}
        started = time.monotonic()
        with self.engine.connect() as conn:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
            if self.native_functions is None:
                names = set(MYSQL_ANALYTIC_FUNCTIONS)
                for category in (
                    "Aggregate Functions and Modifiers",
                    "Bit Functions",
                    "Cast Functions and Operators",
                    "Comparison Operators",
                    "Date and Time Functions",
                    "Flow Control Functions",
                    "Numeric Functions",
                    "String Functions",
                    "Window Functions",
                ):
                    try:
                        topics = conn.exec_driver_sql("HELP %s", (category,)).all()
                    except DBAPIError:
                        break
                    names.update(
                        row[1]
                        for row in topics
                        if len(row) == 3 and row[2] == "N" and re.fullmatch(r"[A-Z][A-Z0-9_]*", row[1])
                    )
                self.native_functions = names - BLOCKED_FUNCTIONS
            for database in sorted(policy.tables.keys() | policy.table_families.keys()):
                result[database] = {}
                configured = policy.tables.get(database, {})
                if configured:
                    if (cancelled and cancelled.is_set()) or time.monotonic() - started > self.settings.query_seconds:
                        raise Failure("元数据发现已停止或超时", 503)
                    statement = text(
                        "SELECT TABLE_NAME,COLUMN_NAME,DATA_TYPE FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA=:db AND TABLE_NAME IN :names ORDER BY TABLE_NAME,ORDINAL_POSITION"
                    ).bindparams(bindparam("names", expanding=True))
                    for table, column, data_type in conn.execute(
                        statement, {"db": database, "names": list(configured)}
                    ).all():
                        if table in configured and (configured[table] == "*" or column in configured[table]):
                            result[database].setdefault(table, {})[column] = data_type
                    for table, columns in configured.items():
                        actual = result[database].get(table)
                        if not actual or columns != "*" and set(actual) != set(columns):
                            logger.error(
                                "taskId=%s 授权元数据不可用 table=%s.%s visibleColumns=%s missingColumns=%s；"
                                "请检查表和字段是否存在，以及数据库账号的访问权限",
                                task_id.get(),
                                database,
                                table,
                                len(actual or {}),
                                sorted(set(columns) - set(actual or {})) if columns != "*" else "*",
                            )
                            raise Failure("授权元数据不可用，请联系管理员", 503)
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
                        logger.error(
                            "taskId=%s 月分表元数据不可用 tableFamily=%s.%sYYYYMM；"
                            "请检查月表是否存在、命名规则以及数据库账号的访问权限",
                            task_id.get(),
                            database,
                            prefix,
                        )
                        raise Failure("未发现符合表族命名规则的月分表，请联系管理员", 503)
                    for table, actual in matched.items():
                        if columns != "*" and set(actual) != set(columns):
                            logger.error(
                                "taskId=%s 月分表字段不可见或缺失 table=%s.%s missingColumns=%s；"
                                "请检查字段是否存在以及数据库账号的访问权限",
                                task_id.get(),
                                database,
                                table,
                                sorted(set(columns) - set(actual)),
                            )
                            raise Failure("月分表字段与授权配置不一致，请联系管理员", 503)
                        # An exact table rule overrides a broader family rule.
                        result[database].setdefault(table, actual)
        return result

    @staticmethod
    def current_authorized_tables(tables, policy):
        """Apply the current config to previously discovered physical metadata."""
        result = {}
        for database, entries in tables.items():
            exact = policy.tables.get(database, {})
            families = getattr(policy, "table_families", {}).get(database, {})
            for table, columns in entries.items():
                rule = exact.get(table)
                if rule is None:
                    matches = [
                        (len(prefix), family_rule)
                        for prefix, family_rule in families.items()
                        if re.fullmatch(r"\d{6}", table[len(prefix) :])
                        and table.startswith(prefix)
                        and 1 <= int(table[-2:]) <= 12
                    ]
                    if not matches:
                        continue
                    rule = max(matches)[1]
                if rule == "*":
                    allowed = columns
                elif isinstance(columns, dict):
                    allowed = {name: kind for name, kind in columns.items() if name in rule}
                else:
                    allowed = [name for name in columns if name in rule]
                if allowed:
                    result.setdefault(database, {})[table] = allowed
        return result

    def metadata(self, policy, cancelled=None):
        result = self.authorized_tables(policy, cancelled)
        return {
            "dialect": "mysql",
            "tables": result,
            "context": policy.context,
            "allowedFunctions": sorted(self.native_functions),
        }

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
        return dict(
            metadata,
            tables=tables,
            tableFamilies=families,
            allowedFunctions=metadata.get("allowedFunctions", sorted(MYSQL_ANALYTIC_FUNCTIONS)),
        )

    @staticmethod
    def describe_tables(metadata, policy, requested):
        view = QueryService.model_metadata(metadata, policy)
        columns = {
            f"{db}.{name}": set(fields) for db, tables in view["tables"].items() for name, fields in tables.items()
        }
        for db, families in view["tableFamilies"].items():
            for name, variants in families.items():
                columns[f"{db}.{name}"] = {c for variant in variants for c in variant["columns"]}
        if any(name not in columns for name in requested):
            return {"message": "请选择目录中可用的完整库表名。"}
        for key in ("tables", "tableFamilies"):
            subset = {}
            for db, entries in view[key].items():
                found = {name: fields for name, fields in entries.items() if f"{db}.{name}" in requested}
                if found:
                    subset[db] = found
            view[key] = subset
        notes = {}
        for name in requested:
            entry = policy.table_metadata.get(name)
            if entry:
                notes[name] = {
                    "description": entry.description,
                    "columns": {c: note for c, note in entry.columns.items() if c in columns[name]},
                    "relations": [
                        r.model_dump(exclude_defaults=True)
                        for r in entry.relations
                        if r.column in columns[name] and r.target_column in columns.get(r.target_table, ())
                    ],
                }
        return dict(view, tableMetadata=notes)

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
        tables = self.current_authorized_tables(tables, policy)
        try:
            checked = validate(sql, parameters, tables, native_functions=getattr(self, "native_functions", None))
        except Failure as error:
            # The validator uses fixed messages. SQL and bind values may contain business data.
            logger.warning(
                "taskId=%s queryRef=%s SQL 校验拒绝 code=%s rule=%s",
                task_id.get(),
                query_ref,
                error.code,
                error.message,
            )
            raise
        if cancelled.is_set():
            logger.warning("taskId=%s queryRef=%s 查询收到取消信号 phase=validate", task_id.get(), query_ref)
            raise Failure("查询已取消", 409)
        started = time.monotonic()
        try:
            with self.engine.connect() as conn:
                conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                conn.exec_driver_sql(f"SET SESSION MAX_EXECUTION_TIME={self.settings.query_seconds * 1000}")
                conn.exec_driver_sql("SET SESSION TRANSACTION READ ONLY")
                # EXPLAIN does not execute the query; LIMIT alone cannot bound scans.
                progress("plan")
                lines = conn.execute(text("EXPLAIN FORMAT=JSON " + checked), parameters).scalars().all()
                plan = json.loads("\n".join(lines))
                estimate = plan.get("query_block", {}).get("cost_info", {}).get("query_cost")
                if estimate is not None and float(estimate) > 100000:
                    raise Failure("查询成本过高，请缩小范围")
                estimated_us = plan.get("EST.TIME(us)")
                if estimated_us is not None and float(estimated_us) > self.settings.query_seconds * 1_000_000:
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
                rows, size, truncated = [], 0, False
                exhausted = False
                try:
                    if len(set(columns)) != len(columns) or any(not IDENTIFIER.fullmatch(name) for name in columns):
                        raise Failure("查询结果字段名称不合法或重复")
                    progress("reading")
                    for row in result:
                        if cancelled.is_set():
                            logger.warning(
                                "taskId=%s queryRef=%s 查询收到取消信号 phase=reading", task_id.get(), query_ref
                            )
                            raise Failure("查询已取消", 409)
                        elapsed = time.monotonic() - started
                        if elapsed > self.settings.query_seconds:
                            logger.warning(
                                "taskId=%s queryRef=%s 查询超时 elapsedMs=%.0f limitSeconds=%s",
                                task_id.get(),
                                query_ref,
                                elapsed * 1000,
                                self.settings.query_seconds,
                            )
                            raise Failure("查询执行超时", 409, phase="query_timeout")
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
                        stream = result.cursor._result if result.cursor is not None else None
                        conn.invalidate()
                        if stream is not None:
                            # The socket is closed, so PyMySQL must skip draining pending results.
                            stream.unbuffered_active = False
                            stream.has_next = False
                            stream.connection = None
                    result.close()
        except PoolTimeout:
            raise Failure("数据库连接繁忙，请稍后重试", 503) from None
        except DBAPIError as error:
            number = error.orig.args[0] if error.orig.args else None
            reason = database_error_reason(error)
            logger.warning(
                "taskId=%s MySQL 查询错误 errno=%s reason=%s",
                task_id.get(),
                number if isinstance(number, int) else "-",
                reason,
            )
            raise Failure(
                reason,
                details={
                    "databaseError": {"errno": number, "message": reason},
                    "queryRef": query_ref,
                    "executedSql": checked,
                    "boundParameters": parameters,
                },
            ) from None
        except StatementError as error:
            reason = database_error_reason(error)
            logger.warning("taskId=%s MySQL 查询参数绑定失败 reason=%s", task_id.get(), reason)
            raise Failure(
                reason,
                details={"queryRef": query_ref, "executedSql": checked, "boundParameters": parameters},
            ) from None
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
