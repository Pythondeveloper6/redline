"""Fix diffs for an N+1 written in raw SQL (``text()`` or driver SQL), not ORM relationships.

The detector already knows the repeated statement, the column compared to a bound parameter
(the one that varies) and the callsite of the loop. When the loop is a plain
``for x in items:`` whose body assigns ``rows = conn.execute(text("..."), {...}).all()``, the
source is rewritten as one query over all the keys, chunked to the database's parameter
limit, grouped back by the key::

    ids = list({order.id for order in orders})
    rows_by_key = {}
    for i in range(0, len(ids), 1000):
        for row in conn.execute(text("... WHERE order_id IN :ids").bindparams(...), {...}):
            rows_by_key.setdefault(row.order_id, []).append(row)
    for order in orders:
        items = rows_by_key.get(order.id, [])

Driver SQL with ``?`` or ``%s`` placeholders gets the same rewrite, with the marks built at run
time. A statement whose key sits anywhere in a ``WHERE`` made of ``AND`` terms, joins included,
is batched on the varying column. A helper function that runs the query for one key and is called
in a loop gets a ``<helper>_many(keys)`` code block. Anything else gets the batched statement as a
code block without a diff, or, for shapes that cannot be batched at all, the reason
(:func:`why_not_batched`). Nothing is ever executed or written.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
from dataclasses import dataclass
from itertools import pairwise

from redline_core.sql import _TOKEN, is_explainable

__all__ = [
    "PARAM_LIMITS",
    "RawFix",
    "batched_sql",
    "build_helper_fix",
    "build_raw_fix",
    "is_dynamic_statement",
    "param_limit",
    "procedure_reason",
    "unsupported_shape_reason",
    "why_not_batched",
]

#: Most bound parameters one statement may carry, by vendor (documented driver/server limits).
PARAM_LIMITS = {"sqlite": 32_766, "postgresql": 32_767, "mysql": 65_535, "mssql": 2_100}
_DEFAULT_LIMIT = 1_000
CHUNK = 1_000

#: Stands for the placeholder list of a driver statement until the code is generated.
_MARKS = "__REDLINE_MARKS__"
_UNBATCHABLE = re.compile(r"\b(LIMIT|OFFSET|TOP|FETCH)\b", re.IGNORECASE)
_PROCEDURE = re.compile(r"^\s*(?:\{\s*(?:\?\s*=\s*)?)?(EXEC|EXECUTE|CALL)\b", re.IGNORECASE)
_KEYWORDS = re.compile(
    r"\b(SELECT|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|FETCH|AND|OR)\b",
    re.IGNORECASE,
)
_TAIL = ("HAVING", "ORDER BY", "LIMIT", "OFFSET", "FETCH")
_AGGREGATE = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", re.IGNORECASE)
_NAMED_PRED = re.compile(r"^(?P<col>[\w.\"`\[\]]+)\s*=\s*:(?P<bind>\w+)$")
_POS_PRED = re.compile(r"^(?P<col>[\w.\"`\[\]]+)\s*=\s*(?P<ph>\?|%s)$")
_PLACEHOLDER = re.compile(r"\?|%s")
#: Fetch methods the rewrite reproduces, by the shape of what they return.
_FETCHES = {
    "all": "list",
    "fetchall": "list",
    "first": "first",
    "fetchone": "first",
    "scalar": "scalar",
}

REASON_PROCEDURE = (
    "the statement calls a stored procedure, which cannot take a list of keys; move the loop "
    "into a set-based procedure that takes a table-valued parameter"
)
REASON_WINDOW = (
    "a TOP or LIMIT applies per parent, so one batch cannot cut each key's rows; use "
    "ROW_NUMBER() OVER (PARTITION BY {col} ORDER BY ...) in one query and keep the rows whose "
    "number is within the limit"
)
REASON_OR = (
    "the WHERE clause has an OR at its top level, so the key is not a single equality "
    "predicate; rewrite it as IN over the key, or join"
)
REASON_AGG = (
    "an aggregate without GROUP BY returns one row for all keys in a batch; add GROUP BY {col} "
    "to the statement, or join"
)
REASON_NO_PREDICATE = "the WHERE clause has no equality predicate of {col} against one bound value"
REASON_REUSED = "the bound value is used more than once in the statement"
REASON_MANY = "the statement has more than one placeholder, so the keys cannot go in one IN list"
REASON_VARYING = (
    "more than one query input can vary within the loop; batch by the full key or use a join"
)
REASON_CHANGED = (
    "a query input ({name}) may be assigned or changed inside the loop, so it cannot be read "
    "before the loop; if it only copies a value of the loop item, bind that expression directly"
)
REASON_RECEIVER = (
    "the connection or cursor ({name}) is created or reassigned inside the loop, so it is not "
    "available before the loop; open it before the loop and record again"
)
REASON_SHAPE = (
    "the result is read with {how}, which the rewrite does not reproduce; it handles .all(), "
    ".fetchall(), .first(), .fetchone() and .scalar() chained to execute(), or execute() "
    "followed at once by rows = <same cursor>.fetchall()"
)
REASON_SET = "the statement combines result sets; batch each branch with its key or use a join"
REASON_DYNAMIC = (
    "the statement is built at run time (an f-string, concatenation, format() or a variable), "
    "so its text is not in the source to rewrite in place; write the batched statement by hand "
    "from the SQL the trace recorded"
)


def param_limit(vendor: str) -> int:
    return PARAM_LIMITS.get(vendor, _DEFAULT_LIMIT)


@dataclass
class RawFix:
    summary: str
    code: str
    diff: str | None
    confidence: str


@dataclass(frozen=True)
class _Rewrite:
    sql: str  # the batched statement (named: ``IN :_ids``; driver: ``IN (<_MARKS>)``)
    key: str  # the key column as written in the statement
    bind: str | None  # the named bind of the key predicate (None for driver placeholders)
    mark: str | None  # the driver placeholder (``?`` or ``%s``), None for named binds
    added: bool  # the key column was appended to the select list
    key_index: int | None


def _bare(column: str) -> str:
    return column.split(".")[-1].strip('"`[]')


def _scan(sql: str) -> tuple[list[bool], list[bool]]:
    """Per character: ``code`` (outside quotes and brackets) and ``top`` (code, not inside
    parentheses)."""
    n = len(sql)
    code = [False] * n
    top = [False] * n
    masked = {
        token.start(): token.end()
        for token in _TOKEN.finditer(sql)
        if token.lastgroup in {"lcomment", "bcomment", "dollar"}
    }
    depth = 0
    i = 0
    while i < n:
        if i in masked:
            i = masked[i]
            continue
        ch = sql[i]
        if ch in "'\"`":
            i += 1
            while i < n:
                if sql[i] == ch:
                    if i + 1 < n and sql[i + 1] == ch:
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if ch == "[":
            end = sql.find("]", i)
            i = n if end < 0 else end + 1
            continue
        code[i] = True
        if ch == "(":
            top[i] = depth == 0
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
            top[i] = depth == 0
        else:
            top[i] = depth == 0
        i += 1
    return code, top


def _code_only(sql: str, code: list[bool]) -> str:
    return "".join(ch if code[i] else " " for i, ch in enumerate(sql))


def _rewrite(
    sql: str, column: str | None, *, positional: bool, named_bind: str | None = None
) -> tuple[_Rewrite | None, str | None]:
    """``(rewrite, None)`` when the statement batches on ``column``, else ``(None, reason)``
    where the reason is ``None`` when the shape is simply not recognised."""
    sql = sql.strip().rstrip(";").rstrip()
    if _PROCEDURE.match(sql):
        return None, REASON_PROCEDURE
    if not is_explainable(sql):
        return None, None
    col_name = _bare(column) if column else "the key"
    code, top = _scan(sql)
    if any(top[match.start()] for match in _UNBATCHABLE.finditer(sql)):
        return None, REASON_WINDOW.format(col=col_name)
    if any(top[m.start()] for m in re.finditer(r"\b(?:UNION|INTERSECT|EXCEPT)\b", sql, re.I)):
        return None, REASON_SET
    kws = [
        (m.start(), m.end(), " ".join(m.group(1).upper().split()))
        for m in _KEYWORDS.finditer(sql)
        if top[m.start()]
    ]

    def first(word: str, after: int = -1) -> tuple[int, int] | None:
        for start, end, name in kws:
            if name == word and start > after:
                return start, end
        return None

    select = first("SELECT")
    frm = first("FROM", select[1]) if select else None
    where = first("WHERE", frm[1]) if frm else None
    if select is None or frm is None or where is None:
        return None, None
    where_end = min(
        (s for s, _, w in kws if s > where[1] and w in ("GROUP BY", *_TAIL)), default=len(sql)
    )
    if any(w == "OR" and where[0] < s < where_end for s, _, w in kws):
        return None, REASON_OR
    bounds = [where[1]]
    for s, e, w in kws:
        if w == "AND" and where[1] <= s < where_end:
            bounds += [s, e]
    bounds.append(where_end)
    pattern = _POS_PRED if positional else _NAMED_PRED
    hits = []
    for k in range(0, len(bounds), 2):
        raw = sql[bounds[k] : bounds[k + 1]]
        stripped = raw.strip()
        match = pattern.match(stripped) if stripped else None
        if match is not None:
            start = bounds[k] + len(raw) - len(raw.lstrip())
            hits.append((start, start + len(stripped), match))
    chosen = [
        h
        for h in hits
        if (
            h[2].group("bind") == named_bind
            if named_bind is not None
            else column is None or _bare(h[2].group("col")).lower() == _bare(column).lower()
        )
    ]
    if not chosen:
        return None, REASON_NO_PREDICATE.format(col=col_name)
    start, end, match = chosen[0]
    key = match.group("col")
    if positional:
        if len(_PLACEHOLDER.findall(_code_only(sql, code))) != 1:
            return None, REASON_MANY
        mark = match.group("ph")
        bind = None
        replacement = f"{key} IN ({_MARKS})"
    else:
        bind = match.group("bind")
        if len(re.findall(rf":{re.escape(bind)}\b", _code_only(sql, code))) != 1:
            return None, REASON_REUSED
        mark = None
        replacement = f"{key} IN :_ids"
    select_text = sql[select[1] : frm[0]]
    cuts = [select[1] - 1]
    cuts.extend(i for i in range(select[1], frm[0]) if top[i] and sql[i] == ",")
    cuts.append(frm[0])
    cols = [sql[a + 1 : b].strip() for a, b in pairwise(cuts)]
    cols[0] = re.sub(r"^DISTINCT\s+", "", cols[0], flags=re.IGNORECASE)
    key_index = None
    for i, col in enumerate(cols):
        if col == key or col == _bare(key):
            key_index = i
            break
        if col == "*" or col.endswith(".*"):
            break  # the following column offsets depend on the cursor's schema
    add = key_index is None and (positional or cols != ["*"])
    edits: list[tuple[int, int, str]] = [(start, end, replacement)]
    if add:
        at = len(sql[: frm[0]].rstrip())
        edits.append((at, at, f", {key}"))
    group = first("GROUP BY", where[1])
    if group is None and _AGGREGATE.search(select_text):
        return None, REASON_AGG.format(col=col_name)
    if group is not None:
        group_end = min((s for s, _, w in kws if s > group[1] and w in _TAIL), default=len(sql))
        group_text = sql[group[1] : group_end]
        if re.search(rf"(?<![\w.]){re.escape(_bare(key))}(?![\w])", group_text) is None:
            at = len(sql[:group_end].rstrip())
            edits.append((at, at, f", {key}"))
    out = sql
    for s, e, text in sorted(edits, key=lambda t: (t[0], t[1]), reverse=True):
        out = out[:s] + text + out[e:]
    return _Rewrite(sql=out, key=key, bind=bind, mark=mark, added=add, key_index=key_index), None


def batched_sql(sql: str, column: str | None = None) -> tuple[str, str, str, bool] | None:
    """``(batched statement, key column, original bind name, key added)`` or ``None`` when
    the statement cannot be batched (not a single equality on ``column`` against a named bind,
    or has a per-parent ``LIMIT``). ``key added`` is true when the key column was not selected
    and was appended, which gives each row one extra trailing column."""
    rewrite, _ = _rewrite(sql, column, positional=False)
    if rewrite is None or rewrite.bind is None:
        return None
    return rewrite.sql, _bare(rewrite.key), rewrite.bind, rewrite.added


def why_not_batched(sql: str, column: str | None = None) -> str | None:
    """Why ``sql`` cannot be rewritten as one batched query on ``column``, or ``None`` when it
    can (or when the shape is not one this module recognises)."""
    code, _ = _scan(sql)
    positional = _PLACEHOLDER.search(_code_only(sql, code)) is not None
    rewrite, reason = _rewrite(sql, column, positional=positional)
    return None if rewrite is not None else reason


def procedure_reason(sql: str) -> str | None:
    return REASON_PROCEDURE if _PROCEDURE.match(sql) else None


def _text_literal(call: ast.Call) -> str | None:
    """The SQL of ``text("...")``/``sa.text("...")`` when it is one plain string literal."""
    func = call.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    if name != "text" or len(call.args) != 1 or call.keywords:
        return None
    arg = call.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return None


def _execute_chain(value: ast.AST) -> tuple[ast.Call, str] | None:
    """``(execute call, shape)`` for ``<recv>.execute(...).all()`` and its fetch variants."""
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr in _FETCHES
        and not value.args
        and isinstance(value.func.value, ast.Call)
    ):
        return None
    execute = value.func.value
    if not (isinstance(execute.func, ast.Attribute) and execute.func.attr == "execute"):
        return None
    return execute, _FETCHES[value.func.attr]


def _find_loop_statement(
    tree: ast.Module, line: int
) -> tuple[ast.For, ast.Assign, ast.Call, ast.stmt, str, bool] | None:
    """The direct execute/fetch assignment at the recorded line and its enclosing loop."""
    best = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) or node.orelse:
            continue
        for i, stmt in enumerate(node.body):
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                continue
            if not isinstance(stmt.targets[0], ast.Name):
                continue
            chain = _execute_chain(stmt.value)
            start = stmt
            separate = False
            if chain is None and i:
                previous = node.body[i - 1]
                fetch = stmt.value
                if (
                    isinstance(previous, ast.Expr)
                    and isinstance(previous.value, ast.Call)
                    and isinstance(previous.value.func, ast.Attribute)
                    and previous.value.func.attr == "execute"
                    and isinstance(fetch, ast.Call)
                    and isinstance(fetch.func, ast.Attribute)
                    and fetch.func.attr == "fetchall"
                    and not (fetch.args or fetch.keywords)
                    and ast.unparse(previous.value.func.value) == ast.unparse(fetch.func.value)
                ):
                    chain = previous.value, "list"
                    start = previous
                    separate = True
            if not (start.lineno <= line <= (stmt.end_lineno or stmt.lineno)):
                continue
            if chain is None:
                continue
            execute, shape = chain
            if best is None or node.lineno > best[0].lineno:
                best = (node, stmt, execute, start, shape, separate)
    return best


def unsupported_shape_reason(tree: ast.Module, line: int) -> str | None:
    """Why the result of the literal ``execute()`` on ``line`` is read in a way with no
    rewrite, or ``None`` when the way it is read is not the problem."""
    if _find_loop_statement(tree, line) is not None:
        return None
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.lineno <= line <= (node.end_lineno or node.lineno)
            and _statement_sql(node) is not None
        ):
            continue
        top: ast.AST = node
        if isinstance(parents.get(top), ast.Await):
            top = parents[top]
        chain = []
        while isinstance(method := parents.get(top), ast.Attribute) and isinstance(
            call := parents.get(method), ast.Call
        ):
            chain.append(method.attr)
            top = call
        if not chain:
            return REASON_SHAPE.format(how="a separate step, not a fetch chained to execute()")
        if len(chain) == 1 and chain[0] in _FETCHES and not top.args:  # type: ignore[attr-defined]
            return None
        return REASON_SHAPE.format(how="".join(f".{name}()" for name in chain))
    return None


def _path(node: ast.AST) -> tuple[str, ...] | None:
    """``a.b["c"]`` as ``("a", "b", "[]")``; subscripts are not told apart."""
    parts = []
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        parts.append(node.attr if isinstance(node, ast.Attribute) else "[]")
        node = node.value
    return (node.id, *reversed(parts)) if isinstance(node, ast.Name) else None


def _changed_input(loop: ast.For, execute: ast.Call, inputs: list[ast.AST]) -> str | None:
    """The first of ``inputs`` (as source) that the loop body may assign or mutate."""
    # shortcut: a mutation through another name or inside a called function is not seen
    own = set(ast.walk(execute))
    changed = []
    for node in (n for stmt in loop.body for n in ast.walk(stmt) if n not in own):
        target = None
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                target = node
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                target = node.func.value
            elif isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
                target = node.args[0] if node.args else None
        if target is not None and (path := _path(target)):
            changed.append(path)
    for expr in inputs:
        # a method in the input reads its receiver; otherwise only the longest chain is read
        inner = {n.value for n in ast.walk(expr) if isinstance(n, (ast.Attribute, ast.Subscript))}
        methods = {n.func for n in ast.walk(expr) if isinstance(n, ast.Call)}
        for node in ast.walk(expr):
            read = node.value if node in methods and isinstance(node, ast.Attribute) else node
            if (node in inner and node not in methods) or (path := _path(read)) is None:
                continue
            if any(all(a == b for a, b in zip(path, other, strict=False)) for other in changed):
                return ast.unparse(read)
    return None


def _bound_in_loop(loop: ast.For, receivers: list[ast.AST]) -> str | None:
    """The first of ``receivers`` (as source) that only exists, or changes, inside the loop."""
    bound = [
        path
        for part in (loop.target, *loop.body)
        for node in ast.walk(part)
        if isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)) and (path := _path(node))
    ]
    for receiver in receivers:
        for node in ast.walk(receiver):
            path = _path(node)
            if path and any(path[: len(other)] == other for other in bound):
                return ast.unparse(receiver)
    return None


def _statement_sql(execute: ast.Call) -> tuple[str, bool] | None:
    """``(SQL, positional)``: a ``text("...")`` literal (named binds) or a driver string literal
    (positional placeholders), or ``None``."""
    if not execute.args:
        return None
    first = execute.args[0]
    if isinstance(first, ast.Call) and (literal := _text_literal(first)) is not None:
        return literal, False
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value, True
    return None


def _key_expression(
    params: ast.AST | None, rewrite: _Rewrite
) -> tuple[ast.AST, list[tuple[str, str]]] | None:
    """The expression bound to the key and the other bound constants, or ``None``."""
    if rewrite.mark is not None:
        if not isinstance(params, (ast.Tuple, ast.List)) or len(params.elts) != 1:
            return None
        return params.elts[0], []
    if not isinstance(params, ast.Dict):
        return None
    key_expr: ast.AST | None = None
    others: list[tuple[str, str]] = []
    for k, v in zip(params.keys, params.values, strict=False):
        if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
            return None
        if k.value == rewrite.bind:
            key_expr = v
        else:
            others.append((k.value, ast.unparse(v)))
    if key_expr is None:
        return None
    return key_expr, others


def _query_lines(
    base: str,
    receiver: str,
    rewrite: _Rewrite,
    others: list[tuple[str, str]],
    chunk: int,
    *,
    ids: str,
    rows: str,
    separate: bool = False,
) -> list[str]:
    """The chunked loop that runs the batched statement and groups its rows by the key."""
    inner = base + "    "
    lines = [f"{base}for _i in range(0, len({ids}), {chunk}):\n"]
    if rewrite.mark is not None:
        head, _, tail = rewrite.sql.partition(_MARKS)
        marks = f"[{json.dumps(rewrite.mark)}] * len(_chunk)"
        lines.append(f"{inner}_chunk = {ids}[_i : _i + {chunk}]\n")
        lines += [
            f"{inner}{'' if separate else 'for _row in '}{receiver}.execute(\n",
            f'{inner}    {json.dumps(head)} + ",".join({marks}) + {json.dumps(tail)},\n',
            f"{inner}    _chunk,\n",
            f"{inner}{')' if separate else ').fetchall():'}\n",
        ]
        if separate:
            lines.append(f"{inner}for _row in {receiver}.fetchall():\n")
        key_ref = -1 if rewrite.added else rewrite.key_index
        row = "_row[:-1]" if rewrite.added else "_row"
        lines.append(f"{inner}    {rows}.setdefault(_row[{key_ref}], []).append({row})\n")
        return lines
    extra = "".join(f", {k!r}: {v}" for k, v in others)
    lines += [
        f"{inner}for _row in {receiver}.execute(\n",
        f"{inner}    text({json.dumps(rewrite.sql)}).bindparams("
        f'bindparam("_ids", expanding=True)),\n',
        f'{inner}    {{"_ids": {ids}[_i : _i + {chunk}]{extra}}},\n',
        f"{inner}):\n",
        f"{inner}    {rows}.setdefault(_row.{_bare(rewrite.key)}, []).append(_row)\n",
    ]
    return lines


def is_dynamic_statement(tree: ast.Module, line: int) -> bool:
    """Whether the ``execute()`` call on ``line`` takes a statement that is not one plain string
    (``text("...")`` or a driver string literal): an f-string, a concatenation, ``format()``,
    or a variable. Such a statement cannot be rewritten in the source, so the reason is
    :data:`REASON_DYNAMIC`, not the generic batching hint."""
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and node.lineno <= line <= (node.end_lineno or node.lineno)
        ):
            continue
        if _statement_sql(node) is None:
            return True
    return False


def _enclosing_function(
    tree: ast.Module, line: int
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = node.end_lineno or node.lineno
            if node.lineno <= line <= end and (best is None or node.lineno > best.lineno):
                best = node
    return best


def _limit_note(vendor: str) -> tuple[int, str]:
    limit = param_limit(vendor)
    note = (
        f"{vendor if vendor != 'other' else 'the database'} allows about {limit:,} bound "
        f"parameters per statement, so the keys go in chunks of {min(CHUNK, limit):,}"
    )
    return limit, note


def build_raw_fix(
    *,
    source: str,
    tree: ast.Module,
    display: str,
    line: int,
    vendor: str,
    table: str,
    column: str,
    parent_table: str | None = None,
) -> RawFix | None:
    """The batched rewrite for the raw-SQL loop at ``line`` of ``source``, or ``None``."""
    found = _find_loop_statement(tree, line)
    if found is None:
        return None
    loop, assign, execute, first_statement, shape, separate = found
    params = execute.args[1] if len(execute.args) > 1 else None
    statement = _statement_sql(execute)
    if statement is None:
        return None
    sql, positional = statement
    target = loop.target
    loop_names = {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
    local_names = {
        n.id
        for body in loop.body
        for n in ast.walk(body)
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
    }
    varying = []
    if not positional and isinstance(params, ast.Dict):
        for key, value in zip(params.keys, params.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                if any(
                    isinstance(n, ast.Name) and n.id in loop_names | local_names
                    for n in ast.walk(value)
                ):
                    varying.append(key.value)
    if len(varying) > 1:
        return RawFix(summary=REASON_VARYING, code="", diff=None, confidence="low")
    rewrite, reason = _rewrite(
        sql,
        None if varying else column,
        positional=positional,
        named_bind=varying[0] if varying else None,
    )
    if rewrite is None:
        return RawFix(summary=reason, code="", diff=None, confidence="low") if reason else None
    bound = _key_expression(params, rewrite)
    if bound is None:
        return None
    key_expr, others = bound
    if any(
        isinstance(n, ast.Call) or (isinstance(n, ast.Name) and n.id in loop_names | local_names)
        for _, value in _others_as_nodes(execute, rewrite)
        for n in ast.walk(value)
    ):
        return RawFix(summary=REASON_VARYING, code="", diff=None, confidence="low")
    if name := _bound_in_loop(loop, [execute.func.value]):  # type: ignore[attr-defined]
        reason = REASON_RECEIVER.format(name=name)
        return RawFix(summary=reason, code="", diff=None, confidence="low")
    inputs = [key_expr, loop.iter, *(v for _, v in _others_as_nodes(execute, rewrite))]
    if name := _changed_input(loop, execute, inputs):
        reason = REASON_CHANGED.format(name=name)
        return RawFix(summary=reason, code="", diff=None, confidence="low")
    if not any(isinstance(n, ast.Name) and n.id in loop_names for n in ast.walk(key_expr)):
        return None
    if not isinstance(loop.iter, (ast.Name, ast.Attribute, ast.Subscript)):
        return None  # iterating a call result twice would run it twice
    limit, limit_note = _limit_note(vendor)
    chunk = min(CHUNK, limit - len(others))
    if chunk < 1:
        return None
    receiver = ast.unparse(execute.func.value)  # type: ignore[attr-defined]
    key_src = ast.unparse(key_expr)
    iter_src = ast.unparse(loop.iter)
    target_src = ast.unparse(target)
    assigned = ast.unparse(assign.targets[0])
    getter = f"_rows_by_key.get({key_src}, [])"
    if shape == "first":
        getter = f"_rows_by_key.get({key_src}, [None])[0]"
    elif shape == "scalar":
        getter = f"_rows_by_key.get({key_src}, [(None,)])[0][0]"

    def block(base: str) -> list[str]:
        return [
            f"{base}_parents = list({iter_src})\n",
            f"{base}_ids = list({{{key_src} for {target_src} in _parents}})\n",
            f"{base}_rows_by_key = {{}}\n",
            *_query_lines(
                base,
                receiver,
                rewrite,
                others,
                chunk,
                ids="_ids",
                rows="_rows_by_key",
                separate=separate,
            ),
        ]

    code_lines = block("")
    code = "".join(code_lines) + f"# in the loop over _parents: {assigned} = {getter}\n"
    try:
        ast.parse(code)
    except SyntaxError:  # pragma: no cover - defensive: never emit code that does not parse
        return None
    summary = (
        f"Replace the per-row SELECT on {table}.{_bare(rewrite.key)} with one IN query "
        f"over all the keys and group rows by {_bare(rewrite.key)}. Limit: {limit_note}."
    )
    if rewrite.added:
        summary += f" {_bare(rewrite.key)} is added to the select list to group by"
        summary += (
            ", as its last column. Check whether removing it changes the driver's row type."
            if rewrite.mark is not None
            else ", so each row gains that column."
        )
    if shape in ("first", "scalar"):
        summary += " Each key keeps its first result, or None if no row matched."
    if parent_table:
        summary += (
            f" The parent query on {parent_table} is in the same trace: joining {table} to it "
            f"in that query is the alternative (join on {table}.{column})."
        )
    diff = None
    if shape == "list" and not rewrite.added and loop.iter.lineno == loop.iter.end_lineno:
        body_indent = " " * assign.col_offset
        lines = source.splitlines(keepends=True)
        start = loop.lineno - 1
        a0, a1 = first_statement.lineno - 1, (assign.end_lineno or assign.lineno)
        block_lines = block(" " * loop.col_offset)
        iterable_line = loop.iter.lineno - 1
        encoded = lines[iterable_line].encode()
        header = (
            encoded[: loop.iter.col_offset] + b"_parents" + encoded[loop.iter.end_col_offset :]
        ).decode()
        replacement = f"{body_indent}{assigned} = {getter}\n"
        new_lines = [
            *lines[:start],
            *block_lines,
            *lines[start:iterable_line],
            header,
            *lines[iterable_line + 1 : a0],
            replacement,
            *lines[a1:],
        ]
        if rewrite.mark is None:
            new_lines = _ensure_sqlalchemy_names(
                tree, new_lines, ("text", "bindparam"), shift=len(block_lines)
            )
        try:
            ast.parse("".join(new_lines))
        except SyntaxError:  # pragma: no cover - defensive
            return None
        diff = (
            "".join(
                d if d.endswith("\n") else d + "\n"
                for d in difflib.unified_diff(
                    lines, new_lines, fromfile=f"a/{display}", tofile=f"b/{display}", n=3
                )
            )
            or None
        )
    return RawFix(
        summary=summary,
        code=code,
        diff=diff,
        confidence="high" if diff else "medium",
    )


def build_helper_fix(
    *,
    helper_source: str,
    helper_tree: ast.Module,
    helper_line: int,
    caller_source: str,
    caller_tree: ast.Module,
    caller_line: int,
    vendor: str,
    table: str,
    column: str,
) -> RawFix | None:
    """A ``<helper>_many(keys)`` code block for a helper that runs the raw query for one key and
    is called once per row in a loop of the caller. ``None`` when the shapes do not line up."""
    func = _enclosing_function(helper_tree, helper_line)
    if func is None:
        return None
    body = func.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body or not isinstance(body[-1], ast.Return):
        return None
    returned = body[-1].value
    if len(body) == 2 and isinstance(body[0], ast.Assign) and isinstance(returned, ast.Name):
        assign = body[0]
        if len(assign.targets) != 1 or not isinstance(assign.targets[0], ast.Name):
            return None
        if returned.id != assign.targets[0].id:
            return None
        returned = assign.value
    elif len(body) != 1:
        return None
    if not isinstance(returned, ast.Call) or not (
        returned.lineno <= helper_line <= (returned.end_lineno or returned.lineno)
    ):
        return None
    statement = _execute_chain(returned)
    if statement is None:
        return None
    execute, shape = statement
    args = func.args
    if args.defaults or args.kw_defaults or args.kwonlyargs or args.posonlyargs or args.vararg:
        return None
    if args.kwarg:
        return None
    names = [a.arg for a in args.args]
    if {"keys", "ids", "rows_by_key"} & set(names):
        return None
    parsed = _statement_sql(execute)
    if parsed is None:
        return None
    sql, positional = parsed
    args_for_sql = execute.args[1] if len(execute.args) > 1 else None
    named_bind = None
    if isinstance(args_for_sql, ast.Dict):
        helper_args = set(names)
        binds = [
            k.value
            for k, v in zip(args_for_sql.keys, args_for_sql.values, strict=True)
            if isinstance(k, ast.Constant)
            and isinstance(k.value, str)
            and isinstance(v, ast.Name)
            and v.id in helper_args
        ]
        if len(binds) > 1:
            return RawFix(summary=REASON_VARYING, code="", diff=None, confidence="low")
        named_bind = binds[0] if binds else None
    rewrite, reason = _rewrite(
        sql, None if named_bind else column, positional=positional, named_bind=named_bind
    )
    if rewrite is None:
        return RawFix(summary=reason, code="", diff=None, confidence="low") if reason else None
    bound = _key_expression(args_for_sql, rewrite)
    if bound is None:
        return None
    key_expr, others = bound
    if not isinstance(key_expr, ast.Name) or key_expr.id not in names:
        return None
    if any(not isinstance(v, ast.Constant) for _, v in _others_as_nodes(execute, rewrite)):
        return None  # other bound values must be constants: the helper signature keeps them
    key_name = key_expr.id
    limit, limit_note = _limit_note(vendor)
    chunk = min(CHUNK, limit - len(others))
    if chunk < 1:
        return None
    receiver = ast.unparse(execute.func.value)  # type: ignore[attr-defined]
    new_args = ["keys" if n == key_name else n for n in names]
    helper_name = f"{func.name}_many"
    helper_lines = [
        f"def {helper_name}({', '.join(new_args)}):\n",
        "    ids = list(set(keys))\n",
        "    rows_by_key = {}\n",
        *_query_lines("    ", receiver, rewrite, others, chunk, ids="ids", rows="rows_by_key"),
        "    return rows_by_key\n",
    ]
    prefix = "" if positional else "from sqlalchemy import bindparam, text\n\n\n"
    helper_code = prefix + "".join(helper_lines)

    site = _caller_site(caller_tree, caller_line, func.name)
    if site is None:
        return None
    loop, assign, call = site
    if any(isinstance(a, ast.Starred) for a in call.args):
        return None
    if not isinstance(loop.iter, (ast.Name, ast.Attribute, ast.Subscript)):
        return None
    key_arg: ast.AST | None = None
    if len(call.args) > names.index(key_name):
        key_arg = call.args[names.index(key_name)]
    for kw in call.keywords:
        if kw.arg == key_name:
            key_arg = kw.value
    if key_arg is None:
        return None
    passed = [a for a in (*call.args, *(kw.value for kw in call.keywords)) if a is not key_arg]
    if name := _bound_in_loop(loop, passed):
        reason = REASON_RECEIVER.format(name=name)
        return RawFix(summary=reason, code="", diff=None, confidence="low")
    if name := _changed_input(loop, call, [key_arg, loop.iter]):
        reason = REASON_CHANGED.format(name=name)
        return RawFix(summary=reason, code="", diff=None, confidence="low")
    loop_names = {n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)}
    if not any(isinstance(n, ast.Name) and n.id in loop_names for n in ast.walk(key_arg)):
        return None
    key_src = ast.unparse(key_arg)
    target_src = ast.unparse(loop.target)
    iter_src = ast.unparse(loop.iter)
    keys_src = f"[{key_src} for {target_src} in _parents]"
    key_index = names.index(key_name)
    call_args = [keys_src if i == key_index else ast.unparse(a) for i, a in enumerate(call.args)]
    for kw in call.keywords:
        if kw.arg == key_name:
            call_args.append(f"keys={keys_src}")
        else:
            call_args.append(f"{kw.arg}={ast.unparse(kw.value)}")
    getter = f"rows_by_key.get({key_src}, [])"
    if shape == "first":
        getter = f"rows_by_key.get({key_src}, [None])[0]"
    elif shape == "scalar":
        getter = f"rows_by_key.get({key_src}, [(None,)])[0][0]"
    caller_code = (
        f"_parents = list({iter_src})\n"
        f"rows_by_key = {helper_name}({', '.join(call_args)})\n"
        f"# in the loop over _parents: {ast.unparse(assign.targets[0])} = {getter}\n"
    )
    code = helper_code + "\n\n" + caller_code
    try:
        ast.parse(code)
    except SyntaxError:  # pragma: no cover - defensive
        return None
    summary = (
        f"The helper {func.name}() runs one SELECT on {table}.{_bare(rewrite.key)} each time "
        f"it is called in a loop. Add {helper_name}(keys) to run one IN query for all keys. "
        f"Call it before the loop and look each key up. Limit: {limit_note}."
    )
    return RawFix(summary=summary, code=code, diff=None, confidence="medium")


def _others_as_nodes(execute: ast.Call, rewrite: _Rewrite) -> list[tuple[str, ast.AST]]:
    params = execute.args[1] if len(execute.args) > 1 else None
    if rewrite.mark is not None or not isinstance(params, ast.Dict):
        return []
    out = []
    for k, v in zip(params.keys, params.values, strict=False):
        if isinstance(k, ast.Constant) and k.value != rewrite.bind:
            out.append((str(k.value), v))
    return out


def _caller_site(
    tree: ast.Module, line: int, name: str
) -> tuple[ast.For, ast.Assign, ast.Call] | None:
    """The ``x = name(...)`` assignment in a ``for`` loop body on ``line``."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) or node.orelse:
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                continue
            if not isinstance(stmt.targets[0], ast.Name):
                continue
            value = stmt.value
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == name
                and value.lineno <= line <= (value.end_lineno or value.lineno)
            ):
                return node, stmt, value
    return None


def _ensure_sqlalchemy_names(
    tree: ast.Module, lines: list[str], names: tuple[str, ...], shift: int
) -> list[str]:
    """Make ``names`` importable from ``sqlalchemy`` (adds to a single-line import or adds a
    new ``from sqlalchemy import ...`` after the imports). ``shift`` is the rows inserted
    after the imports, which does not move the import block."""
    have: set[str] = set()
    target: ast.ImportFrom | None = None
    last_import = 0
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            last_import = node.end_lineno or node.lineno
            if isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy" and not node.level:
                have.update(a.asname or a.name for a in node.names if a.name in names)
                if node.lineno == node.end_lineno and "(" not in lines[node.lineno - 1]:
                    target = node
    missing = [n for n in names if n not in have]
    if not missing:
        return lines
    out = list(lines)
    if target is not None:
        text = out[target.lineno - 1].rstrip("\r\n")
        out[target.lineno - 1] = text + ", " + ", ".join(missing) + "\n"
        return out
    out.insert(last_import, f"from sqlalchemy import {', '.join(missing)}\n")
    return out
