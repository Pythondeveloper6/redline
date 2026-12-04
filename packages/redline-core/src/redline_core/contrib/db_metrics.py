"""Read-only database snapshots for use inside live load metric callbacks."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

Executor = Callable[[str, Any], Sequence[Sequence[Any]]]


def _read(executor: Executor, sql: str) -> dict[str, float]:
    try:
        active, blocked, wait_ms = executor(sql, None)[0]
        return {
            "db_active_sessions": float(active),
            "db_blocked_sessions": float(blocked),
            "db_wait_ms": float(wait_ms),
        }
    except Exception:
        # Missing views, permissions or connectivity mean the resource is unmeasured.
        return {}


def postgres_sessions(executor: Executor) -> dict[str, float]:
    """Active client sessions and heavyweight lock waits in the current database."""
    return _read(
        executor,
        """
        SELECT count(*) FILTER (WHERE a.state = 'active'),
               count(*) FILTER (WHERE a.wait_event_type = 'Lock'),
               COALESCE(avg(l.wait_ms), 0)
        FROM pg_stat_activity a
        LEFT JOIN (
            SELECT pid, max(extract(epoch FROM (clock_timestamp() - waitstart)) * 1000) AS wait_ms
            FROM pg_locks
            WHERE NOT granted
            GROUP BY pid
        ) l USING (pid)
        WHERE a.datname = current_database() AND a.backend_type = 'client backend'
          AND a.pid <> pg_backend_pid()
        HAVING pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')
        """,
    )


def mysql_sessions(executor: Executor) -> dict[str, float]:
    """Instance-wide InnoDB transactions and row lock waits (requires PROCESS)."""
    return _read(
        executor,
        """
        SELECT count(*),
               count(CASE WHEN trx_state = 'LOCK WAIT' THEN 1 END),
               COALESCE(avg(timestampdiff(MICROSECOND, trx_wait_started, now(6))) / 1000, 0)
        FROM information_schema.innodb_trx
        WHERE trx_mysql_thread_id <> connection_id()
        """,
    )


def mssql_sessions(executor: Executor) -> dict[str, float]:
    """Current database requests and positive blocker sessions on SQL Server."""
    try:
        visible = executor(
            "SELECT HAS_PERMS_BY_NAME(NULL, NULL, CASE WHEN "
            "CAST(SERVERPROPERTY('ProductMajorVersion') AS int) >= 16 "
            "THEN 'VIEW SERVER PERFORMANCE STATE' ELSE 'VIEW SERVER STATE' END)",
            None,
        )
        if not visible or visible[0][0] != 1:
            return {}
    except Exception:
        return {}
    return _read(
        executor,
        """
        SELECT count(DISTINCT session_id),
               count(DISTINCT CASE WHEN blocking_session_id > 0 THEN session_id END),
               COALESCE(avg(CASE WHEN blocking_session_id > 0 THEN cast(wait_time AS float) END), 0)
        FROM sys.dm_exec_requests
        WHERE database_id = DB_ID() AND session_id <> @@SPID
        """,
    )
