import pytest

from server.config import Failure
from server.query.policy import QueryDefinitionError, validate

TABLES = {"a": {"orders": ["id", "customer_id", "amount", "created_at"]}, "b": {"customers": ["id", "name"]}}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, amount FROM a.orders",
        "SELECT c.name, SUM(o.amount) AS total FROM a.orders o JOIN b.customers c ON o.customer_id=c.id GROUP BY c.name",
        "WITH totals AS (SELECT customer_id, SUM(amount) AS total FROM a.orders GROUP BY customer_id) SELECT t.total,c.name FROM totals t JOIN b.customers c ON t.customer_id=c.id",
        "SELECT COUNT(*) AS count FROM a.orders",
        "SELECT QUARTER(created_at) AS q, WEEKDAY(created_at) AS wd, BIT_COUNT(id) AS bits FROM a.orders",
        "SELECT SQRT(ABS(amount)) AS magnitude, POWER(amount, 2) AS squared, SIGN(amount) AS sign_value, "
        "EXP(amount) AS exponential, LOG10(amount) AS base10, LN(amount) AS natural_log, "
        "GREATEST(amount, 0) AS positive, LEAST(amount, 0) AS negative FROM a.orders",
        "SELECT STDDEV_POP(amount) AS population_sd, STDDEV_SAMP(amount) AS sample_sd, "
        "VAR_POP(amount) AS population_var, VAR_SAMP(amount) AS sample_var FROM a.orders",
        "SELECT DATE_FORMAT(created_at, '%Y-%m') AS month, SUM(amount) AS total FROM a.orders GROUP BY month",
        "SELECT id FROM a.orders UNION ALL SELECT id FROM b.customers",
    ],
)
def test_allowed(sql):
    assert validate(sql, {}, TABLES)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM a.orders",
        "UPDATE a.orders SET amount=0",
        "SELECT id FROM a.orders; DELETE FROM a.orders",
        "SELECT id INTO OUTFILE '/tmp/out' FROM a.orders",
        "SELECT id FROM a.orders FOR UPDATE",
        "SELECT SLEEP(10) AS result FROM a.orders",
        "SELECT LOAD_FILE('/etc/passwd') AS result FROM a.orders",
        "SELECT GET_LOCK('x',1) AS result FROM a.orders",
        "SELECT unknown_function(id) AS result FROM a.orders",
        "SELECT id FROM secret.users",
        "SELECT id FROM orders",
        "SELECT password FROM b.customers",
        "SELECT c.password FROM b.customers c",
        "SELECT @@version AS v FROM a.orders",
        "SELECT @x:=id FROM a.orders",
        "SELECT /* !50000 SLEEP(1) */ id FROM a.orders",
        "SELECT id FROM a.orders # bypass",
        "WITH RECURSIVE x AS (SELECT id FROM a.orders UNION ALL SELECT id FROM x) SELECT id FROM x",
        "WITH x AS (SELECT password FROM b.customers) SELECT * FROM x",
        "SELECT id FROM a.orders WHERE EXISTS(SELECT password FROM b.customers)",
    ],
)
def test_denied(sql):
    with pytest.raises(Failure):
        validate(sql, {}, TABLES)


def test_denied_function_names_the_function():
    with pytest.raises(Failure, match="查询使用了未经批准的函数（SLEEP）") as error:
        validate("SELECT SLEEP(1) AS result FROM a.orders", {}, TABLES)
    assert error.value.code == 403


@pytest.mark.parametrize(
    "expression",
    ["SPACE(3)", "DATABASE()", "SCHEMA()", "FROM_UNIXTIME(id)", "DATE_FORMAT(created_at, '%Y-%m')"],
)
def test_native_function_aliases_survive_both_sql_validation_passes(expression):
    checked = validate(f"SELECT {expression} AS value FROM a.orders", {}, TABLES)
    assert validate(checked, {}, TABLES)


def test_rejected_function_uses_mysql_name_and_points_to_function_catalog():
    with pytest.raises(QueryDefinitionError) as error:
        validate("SELECT VERSION() AS value FROM a.orders", {}, TABLES)
    assert "（VERSION）" in error.value.message
    assert "CURRENT_VERSION" not in error.value.message
    assert "allowedFunctions" in error.value.message


@pytest.mark.parametrize("function", ["SLEEP(1)", "LOAD_FILE('/etc/passwd')", "GET_LOCK('x',1)"])
def test_function_blocklist_takes_precedence_over_discovered_catalog(function):
    with pytest.raises(QueryDefinitionError):
        validate(
            f"SELECT {function} AS value FROM a.orders",
            {},
            TABLES,
            native_functions={"SLEEP", "LOAD_FILE", "GET_LOCK"},
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()",
        "SELECT column_name FROM information_schema.columns",
        "WITH names AS (SELECT schema_name FROM INFORMATION_SCHEMA.schemata) SELECT * FROM names",
    ],
)
def test_schema_discovery_sql_returns_metadata_tool_guidance(sql):
    with pytest.raises(QueryDefinitionError, match="discover_metadata.*read_table_details") as error:
        validate(sql, {}, TABLES)
    assert error.value.code == 403


def test_star_expands_only_authorized_columns():
    checked = validate("SELECT * FROM b.customers", {}, TABLES)
    assert "*" not in checked and "`name`" in checked and "password" not in checked


def test_report_projections_accept_literals_and_bound_labels():
    sql = "SELECT COUNT(CASE WHEN name = '已处置' THEN 1 END), SUM(name = :status) FROM b.customers"
    assert validate(sql, {"status": "待处置"}, TABLES)
    assert validate(
        "SELECT CASE WHEN amount < 12 THEN '不足12米' ELSE '12米及以上' END AS bucket FROM a.orders", {}, TABLES
    )
    assert validate("SELECT COALESCE(NULLIF(name, ''), '未分类') AS category FROM b.customers", {}, TABLES)
    assert validate("SELECT CASE WHEN name = '已处置' THEN :text END FROM b.customers", {"text": "固定文本"}, TABLES)
    assert validate("SELECT '固定文本' AS label, CONCAT('KPI: ', name) AS title FROM b.customers", {}, TABLES)


def test_parameters():
    assert ":customer" in validate("SELECT id FROM a.orders WHERE customer_id=:customer", {"customer": 3}, TABLES)
    assert validate(
        "SELECT id FROM a.orders WHERE created_at>=:start AND created_at<:end AND (customer_id=1 OR customer_id=2)",
        {"start": "2025-11-01", "end": "2025-12-01"},
        TABLES,
    )
    with pytest.raises(Failure):
        validate("SELECT id FROM a.orders WHERE customer_id=:customer", {}, TABLES)
    with pytest.raises(Failure):
        validate("SELECT id FROM a.orders WHERE customer_id=:customer", {"customer": float("nan")}, TABLES)


MONTHLY_TABLES = {
    "tracking": {
        "track_list202409": ["id", "recorded_at"],
        "track_list202410": ["id", "recorded_at"],
    }
}


@pytest.mark.parametrize("wrapped", [False, True])
def test_explicit_monthly_tables_union_checks_each_month(wrapped):
    sql = (
        "SELECT id, recorded_at FROM tracking.track_list202409 WHERE recorded_at>=:start "
        "UNION ALL SELECT id, recorded_at FROM tracking.track_list202410 WHERE recorded_at<:end"
    )
    if wrapped:
        sql = f"WITH tracks AS ({sql}) SELECT COUNT(*) AS total FROM tracks"
    checked = validate(sql, {"start": "2024-09-01", "end": "2024-11-01"}, MONTHLY_TABLES)
    assert "`track_list202409`" in checked and "`track_list202410`" in checked


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM tracking.track_list202409 UNION ALL SELECT id FROM tracking.track_list202411",
        "WITH tracks AS (SELECT id FROM tracking.track_list202411) SELECT id FROM tracks",
        "SELECT id FROM tracking.track_list202409 WHERE EXISTS (SELECT id FROM tracking.track_list202411)",
        "SELECT id FROM other_db.track_list202409",
        "SELECT id FROM tracking.track_list202409 UNION ALL SELECT secret FROM tracking.track_list202410",
        "SELECT id FROM tracking.track_list202409_backup",
        "SELECT id FROM tracking.track_list202413",
    ],
)
def test_monthly_prefix_never_bypasses_table_or_column_permissions(sql):
    with pytest.raises(Failure) as error:
        validate(sql, {}, MONTHLY_TABLES)
    assert error.value.code == 403


def test_monthly_wildcard_does_not_implicitly_authorize_new_tables():
    with pytest.raises(Failure) as error:
        validate("SELECT id FROM tracking.track_list202411", {}, {"tracking": {"track_list*": ["id"]}})
    assert error.value.code == 403
