"""N+1 written in raw SQL gets a real batched rewrite, and it verifies."""

from __future__ import annotations

import ast
import importlib.util
import shutil
import subprocess
import sys
import textwrap

import pytest
from sqlalchemy import create_engine, text

from redline_core.callsite import CallsiteCapturer
from redline_core.conf import Settings
from redline_core.contrib.sqlalchemy import SQLAlchemyFixSuggester, instrument_engine
from redline_core.contrib.sqlalchemy.rawfix import batched_sql, param_limit
from redline_core.detect import Detector

SOURCE = textwrap.dedent(
    """\
    from sqlalchemy import text


    def load(conn, orders):
        out = {}
        for order in orders:
            rows = conn.execute(
                text("SELECT id, qty, order_id FROM items WHERE order_id = :oid"), {"oid": order.id}
            ).all()
            out[order.id] = [tuple(r) for r in rows]
        return out
    """
)


class Order:
    def __init__(self, id):
        self.id = id


def import_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def project(tmp_path, monkeypatch, tracer):
    monkeypatch.chdir(tmp_path)
    engine = create_engine(f"sqlite:///{tmp_path / 'p.db'}")
    instrument_engine(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, order_id INT, qty INT)"))
        for i in range(1, 31):
            conn.execute(
                text("INSERT INTO items (order_id, qty) VALUES (:o, :q)"), {"o": i, "q": i}
            )
            conn.execute(
                text("INSERT INTO items (order_id, qty) VALUES (:o, :q)"), {"o": i, "q": 100}
            )
    (tmp_path / "rawshop.py").write_text(SOURCE)
    previous = tracer.recorder.capturer
    tracer.recorder.capturer = CallsiteCapturer(project_root=str(tmp_path))  # the project
    yield tmp_path, engine
    tracer.recorder.capturer = previous
    sys.modules.pop("rawshop", None)


def run_loop(tracer, tmp_path, engine):
    module = import_module(tmp_path / "rawshop.py")
    builder = tracer.start()
    with engine.connect() as conn:
        result = module.load(conn, [Order(i) for i in range(1, 31)])
    return result, tracer.recorder.finish_trace(builder, status=200)


def detect(trace, tmp_path):
    detector = Detector(Settings(), [SQLAlchemyFixSuggester(project_root=str(tmp_path))])
    return detector.detect(trace)


def test_the_same_text_select_30_times_yields_a_diff_that_verifies(tracer, project):
    tmp_path, engine = project
    before, trace = run_loop(tracer, tmp_path, engine)
    issue = next(i for i in detect(trace, tmp_path) if i.kind == "n_plus_one")
    suggestion = issue.suggestion
    assert suggestion.diff and suggestion.confidence == "high"
    assert "IN :_ids" in suggestion.diff and "expanding=True" in suggestion.diff
    assert "sqlite allows about 32,766" in suggestion.summary
    if shutil.which("patch") is None:
        pytest.skip("patch not available")
    applied = subprocess.run(
        ["patch", "-p1", "--quiet"], input=suggestion.diff, text=True, cwd=tmp_path
    )
    assert applied.returncode == 0
    sys.modules.pop("rawshop", None)
    after, trace2 = run_loop(tracer, tmp_path, engine)
    assert after == before  # same data, grouped back per parent
    assert [i for i in detect(trace2, tmp_path) if i.kind == "n_plus_one"] == []
    assert len([s for s in trace2.spans if s.kind == "sql"]) == 1


def test_batched_sql_rewrites_only_what_it_can():
    sql, col, bind, added = batched_sql(
        "SELECT id, qty FROM items WHERE order_id = :oid AND qty > 1"
    )
    assert sql == "SELECT id, qty, order_id FROM items WHERE order_id IN :_ids AND qty > 1"
    assert (col, bind, added) == ("order_id", "oid", True)
    assert batched_sql("SELECT order_id, qty FROM items WHERE order_id = :o")[3] is False
    assert batched_sql("SELECT * FROM items WHERE order_id = :o")[0].endswith("IN :_ids")
    assert batched_sql("SELECT * FROM items WHERE order_id = :o LIMIT 1") is None
    assert batched_sql("UPDATE items SET qty = 1 WHERE order_id = :o") is None


def test_limits_per_database():
    assert param_limit("mssql") == 2100 and param_limit("sqlite") > 30_000
    assert param_limit("something-else") == 1000


def test_a_dynamic_statement_gets_the_code_block_not_a_diff(tracer, project):
    tmp_path, engine = project
    dynamic = SOURCE.replace(
        'text("SELECT id, qty, order_id FROM items WHERE order_id = :oid")',
        'text("SELECT id, qty, order_id FROM items " + "WHERE order_id = :oid")',
    )
    (tmp_path / "rawshop.py").write_text(dynamic)  # not one literal: no rewrite is attempted
    _, trace = run_loop(tracer, tmp_path, engine)
    issue = next(i for i in detect(trace, tmp_path) if i.kind == "n_plus_one")
    assert issue.suggestion.diff is None
    assert "bindparam" in issue.suggestion.code
    assert "built at run time" in issue.suggestion.summary  # the reason, not the generic hint
    assert "replace the per-row SELECT" not in issue.suggestion.summary


def test_a_statement_built_at_run_time_is_detected_at_the_callsite():
    from redline_core.contrib.sqlalchemy.rawfix import is_dynamic_statement

    dynamic = (
        "def f(conn, y):\n"
        '    rows = conn.execute(f"SELECT id FROM items WHERE order_id = {y}").all()\n'
        "    return rows\n"
    )
    assert is_dynamic_statement(ast.parse(dynamic), 2)
    assert not is_dynamic_statement(ast.parse(SOURCE), 7)  # a literal text() is not dynamic
    assert not is_dynamic_statement(ast.parse(SOURCE), 1)  # no statement on that line


# ── wider raw-SQL shapes (joins, driver placeholders, helpers, reasons) ─────────────────

from redline_core.contrib.sqlalchemy.rawfix import (  # noqa: E402
    build_helper_fix,
    build_raw_fix,
    unsupported_shape_reason,
    why_not_batched,
)


def new_side(diff):
    """The file as it reads after applying a single-file unified diff."""
    out, in_hunk = [], False
    for line in diff.splitlines(keepends=True):
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in (" ", "+"):
            out.append(line[1:])
        elif in_hunk and line[:1] not in ("-", "\\"):
            out.append(line)
    return "".join(out)


JOIN_SOURCE = textwrap.dedent(
    """\
    from sqlalchemy import text


    def load(conn, orders):
        out = {}
        for order in orders:
            rows = conn.execute(
                text(
                    "SELECT o.id, i.qty, i.order_id FROM orders o JOIN items i "
                    "ON i.order_id = o.id WHERE i.order_id = :oid"
                ),
                {"oid": order.id},
            ).all()
            out[order.id] = [tuple(r) for r in rows]
        return out
    """
)

DRIVER_SOURCE = textwrap.dedent(
    """\
    def load(cur, orders):
        out = {}
        for order in orders:
            rows = cur.execute(
                "SELECT id, qty, order_id FROM items WHERE order_id = ?", (order.id,)
            ).fetchall()
            out[order.id] = [tuple(r) for r in rows]
        return out
    """
)

FIRST_SOURCE = textwrap.dedent(
    """\
    from sqlalchemy import text


    def load(conn, orders):
        out = {}
        for order in orders:
            row = conn.execute(
                text("SELECT id, qty FROM items WHERE order_id = :oid"), {"oid": order.id}
            ).first()
            out[order.id] = row
        return out
    """
)

HELPER_SOURCE = textwrap.dedent(
    """\
    from sqlalchemy import text


    def items_for(conn, oid):
        return conn.execute(
            text("SELECT id, qty FROM items WHERE order_id = :oid"), {"oid": oid}
        ).all()
    """
)

CALLER_SOURCE = textwrap.dedent(
    """\
    from rawhelpers import items_for


    def load(conn, orders):
        out = {}
        for order in orders:
            items = items_for(conn, order.id)
            out[order.id] = items
        return out
    """
)


def test_join_statement_is_batched_on_the_varying_column():
    sql = (
        "SELECT o.id, i.qty FROM orders o JOIN items i ON i.order_id = o.id WHERE i.order_id = :oid"
    )
    new, key, bind, added = batched_sql(sql, "order_id")
    assert new == (
        "SELECT o.id, i.qty, i.order_id FROM orders o JOIN items i ON i.order_id = o.id "
        "WHERE i.order_id IN :_ids"
    )
    assert (key, bind, added) == ("order_id", "oid", True)
    fix = build_raw_fix(
        source=JOIN_SOURCE,
        tree=ast.parse(JOIN_SOURCE),
        display="joinshop.py",
        line=7,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix is not None and fix.diff and fix.confidence == "high"
    ast.parse(new_side(fix.diff))


def test_key_predicate_after_other_predicates():
    sql = "SELECT id, qty FROM items WHERE qty > 1 AND order_id = :oid"
    assert batched_sql(sql, "order_id")[0] == (
        "SELECT id, qty, order_id FROM items WHERE qty > 1 AND order_id IN :_ids"
    )
    assert why_not_batched(sql, "order_id") is None
    # an OR at the top level of WHERE: the key is not one equality predicate
    assert batched_sql("SELECT id FROM items WHERE qty > 1 OR order_id = :oid", "order_id") is None
    assert "OR" in why_not_batched("SELECT id FROM items WHERE qty > 1 OR order_id = ?", "order_id")
    # the bound value used again inside a subquery: not a single-key batch
    reused = (
        "SELECT id FROM items WHERE order_id = :oid "
        "AND id IN (SELECT id FROM x WHERE order_id = :oid)"
    )
    assert batched_sql(reused, "order_id") is None


def test_helper_function_called_in_a_loop_gets_a_many_helper():
    fix = build_helper_fix(
        helper_source=HELPER_SOURCE,
        helper_tree=ast.parse(HELPER_SOURCE),
        helper_line=7,
        caller_source=CALLER_SOURCE,
        caller_tree=ast.parse(CALLER_SOURCE),
        caller_line=7,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix is not None and fix.diff is None and fix.confidence == "medium"
    assert "def items_for_many(conn, keys):" in fix.code
    assert "IN :_ids" in fix.code
    assert "_parents = list(orders)" in fix.code
    assert "rows_by_key = items_for_many(conn, [order.id for order in _parents])" in fix.code
    ast.parse(fix.code)


def test_helper_join_uses_the_varying_column_and_resolves_the_finding(tracer, project):
    tmp_path, engine = project
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orders AS SELECT DISTINCT order_id AS id FROM items"))
    helper = HELPER_SOURCE.replace(
        'text("SELECT id, qty FROM items WHERE order_id = :oid"), {"oid": oid}',
        'text("SELECT i.id, i.qty, i.order_id FROM items i JOIN orders o '
        'ON o.id = i.order_id WHERE i.qty = :qty AND i.order_id = :oid"), '
        '{"oid": oid, "qty": 100}',
    )
    path = tmp_path / "rawshop.py"
    path.write_text(helper + CALLER_SOURCE.replace("from rawhelpers import items_for", ""))
    before, trace = run_loop(tracer, tmp_path, engine)
    issue = next(i for i in detect(trace, tmp_path) if i.kind == "n_plus_one")
    replacement = issue.suggestion
    assert replacement.confidence == "medium" and replacement.diff is None
    assert "i.qty = :qty AND i.order_id IN :_ids" in replacement.code
    helper, separator, caller = replacement.code.partition("_parents = list(orders)\n")
    assert separator
    path.write_text(
        helper
        + "\ndef load(conn, orders):\n"
        + textwrap.indent(separator + caller, "    ")
        + "    return {order.id: rows_by_key.get(order.id, []) for order in _parents}\n"
    )
    after, trace = run_loop(tracer, tmp_path, engine)
    assert after == before
    assert len(trace.sql_spans()) == 1
    assert all(i.kind != "n_plus_one" for i in detect(trace, tmp_path))


def test_driver_qmark_and_format_placeholders_get_a_diff():
    for source, mark in (
        (DRIVER_SOURCE, "?"),
        (DRIVER_SOURCE.replace("= ?", "= %s"), "%s"),
    ):
        fix = build_raw_fix(
            source=source,
            tree=ast.parse(source),
            display="driver.py",
            line=4,
            vendor="other",
            table="items",
            column="order_id",
        )
        assert fix is not None and fix.diff and fix.confidence == "high"
        assert f'["{mark}"] * len(_chunk)' in fix.diff
        ast.parse(new_side(fix.diff))


@pytest.mark.parametrize("separate", [False, True])
def test_driver_rewrite_runs_the_same_on_sqlite(tmp_path, monkeypatch, separate):
    import sqlite3

    if shutil.which("patch") is None:
        pytest.skip("patch not available")
    monkeypatch.chdir(tmp_path)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, order_id INT, qty INT)")
    conn.executemany(
        "INSERT INTO items (order_id, qty) VALUES (?, ?)",
        [(i % 7, i) for i in range(1, 61)],
    )
    conn.row_factory = sqlite3.Row
    source = DRIVER_SOURCE.replace("[tuple(r) for r in rows]", "[r['qty'] for r in rows]")
    if separate:
        source = source.replace("rows = cur.execute(", "cur.execute(").replace(
            ").fetchall()", ")\n        rows = cur.fetchall()"
        )
    else:
        source = source.replace("cur.execute(", "cur.connection.execute(")

    def run():
        module = import_module(tmp_path / "driver.py")
        result = module.load(conn.cursor(), (Order(i) for i in range(0, 9)))
        sys.modules.pop("driver", None)
        return {k: sorted(v) for k, v in result.items()}

    (tmp_path / "driver.py").write_text(source)
    before = run()
    fix = build_raw_fix(
        source=source,
        tree=ast.parse(source),
        display="driver.py",
        line=4,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix is not None and fix.diff
    applied = subprocess.run(["patch", "-p1", "--quiet"], input=fix.diff, text=True, cwd=tmp_path)
    assert applied.returncode == 0
    after = run()
    assert after == before
    assert before[1] and before[7] == [] and before[8] == []


def test_first_result_gets_a_code_block_with_a_default():
    fix = build_raw_fix(
        source=FIRST_SOURCE,
        tree=ast.parse(FIRST_SOURCE),
        display="firstshop.py",
        line=7,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix is not None and fix.diff is None and fix.confidence == "medium"
    assert "[None])[0]" in fix.code
    ast.parse(fix.code)


def test_procedure_call_explains_why_it_is_not_batched():
    reason = why_not_batched("EXEC load_items @order_id = ?", "order_id")
    assert reason and "stored procedure" in reason and "table-valued" in reason
    assert why_not_batched("CALL load_items(?)", "order_id") is not None
    assert why_not_batched("{CALL load_items(?)}", "order_id") == reason
    assert why_not_batched("SELECT 'top' FROM items WHERE order_id = ?", "order_id") is None


def test_per_parent_limit_suggests_a_window_function():
    reason = why_not_batched(
        "SELECT id FROM items WHERE order_id = ? ORDER BY id LIMIT 3", "order_id"
    )
    assert reason and "ROW_NUMBER() OVER (PARTITION BY order_id" in reason


def test_aggregate_without_group_by_is_explained_and_grouped_when_grouped():
    reason = why_not_batched("SELECT COUNT(*) FROM items WHERE order_id = ?", "order_id")
    assert reason and "GROUP BY" in reason
    new = batched_sql(
        "SELECT COUNT(*) AS n FROM items WHERE order_id = :o GROUP BY status", "order_id"
    )[0]
    assert new == (
        "SELECT COUNT(*) AS n, order_id FROM items WHERE order_id IN :_ids "
        "GROUP BY status, order_id"
    )


def test_generated_code_always_parses():
    for source, line, vendor in (
        (SOURCE, 7, "sqlite"),
        (JOIN_SOURCE, 7, "sqlite"),
        (DRIVER_SOURCE, 4, "other"),
    ):
        fix = build_raw_fix(
            source=source,
            tree=ast.parse(source),
            display="shop.py",
            line=line,
            vendor=vendor,
            table="items",
            column="order_id",
        )
        assert fix is not None and fix.diff
        ast.parse(new_side(fix.diff))
        ast.parse(fix.code)
    helper = build_helper_fix(
        helper_source=HELPER_SOURCE,
        helper_tree=ast.parse(HELPER_SOURCE),
        helper_line=7,
        caller_source=CALLER_SOURCE,
        caller_tree=ast.parse(CALLER_SOURCE),
        caller_line=7,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    ast.parse(helper.code)


def test_named_constants_keep_the_varying_key_and_hoisted_references_are_safe():
    source = SOURCE.replace(
        "WHERE order_id = :oid", "WHERE qty > :qty AND order_id = :oid"
    ).replace('{"oid": order.id}', '{"oid": order.id, "qty": qty}')
    options = {
        "display": "rawshop.py",
        "line": 7,
        "vendor": "sqlite",
        "table": "items",
        "column": "qty",
    }
    fix = build_raw_fix(source=source, tree=ast.parse(source), **options)
    assert fix is not None and fix.diff and "order_id IN" in fix.code
    source = source.replace(
        "    for order in orders:\n", "    for order in orders:\n        qty = order.id\n"
    )
    options["line"] = 8
    fix = build_raw_fix(source=source, tree=ast.parse(source), **options)
    assert fix is not None and fix.diff is None and "vary" in fix.summary


def test_driver_requires_manual_review_when_key_is_added_to_projection():
    source = DRIVER_SOURCE.replace("SELECT id, qty, order_id", "SELECT id, qty")
    fix = build_raw_fix(
        source=source,
        tree=ast.parse(source),
        display="driver.py",
        line=4,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix is not None and fix.diff is None and fix.confidence == "medium"
    assert "row type" in fix.summary


# ── values changed inside the loop, and result shapes with no rewrite ───────────────────

TENANT_SOURCE = SOURCE.replace(
    "WHERE order_id = :oid", "WHERE qty > :t AND order_id = :oid"
).replace('{"oid": order.id}', '{"t": holder["t"], "oid": order.id}')


def fix_for(source, line=None):
    if line is None:
        line = next(i for i, s in enumerate(source.splitlines(), 1) if ".execute(" in s)
    return build_raw_fix(
        source=source,
        tree=ast.parse(source),
        display="shop.py",
        line=line,
        vendor="sqlite",
        table="items",
        column="order_id",
    )


def in_loop(source, statement):
    """``source`` with ``statement`` as the last line of the loop body."""
    return source.replace("    return out\n", f"        {statement}\n    return out\n")


@pytest.mark.parametrize(
    "statement",
    [
        'holder["t"] = 1',
        'holder["other"] = 1',  # another key: still refused, subscripts are not told apart
        'holder["t"] += 1',
        'del holder["t"]',
        'holder.update({"t": 1})',
        'setattr(holder, "t", 1)',
        "holder = {}",
        "orders.remove(order)",
        "order.id = 0",
        "order.refresh()",
    ],
)
def test_a_value_changed_in_the_loop_is_not_read_before_it(statement):
    fix = fix_for(in_loop(TENANT_SOURCE, statement))
    assert fix is not None and fix.diff is None and fix.code == "" and fix.confidence == "low"
    assert "the loop" in fix.summary


def test_a_changed_attribute_of_a_shared_object_is_refused():
    source = TENANT_SOURCE.replace('holder["t"]', "ctx.tenant.id")
    for statement in ("ctx.tenant = None", "ctx.tenant.id += 1", "ctx.reset()"):
        fix = fix_for(in_loop(source, statement))
        assert fix.diff is None and "ctx.tenant.id" in fix.summary


@pytest.mark.parametrize(
    "statement",
    [
        "order.items = rows",
        "order.items.extend(rows)",
        "seen.append(holder)",
        "other['t'] = 1",
    ],
)
def test_unrelated_writes_in_the_loop_keep_the_diff(statement):
    plain = fix_for(TENANT_SOURCE)
    fix = fix_for(in_loop(TENANT_SOURCE, statement))
    assert plain.diff and fix.diff and fix.confidence == "high" and fix.code == plain.code


def test_a_method_call_inside_the_bound_value_keeps_the_diff():
    fix = fix_for(SOURCE.replace('{"oid": order.id}', '{"oid": order.key()}'))
    assert fix.diff and fix.confidence == "high"


def test_helper_key_changed_in_the_caller_loop_is_refused():
    caller = in_loop(CALLER_SOURCE, "order.id = 0")
    fix = build_helper_fix(
        helper_source=HELPER_SOURCE,
        helper_tree=ast.parse(HELPER_SOURCE),
        helper_line=7,
        caller_source=caller,
        caller_tree=ast.parse(caller),
        caller_line=7,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix.code == "" and "order.id" in fix.summary and "inside the loop" in fix.summary


@pytest.mark.parametrize("params", ['{"oid": oid}', '{"t": 1, "oid": oid}'])
def test_an_alias_assigned_in_the_loop_gets_the_right_reason(params):
    sql_source = SOURCE if '"t"' not in params else TENANT_SOURCE
    old = '{"oid": order.id}' if '"t"' not in params else '{"t": holder["t"], "oid": order.id}'
    source = sql_source.replace(old, params).replace(
        "    for order in orders:\n", "    for order in orders:\n        oid = order.id\n"
    )
    fix = fix_for(source)
    assert fix.diff is None and fix.code == ""
    assert "(oid)" in fix.summary and "inside the loop" in fix.summary
    assert "more than one" not in fix.summary


ONE_ROW = SOURCE.replace("WHERE order_id = :oid", "WHERE qty = 100 AND order_id = :oid")
CHAINED = '{"oid": order.id}\n        ).all()\n        out[order.id] = [tuple(r) for r in rows]'


def reshaped(tail, head="rows = conn.execute("):
    assert CHAINED in ONE_ROW
    return ONE_ROW.replace("rows = conn.execute(", head).replace(
        CHAINED, '{"oid": order.id}\n        ' + tail
    )


@pytest.mark.parametrize(
    "source, how",
    [
        (reshaped(").one()\n        out[order.id] = rows"), ".one()"),
        (reshaped(").one_or_none()\n        out[order.id] = rows"), ".one_or_none()"),
        (reshaped(").scalar_one()\n        out[order.id] = rows"), ".scalar_one()"),
        (reshaped(").mappings().all()\n        out[order.id] = rows"), ".mappings().all()"),
        (
            reshaped(
                ")\n        rows = result.fetchall()\n        out[order.id] = rows",
                "result = conn.execute(",
            ),
            "separate step",
        ),
        (
            reshaped(
                ")\n        row = result.fetchone()\n        out[order.id] = row",
                "result = conn.execute(",
            ),
            "separate step",
        ),
    ],
)
def test_an_unhandled_result_shape_says_why_and_offers_no_in_code(tracer, project, source, how):
    tmp_path, engine = project
    (tmp_path / "rawshop.py").write_text(source)
    _, trace = run_loop(tracer, tmp_path, engine)
    suggestion = next(i for i in detect(trace, tmp_path) if i.kind == "n_plus_one").suggestion
    assert suggestion.diff is None and suggestion.code == ""
    assert how in suggestion.summary and "replace the per-row SELECT" not in suggestion.summary


def test_driver_cursor_shapes_without_a_rewrite_are_recognised():
    for tail in ("rows = list(cur)", "row = cur.fetchone()"):
        source = DRIVER_SOURCE.replace("rows = cur.execute(", "cur.execute(").replace(
            ").fetchall()", f")\n        {tail}"
        )
        assert "separate step" in unsupported_shape_reason(ast.parse(source), 4)
    for source, line in ((SOURCE, 7), (DRIVER_SOURCE, 4), (FIRST_SOURCE, 7), (HELPER_SOURCE, 6)):
        assert unsupported_shape_reason(ast.parse(source), line) is None


@pytest.mark.parametrize(
    "receiver, setup",
    [
        ("cur", "cur = db.cursor()"),
        ("self.cur", "self.cur = db.cursor()"),
        ("order.cur", "pass"),
        ("db.cursor()", "db = connect()"),
    ],
)
def test_a_receiver_bound_inside_the_loop_is_not_used_before_it(receiver, setup):
    source = DRIVER_SOURCE.replace("cur.execute(", f"{receiver}.execute(").replace(
        "    for order in orders:\n", f"    for order in orders:\n        {setup}\n"
    )
    fix = fix_for(source)
    assert fix.diff is None and fix.code == "" and fix.confidence == "low"
    assert f"connection or cursor ({receiver})" in fix.summary


def test_a_setting_on_the_receiver_keeps_the_diff():
    fix = fix_for(in_loop(DRIVER_SOURCE, "cur.arraysize = 100"))
    assert fix.diff and fix.confidence == "high"


def test_helper_connection_opened_in_the_caller_loop_is_refused():
    caller = CALLER_SOURCE.replace(
        "    for order in orders:\n", "    for order in orders:\n        conn = connect()\n"
    )
    fix = build_helper_fix(
        helper_source=HELPER_SOURCE,
        helper_tree=ast.parse(HELPER_SOURCE),
        helper_line=7,
        caller_source=caller,
        caller_tree=ast.parse(caller),
        caller_line=8,
        vendor="sqlite",
        table="items",
        column="order_id",
    )
    assert fix.code == "" and "connection or cursor (conn)" in fix.summary
