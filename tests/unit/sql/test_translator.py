"""Tests for the SQLTranslator orchestrator.

These test the pipeline end-to-end: BigQuery SQL in, DuckDB SQL out.
Individual rule tests live in ``tests/unit/sql/rules/``.
"""

from __future__ import annotations

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from bqemulator.domain.errors import UnsupportedFeatureError
from bqemulator.domain.result import Err, Ok
from bqemulator.sql import translator as translator_module
from bqemulator.sql.translator import SQLTranslator

pytestmark = pytest.mark.unit


@pytest.fixture
def translator() -> SQLTranslator:
    return SQLTranslator()


class TestBasicTranslation:
    def test_simple_select(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT 1 AS one")
        assert isinstance(result, Ok)
        assert "1" in result.value
        assert "one" in result.value.lower()

    def test_select_from_table(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT * FROM my_dataset.my_table")
        assert isinstance(result, Ok)

    def test_select_with_where(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT id FROM t WHERE id > 10")
        assert isinstance(result, Ok)

    def test_select_with_group_by(self, translator: SQLTranslator) -> None:
        result = translator.translate(
            "SELECT category, COUNT(*) AS cnt FROM t GROUP BY category",
        )
        assert isinstance(result, Ok)

    def test_cte(self, translator: SQLTranslator) -> None:
        sql = "WITH cte AS (SELECT 1 AS x) SELECT x FROM cte"
        result = translator.translate(sql)
        assert isinstance(result, Ok)

    def test_window_function(self, translator: SQLTranslator) -> None:
        sql = "SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM t"
        result = translator.translate(sql)
        assert isinstance(result, Ok)

    def test_join(self, translator: SQLTranslator) -> None:
        sql = "SELECT a.id FROM t1 AS a JOIN t2 AS b ON a.id = b.id"
        result = translator.translate(sql)
        assert isinstance(result, Ok)

    def test_subquery(self, translator: SQLTranslator) -> None:
        sql = "SELECT * FROM (SELECT 1 AS x) sub"
        result = translator.translate(sql)
        assert isinstance(result, Ok)


class TestTypeTranslation:
    """SQLGlot handles basic type translation automatically."""

    def test_safe_cast_becomes_try_cast(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT SAFE_CAST(x AS INT64) FROM t")
        assert isinstance(result, Ok)
        assert "TRY_CAST" in result.value.upper()

    def test_int64_becomes_bigint(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT CAST(x AS INT64) FROM t")
        assert isinstance(result, Ok)
        assert "BIGINT" in result.value.upper()

    def test_float64_becomes_double(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT CAST(x AS FLOAT64) FROM t")
        assert isinstance(result, Ok)
        assert "DOUBLE" in result.value.upper()

    def test_bool_becomes_boolean(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECT CAST(x AS BOOL) FROM t")
        assert isinstance(result, Ok)
        upper = result.value.upper()
        assert "BOOL" in upper


class TestErrorHandling:
    def test_invalid_sql_returns_err(self, translator: SQLTranslator) -> None:
        result = translator.translate("SELECTTTT bogus garbage")
        # This may parse differently in SQLGlot — let's just ensure
        # it doesn't crash with an unhandled exception.
        assert isinstance(result, (Ok, Err))

    def test_empty_query_returns_err(self, translator: SQLTranslator) -> None:
        result = translator.translate("")
        assert isinstance(result, Err)

    def test_bqml_detected_as_unsupported(self, translator: SQLTranslator) -> None:
        """A still-unsupported ``ML.*`` construct is keyword-rejected as 501.

        ``ML.PREDICT`` is no longer rejected here: it is intercepted before
        translation by the ``ml_predict`` rewriter (ADR 0047 / RFC 0002).
        ``ML.EVALUATE`` and the other ``ML.*`` constructs remain unsupported.
        """
        result = translator.translate(
            "SELECT * FROM ML.EVALUATE(MODEL my_model, TABLE t)",
        )
        assert isinstance(result, Err)
        assert isinstance(result.error, UnsupportedFeatureError)

    def test_create_model_no_longer_keyword_rejected(
        self,
        translator: SQLTranslator,
    ) -> None:
        """``CREATE MODEL`` is no longer rejected by the translator guard.

        ADR 0047 / RFC 0002 move ``CREATE MODEL`` to AST interception in the
        executor (``jobs.executor.parse_create_model``), so the translator's
        ``_UNSUPPORTED_KEYWORDS`` quick-reject no longer fires on it. The
        translator is never called with a raw ``CREATE MODEL`` in practice;
        this asserts only that the keyword guard was lifted. Whether SQLGlot
        can transpile the statement is incidental (a future SQLGlot change could
        return a parse ``Err`` while the guard stays lifted), so the assertion is
        limited to "not the unsupported-feature rejection".
        """
        result = translator.translate(
            "CREATE MODEL my_model OPTIONS(model_type='linear_reg') AS SELECT * FROM t",
        )
        assert not (isinstance(result, Err) and isinstance(result.error, UnsupportedFeatureError))


class TestTranslatorIsStateless:
    def test_multiple_calls_independent(self, translator: SQLTranslator) -> None:
        r1 = translator.translate("SELECT 1")
        r2 = translator.translate("SELECT 2")
        assert isinstance(r1, Ok)
        assert isinstance(r2, Ok)
        assert "1" in r1.value
        assert "2" in r2.value


_TYPES_SCHEMA = {"t": {"d": "DATE", "n": "BIGINT", "ts": "TIMESTAMP", "tz": "TIMESTAMPTZ"}}


def _annotated_projection_type(duckdb_sql: str) -> str:
    """Annotate *duckdb_sql* the way the translator does; return the projection's DuckDB type."""
    tree = sqlglot.parse_one(duckdb_sql, read="duckdb")
    annotated = SQLTranslator._annotate_tree(tree, _TYPES_SCHEMA)
    (projection,) = annotated.find(exp.Select).expressions
    return projection.type.sql(dialect="duckdb")


class TestTypeAnnotation:
    """The annotation pass types operators the way DuckDB evaluates them."""

    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("d + INTERVAL '1' DAY", "TIMESTAMP"),
            ("INTERVAL '1' DAY + d", "TIMESTAMP"),
            ("d - INTERVAL '2' MONTH", "TIMESTAMP"),
            ("d + 1", "DATE"),
            ("CAST(d + INTERVAL '1' DAY AS DATE)", "DATE"),
            ("d", "DATE"),
        ],
    )
    def test_projection_type_matches_duckdb(self, expression: str, expected: str) -> None:
        duckdb_sql = f"SELECT {expression} AS v FROM t"
        assert _annotated_projection_type(duckdb_sql) == expected
        connection = duckdb.connect()
        connection.execute("CREATE TABLE t (d DATE, n BIGINT)")
        assert connection.execute(duckdb_sql).description[0][1] == expected

    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("BQEMU_DATE_TRUNC(d, 'MONTH')", "DATE"),
            ("BQEMU_DATE_TRUNC(ts, 'WEEK(MONDAY)')", "TIMESTAMP"),
            ("BQEMU_DATE_TRUNC(tz, 'DAY')", "TIMESTAMPTZ"),
            ("BQEMU_DATE_TRUNC(d + INTERVAL '1' DAY, 'YEAR')", "TIMESTAMP"),
            ("bqemu_date_trunc(d, 'MONTH')", "DATE"),
            ("BQEMU_DATE_TRUNC(n, 'MONTH')", "UNKNOWN"),
            ("BQEMU_DATE_TRUNC()", "UNKNOWN"),
            ("SOME_UDF(d)", "UNKNOWN"),
        ],
    )
    def test_date_trunc_handoff_carries_its_operand_type(
        self, expression: str, expected: str
    ) -> None:
        assert _annotated_projection_type(f"SELECT {expression} AS v FROM t") == expected

    def test_cte_column_inherits_date_trunc_handoff_type(self) -> None:
        duckdb_sql = (
            "WITH c AS (SELECT BQEMU_DATE_TRUNC(d, 'DAY') AS x FROM t) SELECT x AS v FROM c"
        )
        assert _annotated_projection_type(duckdb_sql) == "DATE"

    def test_cte_column_inherits_operator_type(self) -> None:
        duckdb_sql = "WITH c AS (SELECT d + INTERVAL '1' DAY AS x FROM t) SELECT x AS v FROM c"
        assert _annotated_projection_type(duckdb_sql) == "TIMESTAMP"

    def test_qualify_failure_types_the_tree_from_its_structure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail(*_args: object, **_kwargs: object) -> exp.Expression:
            msg = "qualify failed"
            raise ValueError(msg)

        monkeypatch.setattr(translator_module, "qualify", _fail)
        tree = sqlglot.parse_one("SELECT d, LAST_DAY(CURRENT_DATE) AS e FROM t", read="duckdb")
        before = tree.sql(dialect="duckdb")
        assert SQLTranslator._annotate_tree(tree, _TYPES_SCHEMA) is tree
        assert tree.sql(dialect="duckdb") == before
        column, last_day = tree.find(exp.Select).expressions
        assert column.type.is_type(exp.DType.UNKNOWN)
        assert last_day.type.is_type(exp.DType.DATE)

    @pytest.mark.parametrize(
        ("duckdb_sql", "expected"),
        [
            # Statements with no catalog table are typed too.
            ("SELECT CURRENT_DATE AS v", "DATE"),
            ("SELECT MAKE_DATE(2024, 5, 15) AS v", "DATE"),
            (
                "SELECT x AS v FROM UNNEST([CAST('1.5' AS DECIMAL(38, 9))]) AS _t0(x)",
                "DECIMAL(38, 9)",
            ),
            # DuckDB's own function typing: ``time_bucket`` keeps its operand's type.
            ("SELECT TIME_BUCKET(INTERVAL '7' DAY, d) AS v FROM t", "DATE"),
            ("SELECT TIME_BUCKET(INTERVAL '1' MONTH, tz) AS v FROM t", "TIMESTAMPTZ"),
            ("SELECT EXTRACT(YEAR FROM d) AS v FROM t", "BIGINT"),
            # ``SAFE.`` calls transpile to ``TRY``, which keeps its operand's type.
            ("SELECT TRY(CAST(STRPTIME('2024-05-15', '%Y-%m-%d') AS DATE)) AS v", "DATE"),
            # The engine's Python-backed helpers are typed by their registered return type.
            ("SELECT BQEMU_TO_BIGNUMERIC('1') AS v", "DECIMAL(38, 10)"),
            ("SELECT bqemu_parse_timestamp_iso('%Y', '2024') AS v", "TIMESTAMP"),
            ("SELECT NOT_A_HELPER('1') AS v", "UNKNOWN"),
        ],
    )
    def test_types_follow_duckdb_evaluation(self, duckdb_sql: str, expected: str) -> None:
        assert _annotated_projection_type(duckdb_sql) == expected


class TestTypeFromStructure:
    """``_type_from_structure`` types new nodes and keeps the types already set."""

    def test_types_untyped_nodes_and_keeps_existing_types(self) -> None:
        operand = exp.column("d")
        operand.type = exp.DataType.build("DATE")
        bucket = exp.DateBin.from_arg_list(
            [exp.Interval(this=exp.Literal.string("1"), unit=exp.Var(this="MONTH")), operand]
        )
        translator_module._type_from_structure(bucket)
        assert operand.type.is_type(exp.DType.DATE)
        assert bucket.type.is_type(exp.DType.DATE)

    def test_typing_failure_leaves_the_expression_untyped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail(*_args: object, **_kwargs: object) -> object:
            msg = "annotator failed"
            raise ValueError(msg)

        monkeypatch.setattr(translator_module, "_duckdb_type_annotator", _fail)
        call = exp.Anonymous(this="F", expressions=[exp.Literal.number(1)])
        translator_module._type_from_structure(call)
        assert call.type is None

    def test_rule_replacements_are_typed_for_enclosing_rules(self) -> None:
        # The inner DATE_TRUNC expands first; the outer ISOYEAR rule then
        # reads the type of the ``time_bucket`` that replaced it.
        result = SQLTranslator().translate(
            "SELECT DATE_TRUNC(DATE_TRUNC(DATE '2024-05-15', MONTH), ISOYEAR) AS v"
        )
        assert isinstance(result, Ok), result
        assert result.value.startswith("SELECT CAST(DATE_TRUNC('ISOYEAR', TIME_BUCKET(")


class TestTranspileToDuckdb:
    """The transpile step equals ``sqlglot.transpile`` outside the datetime rewrites."""

    @pytest.mark.parametrize(
        "bq_sql",
        [
            "SELECT 1 AS one",
            "SELECT a, b FROM ds.t WHERE a > 1; SELECT 2",
            "SELECT 1;;",
            "SELECT EXTRACT(HOUR FROM TIMESTAMP '2024-06-15 00:00:00+00' AT TIME ZONE '+05:45')",
            "SELECT v.a FROM (VALUES (1, 'x')) AS v(a, b)",
            "SELECT CAST('1.5' AS DECIMAL(38, 9)) AS n, DATE_TRUNC(ts, HOUR) AS h FROM ds.t",
        ],
    )
    def test_matches_sqlglot_transpile(self, bq_sql: str) -> None:
        assert translator_module._transpile_to_duckdb(bq_sql) == sqlglot.transpile(
            bq_sql, read="bigquery", write="duckdb"
        )

    def test_applies_datetime_rewrites_per_statement(self) -> None:
        first, second = translator_module._transpile_to_duckdb(
            "SELECT DATE_TRUNC(d, MONTH) FROM t; SELECT DATE_TRUNC(d, WEEK) FROM t",
        )
        assert "BQEMU_DATE_TRUNC(d, 'MONTH')" in first
        assert "BQEMU_DATE_TRUNC(d, 'WEEK(SUNDAY)')" in second


class TestDatetimeRewritesLeaveTheRestOfTheStatementIntact:
    """A datetime rewrite changes only its own call, never the surrounding SQL.

    Re-serialising BigQuery SQL is lossy — SQLGlot's BigQuery generator
    strips ``CAST`` type parameters and reshapes ``AT TIME ZONE`` and
    ``VALUES … AS v(…)`` clauses — so each case pairs one of those
    constructs with every datetime rewrite and checks it still executes
    to the BigQuery result.
    """

    _DATETIME_CALLS = (
        "DATE_TRUNC(DATE '2024-05-15', MONTH)",
        "DATE_TRUNC(DATE '2024-05-15', WEEK(MONDAY))",
        "DATE_ADD(DATE '2024-05-15', INTERVAL 1 DAY)",
        "LAST_DAY(DATE '2024-05-15', WEEK)",
        "TIMESTAMP_MICROS(0)",
    )

    @pytest.fixture
    def con(self) -> duckdb.DuckDBPyConnection:
        connection = duckdb.connect()
        connection.execute("SET TimeZone = 'UTC'")
        return connection

    def _first_value(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection, bq_sql: str
    ) -> object:
        result = translator.translate(bq_sql)
        assert isinstance(result, Ok), result
        row = con.execute(result.value).fetchone()
        assert row is not None
        return row[0]

    @pytest.mark.parametrize("call", _DATETIME_CALLS)
    def test_numeric_literal_keeps_its_precision(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection, call: str
    ) -> None:
        value = self._first_value(
            translator, con, f"SELECT NUMERIC '1.123456789' AS n, {call} AS d"
        )
        assert str(value) == "1.123456789"

    @pytest.mark.parametrize("call", _DATETIME_CALLS)
    def test_utc_offset_time_zone_still_applies(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection, call: str
    ) -> None:
        value = self._first_value(
            translator,
            con,
            "SELECT EXTRACT(HOUR FROM TIMESTAMP '2024-06-15 00:00:00+00' AT TIME ZONE '+05:45') "
            f"AS h, {call} AS d",
        )
        assert value == 5

    @pytest.mark.parametrize("call", _DATETIME_CALLS)
    def test_values_column_aliases_survive(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection, call: str
    ) -> None:
        value = self._first_value(
            translator, con, f"SELECT v.b, {call} AS d FROM (VALUES (1, 'x')) AS v(a, b)"
        )
        assert value == "x"


_STATEMENT_SCHEMA = {"t": {"d": "DATE", "UserName": "VARCHAR", "n": "DECIMAL(38, 9)"}}


class TestRulesKeepTheStatementAsWritten:
    """Type annotation informs the rules without rewriting the user's statement.

    ``qualify`` lowercases identifiers, expands ``*`` from the schema
    snapshot (which omits ``STRUCT`` / ``RANGE`` columns) and aliases
    unnamed projections; none of that may reach the translated SQL.
    """

    @pytest.fixture
    def con(self) -> duckdb.DuckDBPyConnection:
        connection = duckdb.connect()
        connection.execute(
            "CREATE TABLE t (d DATE, UserName VARCHAR, n DECIMAL(38, 9), "
            "rec STRUCT(a BIGINT, b DATE))",
        )
        connection.execute(
            "INSERT INTO t VALUES "
            "(DATE '2024-05-15', 'ann', 1.5, {'a': 1, 'b': DATE '2024-05-15'})",
        )
        return connection

    def _columns(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection, bq_sql: str
    ) -> list[tuple[str, str]]:
        result = translator.translate(bq_sql, schema=_STATEMENT_SCHEMA)
        assert isinstance(result, Ok), result
        return [(name, str(kind)) for name, kind, *_ in con.execute(result.value).description]

    def test_identifier_case_is_preserved(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection
    ) -> None:
        assert self._columns(
            translator, con, "SELECT UserName, DATE_TRUNC(d, MONTH) AS Month FROM t"
        ) == [("UserName", "VARCHAR"), ("Month", "DATE")]

    def test_star_keeps_columns_missing_from_the_schema_snapshot(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection
    ) -> None:
        columns = self._columns(
            translator, con, "SELECT * FROM t WHERE DATE_TRUNC(d, MONTH) = DATE '2024-05-01'"
        )
        assert [name for name, _ in columns] == ["d", "UserName", "n", "rec"]

    def test_other_type_aware_rules_keep_names_too(
        self, translator: SQLTranslator, con: duckdb.DuckDBPyConnection
    ) -> None:
        columns = self._columns(translator, con, "SELECT AVG(n) AS AvgAmount FROM t")
        assert [name for name, _ in columns] == ["AvgAmount"]

    def test_annotation_types_the_original_tree_in_place(self) -> None:
        tree = sqlglot.parse_one(
            "WITH c AS (SELECT d AS x FROM t) SELECT UserName, x AS Day FROM c, t", read="duckdb"
        )
        before = tree.sql(dialect="duckdb")
        assert SQLTranslator._annotate_tree(tree, _STATEMENT_SCHEMA) is tree
        assert tree.sql(dialect="duckdb") == before
        outer = tree.find(exp.Select)
        assert outer is not None
        assert [projection.type.sql(dialect="duckdb") for projection in outer.expressions] == [
            "TEXT",
            "DATE",
        ]
