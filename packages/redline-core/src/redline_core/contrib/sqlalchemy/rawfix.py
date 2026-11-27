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

__all__ = [
    "PARAM_LIMITS",
    "RawFix",
    "batched_sql",
    "build_helper_fix",
    "build_raw_fix",
    "is_dynamic_statement",
    "param_limit",
    "why_not_batched",
]

#: Most bound parameters one statement may carry, by vendor (documented driver/server limits).
PARAM_LIMITS = {"sqlite": 32_766, "postgresql": 32_767, "mysql": 65_535, "mssql": 2_100}
_DEFAULT_LIMIT = 1_000
CHUNK = 1_000

#: Stands for the placeholder list of a driver statement until the code is generated.
_MARKS = "__REDLINE_MARKS__"
_UNBATCHABLE = re.compile(r"\b(LIMIT|OFFSET|TOP|FETCH)\b", re.IGNORECASE)
_PROCEDURE = re.compile(r"^\s*(EXEC|EXECUTE|CALL)\b", re.IGNORECASE)
_KEYWORDS = re.compile(
    r"\b(SELECT|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|FETCH|AND|OR)\b",
    re.IGNORECASE,
)
_TAIL = ("HAVING", "ORDER BY", "LIMIT", "OFFSET", "FETCH")
_AGGREGATE = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", re.IGNORECASE)
_NAMED_PRED = re.compile(r"^(?P<col>[\w.\"`\[\]]+)\s*=\s*:(?P<bind>\w+)$")
_POS_PRED = re.compile(r"^(?P<col>[\w.\"`\[\]]+)\s*=\s*(?P<ph>\?|%s)$")
_PLACEHOLDER = re.compile(r"\?|%s")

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


def _bare(column: str) -> str:
    return column.split(".")[-1].strip('"`[]')


def _scan(sql: str) -> tuple[list[bool], list[bool]]:
    """Per character: ``code`` (outside quotes and brackets) and ``top`` (code, not inside
    parentheses)."""
    n = len(sql)
    code = [False] * n
    top = [False] * n
    depth = 0
    i = 0
    while i < n:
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
    sql: str, column: str | None, *, positional: bool
) -> tuple[_Rewrite | None, str | None]:
    """``(rewrite, None)`` when the statement batches on ``column``, else ``(None, reason)``
    where the reason is ``None`` when the shape is simply not recognised."""
    sql = sql.strip().rstrip(";").rstrip()
    if _PROCEDURE.match(sql):
        return None, REASON_PROCEDURE
    col_name = _bare(column) if column else "the key"
    if _UNBATCHABLE.search(sql):
        return None, REASON_WINDOW.format(col=col_name)
    code, top = _scan(sql)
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
    chosen = [h for h in hits if column is None or _bare(h[2].group("col")) == _bare(column)]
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
        if len(re.findall(rf":{re.escape(bind)}\b", sql)) != 1:
            return None, REASON_REUSED
        mark = None
        replacement = f"{key} IN :_ids"
    select_text = sql[select[1] : frm[0]]
    cols = select_text.strip()
    star = cols == "*" or cols.endswith(".*")
    present = re.search(rf"(?<![\w.]){re.escape(_bare(key))}(?![\w])", cols) is not None
    add = True if positional else (not star and not present)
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
    return _Rewrite(sql=out, key=key, bind=bind, mark=mark, added=add), None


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
        and value.func.attr in ("all", "fetchall", "first", "fetchone")
        and not value.args
        and isinstance(value.func.value, ast.Call)
    ):
        return None
    execute = value.func.value
    if not (isinstance(execute.func, ast.Attribute) and execute.func.attr == "execute"):
        return None
    shape = "list" if value.func.attr in ("all", "fetchall") else "first"
    return execute, shape


def _find_loop_statement(
    tree: ast.Module, line: int
) -> tuple[ast.For, ast.Assign, ast.Call, ast.AST | None, str] | None:
    """The ``for`` loop whose direct body assigns ``x = <recv>.execute(SQL, params).all()`` (or
    ``.first()``) on ``line``: ``(loop, assign, execute call, params node, result shape)``."""
    best = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) or node.orelse:
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                continue
            if not (stmt.lineno <= line <= (stmt.end_lineno or stmt.lineno)):
                continue
            if not isinstance(stmt.targets[0], ast.Name):
                continue
            chain = _execute_chain(stmt.value)
            if chain is None:
                continue
            execute, shape = chain
            params = execute.args[1] if len(execute.args) > 1 else None
            if best is None or node.lineno > best[0].lineno:
                best = (node, stmt, execute, params, shape)
    return best  # type: ignore[return-value]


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
) -> list[str]:
    """The chunked loop that runs the batched statement and groups its rows by the key."""
    inner = base + "    "
    lines = [f"{base}for _i in range(0, len({ids}), {chunk}):\n"]
    if rewrite.mark is not None:
        head, _, tail = rewrite.sql.partition(_MARKS)
        marks = f"[{json.dumps(rewrite.mark)}] * len(_chunk)"
        lines += [
            f"{inner}_chunk = {ids}[_i : _i + {chunk}]\n",
            f"{inner}_cur = {receiver}\n",
            f"{inner}_cur.execute(\n",
            f'{inner}    {json.dumps(head)} + ",".join({marks}) + {json.dumps(tail)},\n',
            f"{inner}    _chunk,\n",
            f"{inner})\n",
            f"{inner}for _row in _cur.fetchall():\n",
            f"{inner}    {rows}.setdefault(_row[-1], []).append(_row[:-1])\n",
        ]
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
    loop, assign, execute, params, shape = found
    statement = _statement_sql(execute)
    if statement is None:
        return None
    sql, positional = statement
    rewrite, _ = _rewrite(sql, column, positional=positional)
    if rewrite is None:
        return None
    bound = _key_expression(params, rewrite)
    if bound is None:
        return None
    key_expr, others = bound
    target = loop.target
    loop_names = {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
    if any(
        isinstance(n, ast.Name) and n.id in loop_names
        for _, text_value in others
        for n in ast.walk(ast.parse(text_value, mode="eval"))
    ):
        return None  # another parameter also varies per row: not a single-key batch
    if not any(isinstance(n, ast.Name) and n.id in loop_names for n in ast.walk(key_expr)):
        return None
    if not isinstance(loop.iter, (ast.Name, ast.Attribute, ast.Subscript)):
        return None  # iterating a call result twice would run it twice
    limit, limit_note = _limit_note(vendor)
    chunk = min(CHUNK, limit)
    receiver = ast.unparse(execute.func.value)  # type: ignore[attr-defined]
    key_src = ast.unparse(key_expr)
    iter_src = ast.unparse(loop.iter)
    target_src = ast.unparse(target)
    assigned = ast.unparse(assign.targets[0])
    getter = f"_rows_by_key.get({key_src}, [])"
    if shape == "first":
        getter = f"_rows_by_key.get({key_src}, [None])[0]"

    def block(base: str) -> list[str]:
        return [
            f"{base}_ids = list({{{key_src} for {target_src} in {iter_src}}})\n",
            f"{base}_rows_by_key = {{}}\n",
            *_query_lines(
                base,
                receiver,
                rewrite,
                others,
                chunk,
                ids="_ids",
                rows="_rows_by_key",
            ),
        ]

    code_lines = block("")
    code = "".join(code_lines) + f"# in the loop: {assigned} = {getter}\n"
    try:
        ast.parse(code)
    except SyntaxError:  # pragma: no cover - defensive: never emit code that does not parse
        return None
    summary = (
        f"Replace the per-row SELECT on {table}.{column} with one IN query over all the keys "
        f"and group the rows back by {_bare(rewrite.key)}. Limit: {limit_note}."
    )
    if rewrite.added:
        summary += f" {_bare(rewrite.key)} is added to the select list to group by"
        summary += (
            ", as its last column, removed again from each row."
            if rewrite.mark is not None
            else ", so each row gains that column."
        )
    if shape == "first":
        summary += " Each key keeps its first row; a key with no row gets None."
    if parent_table:
        summary += (
            f" The parent query on {parent_table} is in the same trace: joining {table} to it "
            f"in that query is the alternative (join on {table}.{column})."
        )
    diff = None
    if shape == "list":
        body_indent = " " * assign.col_offset
        lines = source.splitlines(keepends=True)
        start = loop.lineno - 1
        a0, a1 = assign.lineno - 1, (assign.end_lineno or assign.lineno)
        block_lines = block(" " * loop.col_offset)
        replacement = f"{body_indent}{assigned} = {getter}\n"
        new_lines = [*lines[:start], *block_lines, *lines[start:a0], replacement, *lines[a1:]]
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
    statement = None
    for node in ast.walk(func):
        if isinstance(node, (ast.Assign, ast.Return)) and node.value is not None:
            if node.lineno <= helper_line <= (node.end_lineno or node.lineno):
                chain = _execute_chain(node.value)
                if chain is not None:
                    statement = chain
    if statement is None:
        return None
    execute, shape = statement
    if shape != "list":
        return None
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
    rewrite, _ = _rewrite(sql, column, positional=positional)
    if rewrite is None:
        return None
    bound = _key_expression(execute.args[1] if len(execute.args) > 1 else None, rewrite)
    if bound is None:
        return None
    key_expr, others = bound
    if not isinstance(key_expr, ast.Name) or key_expr.id not in names:
        return None
    if any(not isinstance(v, ast.Constant) for _, v in _others_as_nodes(execute, rewrite)):
        return None  # other bound values must be constants: the helper signature keeps them
    key_name = key_expr.id
    limit, limit_note = _limit_note(vendor)
    chunk = min(CHUNK, limit)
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
    loop_names = {n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)}
    if not any(isinstance(n, ast.Name) and n.id in loop_names for n in ast.walk(key_arg)):
        return None
    key_src = ast.unparse(key_arg)
    target_src = ast.unparse(loop.target)
    iter_src = ast.unparse(loop.iter)
    keys_src = f"[{key_src} for {target_src} in {iter_src}]"
    key_index = names.index(key_name)
    call_args = [keys_src if i == key_index else ast.unparse(a) for i, a in enumerate(call.args)]
    for kw in call.keywords:
        if kw.arg == key_name:
            call_args.append(f"keys={keys_src}")
        else:
            call_args.append(f"{kw.arg}={ast.unparse(kw.value)}")
    caller_code = (
        f"rows_by_key = {helper_name}({', '.join(call_args)})\n"
        f"# in the loop: {ast.unparse(assign.targets[0])} = rows_by_key.get({key_src}, [])\n"
    )
    code = helper_code + "\n\n" + caller_code
    try:
        ast.parse(code)
    except SyntaxError:  # pragma: no cover - defensive
        return None
    summary = (
        f"The helper {func.name}() runs one SELECT on {table}.{column} for each call made in a "
        f"loop. Add {helper_name}(keys) that runs one IN query over all the keys, call it once "
        f"before the loop and look each key up. Limit: {limit_note}."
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
