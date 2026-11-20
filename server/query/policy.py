import math
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from ..config import Failure

IDENTIFIER = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,63}$")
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


def validate(sql: str, parameters: dict, tables: dict):
    if len(sql) > 20000 or any(marker in sql for marker in ("/*", "--", "#", "@", "\\")):
        raise Failure("查询包含不允许的语法")
    try:
        statements = sqlglot.parse(sql, read="mysql")
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            raise Failure("仅允许单条只读查询")
        tree = statements[0]
        if any(node.__class__.__name__ in DENIED_NODES for node in tree.walk()):
            raise Failure("查询违反只读策略", 403)
        if any(not isinstance(node, exp.Func) and type(node).__name__ not in SAFE_NODES for node in tree.walk()):
            raise Failure("查询包含尚未批准的语法", 403)
        for select in tree.find_all(exp.Select):
            for projection in select.expressions:
                for node in projection.walk():
                    # A comparison with a column produces a boolean, including in conditional counts.
                    if isinstance(node, (exp.Placeholder, exp.Literal)) and isinstance(node.parent, exp.EQ):
                        if isinstance(node.parent.left, exp.Column) or isinstance(node.parent.right, exp.Column):
                            continue
                    if isinstance(node, exp.Placeholder):
                        raise Failure("不允许将绑定参数直接输出为报表数据")
                    if isinstance(node, exp.Literal) and node.is_string:
                        if not isinstance(node.parent, exp.TimeToStr) or not re.fullmatch(
                            r"[%YymdHMSWwVvuXx /:.-]{1,40}", node.this
                        ):
                            raise Failure("不允许将自由文本常量输出为报表数据")
        if any(node.args.get("recursive") for node in tree.find_all(exp.With)):
            raise Failure("暂不允许递归查询")
        for function in tree.find_all(exp.Func):
            if isinstance(function, (exp.And, exp.Or)):
                continue
            name = function.name.upper() if isinstance(function, exp.Anonymous) else function.sql_name()
            if name not in FUNCTIONS:
                function_name = name if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name) else "未知"
                raise Failure(f"查询使用了未经批准的函数（{function_name}）", 403)
        sources = []
        for scope in traverse_scope(tree):
            for source in scope.sources.values():
                if isinstance(source, exp.Table):
                    if source.catalog or not source.db or source.name not in tables.get(source.db, {}):
                        raise Failure("查询对象不在授权范围内，必须使用库名和表名", 403)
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
        except sqlglot.errors.SqlglotError:
            raise Failure("字段不在授权范围内或无法确定归属", 403) from None
        for column in qualified.find_all(exp.Column):
            if column.is_star:
                raise Failure("字段授权校验失败", 403)
        for name in qualified.named_selects:
            if not IDENTIFIER.fullmatch(name):
                raise Failure("请使用简短的字段别名")
        names = [node.name for node in qualified.find_all(exp.Placeholder)]
        if set(names) != set(parameters) or any(not IDENTIFIER.fullmatch(key) for key in parameters):
            raise Failure("查询参数不匹配")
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
    except (sqlglot.errors.SqlglotError, ValueError, TypeError):
        raise Failure("查询语法或字段校验失败") from None
