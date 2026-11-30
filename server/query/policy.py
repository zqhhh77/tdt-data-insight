import math
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from ..config import Failure

IDENTIFIER = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,63}$")


def sql_error_message(error):
    details = getattr(error, "errors", [])
    if details:
        item = details[0]
        context = "".join(str(item.get(key) or "") for key in ("start_context", "highlight", "end_context"))
        return (
            f"SQL 语法错误，第 {item.get('line')} 行、第 {item.get('col')} 列："
            f"{item.get('description')}；附近片段：{context[:240]}。请修正该位置后重试。"
        )
    return f"SQL 解析失败：{str(error)[:300]}。请按 MySQL 语法修正。"


FUNCTIONS = {
    "TS_OR_DS_TO_TIMESTAMP",
    "TS_OR_DS_TO_DATE",  # SQLGlot's expression for MySQL DATE(column).
    "COUNT",
    "SUM",
    "AVG",
    "MIN",
    "MAX",
    "COALESCE",
    "IF",
    "NULLIF",
    "ABS",
    "ROUND",
    "CEIL",
    "FLOOR",
    "POWER",
    "SQRT",
    "SIGN",
    "EXP",
    "LN",
    "LOG",
    "GREATEST",
    "LEAST",
    "STDDEV_POP",
    "STDDEV_SAMP",
    "VARIANCE_POP",
    "VARIANCE",
    "LOWER",
    "UPPER",
    "LENGTH",
    "CHAR_LENGTH",
    "CONCAT",
    "CONCAT_WS",
    "SUBSTRING",
    "LEFT",
    "RIGHT",
    "REGEXP_LIKE",
    "TRIM",
    "YEAR",
    "MONTH",
    "DAY",
    "DAY_OF_MONTH",
    "DATE",
    "DATE_FORMAT",
    "TIME_TO_STR",
    "STR_TO_DATE",
    "STR_TO_TIME",
    "DATE_ADD",
    "DATE_SUB",
    "DATEDIFF",
    "DATE_DIFF",
    "CAST",
    "EXTRACT",
    "ROW_NUMBER",
    "RANK",
    "DENSE_RANK",
    "LAG",
    "LEAD",
    "IFNULL",
    "CASE",
    "TIMESTAMPDIFF",
    "TIMESTAMP_DIFF",
    "CURRENT_DATE",
}
# MySQL HELP groups for aggregation, windows, dates, strings, comparison and numeric expressions.
# Keep the checked catalog local so query validation needs no server metadata privileges.
MYSQL_ANALYTIC_FUNCTIONS = set(
    """
ABS ACOS ADDDATE ADDTIME ASCII ASIN ATAN ATAN2 AVG BIN BIT_AND BIT_COUNT BIT_LENGTH BIT_OR BIT_XOR
CAST CEIL CEILING CHARACTER_LENGTH CHAR_LENGTH COALESCE CONCAT CONCAT_WS CONV CONVERT CONVERT_TZ COS COT
COUNT CRC32 CUME_DIST CURDATE CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP CURTIME DATABASE DATE DATEDIFF DATE_ADD
DATE_FORMAT DATE_SUB DAY DAYNAME DAYOFMONTH DAYOFWEEK DAYOFYEAR DEGREES DENSE_RANK ELT EXP EXPORT_SET
EXTRACT FIELD FIND_IN_SET FIRST_VALUE FLOOR FORMAT FROM_BASE64 FROM_DAYS FROM_UNIXTIME GET_FORMAT
GREATEST GROUP_CONCAT HEX HOUR IF IFNULL INSTR ISNULL JSON_ARRAYAGG JSON_OBJECTAGG LAG LAST_DAY LAST_VALUE
LCASE LEAD LEAST LEFT LENGTH LN LOCALTIME LOCALTIMESTAMP LOCATE LOG LOG10 LOG2 LOWER LPAD LTRIM MAKEDATE
MAKETIME MAKE_SET MAX MICROSECOND MID MIN MINUTE MOD MONTH MONTHNAME NOW NTH_VALUE NTILE NULLIF OCT
OCTET_LENGTH ORD PERCENT_RANK PERIOD_ADD PERIOD_DIFF PI POSITION POW POWER QUARTER QUOTE RADIANS RAND
RANK REGEXP_INSTR REGEXP_LIKE REGEXP_REPLACE REGEXP_SUBSTR REPEAT REVERSE RIGHT ROUND ROW_NUMBER RPAD RTRIM SCHEMA
SECOND SEC_TO_TIME SIGN SIN SOUNDEX SPACE SQRT STD STDDEV STDDEV_POP STDDEV_SAMP STRCMP STR_TO_DATE
SUBDATE SUBSTR SUBSTRING SUBSTRING_INDEX SUBTIME SUM SYSDATE TAN TIMEDIFF TIMESTAMPADD TIMESTAMPDIFF
TIME_FORMAT TIME_TO_SEC TO_BASE64 TO_DAYS TO_SECONDS TRIM TRUNCATE UCASE UNHEX UNIX_TIMESTAMP UPPER
UTC_DATE UTC_TIME UTC_TIMESTAMP VARIANCE VAR_POP VAR_SAMP WEEK WEEKDAY WEEKOFYEAR WEIGHT_STRING YEAR YEARWEEK
""".split()
)
BLOCKED_FUNCTIONS = {
    "LOAD_FILE",
    "SLEEP",
    "BENCHMARK",
    "GET_LOCK",
    "RELEASE_LOCK",
    "RELEASE_ALL_LOCKS",
    "MASTER_POS_WAIT",
    "SOURCE_POS_WAIT",
    "WAIT_FOR_EXECUTED_GTID_SET",
}
SAFE_NODES = {
    "Select",
    "Union",
    "Intersect",
    "Except",
    "With",
    "CTE",
    "Subquery",
    "From",
    "Join",
    "Table",
    "TableAlias",
    "Identifier",
    "Column",
    "Alias",
    "Star",
    "Literal",
    "Null",
    "Boolean",
    "Placeholder",
    "Distinct",
    "Where",
    "Group",
    "Having",
    "Order",
    "Ordered",
    "Limit",
    "Offset",
    "Paren",
    "Tuple",
    "And",
    "Or",
    "Not",
    "EQ",
    "NEQ",
    "GT",
    "GTE",
    "LT",
    "LTE",
    "Is",
    "In",
    "Between",
    "Like",
    "Exists",
    "Add",
    "Sub",
    "Mul",
    "Div",
    "IntDiv",
    "Mod",
    "Neg",
    "DataType",
    "DataTypeParam",
    "Window",
    "WindowSpec",
    "Interval",
    "Var",
}
DENIED_NODES = {
    "Into",
    "Lock",
    "Command",
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "Grant",
    "Revoke",
    "Transaction",
    "Commit",
    "Rollback",
    "Set",
    "Use",
    "Pragma",
    "Copy",
    "LoadData",
    "Execute",
    "SessionParameter",
    "Parameter",
    "PropertyEQ",
    "UserDefinedFunction",
    "TableSample",
    "Pivot",
    "Unpivot",
    "Hint",
    "MatchAgainst",
}


class QueryDefinitionError(Failure):
    """The proposed SQL must be corrected before it can run."""


def validate(sql: str, parameters: dict, tables: dict, *, native_functions=None):
    catalog = MYSQL_ANALYTIC_FUNCTIONS if native_functions is None else native_functions
    if len(sql) > 20000 or any(marker in sql for marker in ("/*", "--", "#", "@", "\\")):
        raise Failure("查询包含不允许的语法")
    try:
        statements = sqlglot.parse(sql, read="mysql")
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            raise Failure("仅允许单条只读查询")
        tree = statements[0]
        if any(node.__class__.__name__ in DENIED_NODES for node in tree.walk()):
            raise Failure("查询违反只读策略", 403)
        for node in tree.walk():
            if not isinstance(node, exp.Func) and type(node).__name__ not in SAFE_NODES:
                raise QueryDefinitionError(f"查询暂不支持此语法（{type(node).__name__}），请改写表达式", 403)
        if any(node.args.get("recursive") for node in tree.find_all(exp.With)):
            raise Failure("暂不允许递归查询")
        if any(
            source.db.lower() == "information_schema" and source.name not in tables.get(source.db, {})
            for source in tree.find_all(exp.Table)
        ):
            raise QueryDefinitionError("读取表结构请调用 discover_metadata，子 Agent 使用 read_table_details。", 403)
        for function in tree.find_all(exp.Func):
            if isinstance(function, (exp.And, exp.Or)):
                continue
            name = function.name.upper() if isinstance(function, exp.Anonymous) else function.sql_name()
            native = None
            if name not in FUNCTIONS:
                spelling = re.match(r"([A-Z][A-Z0-9_]*)\(", function.sql(dialect="mysql"), re.I)
                native = spelling.group(1).upper() if spelling else name
            if (
                name in BLOCKED_FUNCTIONS
                or native in BLOCKED_FUNCTIONS
                or (name not in FUNCTIONS and name not in catalog and native not in catalog)
            ):
                function_name = native or name
                if "start" in function.meta and "end" in function.meta:
                    function_name = sql[function.meta["start"] : function.meta["end"] + 1].upper()
                if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", function_name):
                    function_name = "未知"
                raise QueryDefinitionError(
                    f"查询使用了未经批准的函数（{function_name}），请按元数据中的 allowedFunctions 改写。", 403
                )
        sources = []
        for scope in traverse_scope(tree):
            for source in scope.sources.values():
                if isinstance(source, exp.Table):
                    if source.catalog or not source.db or source.name not in tables.get(source.db, {}):
                        raise QueryDefinitionError("查询对象不在授权范围内，必须使用库名和表名", 403)
                    sources.append(source)
        if not sources:
            raise Failure("查询必须使用授权业务数据")
        schema = {
            db: {table: {column: "UNKNOWN" for column in columns} for table, columns in entries.items()}
            for db, entries in tables.items()
        }
        try:
            qualified = qualify(
                tree, dialect="mysql", schema=schema, validate_qualify_columns=True, quote_identifiers=True
            )
        except sqlglot.errors.SqlglotError as error:
            raise QueryDefinitionError(
                f"字段不在授权范围内或无法确定归属：{str(error)[:240]}。请核对元数据中的列名和表别名", 403
            ) from None
        for column in qualified.find_all(exp.Column):
            if column.is_star:
                raise Failure("字段授权校验失败", 403)
        for name in qualified.named_selects:
            if not IDENTIFIER.fullmatch(name):
                raise Failure("请使用简短的字段别名")
        names = [node.name for node in qualified.find_all(exp.Placeholder)]
        if any(not IDENTIFIER.fullmatch(key) for key in parameters):
            raise Failure("查询参数名称须为合法标识符")
        if set(names) != set(parameters):
            missing = "、".join(sorted(set(names) - set(parameters))) or "无"
            unused = "、".join(sorted(set(parameters) - set(names))) or "无"
            raise Failure(f"查询参数不匹配：SQL 缺少绑定值的参数：{missing}；传入但 SQL 未使用的参数：{unused}")
        if any(
            not isinstance(value, (str, int, float, bool, type(None)))
            or isinstance(value, str)
            and len(value) > 1000
            or isinstance(value, float)
            and not math.isfinite(value)
            for value in parameters.values()
        ):
            raise Failure("查询参数类型或长度不合法")
        return qualified.sql(dialect="mysql")
    except Failure:
        raise
    except sqlglot.errors.SqlglotError as error:
        raise Failure(sql_error_message(error)) from None
    except (ValueError, TypeError):
        raise Failure("查询语法或字段校验失败") from None
