"""One SQLAlchemy engine and one direct DB-API connection on the same driver.

The application uses sqlite3 through two routes: an engine (SQLAlchemy opens the connections)
and a direct ``sqlite3.dbapi2`` connection (the application's own code). Redline records each
statement once: the engine's statements through the engine events, the direct connection's
through the raw-cursor proxy. ``engine_connections="skip"`` (the default) leaves the engine's
own connections unwrapped, so the proxy never sees them.

    uv run python examples/dbapi_mixed.py

``run()`` returns the recorded statements as ``(source, sql)`` pairs; the test in
``packages/redline-core/tests/test_examples.py`` checks each one appears exactly once.
"""

from __future__ import annotations

import os
import tempfile
from sqlite3 import dbapi2 as sqlite_dbapi

from sqlalchemy import create_engine, text

from redline_core.conf import Settings
from redline_core.contrib.dbapi import instrument_dbapi, uninstrument_dbapi
from redline_core.contrib.sqlalchemy import instrument_engine
from redline_core.recorder import Recorder

HERE = os.path.dirname(os.path.abspath(__file__))
DDL = "CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, status TEXT)"


def run(db_path: str) -> list[tuple[str, str]]:
    """Run the mixed workload against ``db_path`` and return what was recorded, in order."""
    recorder = Recorder(Settings.from_mapping({"project_root": HERE, "sample_rate": 1.0}))
    engine = create_engine(f"sqlite:///{db_path}")
    instrument_engine(engine)
    instrument_dbapi(sqlite_dbapi)  # engine_connections="skip": engine connections stay unwrapped
    try:
        # Setup runs outside the trace, so it is not counted below.
        with engine.begin() as conn:
            conn.execute(text(DDL))
        trace = recorder.start_trace(method="GET", path="/mixed")
        # 1. through the engine
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO orders (status) VALUES (:s)"), {"s": "new"})
        # 2. through a direct DB-API connection
        raw = sqlite_dbapi.connect(db_path)
        cur = raw.cursor()
        cur.execute("INSERT INTO orders (status) VALUES (?)", ("paid",))
        raw.commit()
        # 3. a direct read, fetched row by row
        cur.execute("SELECT id, status FROM orders ORDER BY id")
        rows = cur.fetchall()
        assert len(rows) == 2, rows
        raw.close()
        # 4. back through the engine
        with engine.connect() as conn:
            conn.execute(text("SELECT count(*) FROM orders")).scalar()
        spans = recorder.finish_trace(trace, status=200).spans
    finally:
        uninstrument_dbapi(sqlite_dbapi)
        engine.dispose()
    return [
        (str(s.data.get("source", "engine")), str(s.data.get("sql") or s.name))
        for s in spans
        if s.kind == "sql"
    ]


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        recorded = run(os.path.join(tmp, "mixed.db"))
    print(f"{len(recorded)} statements recorded, each once:")
    for source, sql in recorded:
        print(f"  [{source}] {sql}")


if __name__ == "__main__":
    main()
