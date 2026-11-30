import re
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.lineage import lineage

from ..config import Failure

TIME_RANGE_PRESETS = [
    {"key": "yesterday", "label": "昨天", "rule": {"kind": "calendar", "unit": "day", "count": 1, "offset": -1}},
    {"key": "last3Days", "label": "最近3天", "rule": {"kind": "rolling", "unit": "day", "count": 3}},
    {"key": "last7Days", "label": "最近7天", "rule": {"kind": "rolling", "unit": "day", "count": 7}},
    {"key": "lastWeek", "label": "上周", "rule": {"kind": "calendar", "unit": "week", "count": 1, "offset": -1}},
    {"key": "thisMonth", "label": "这个月", "rule": {"kind": "calendar", "unit": "month", "count": 1, "offset": 0}},
    {"key": "lastMonth", "label": "上个月", "rule": {"kind": "calendar", "unit": "month", "count": 1, "offset": -1}},
    {
        "key": "lastQuarter",
        "label": "上个季度",
        "rule": {"kind": "calendar", "unit": "quarter", "count": 1, "offset": -1},
    },
]
DEFAULT_TIME_RANGE_PRESET_KEYS = ("yesterday", "last3Days", "last7Days")


def time_range_presets(additional=None, selected=None):
    additional = [] if additional is None else additional
    allowed = {item["key"] for item in TIME_RANGE_PRESETS}
    if not isinstance(additional, list) or any(not isinstance(key, str) for key in additional):
        raise Failure("时间快捷项格式不正确")
    unknown = set(additional) - allowed
    if unknown:
        raise Failure("时间快捷项只支持昨天、最近3天、最近7天、上周、这个月、上个月、上个季度")
    enabled = set(DEFAULT_TIME_RANGE_PRESET_KEYS) | set(additional)
    if selected in allowed:
        enabled.add(selected)
    return [item for item in TIME_RANGE_PRESETS if item["key"] in enabled]


def selected_time_preset(rule):
    if rule == "last7Days":
        return "last7Days"
    if not isinstance(rule, dict):
        return None
    if rule.get("kind") == "rolling":
        minutes = {"minute": 1, "hour": 60, "day": 1440, "week": 10080}.get(rule.get("unit"), 0) * rule.get("count", 0)
        if minutes == 3 * 1440:
            return "last3Days"
        if minutes == 7 * 1440:
            return "last7Days"
    signature = rule.get("kind"), rule.get("unit"), rule.get("count"), rule.get("offset", 0)
    for preset in TIME_RANGE_PRESETS:
        candidate = preset["rule"]
        if signature == (candidate["kind"], candidate["unit"], candidate["count"], candidate.get("offset", 0)):
            return preset["key"]
    return None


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
    if data.get("queryVersion") in (2, 3):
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
        operand = bind
        # MySQL DATE_FORMAT on a bound preserves the index on a yyyyMMddHHmmss column.
        if isinstance(bind.parent, exp.TsOrDsToTimestamp) and isinstance(bind.parent.parent, exp.TimeToStr):
            formatted = bind.parent.parent
            if formatted.text("format") == "%Y%m%d%H%M%S":
                operand = formatted
        predicate = operand.parent
        if (
            isinstance(predicate, (exp.GTE, exp.LT))
            and predicate.expression is operand
            and date_value(parameters[name])
        ):
            field = predicate.this
            if not (
                isinstance(field, exp.Column)
                or isinstance(field, exp.StrToTime)
                and isinstance(field.this, exp.Column)
                and field.text("format") == "%Y%m%d%H%M%S"
            ):
                continue
            by_side = bounds.setdefault((field.sql(), type(operand)), {})
            by_side.setdefault(type(predicate), set()).add(name)
    for name in blocked:
        editable.pop(name, None)
    pairs = {
        (start, end)
        for sides in bounds.values()
        for start in sides.get(exp.GTE, ())
        for end in sides.get(exp.LT, ())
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
            groups.append(
                dict(
                    datasetId=key,
                    parameters=values,
                    labels=data.get("filterLabels", {}),
                    timeRange=mode,
                    choiceParameters=[name for name in values if name in data.get("filterSources", {})],
                    timeBounds=pair,
                )
            )
            if data.get("queryVersion") in (2, 3):
                groups[-1]["fields"] = data["filters"]
    shared = modes[0] if modes else "fixed"
    if any(mode != shared for mode in modes):
        shared = "mixed"
    options = dict(datasets=groups, timeRange=shared, dateFormat=definition.get("dateFormat", "original"))
    layout = definition.get("filterLayout", {})
    configured = layout.get("controls", {})
    bindings = []
    for group in groups:
        if len(group["timeBounds"]) != 2:
            continue
        start, end = group["timeBounds"]
        if configured.get(start) == "hidden" or configured.get(end) == "hidden":
            continue
        if layout.get("only") and not (start in configured and end in configured):
            continue
        bindings.append(
            dict(
                datasetId=group["datasetId"],
                startParameter=start,
                endParameter=end,
                startLabel=group["labels"].get(start, "开始时间"),
                endLabel=group["labels"].get(end, "结束时间"),
                startValue=group["parameters"][start],
                endValue=group["parameters"][end],
            )
        )
    if bindings:
        values = [item[key] for item in bindings for key in ("startValue", "endValue")]
        has_time = any(isinstance(value, str) and len(value) > 10 for value in values)
        pairs = {(item["startValue"], item["endValue"]) for item in bindings}
        current = next(iter(pairs)) if len(pairs) == 1 else None
        selected_preset = selected_time_preset(shared)
        options["timeControl"] = dict(
            widget="datetimeRange" if has_time else "dateRange",
            label="时间范围",
            valueFormat="YYYY-MM-DD HH:mm:ss" if has_time else "YYYY-MM-DD",
            endExclusive=True,
            submitMode="fixed",
            selectedPreset=selected_preset,
            value=None if current is None else {"start": current[0], "end": current[1]},
            bindings=bindings,
            presets=time_range_presets(definition.get("timePresets"), selected_preset),
        )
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
            controls.append(
                dict(
                    parameter=name,
                    widget=widget,
                    datasetId=source["datasetId"],
                    targets=[g["datasetId"] for g in targets],
                )
            )
        options["controls"] = controls
        options["onlyControls"] = layout["only"]
    return options


def validate_choice_columns(sql, tables):
    """Trace both dropdown columns through joins, subqueries and set operations to stored fields."""
    schema = {
        db: {table: dict.fromkeys(columns, "UNKNOWN") for table, columns in entries.items()}
        for db, entries in tables.items()
    }
    try:
        outputs = lineage(None, sql, schema=schema, dialect="mysql")
    except (SqlglotError, ValueError):
        raise Failure("无法确认候选来源，请用授权表字段查询 value 和 label") from None
    if set(outputs) != {"value", "label"}:
        raise Failure("候选查询须返回 value 和 label 两列")
    for name, output in outputs.items():
        for node in output.walk():
            if node.downstream:
                continue
            expr = node.expression.unalias()
            if not isinstance(expr, exp.Table) or expr.name not in tables.get(expr.db, {}):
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
    widget = definition.get("filterLayout", {}).get("controls", {}).get(name)
    sql += " ORDER BY c.label,c.value"
    if search or widget != "select":
        sql += " LIMIT 50"
    result = execute(sql, parameters)
    if result.get("truncated") and widget == "select" and not search:
        raise Failure("候选数据超过单次读取上限，请将该筛选项改为可搜索下拉")
    return result["rows"]


def check_partition_range(tables, families, start, end):
    partitions = {}
    for table in tables:
        for prefix in families.get(table.db, {}):
            suffix = table.name[len(prefix) :]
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


def validate_filter(name, spec, value):
    field = f"筛选参数 {name}（{spec['label']}）"
    kind = spec["type"]
    expected = {
        "string": "字符串（最多一千字符）",
        "integer": "整数",
        "number": "有限数值",
        "boolean": "布尔值（true 或 false）",
        "date": "有效日期或日期时间（如 2026-11-21）",
    }[kind]
    if spec["multiple"]:
        if not isinstance(value, list) or len(value) > 100:
            raise Failure(f"{field} 是多选项，请传入不超过一百项的数组，元素类型为{expected}")
        values = value
    else:
        if isinstance(value, list):
            raise Failure(f"{field} 是单值项，请传入单个{expected}")
        values = [] if value is None else [value]
    if spec["required"] and (not values or kind == "string" and any(item == "" for item in values)):
        raise Failure(f"请填写{field}")
    for item in values:
        if not (
            kind == "string"
            and isinstance(item, str)
            and len(item) <= 1000
            or kind == "integer"
            and type(item) is int
            or kind == "number"
            and (type(item) is int or type(item) is float and isfinite(item))
            or kind == "boolean"
            and type(item) is bool
            or kind == "date"
            and date_value(item)
        ):
            target = "数组元素" if spec["multiple"] else "值"
            raise Failure(f"{field} 的{target}类型或格式有误，请使用{expected}")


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
                raise Failure(f"筛选参数不存在：{name}。当前可用参数：{'、'.join(editable) or '无'}")
            if data.get("queryVersion") in (2, 3):
                validate_filter(name, data["filters"][name], value)
                continue
            if date_value(editable[name]) and not date_value(value):
                raise Failure(f"筛选参数 {name} 须为有效日期或日期时间（如 2026-11-21）")
            if type(value) is not type(editable[name]):
                expected = {str: "字符串", int: "整数", float: "浮点数", bool: "布尔值", list: "数组", dict: "对象"}
                raise Failure(f"筛选参数 {name} 的值类型有误，请使用{expected[type(editable[name])]}")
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
