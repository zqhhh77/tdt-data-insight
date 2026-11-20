import re
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.lineage import lineage

from ..config import Failure


def report_datasets(definition):
    dataset = definition["dataset"]
    return {dataset["datasetId"]: dataset, **definition.get("datasets", {})}


def date_value(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?)?", value):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return None


def query_filters(data, time_bounds=None):
    parameters = data["parameters"]
    if data.get("queryVersion") == 2:
        return parameters, data.get("timeBounds", []), []
    editable, bounds, blocked = {}, {}, set()
    if not parameters:
        return editable, [], []
    tree = parse_one(data["sql"], read="mysql")
    for bind in tree.find_all(exp.Placeholder):
        name = bind.name
        clause = bind.find_ancestor(exp.Where, exp.Having, exp.Select)
        if not isinstance(clause, (exp.Where, exp.Having)) or parameters.get(name) is None:
            blocked.add(name)
            continue
        editable[name] = parameters[name]
        predicate = bind.parent
        if (isinstance(predicate, (exp.GTE, exp.LT)) and predicate.expression is bind
                and isinstance(predicate.this, exp.Column) and date_value(parameters[name])):
            by_side = bounds.setdefault(predicate.this.sql(), {})
            by_side.setdefault(type(predicate), set()).add(name)
    for name in blocked:
        editable.pop(name, None)
    pairs = {
        (start, end) for sides in bounds.values()
        for start in sides.get(exp.GTE, ()) for end in sides.get(exp.LT, ())
        if start != end and start in editable and end in editable
    }
    if time_bounds is not None:
        pair = time_bounds if tuple(time_bounds) in pairs else []
    else:
        pair = list(next(iter(pairs))) if len(pairs) == 1 else []
    if "filterLabels" in data:
        editable = {key: value for key, value in editable.items() if key in data["filterLabels"]}
    return editable, pair, [table for table in tree.find_all(exp.Table) if table.db]


def refresh_options(definition):
    groups = []
    modes = []
    for key, data in report_datasets(definition).items():
        values, pair, _ = query_filters(data)
        if values:
            pair = pair if all(name in values for name in pair) else []
            mode = "fixed"
            if pair:
                mode = definition.get("timeRange", data.get("timeRange", "fixed"))
                modes.append(mode)
            groups.append(dict(datasetId=key, parameters=values, labels=data.get("filterLabels", {}), timeRange=mode,
                               choiceParameters=[name for name in values if name in data.get("filterSources", {})],
                               timeBounds=pair))
            if data.get("queryVersion") == 2:
                groups[-1]["fields"] = data["filters"]
    shared = modes[0] if modes else "fixed"
    if any(mode != shared for mode in modes):
        shared = "mixed"
    options = dict(datasets=groups, timeRange=shared, dateFormat=definition.get("dateFormat", "original"))
    if "filterLayout" in definition:
        layout = definition["filterLayout"]
        controls = []
        for name, widget in layout["controls"].items():
            targets = [g for g in groups if name in g["parameters"]]
            if not targets or widget not in {"input", "select", "searchSelect", "hidden"}:
                raise Failure(f"请检查筛选参数 {name} 和控件类型")
            source = targets[0]
            if widget in {"select", "searchSelect"}:
                source = next((g for g in targets if name in g["choiceParameters"]), None)
                if source is None:
                    raise Failure(f"筛选参数 {name} 缺少下拉候选来源，请先准备候选数据集")
            spec = source.get("fields", {}).get(name, {})
            for target in targets if widget != "hidden" else ():
                other = target.get("fields", {}).get(name, {})
                if any(other.get(k) != spec.get(k) for k in ("type", "multiple", "required")):
                    raise Failure(f"不同数据集的 {name} 类型不一致，无法共用控件")
                if target["parameters"][name] != source["parameters"][name]:
                    raise Failure(f"不同数据集的 {name} 当前取值不一致，无法共用控件")
            controls.append(dict(parameter=name, widget=widget, datasetId=source["datasetId"],
                                 targets=[g["datasetId"] for g in targets]))
        options["controls"] = controls
        options["onlyControls"] = layout["only"]
    return options


def validate_choice_columns(sql, tables):
    """Trace both dropdown columns through joins, subqueries and set operations to stored fields."""
    schema = {db: {table: dict.fromkeys(columns, "UNKNOWN") for table, columns in entries.items()}
              for db, entries in tables.items()}
    try:
        outputs = lineage(None, sql, schema=schema, dialect="mysql")
    except (SqlglotError, ValueError):
        raise Failure("无法确认候选来源，请用授权表字段查询 value 和 label") from None
    if set(outputs) != {"value", "label"}:
        raise Failure("候选查询须返回 value 和 label 两列")
    for name, output in outputs.items():
        for node in output.walk():
            expr = node.expression.unalias()
            if isinstance(expr, exp.Table) and expr.name in tables.get(expr.db, {}):
                continue
            while isinstance(expr, (exp.Paren, exp.Cast, exp.Trim, exp.Upper, exp.Lower)):
                expr = expr.this
            if not isinstance(expr, exp.Column) or not node.downstream:
                raise Failure(f"候选 {name} 须取自授权业务表或字典表的实际字段，请核实候选值和名称的来源")


def filter_choices(definition, dataset_id, name, search, execute, build_source=None, *, tables):
    data = report_datasets(definition).get(dataset_id, {})
    source = data.get("filterSources", {}).get(name)
    if not source or name not in data.get("filterLabels", {}):
        raise Failure("该筛选项没有可用的候选来源", 404)
    if "scriptPath" in source or "script" in source:
        source = build_source(source)
    validate_choice_columns(source["sql"], tables)
    sql = f"SELECT DISTINCT c.value AS value,c.label AS label FROM ({source['sql']}) c WHERE c.value IS NOT NULL"
    parameters = dict(source["parameters"])
    if search:
        bind = "filter_search"
        while bind in parameters:
            bind += "_"
        sql += f" AND (c.label LIKE :{bind} OR c.value LIKE :{bind})"
        parameters[bind] = f"%{search}%"
    result = execute(sql + " ORDER BY c.label,c.value LIMIT 50", parameters)
    return result["rows"]


def check_partition_range(tables, families, start, end):
    partitions = {}
    for table in tables:
        for prefix in families.get(table.db, {}):
            suffix = table.name[len(prefix):]
            if table.name.startswith(prefix) and re.fullmatch(r"\d{6}", suffix):
                partitions.setdefault((table.db, prefix), set()).add(suffix)
    last = end - timedelta(microseconds=1)
    for months in partitions.values():
        year, month = start.year, start.month
        while (year, month) <= (last.year, last.month):
            if f"{year:04}{month:02}" not in months:
                raise Failure("所选日期超出已保存查询的月分表范围")
            year, month = year + month // 12, month % 12 + 1
    return partitions


def relative_bounds(rule, now):
    if rule == "last7Days":
        rule = {"kind": "rolling", "unit": "day", "count": 7}
    unit, count = rule["unit"], rule["count"]
    if rule.get("timeZone"):
        now = now.astimezone(ZoneInfo(rule["timeZone"]))
    if rule["kind"] == "rolling":
        duration = timedelta(**{unit + "s": count})
        start = (now.astimezone(timezone.utc) - duration).astimezone(now.tzinfo)
        return start, now

    # Offset identifies the last included calendar period, counted in local business time.
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_offset = rule.get("offset", 0) + 1
    if unit in ("day", "week"):
        if unit == "week":
            midnight -= timedelta(days=midnight.weekday())
        return tuple(midnight + timedelta(**{unit + "s": n}) for n in (end_offset - count, end_offset))
    months = {"month": 1, "quarter": 3, "year": 12}[unit]
    index = midnight.year * 12 + (midnight.month - 1) // months * months
    bounds = []
    for n in (end_offset - count, end_offset):
        year, month = divmod(index + n * months, 12)
        if not 1 <= year <= 9999:
            raise Failure("相对日期超出支持的年份范围")
        bounds.append(midnight.replace(year=year, month=month + 1, day=1))
    return bounds


def validate_filter(spec, value):
    if spec["multiple"]:
        if not isinstance(value, list) or len(value) > 100:
            raise Failure("多选筛选值须为不超过一百项的数组")
        values = value
    else:
        values = [] if value is None else [value]
    if spec["required"] and not values:
        raise Failure(f"请填写{spec['label']}")
    for item in values:
        kind = spec["type"]
        if not (
            kind == "string" and isinstance(item, str) and 0 < len(item) <= 1000
            or kind == "integer" and type(item) is int
            or kind == "number" and (type(item) is int or type(item) is float and isfinite(item))
            or kind == "boolean" and type(item) is bool
            or kind == "date" and date_value(item)
        ):
            raise Failure(f"{spec['label']}的筛选值类型或格式不正确")


def refresh_parameters(definition, payload, now, families):
    datasets = report_datasets(definition)
    overrides = payload.get("filters", {})
    report_mode = payload.get("timeRange", definition.get("timeRange"))
    if overrides.keys() - datasets.keys():
        raise Failure("筛选条件引用了当前版本中不存在的数据集")
    if overrides and definition.get("filterLayout"):
        overrides = {key: dict(values) for key, values in overrides.items()}
        for name, widget in definition["filterLayout"]["controls"].items():
            if widget == "hidden":
                continue
            targets = [key for key, data in datasets.items() if name in data["parameters"]]
            values = [overrides[key][name] for key in targets if name in overrides.get(key, {})]
            if values:
                if any(v != values[0] for v in values):
                    raise Failure(f"共享筛选控件 {name} 只能提交一个取值")
                for key in targets:
                    overrides.setdefault(key, {})[name] = values[0]
    resolved, has_range = {}, False
    for key, data in datasets.items():
        mode = report_mode if report_mode is not None else data.get("timeRange", "fixed")
        changes = overrides.get(key, {})
        params = dict(data["parameters"])
        resolved[key] = params
        if not changes and mode == "fixed":
            continue
        editable, pair, tables = query_filters(data)
        for name, value in changes.items():
            if name not in editable:
                raise Failure("筛选参数不存在或值类型与原条件不一致")
            if data.get("queryVersion") == 2:
                validate_filter(data["filters"][name], value)
                continue
            if type(value) is not type(editable[name]):
                raise Failure("筛选参数不存在或值类型与原条件不一致")
            if date_value(editable[name]) and not date_value(value):
                raise Failure("日期条件须为有效的年、月、日或日期时间")
        params.update(changes)
        if pair:
            start, end = pair
            rolling = mode != "fixed" and start in editable and end in editable
            if rolling:
                has_range = True
                if start in changes or end in changes:
                    raise Failure("相对时间模式下不能同时指定起止时间")
                for name, instant in zip(pair, relative_bounds(mode, now)):
                    params[name] = instant.strftime("%Y-%m-%d %H:%M:%S")
            if rolling or start in changes or end in changes:
                lower, upper = date_value(params[start]), date_value(params[end])
                if lower >= upper:
                    raise Failure("开始时间必须早于结束时间")
                check_partition_range(tables, families, lower, upper)
    if report_mode not in (None, "fixed") and not has_range:
        raise Failure("当前报表没有可滚动刷新的起止时间条件")
    return resolved
