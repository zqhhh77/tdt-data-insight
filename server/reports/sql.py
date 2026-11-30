from datetime import timedelta

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from ..config import Failure
from ..query.policy import QueryDefinitionError, sql_error_message, validate
from .refresh import check_partition_range, date_value, query_filters


def prepare_sql(sql, data, values, tables, families, *, native_functions=None):
    """Resolve authorized monthly relations and typed list parameters before the normal query gate."""
    if not sql.strip() or len(sql.encode()) > 20000:
        raise Failure("查询为空或过长")
    try:
        tree = parse_one(sql, read="mysql")
    except SqlglotError as error:
        raise Failure(sql_error_message(error)) from None
    schema = {db: dict(entries) for db, entries in tables.items()}
    months_by_family = {}
    bounds = data["timeBounds"]
    normalized_table = False
    for table in tree.find_all(exp.Table):
        if table.db or table.name.count(".") != 1:
            continue
        db, name = table.name.split(".", 1)
        if name not in tables.get(db, {}) and name not in families.get(db, {}):
            continue
        table.set("db", exp.to_identifier(db, quoted=True))
        table.set("this", exp.to_identifier(name, quoted=True))
        normalized_table = True
    for table in tree.find_all(exp.Table):
        db, prefix = table.db, table.name
        if prefix in tables.get(db, {}) or prefix not in families.get(db, {}) or (db, prefix) in months_by_family:
            continue
        if not bounds:
            raise Failure("按月分表查询须声明起止时间")
        start, end = (date_value(values[key]) for key in bounds)
        if not start or not end or start >= end:
            raise Failure("开始时间必须早于结束时间")
        last = end - timedelta(microseconds=1)
        year, month = start.year, start.month
        names = []
        while (year, month) <= (last.year, last.month):
            name = f"{prefix}{year:04d}{month:02d}"
            if name not in tables.get(db, {}):
                raise Failure(f"所选日期缺少已授权的 {year:04d}-{month:02d} 月分表")
            names.append(name)
            year, month = year + month // 12, month % 12 + 1
        common = set.intersection(*(set(tables[db][name]) for name in names))
        if not common:
            raise Failure("所选月份没有共同授权字段")
        schema[db][prefix] = sorted(common)
        months_by_family[db, prefix] = names

    # Validate the original text before any AST transformation can discard syntax or comments.
    validation_values = {k: None if isinstance(v, list) else v for k, v in values.items()}
    try:
        checked = validate(sql, validation_values, schema, native_functions=native_functions)
    except QueryDefinitionError as error:
        if not normalized_table or "查询对象不在授权范围内" not in error.message:
            raise
        checked = validate(tree.sql(dialect="mysql"), validation_values, schema, native_functions=native_functions)
    tree = parse_one(checked, read="mysql")
    referenced = {(col.table, col.name) for col in tree.find_all(exp.Column)}
    for table in list(tree.find_all(exp.Table)):
        names = months_by_family.get((table.db, table.name))
        if names:
            columns = [
                exp.column(name, quoted=True)
                for name in schema[table.db][table.name]
                if (table.alias_or_name, name) in referenced
            ]
            if not columns:  # COUNT(*) needs only the cardinality of each month.
                columns = [exp.alias_(exp.Literal.number(1), "_tdt_row")]
            selects = [exp.select(*columns).from_(exp.table_(name, db=table.db, quoted=True)) for name in names]
            union = selects[0]
            for select in selects[1:]:
                union = union.union(select, distinct=False, copy=False)
            table.replace(union.subquery(table.alias_or_name))

    binds = {key: value for key, value in values.items() if not isinstance(value, list)}
    for param in list(tree.find_all(exp.Placeholder)):
        name = param.name
        value = values[name]
        if not isinstance(value, list):
            continue
        parent = param.parent
        if isinstance(parent, exp.Is) and parent.this is param and isinstance(parent.expression, exp.Null):
            binds[name] = 1 if value else None
        elif isinstance(parent, exp.In) and parent.expressions == [param]:
            items = []
            for index, item in enumerate(value):
                # User filter identifiers must start with a letter.
                key = f"_p{list(values).index(name)}_{index}"
                binds[key] = item
                items.append(exp.Placeholder(this=key))
            parent.set("expressions", items or [exp.Null()])
        else:
            raise Failure(f"多选筛选 {name} 请使用 IN (:{name}) 或 :{name} IS NULL")
    query = tree.sql(dialect="mysql")
    if bounds:
        _, pair, refs = query_filters({"sql": query, "parameters": binds}, bounds)
        if pair != bounds:
            raise Failure("查询须在同一时间字段上使用 >= 起点和 < 终点")
        check_partition_range(refs, families, *(date_value(values[key]) for key in bounds))
    return query, binds


def execute_sql(sql, data, values, tables, query, policy, cancelled, progress=None):
    statement, binds = prepare_sql(
        sql, data, values, tables, policy.table_families, native_functions=getattr(query, "native_functions", None)
    )
    fresh = query.execute(statement, binds, policy, cancelled, progress, tables)
    if "columns" in data and list(data["columns"].items()) != list(fresh["columns"].items()):
        raise Failure(
            "不同筛选条件下的查询结果列或类型发生变化",
            details={"expectedColumns": data["columns"], "actualColumns": fresh["columns"]},
        )
    fresh.pop("sql", None)
    return data | fresh | dict(parameters=values, queryVersion=3)
