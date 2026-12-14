import logging
import time
from typing import Any, Dict, Optional

from config import settings

logger = logging.getLogger("speak2sql.executor")

try:
    import psycopg
    from psycopg.rows import dict_row

    PSYCOPG_AVAILABLE = True
except ImportError:
    PSYCOPG_AVAILABLE = False


class QueryExecutor:
    """Runs internal metadata queries against one PostgreSQL database.

    Every call opens its own connection, so there is no persistent connection
    state to track or clean up.
    """

    def __init__(self, db_url: Optional[str] = None):
        self.internal_timeout_ms = settings.INTERNAL_TIMEOUT_MS
        self.db_url = (db_url if db_url is not None else settings.DATABASE_URL).strip()

    @staticmethod
    def test_connection(db_url: str) -> Dict[str, Any]:
        """Validates a target database connection with a fast timeout."""
        if not PSYCOPG_AVAILABLE:
            return {"success": False, "error": "PostgreSQL driver (psycopg) is not installed."}
        try:
            with psycopg.connect(db_url, connect_timeout=8) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT current_database(), current_user, version();")
                    row = cur.fetchone()
                    db_name = row[0] if row else "unknown"
                    user = row[1] if row else "unknown"
                    ver = row[2].split(",")[0] if (row and row[2]) else "PostgreSQL"

                    cur.execute("""
                        SELECT count(*)
                        FROM information_schema.tables
                        WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
                          AND table_schema NOT LIKE 'pg_%'
                          AND table_type = 'BASE TABLE';
                    """)
                    t_count = cur.fetchone()[0]

                    return {
                        "success": True,
                        "database": db_name,
                        "user": user,
                        "version": ver,
                        "table_count": t_count,
                    }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def _run(
        self,
        sql: str,
        timeout_ms: int,
        params: Optional[Any] = None,
    ) -> Dict[str, Any]:
        if not PSYCOPG_AVAILABLE:
            raise RuntimeError("PostgreSQL driver (psycopg) is not installed.")
        if not self.db_url:
            raise RuntimeError("No target database is configured.")

        start = time.perf_counter()
        with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET statement_timeout = {int(timeout_ms)};")
                if params is None:
                    cur.execute(sql)
                else:
                    cur.execute(sql, params)
                rows = cur.fetchall()
                cols = [desc[0] for desc in cur.description] if cur.description else []
        elapsed = (time.perf_counter() - start) * 1000.0
        return {
            "status": "SUCCESS",
            "columns": cols,
            "rows": [dict(r) for r in rows],
            "row_count": len(rows),
            "latency_ms": round(elapsed, 2),
            "executed_sql": sql,
        }

    def _error(self, message: str, sql: str) -> Dict[str, Any]:
        return {
            "status": "ERROR",
            "error": message,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "latency_ms": 0.0,
            "executed_sql": sql,
        }

    def execute_internal(
        self,
        sql: str,
        params: Optional[Any] = None,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Executes an internal metadata query without a row cap."""
        timeout_ms = timeout_ms or self.internal_timeout_ms
        try:
            return self._run(sql, timeout_ms, params=params)
        except Exception as exc:
            return self._error(str(exc), sql)
