from __future__ import annotations

import logging

import pytest

from aws_tui.domain import sql_policy
from aws_tui.domain.data_catalog import TableRef
from aws_tui.domain.query import QueryContext
from aws_tui.domain.sql_policy import (
    QueryRejectedError,
    ReadOnlySqlPolicy,
    quote_athena_query_table_ref,
    quote_athena_table_ref,
    select_starter_sql,
)

CONTEXT = QueryContext(
    "prod-west",
    "us-west-2",
    "analysts",
    "AwsDataCatalog",
    "analytics",
)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM analytics.events LIMIT 100",
        "WITH recent AS (SELECT * FROM events) SELECT * FROM recent",
        "SHOW TABLES",
        "SHOW TBLPROPERTIES analytics.events",
        "DESCRIBE analytics.events",
        "EXPLAIN SELECT * FROM analytics.events",
        "  SELECT 1;  ",
        'SELECT "select", "mixed Case" FROM "analytics"."events"',
        "SELECT * FROM (SELECT event_id FROM events) AS nested",
        "-- Athena line comment\nSELECT 1",
        "/* Athena block comment */ SELECT 1",
        "sElEcT * FrOm events",
        "EXPLAIN WITH recent AS (SELECT * FROM events) SELECT * FROM recent",
    ],
)
def test_policy_accepts_one_read_only_statement(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql.strip()


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE analytics.events",
        "DESCRIBE FORMATTED analytics.events",
        "DESCRIBE EXTENDED analytics.events",
        "DESCRIBE analytics.events PARTITION (event_date = '2026-07-25')",
    ],
)
def test_policy_accepts_athena_table_describe_grammar(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE orders columnA",
        "DESCRIBE `orders table` `column name`",
        "DESCRIBE analytics.orders PARTITION "
        "(`event date` = '2026-07-25', shard = 7) `column name`",
        "EXPLAIN DESCRIBE orders columnA",
        "EXPLAIN (TYPE IO, FORMAT TEXT) DESCRIBE analytics.orders "
        "PARTITION (`event date` = '2026-07-25', shard = 7) `column name`",
    ],
)
def test_policy_accepts_bounded_athena_describe_column_grammar(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE orders complex.field",
        "DESCRIBE orders complex.'$elem$'.field",
        "DESCRIBE orders complex.'$key$'.'$value$'",
        "DESCRIBE `orders table` `complex column`.`field name`.'$elem$'",
        "DESCRIBE orders PARTITION (shard = 7) complex.'$value$'.nested",
        "EXPLAIN DESCRIBE orders complex.'$key$'.'$value$'",
        "EXPLAIN (TYPE IO, FORMAT TEXT) DESCRIBE orders complex.'$elem$'.field",
    ],
)
def test_policy_accepts_documented_athena_describe_complex_column_selectors(
    sql: str,
) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE orders complex.'$unknown$'",
        "DESCRIBE orders complex.'field'",
        "DESCRIBE orders complex.",
        "DESCRIBE orders complex..field",
        "DESCRIBE orders complex.field + 1",
        "DESCRIBE orders complex.lower()",
        "DESCRIBE orders complex[1]",
        "DESCRIBE orders complex.'$elem$' DELETE FROM orders",
        "DESCRIBE orders complex.'$elem$' trailing",
        "DESCRIBE orders complex.'$elem",
        "EXPLAIN DESCRIBE orders complex.'$unknown$'",
        "EXPLAIN DESCRIBE orders complex.'field'",
        "EXPLAIN DESCRIBE orders complex.",
        "EXPLAIN DESCRIBE orders complex..field",
        "EXPLAIN DESCRIBE orders complex.field + 1",
        "EXPLAIN DESCRIBE orders complex.lower()",
        "EXPLAIN DESCRIBE orders complex[1]",
        "EXPLAIN DESCRIBE orders complex.'$elem$' DELETE FROM orders",
        "EXPLAIN DESCRIBE orders complex.'$elem$' trailing",
        "EXPLAIN DESCRIBE orders complex.'$elem",
    ],
)
def test_policy_rejects_non_documented_athena_describe_complex_column_selectors(
    sql: str,
) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE orders PARTITION (p > 1)",
        "DESCRIBE orders PARTITION (p <> 1)",
        "DESCRIBE orders PARTITION (p = other_column)",
        "DESCRIBE orders PARTITION (p = lower('value'))",
        "DESCRIBE orders PARTITION (p = (SELECT 1))",
        "DESCRIBE orders PARTITION (p = TRUE)",
        "DESCRIBE orders PARTITION (p 1)",
        "DESCRIBE orders PARTITION (p = 'value',)",
        "DESCRIBE orders PARTITION ()",
        "DESCRIBE orders PARTITION (p = 'value') columnA trailing",
        "DESCRIBE orders columnA trailing",
        "DESCRIBE orders PARTITION (p = 'value') PARTITION (q = 'next')",
        "DESCRIBE AwsDataCatalog.analytics.orders",
        "DESCRIBE orders; DELETE FROM orders",
        "EXPLAIN DESCRIBE orders PARTITION (p > 1)",
        "EXPLAIN DESCRIBE orders PARTITION (p = other_column)",
        "EXPLAIN DESCRIBE orders PARTITION (p = lower('value'))",
        "EXPLAIN DESCRIBE orders PARTITION (p = (SELECT 1))",
        "EXPLAIN DESCRIBE orders PARTITION (p = 'value') columnA trailing",
        "EXPLAIN DESCRIBE orders columnA trailing",
    ],
)
def test_policy_rejects_unbounded_athena_describe_grammar(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE SELECT 1",
        "DESCRIBE TABLE events",
        "DESCRIBE DELETE FROM events",
        "DESCRIBE INSERT INTO events SELECT 1",
        "DESCRIBE UPDATE events SET value = 1",
        "DESCRIBE CREATE TABLE events (value int)",
        "DESCRIBE DROP TABLE events",
        "DESCRIBE CALL system.runtime.kill_query()",
        "DESCRIBE VACUUM events",
        "EXPLAIN DESCRIBE DELETE FROM events",
        "EXPLAIN DESCRIBE INSERT INTO events SELECT 1",
        "EXPLAIN DESCRIBE UPDATE events SET value = 1",
        "EXPLAIN DESCRIBE CREATE TABLE events (value int)",
    ],
)
def test_policy_rejects_non_table_or_write_describe_grammar(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SHOW DATABASES",
        "SHOW DATABASES LIKE '.*analytics'",
        "SHOW DATABASES IN `lambda:function`",
        "SHOW SCHEMAS",
        "SHOW TABLES",
        "SHOW TABLES IN sampledb",
        "SHOW TABLES IN AwsDataCatalog.sampledb '*logs'",
        "SHOW COLUMNS FROM orders",
        "SHOW COLUMNS IN customers.orders",
        "SHOW COLUMNS FROM orders FROM customers",
        "SHOW PARTITIONS flight_delays_csv",
        "SHOW TBLPROPERTIES orders",
        "SHOW TBLPROPERTIES orders('comment')",
        "SHOW TBLPROPERTIES `orders table`('comment')",
        "SHOW VIEWS",
        "SHOW VIEWS IN marketing_analytics LIKE 'orders*'",
    ],
)
def test_policy_accepts_allowlisted_athena_show_grammar(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "SHOW",
        "SHOW FROBNICATE events",
        "SHOW DROP TABLE events",
        "SHOW CALL system.runtime.kill_query()",
        "SHOW VACUUM events",
        "SHOW TABLES DELETE FROM events",
        "SHOW TABLES IN analytics INSERT INTO events SELECT 1",
        "SHOW DATABASES LIKE 'analytics' UPDATE events SET value = 1",
        "SHOW CREATE TABLE events",
        "SHOW CREATE VIEW event_view",
        "SHOW COLUMNS",
        "SHOW PARTITIONS",
        "SHOW TBLPROPERTIES",
    ],
)
def test_policy_rejects_unknown_write_or_incomplete_show_grammar(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SHOW TBLPROPERTIES orders(comment)",
        "SHOW TBLPROPERTIES orders(`comment`)",
    ],
)
def test_policy_rejects_identifier_tblproperties_selectors(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 UNION SELECT 2",
        "SELECT 1 INTERSECT SELECT 1",
        "SELECT 1 EXCEPT SELECT 2",
        "(SELECT 1 UNION SELECT 2) EXCEPT SELECT 3",
        "SELECT * FROM (SELECT 1 UNION SELECT 2) AS combined",
    ],
)
def test_policy_accepts_safe_select_set_operations(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize("operator", ["UNION", "INTERSECT", "EXCEPT"])
@pytest.mark.parametrize(
    "modifier",
    [
        "",
        "ALL",
        "DISTINCT",
        "BY NAME",
        "ALL BY NAME ON (a, b)",
        "DISTINCT BY NAME ON (a, b)",
        "CORRESPONDING",
        "ALL CORRESPONDING ON (a, b)",
        "DISTINCT CORRESPONDING BY (a, b)",
        "STRICT CORRESPONDING ON (a, b)",
    ],
)
def test_policy_accepts_current_set_operation_matching_forms(operator: str, modifier: str) -> None:
    sql = f"SELECT a, b FROM left_relation {operator} {modifier} SELECT a, b FROM right_relation"
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a FROM left_relation UNION BY NAME ALL SELECT a FROM right_relation",
        "SELECT a FROM left_relation UNION CORRESPONDING DISTINCT SELECT a FROM right_relation",
        "SELECT a FROM left_relation UNION CORRESPONDING BY NAME SELECT a FROM right_relation",
        "SELECT a FROM left_relation UNION BY NAME ON SELECT a FROM right_relation",
    ],
)
def test_policy_rejects_misordered_or_incomplete_set_operation_matching_forms(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (VALUES (1), (2)) AS samples(value)",
        "SELECT 1 UNION ALL VALUES (2)",
        "VALUES (1) UNION VALUES (2)",
        "VALUES (1) INTERSECT SELECT 1",
        "VALUES (1) EXCEPT VALUES (2)",
    ],
)
def test_policy_accepts_values_below_select_or_set_operation_roots(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "VALUES (1)",
        "VALUES (1), (2)",
    ],
)
def test_policy_rejects_standalone_values_roots(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # A generated BI query reaches this depth easily.
        "SELECT " + "coalesce(" * 60 + "1" + ")" * 60,
        "SELECT " + "(" * 3000 + "1" + ")" * 3000,
    ],
    ids=["coalesce-60", "parentheses-3000"],
)
def test_a_deeply_nested_query_is_refused_as_too_deep(sql: str) -> None:
    """sqlglot raises RecursionError, or from 30.39 on a ParseError from it."""
    with pytest.raises(QueryRejectedError, match="nested too deeply"):
        ReadOnlySqlPolicy().validate(sql)


def test_a_recursion_failure_is_found_behind_two_parse_errors() -> None:
    """sqlglot 30.39 and 30.40 wrap the parser's ParseError in another one."""
    from sqlglot.errors import ParseError

    from aws_tui.domain.sql_policy import is_recursion_failure

    inner = ParseError("Maximum recursion depth exceeded while parsing")
    inner.__cause__ = RecursionError()
    outer = ParseError("Failed to parse into DataType")
    outer.__cause__ = inner

    assert is_recursion_failure(outer)
    assert is_recursion_failure(RecursionError())
    assert not is_recursion_failure(ParseError("Invalid expression"))


def test_policy_rejects_write_nested_in_set_operation() -> None:
    sql = (
        "WITH changed AS (DELETE FROM events RETURNING *) "
        "SELECT * FROM changed UNION SELECT * FROM events"
    )

    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN (TYPE DISTRIBUTED) SELECT * FROM analytics.events",
        "EXPLAIN (FORMAT JSON) SELECT * FROM analytics.events",
        "EXPLAIN (FORMAT GRAPHVIZ, TYPE LOGICAL) SELECT 1 UNION SELECT 2",
        "EXPLAIN (TYPE IO, FORMAT TEXT) DESCRIBE analytics.events",
    ],
)
def test_policy_accepts_valid_explain_options(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN (TYPE UNKNOWN) SELECT 1",
        "EXPLAIN (FORMAT YAML) SELECT 1",
        'EXPLAIN ("TYPE" DISTRIBUTED) SELECT 1',
        'EXPLAIN ("FORMAT" JSON) SELECT 1',
        "EXPLAIN (FORMAT JSON) ANALYZE SELECT 1",
        "EXPLAIN (TYPE DISTRIBUTED) DELETE FROM events",
        "EXPLAIN (FORMAT JSON) CREATE TABLE events AS SELECT 1",
    ],
)
def test_policy_rejects_unknown_explain_options_or_unsafe_body(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "   ",
        "SELECT 1; SELECT 2",
        "SELECT 1; /* hidden */ DELETE FROM events",
        "CREATE TABLE x AS SELECT 1",
        "INSERT INTO x SELECT 1",
        "UPDATE x SET value = 1",
        "DELETE FROM x",
        "MERGE INTO x USING y ON x.id = y.id WHEN MATCHED THEN DELETE",
        "UNLOAD (SELECT 1) TO 's3://bucket/out/'",
        "CALL system.runtime.kill_query()",
        "EXPLAIN CREATE TABLE x AS SELECT 1",
        "EXPLAIN ANALYZE SELECT * FROM analytics.events",
        "EXPLAIN /* bypass */ ANALYZE SELECT * FROM analytics.events",
        "SHOW CREATE TABLE analytics.events",
        "show create table analytics.events",
        "SHOW /* bypass */ CREATE TABLE analytics.events",
        "VACUUM x",
        "SELEC FROM",
        "/* comment only */",
        "/* bypass */ INSERT INTO x SELECT 1",
        "WITH changed AS (DELETE FROM x RETURNING *) SELECT * FROM changed",
        "SELECT * FROM (DELETE FROM x RETURNING *) AS changed",
    ],
)
def test_policy_rejects_mutating_or_unknown_sql(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


def test_query_rejected_error_is_a_validation_error() -> None:
    from aws_tui.domain.filesystem import ValidationError

    assert issubclass(QueryRejectedError, ValidationError)


def test_policy_does_not_log_query_text_during_command_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sql = "EXPLAIN SELECT sensitive_customer_secret FROM analytics.events"
    caplog.set_level(logging.WARNING, logger="sqlglot")

    ReadOnlySqlPolicy().validate(sql)

    assert "sensitive_customer_secret" not in caplog.text


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            "SELECT * FROM events",
            (
                TableRef(
                    "AwsDataCatalog",
                    "analytics",
                    "events",
                    "prod-west",
                    "us-west-2",
                ),
            ),
        ),
        (
            "SELECT * FROM reporting.events AS e",
            (
                TableRef(
                    "AwsDataCatalog",
                    "reporting",
                    "events",
                    "prod-west",
                    "us-west-2",
                ),
            ),
        ),
        (
            'SELECT * FROM "AwsDataCatalog"."analytics"."events"',
            (
                TableRef(
                    "AwsDataCatalog",
                    "analytics",
                    "events",
                    "prod-west",
                    "us-west-2",
                ),
            ),
        ),
    ],
)
def test_table_refs_resolves_catalog_and_database_defaults(
    sql: str,
    expected: tuple[TableRef, ...],
) -> None:
    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == expected


@pytest.mark.parametrize(
    ("sql", "expected_database", "expected_table"),
    [
        ("EXPLAIN SELECT * FROM events", "analytics", "events"),
        (
            "EXPLAIN (TYPE IO, FORMAT TEXT) "
            "WITH recent AS (SELECT * FROM reporting.events) SELECT * FROM recent",
            "reporting",
            "events",
        ),
        ("DESCRIBE events", "analytics", "events"),
        ("DESCRIBE `reporting`.`event archive`", "reporting", "event archive"),
        ("EXPLAIN DESCRIBE events", "analytics", "events"),
        ("SHOW COLUMNS FROM events", "analytics", "events"),
        ('SHOW COLUMNS IN "reporting"."event archive"', "reporting", "event archive"),
        ("SHOW COLUMNS FROM events FROM reporting", "reporting", "events"),
        (
            'SHOW COLUMNS FROM "event archive" FROM "AwsDataCatalog"."reporting"',
            "reporting",
            "event archive",
        ),
    ],
)
def test_table_refs_extracts_every_accepted_table_target_statement(
    sql: str,
    expected_database: str,
    expected_table: str,
) -> None:
    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == (
        TableRef(
            "AwsDataCatalog",
            expected_database,
            expected_table,
            "prod-west",
            "us-west-2",
        ),
    )


@pytest.mark.parametrize(
    "sql",
    [
        'EXPLAIN SELECT * FROM "ForeignCatalog"."analytics"."events"',
        'SHOW COLUMNS FROM events FROM "ForeignCatalog"."analytics"',
    ],
)
def test_table_refs_special_statements_fail_closed_for_foreign_catalog(sql: str) -> None:
    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == ()


def test_table_refs_excludes_cte_aliases_and_preserves_nested_physical_tables() -> None:
    sql = """
        WITH recent AS (
            SELECT * FROM events AS source_events
        ),
        counted AS (
            SELECT event_id FROM recent
        )
        SELECT *
        FROM counted
        JOIN (SELECT event_id FROM users) AS nested USING (event_id)
    """

    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == (
        TableRef(
            "AwsDataCatalog",
            "analytics",
            "events",
            "prod-west",
            "us-west-2",
        ),
        TableRef(
            "AwsDataCatalog",
            "analytics",
            "users",
            "prod-west",
            "us-west-2",
        ),
    )


def test_table_refs_deduplicates_aliases_but_keeps_distinct_tables() -> None:
    sql = """
        SELECT *
        FROM events AS current_events
        JOIN events AS previous_events ON current_events.id = previous_events.id
        JOIN users ON users.id = current_events.user_id
    """

    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == (
        TableRef(
            "AwsDataCatalog",
            "analytics",
            "events",
            "prod-west",
            "us-west-2",
        ),
        TableRef(
            "AwsDataCatalog",
            "analytics",
            "users",
            "prod-west",
            "us-west-2",
        ),
    )


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT * FROM "ForeignCatalog"."analytics"."events"',
        (
            'SELECT * FROM "AwsDataCatalog"."analytics"."events" '
            'JOIN "ForeignCatalog"."analytics"."users" USING (id)'
        ),
        "SELECT 1; SELECT * FROM events",
        "DELETE FROM events",
        "SELEC sensitive_sql_marker FROM events",
    ],
)
def test_table_refs_fails_closed_for_foreign_or_invalid_sql(sql: str) -> None:
    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == ()


def test_table_refs_does_not_log_full_sql(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sql = "SELEC sensitive_sql_marker FROM events"
    caplog.set_level(logging.DEBUG)

    assert ReadOnlySqlPolicy().table_refs(sql, CONTEXT) == ()

    assert "sensitive_sql_marker" not in caplog.text


@pytest.mark.parametrize(
    ("snapshot_id", "expected"),
    [
        (
            None,
            'SELECT * FROM "db name"."table""name" LIMIT 5',
        ),
        (
            42,
            ('SELECT * FROM "db name"."table""name" FOR VERSION AS OF 42 LIMIT 5'),
        ),
    ],
)
def test_select_starter_sql_quotes_every_identifier_exactly(
    snapshot_id: int | None,
    expected: str,
) -> None:
    ref = TableRef(
        'Catalog"Name',
        "db name",
        'table"name',
        "prod-west",
        "us-west-2",
    )

    assert select_starter_sql(ref, snapshot_id) == expected


def test_quote_athena_table_ref_quotes_all_segments_and_embedded_quotes() -> None:
    ref = TableRef(
        'Catalog"Name',
        "db name",
        'table"name',
        "prod-west",
        "us-west-2",
    )

    assert quote_athena_table_ref(ref) == '"Catalog""Name"."db name"."table""name"'


def test_quote_athena_query_table_ref_uses_resolved_database_context() -> None:
    ref = TableRef(
        'Catalog"Name',
        "db name",
        'table"name',
        "prod-west",
        "us-west-2",
    )

    assert quote_athena_query_table_ref(ref) == '"db name"."table""name"'


def test_select_starter_sql_delegates_qualified_identifier_quoting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = TableRef(
        "AwsDataCatalog",
        "analytics",
        "events",
        "prod-west",
        "us-west-2",
    )
    seen: list[TableRef] = []

    def quote(candidate: TableRef) -> str:
        seen.append(candidate)
        return '"canonical"."reference"'

    monkeypatch.setattr(sql_policy, "quote_athena_query_table_ref", quote)

    assert select_starter_sql(ref) == 'SELECT * FROM "canonical"."reference" LIMIT 5'
    assert seen == [ref]


@pytest.mark.parametrize("snapshot_id", [-1, True, 1.5, "42"])
def test_select_starter_sql_requires_a_non_negative_integer_snapshot(
    snapshot_id: object,
) -> None:
    ref = TableRef(
        "AwsDataCatalog",
        "analytics",
        "events",
        "prod-west",
        "us-west-2",
    )

    with pytest.raises(ValueError, match="snapshot"):
        select_starter_sql(ref, snapshot_id)  # type: ignore[arg-type]


# ── Read-only envelope: statements that must never reach Athena ──────────────
#
# ``AthenaClient.start_query`` passes ``ReadOnlySqlPolicy.validate``'s return
# value verbatim as ``QueryString``, so this policy is the sole app-side gate.
# A mutation sweep found large parts of that gate unpinned: deleting the
# ``_validate_describe`` call, or dropping ``exp.Into`` / ``exp.Lock`` from the
# ``forbidden`` tuple, left the entire repo suite green while the statements
# below became acceptable. Each case here was verified to be accepted under the
# corresponding mutation and rejected without it.


@pytest.mark.parametrize(
    "sql",
    [
        # ``DESC`` tokenizes as TokenType.DESC, not DESCRIBE, so it bypasses
        # validate()'s token fast-path and lands in _validate_describe. Deleting
        # that one call removed both the write-node rejection and the grammar
        # check. No test in the repo used the DESC keyword at all.
        "DESC DROP TABLE t",
        "DESC DELETE FROM t",
        "DESC INSERT INTO t VALUES (1)",
        "DESC UPDATE t SET a = 1",
        "DESC CREATE TABLE t AS SELECT 1",
        "DESC ALTER TABLE t ADD COLUMN b int",
        "DESC SELECT * INTO y FROM t",
        "DESC START TRANSACTION",
        # exp.Grant is NOT a member of the forbidden tuple — nor are Revoke,
        # Commit, Rollback, Use, Set, Cache, Uncache. For this shape the
        # isinstance check in _validate_describe is the only thing rejecting it.
        "DESC GRANT SELECT ON t TO u",
    ],
)
def test_describe_prefix_cannot_smuggle_a_write(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # exp.Into — SELECT ... INTO materialises a new table.
        "SELECT * INTO newtable FROM t",
        "SELECT a INTO y FROM t",
        "SELECT * FROM t UNION ALL SELECT * INTO y FROM s",
        "EXPLAIN SELECT * INTO y FROM t",
        # exp.Lock — row locks are writes against the engine's state.
        "SELECT * FROM t FOR UPDATE",
        "SELECT * FROM t FOR SHARE",
        "SELECT * FROM (SELECT * FROM t FOR UPDATE) z",
        "WITH x AS (SELECT * FROM t FOR UPDATE) SELECT x.a FROM x",
    ],
)
def test_select_shaped_writes_are_rejected(sql: str) -> None:
    """`exp.Into` and `exp.Lock` were the two forbidden entries whose removal is
    demonstrably exploitable; only `exp.DML` was previously pinned."""
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # The equivalent bound on SHOW DATABASES / SHOW TABLES is pinned; the
        # other four SHOW forms had no trailing-token test.
        "SHOW COLUMNS FROM t DROP TABLE x",
        "SHOW COLUMNS FROM t IN db DROP TABLE x",
        "SHOW PARTITIONS analytics.events DELETE FROM analytics.events",
        "SHOW PARTITIONS t DROP TABLE x",
        "SHOW TBLPROPERTIES t DROP TABLE x",
        "SHOW TBLPROPERTIES t ('a') DROP TABLE x",
        "SHOW VIEWS IN db DROP TABLE x",
    ],
)
def test_show_forms_reject_trailing_tokens(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # Not named in the forbidden tuple; rejected today only by
        # _validate_expression's fail-closed default. Pin the outcome so a
        # future "allow unknown statements" change cannot pass silently.
        "GRANT SELECT ON t TO u",
        "REVOKE SELECT ON t FROM u",
        "COMMIT",
        "ROLLBACK",
        "USE db",
        "SHOW GRANTS",
        "SHOW ROLES",
    ],
)
def test_unlisted_non_read_only_statements_fail_closed(sql: str) -> None:
    with pytest.raises(QueryRejectedError):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "DESC t",
        "DESC analytics.events",
        "DESCRIBE analytics.events",
        "DESCRIBE analytics.events;",
        "SHOW TABLES",
        "SHOW COLUMNS FROM t",
        "SHOW PARTITIONS analytics.events",
        "EXPLAIN SELECT 1",
    ],
)
def test_legitimate_read_only_statements_are_still_accepted(sql: str) -> None:
    """Positive control. Without this the tests above would also pass against a
    policy that simply rejected everything."""
    assert ReadOnlySqlPolicy().validate(sql)


def test_table_function_passthrough_cannot_smuggle_a_write() -> None:
    """A TABLE(system.query(...)) relation ran its text at the source, unparsed by the policy.

    A DELETE inside the string passed as read-only. Table functions are refused, so no
    passthrough text reaches the source.
    """
    from aws_tui.domain.sql_policy import QueryRejectedError, ReadOnlySqlPolicy

    policy = ReadOnlySqlPolicy()
    with pytest.raises(QueryRejectedError, match="table functions"):
        policy.validate("SELECT * FROM TABLE(system.query(query => 'DELETE FROM t'))")
    assert policy.validate("SELECT * FROM db.t")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM system.query(query => 'DELETE FROM t')",
        "SELECT * FROM my_fn('DELETE FROM t')",
        "SELECT * FROM \"TABLE\"(system.query(query => 'DELETE FROM t'))",
        "SELECT * FROM t CROSS JOIN system.query(query => 'DROP TABLE t')",
        "SELECT * FROM t JOIN LATERAL system.query(query => 'DELETE FROM t') AS q ON true",
        "SELECT * FROM t, LATERAL system.query(query => 'DELETE FROM t') q",
        "SELECT * FROM t CROSS JOIN LATERAL my_fn(1) AS q",
        "SELECT * FROM t WHERE EXISTS (SELECT 1 FROM LATERAL system.query(query => 'x') q)",
        "SELECT * FROM system.execute('DELETE FROM t')",
        "SELECT * FROM t1 CROSS JOIN LATERAL execute('DELETE FROM t')",
        "SELECT * FROM t1, LATERAL execute('DELETE FROM t')",
        "SELECT * FROM execute('DELETE FROM t')",
        "SELECT * FROM execute(x)",
        "SELECT * FROM t CROSS JOIN explode(ARRAY[1])",
        "SELECT * FROM read_csv('s3://bucket/key')",
    ],
)
def test_any_table_function_relation_is_refused(sql: str) -> None:
    """The earlier refusal named only TABLE(...), so system.query and other functions passed."""
    from aws_tui.domain.sql_policy import QueryRejectedError, ReadOnlySqlPolicy

    with pytest.raises(QueryRejectedError, match="table functions"):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM t",
        "SELECT count(*), upper(name) FROM db.t WHERE id IN (SELECT id FROM u)",
        "SELECT x FROM UNNEST(ARRAY[1, 2]) AS t(x)",
        "SELECT * FROM t CROSS JOIN UNNEST(ARRAY[1]) AS u(y)",
        "SELECT * FROM t, LATERAL (SELECT upper(name) AS n FROM u) q",
        "SELECT * FROM t AS x(a, b)",
        "SELECT * FROM t1 CROSS JOIN LATERAL UNNEST(ARRAY[1]) AS u(y)",
        "SELECT x FROM UNNEST(ARRAY[1, 2]) AS u(x)",
    ],
)
def test_ordinary_relations_and_scalar_functions_still_pass(sql: str) -> None:
    from aws_tui.domain.sql_policy import ReadOnlySqlPolicy

    assert ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "/* /* */ DROP TABLE t -- */ DESCRIBE x",
        "/* /* */ DROP DATABASE d CASCADE -- */ DESCRIBE x",
        "/* /* */ CREATE TABLE x AS SELECT 1 AS a -- */ SHOW TABLES",
        "/* /* */ MSCK REPAIR TABLE t -- */ DESCRIBE x",
        "/* /* */ ALTER TABLE t SET LOCATION 's3://b/p' -- */ SHOW PARTITIONS t",
        "DESCRIBE /* /* */ x; DROP TABLE t -- */ y",
        "EXPLAIN /* /* */ DROP TABLE t -- */ SELECT 1",
        "/* old: SELECT a /* note */ FROM t */ SELECT 1",
        # The readers kept the EXPLAIN body as one string token, so a nesting
        # reading of EXPLAIN ANALYZE DELETE compared equal to the SELECT.
        "EXPLAIN /* /* */ SELECT * FROM t -- */ ANALYZE DELETE FROM t\nWHERE id = 1",
        "SHOW TABLES /* /* */ IN db -- */ ; DROP TABLE t\n",
        # The nested comment flips Athena's routing from Hive to Trino, so the
        # policy validated one odd identifier while Hive rules read DROP TABLE.
        "/* /* */ DESCRIBE `tb'` ; DROP TABLE t ; -- */ SELECT \"\\\", `'`",
        # sqlglot does not nest these comments where an engine does. A nesting
        # lexer such as DuckDB's runs the write.
        "/*/* */ SELECT 1 -- */ DROP TABLE t",
        "EXPLAIN /*/* */ SELECT * FROM t -- */ ANALYZE DELETE FROM t",
        "/* /* /* */ SELECT 1 -- */* */ DROP TABLE t",
        "/*+ /* */ SELECT 1 -- */ DELETE FROM t WHERE p <> E'\\''",
        # Only the Hive nesting reader tokenizes this; it reads ALTER TABLE.
        "/* /* */ SELECT '\\''` */ ALTER TABLE t DROP PARTITION (p = ' -- \\' ')",
    ],
)
def test_text_that_depends_on_comment_nesting_is_refused(sql: str) -> None:
    """DuckDB and recent Hive nest block comments, and Trino does not.

    In each case one reading is a read-only statement and the other is a
    write or a second statement, so the policy must not pick a reading.
    """
    with pytest.raises(QueryRejectedError, match="nested block comments"):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 -- a line comment may contain /* safely",
        "SELECT '/* not a comment */' AS a",
        "SELECT 1 /* plain */ FROM t",
        "/* a */ /* b */ SELECT 1",
        "DESCRIBE x /* trailing */",
        "SELECT a FROM t WHERE b LIKE '%/*%'",
        "/* reads s3://bucket/logs/* partitions */\nSELECT * FROM logs",
        "/* reads s3://bucket/logs/* */ SELECT * FROM logs /* last week */",
        "SELECT * FROM t WHERE p LIKE '%/*%' /* a */ AND 1 = 1 /* b */",
        "SELECT 2*/* c */3 /* d *//* e */",
        "SELECT 1 /* /* */",
    ],
)
def test_comments_that_read_the_same_either_way_still_pass(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH q AS (SELECT $$/*$$ AS a) DELETE FROM t -- */ AS a) SELECT 1 FROM q",
        "WITH q AS (SELECT $x$/*$x$ AS a) DELETE FROM t -- */ AS a) SELECT 1 FROM q",
        "EXPLAIN SELECT $$a$$",
    ],
)
def test_dollar_quoted_text_is_refused(sql: str) -> None:
    """DuckDB reads ``$$...$$`` as a string, which hid the comment opener."""
    with pytest.raises(QueryRejectedError, match="dollar-quoted"):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # sqlglot ends this comment after DROP TABLE; no engine does.
        "/* /* *//*/*/ DROP TABLE t -- */ DESCRIBE x",
        # A line comment must not end early to let the next line look like a comment.
        "/* /* *//*/*/ -- */ /*\n DROP TABLE t -- */ DESCRIBE x",
        # A dashed header once took exponential time here.
        "-" * 200 + "\n{# model docs #}\nSELECT 1",
        # sqlglot skips {# #}, and DuckDB reads a MAP key.
        "WITH q AS (SELECT MAP {#1: 2} AS m) DELETE FROM t -- #} AS m) SELECT 1 FROM q",
        "EXPLAIN SELECT {# x #} 1",
        "SHOW TABLES {# x #}",
        "SELECT 1 /* a */ {# b #}",
        # From sqlglot 30.32 on, these two words are one token that spans the text between them.
        "SELECT a FROM t GROUP {# x #} BY a",
        "SELECT a FROM t GROUP /* y */ {# x #} BY a",
        "SELECT a FROM t ORDER {#1: 2}) DROP TABLE t #} BY a",
        "EXPLAIN SELECT a FROM t ORDER {# BY #} BY a",
    ],
)
def test_text_that_the_tokenizer_skips_is_refused(sql: str) -> None:
    """The policy validates tokens, so skipped text was never checked."""
    with pytest.raises(QueryRejectedError, match="text that cannot be validated"):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH q AS (SELECT JOIN E'\\'' ) DELETE FROM t --' ) SELECT 1 FROM q",
        "SELECT e'a'",
        "SELECT 1E'x'",
    ],
)
def test_escape_strings_are_refused(sql: str) -> None:
    """DuckDB ends ``E'\\''`` one quote later than Trino does."""
    with pytest.raises(QueryRejectedError, match="escape strings"):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        '  -- lead\n\tSELECT "a b" /* m\nn */ FROM t ;',
        "SELECT 1 -- c\r\nFROM t",
        "EXPLAIN   (TYPE IO, FORMAT TEXT)  SELECT 1 /* x */ -- done",
        "SHOW  PARTITIONS  db.t  -- all",
        "SELECT DATE'2020-01-01', X'65683F', split(p, '\\'), '{# x #}' FROM t",
    ],
)
def test_ordinary_layout_comments_and_typed_literals_still_pass(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "select release, count(*) from deploys group by release order by 2 desc",
        "SELECT id AS release -- app version\nFROM deploys",
        "-" * 200 + "\nSELECT 1\n" + "-" * 200,
    ],
)
def test_command_words_as_names_and_dashed_headers_still_pass(sql: str) -> None:
    """Only the first word can start a command whose body is one raw string."""
    assert ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH q AS (SELECT 1 AS a, `'`) DELETE FROM t -- ') SELECT 1 FROM q",
        "EXPLAIN SELECT 1 AS a, `x`",
    ],
)
def test_backticks_are_refused_outside_describe_and_show(sql: str) -> None:
    """DuckDB reads backticks as quotes, which hid the string opener."""
    with pytest.raises(QueryRejectedError, match="character that Athena SQL does not use"):
        ReadOnlySqlPolicy().validate(sql)


@pytest.mark.parametrize("between", [" ", "\n\t", "  \r\n "])
def test_a_keyword_of_several_words_passes_with_any_spacing(between: str) -> None:
    sql = f"SELECT a, ' GROUP  BY ' AS \"order  by\" FROM t GROUP{between}BY a ORDER{between}BY a"
    assert ReadOnlySqlPolicy().validate(sql) == sql


def test_an_internal_parser_error_is_a_refusal() -> None:
    """sqlglot raised AttributeError here, which escaped the policy."""
    with pytest.raises(QueryRejectedError, match="could not be parsed"):
        ReadOnlySqlPolicy().validate("SELECT {:}")


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "$path" FROM "db"."t$snapshots"',
        "SELECT regexp_replace(a, '^x$', '$1'), '$5' FROM t -- costs $5",
        "DESCRIBE orders payload.'$elem$'",
        "DESCRIBE `a$b`",
    ],
)
def test_dollar_signs_in_quoted_names_strings_and_comments_still_pass(sql: str) -> None:
    assert ReadOnlySqlPolicy().validate(sql)


def test_unterminated_comment_is_still_reported_as_unparsable() -> None:
    with pytest.raises(QueryRejectedError, match="could not be parsed"):
        ReadOnlySqlPolicy().validate("SELECT 1 /* never closed")
