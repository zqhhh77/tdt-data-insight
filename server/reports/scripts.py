import json
import re
from collections import defaultdict
from datetime import timedelta

from pydantic import TypeAdapter, ValidationError
from pydantic_monty import Monty, MontyConversionError, MontyError, MontyRuntimeError, MontySyntaxError

from ..config import Failure
from ..contracts import ReportFilter, TimeRange
from ..diagnostics import operation
from .refresh import check_partition_range, date_value, query_filters, validate_filter
from .sql import execute_sql


def script_definition(script, filters, bounds, time_range):
    if not script.strip() or len(script.encode()) > 20000:
        raise Failure("查询脚本为空或过长")
    if len(filters) > 32 or any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", key) for key in filters):
        raise Failure("筛选名称须为字母开头的标识符，每个数据集最多支持三十二项")
    try:
        specs = TypeAdapter(dict[str, ReportFilter]).validate_python(filters)
        mode = TypeAdapter(TimeRange).dump_python(
            TypeAdapter(TimeRange).validate_python(time_range), mode="json", exclude_none=True
        )
    except ValidationError as error:
        raise Failure(
            f"筛选定义或时间规则校验失败：{error}",
            details={"validationErrors": json.loads(error.json(include_url=False, include_context=False))},
        ) from None
    specs = {name: spec.model_dump() for name, spec in specs.items()}
    for name, spec in specs.items():
        validate_filter(name, spec, spec["default"])
        if spec["type"] == "string" and not spec["multiple"] and not spec["required"] and spec["default"] == "":
            spec["default"] = None
    if bounds or mode != "fixed":
        if (
            len(bounds) != 2
            or len(set(bounds)) != 2
            or any(
                k not in specs or specs[k]["type"] != "date" or not specs[k]["required"] or specs[k]["multiple"]
                for k in bounds
            )
        ):
            raise Failure("时间边界须引用两个不同的必填单值日期筛选项")
    values = {k: spec["default"] for k, spec in specs.items()}
    if bounds and date_value(values[bounds[0]]) >= date_value(values[bounds[1]]):
        raise Failure("开始时间必须早于结束时间")
    return dict(
        datasetId="trial",
        dialect="mysql",
        queryVersion=2,
        filters=specs,
        parameters=values,
        filterLabels={k: spec["label"] for k, spec in specs.items()},
        timeBounds=bounds,
        timeRange=mode,
    )


def sample_trials(default, candidates, previous, time_bounds):
    """Select examples per filter, sharing one query across several filters when possible."""

    def examples(values):
        for name, value in values.items():
            if name in time_bounds:
                continue
            if isinstance(value, list):
                yield (name, min(len(value), 2)), tuple(value)
            else:
                yield (name, value is not None), value
        if time_bounds:
            start, end = (date_value(values[name]) for name in time_bounds)
            last = end - timedelta(microseconds=1)
            yield (tuple(time_bounds), (start.year, start.month) != (last.year, last.month)), (start, end)

    seen = defaultdict(set)
    selected = []

    def remember(values):
        for group, value in examples(values):
            seen[group].add(value)

    for values in previous:
        remember(values)
    if not previous:
        selected.append(default)
        remember(default)
    remaining = [(values, list(examples(values))) for values in candidates]

    def coverage(item):
        return sum(len(seen[group]) < 2 and value not in seen[group] for group, value in item[1])

    while remaining:
        best = max(remaining, key=coverage)
        if not coverage(best):
            break
        selected.append(best[0])
        remember(best[0])
        remaining.remove(best)
    return selected


def build_query(script, filters, tables):
    # Only plain JSON values cross the interpreter boundary. No mounts, OS handlers or host functions.
    try:
        with Monty(max_processes=1, request_timeout=3) as pool:
            with pool.checkout(
                limits={
                    "max_feed_duration_secs": 0.5,
                    "max_memory": 8_000_000,
                    "max_recursion_depth": 64,
                    "max_suspensions": 0,
                }
            ) as sandbox:
                output = sandbox.feed_run(
                    script + "\nimport json\njson.dumps(build_query(filters, available_tables))",
                    inputs=dict(filters=filters, available_tables={db: sorted(names) for db, names in tables.items()}),
                    print_callback=lambda *_: None,
                )
    except (MontyRuntimeError, MontySyntaxError, MontyConversionError) as error:
        raise Failure(f"脚本试跑失败：{str(error)[:240]}") from None
    except (MontyError, OSError) as error:
        raise Failure("查询脚本沙箱不可用或超时", 503) from error
    if not isinstance(output, str) or len(output) > 150000:
        raise Failure("脚本输出超过限制或格式不正确")
    try:
        result = json.loads(output)
    except (ValueError, RecursionError):
        raise Failure("脚本输出格式不正确") from None
    if (
        not isinstance(result, dict)
        or result.keys() != {"sql", "parameters"}
        or not isinstance(result["sql"], str)
        or not isinstance(result["parameters"], dict)
    ):
        raise Failure("build_query 须返回含 sql 字符串和 parameters 对象的字典")
    return result


def execute_script(script, data, values, tables, query, policy, cancelled, progress=None):
    if cancelled.is_set():
        raise Failure("任务已停止", 409)
    if progress:
        progress("sandbox")
    with operation("沙箱生成 SQL"):
        built = build_query(script, values, tables)
    binds = built["parameters"]
    for key, spec in data["filters"].items():
        value = values[key]
        expected = (
            {f"{key}_{i}": item for i, item in enumerate(value)}
            if spec["multiple"]
            else ({} if value is None else {key: value})
        )
        for name, item in expected.items():
            if type(binds.get(name)) is not type(item) or binds[name] != item:
                raise Failure(f"请将{spec['label']}的值通过 {name} 绑定")
    fresh = query.execute(built["sql"], binds, policy, cancelled, progress, tables)
    if data.get("timeBounds"):
        _, pair, refs = query_filters({"sql": fresh["sql"], "parameters": binds}, data["timeBounds"])
        if pair != data["timeBounds"]:
            raise Failure("查询须在同一时间字段上使用已声明的 >= 起点和 < 终点绑定条件")
        start, end = (date_value(values[key]) for key in data["timeBounds"])
        check_partition_range(refs, policy.table_families, start, end)
    if "columns" in data and list(data["columns"].items()) != list(fresh["columns"].items()):
        raise Failure("不同筛选条件下的查询结果列或类型发生变化")
    del fresh["sql"]
    return data | fresh | dict(parameters=values, queryVersion=2)


def execute_saved(store, query, data, values, tables, policy, cancelled, progress=None):
    if data.get("dialect") != "mysql" or data.get("queryVersion") not in (1, 2, 3):
        raise Failure("查询定义版本不兼容，请重新生成报表", 409)
    if data["queryVersion"] == 1:
        return query.execute(data["sql"], values, policy, cancelled, progress)
    source = data.get("script") or store.read_script(data["scriptPath"])
    execute = execute_sql if data["queryVersion"] == 3 else execute_script
    return execute(source, data, values, tables, query, policy, cancelled, progress)
