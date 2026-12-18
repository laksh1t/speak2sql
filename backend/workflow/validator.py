import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

logger = logging.getLogger("speak2sql.validator")

READ_ONLY_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except)

_MUTATING_TYPES = tuple(
    node
    for node in (
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Drop", None),
        getattr(exp, "Create", None),
        getattr(exp, "Alter", None),
        getattr(exp, "TruncateTable", None),
        getattr(exp, "Merge", None),
        getattr(exp, "Copy", None),
        getattr(exp, "Grant", None),
        getattr(exp, "Revoke", None),
        getattr(exp, "Command", None),
    )
    if node is not None
)


class SQLValidator:
    """Deterministic SQL guardrails.

    Read-only enforcement and schema verification operate on the SQLGlot AST
    rather than raw text, so words inside string literals never trigger a
    false rejection.
    """

    FORBIDDEN_CATALOGS = {
        "information_schema",
        "pg_catalog",
        "pg_tables",
        "pg_class",
        "pg_user",
        "sqlite_master",
        "sqlite_schema",
        "sqlite_temp_master",
    }

    ALLOWED_FUNCTIONS = {
        "COUNT",
        "SUM",
        "AVG",
        "MIN",
        "MAX",
        "COALESCE",
        "NULLIF",
        "ROUND",
        "FLOOR",
        "CEIL",
        "ABS",
        "LOWER",
        "UPPER",
        "TRIM",
        "SUBSTRING",
        "CONCAT",
        "LENGTH",
        "DATE",
        "NOW",
        "CURRENT_DATE",
        "CURRENT_TIMESTAMP",
        "EXTRACT",
        "DATE_TRUNC",
        "CAST",
        "TO_CHAR",
        "TO_DATE",
        "DATEDIFF",
        "STRFTIME",
    }

    DENIED_FUNCTIONS = {
        "PG_SLEEP",
        "PG_READ_FILE",
        "PG_READ_BINARY_FILE",
        "PG_LS_DIR",
        "PG_STAT_FILE",
        "LO_IMPORT",
        "LO_EXPORT",
        "DBLINK",
        "QUERY_TO_XML",
        "SET_CONFIG",
        "PG_TERMINATE_BACKEND",
        "PG_CANCEL_BACKEND",
        "PG_ADVISORY_LOCK",
        "NEXTVAL",
        "SETVAL",
    }

    def __init__(self, catalog_schema: Optional[Dict[str, Any]] = None):
        self.catalog_schema = catalog_schema or {}

    def set_catalog_schema(self, catalog_schema: Dict[str, Any]):
        self.catalog_schema = catalog_schema

    def parse(self, sql: str) -> Tuple[bool, Optional[Any], Optional[str]]:
        clean_sql = self._clean_sql(sql)
        if not clean_sql:
            return False, None, "SQL query cannot be empty."

        try:
            expressions = sqlglot.parse(clean_sql, read="postgres")
            if not expressions:
                return False, None, "No valid SQL expressions parsed."
            if len(expressions) > 1:
                return (
                    False,
                    None,
                    "Multiple statements are not permitted (semicolon injection prevention).",
                )
            expr = expressions[0]
            if expr is None:
                return False, None, "Failed to build AST from SQL."
            return True, expr, None
        except Exception as e:
            return False, None, f"SQL Syntax/Parse Error: {str(e)}"

    def is_read_only(
        self, sql: str, parsed_ast: Optional[Any] = None
    ) -> Tuple[bool, Optional[str]]:
        if parsed_ast is None:
            parse_ok, parsed_ast, parse_err = self.parse(sql)
            if not parse_ok:
                return False, parse_err

        if not isinstance(parsed_ast, READ_ONLY_TYPES):
            stmt = type(parsed_ast).__name__.upper()
            command_type = getattr(exp, "Command", None)
            if command_type is not None and isinstance(parsed_ast, command_type):
                stmt = str(parsed_ast.this or stmt).upper()
            return (
                False,
                f"Forbidden statement type '{stmt}'. Only read-only SELECT queries are allowed.",
            )

        if parsed_ast.find(exp.Into):
            return False, "SELECT INTO is not allowed."

        for node_type in _MUTATING_TYPES:
            if parsed_ast.find(node_type):
                stmt = node_type.__name__.upper()
                return (
                    False,
                    f"Forbidden statement type '{stmt}' detected. "
                    "Only read-only SELECT queries are allowed.",
                )

        return True, None

    def _build_name_index(self) -> Dict[str, str]:
        """Maps bare, qualified, and catalogue-key names to a catalogue key."""
        index: Dict[str, str] = {}
        for key, info in self.catalog_schema.items():
            schema = str(info.get("schema") or "").lower()
            table_name = str(info.get("table_name") or key.split(".")[-1]).lower()
            candidates = {str(key).lower(), table_name}
            if schema:
                candidates.add(f"{schema}.{table_name}")
            for candidate in candidates:
                index.setdefault(candidate, key)
        return index

    def _resolve_table(self, table: exp.Table) -> Optional[str]:
        index = self._build_name_index()
        if table.catalog and table.db:
            catalog_name = f"{table.catalog}.{table.db}.{table.name}".lower()
            if catalog_name in index:
                return index[catalog_name]
        if table.db:
            qualified = f"{table.db}.{table.name}".lower()
            if qualified in index:
                return index[qualified]
        return index.get(table.name.lower())

    def check_schema(self, sql: str, parsed_ast: Optional[Any] = None) -> Tuple[bool, List[str]]:
        errors: List[str] = []

        if parsed_ast is None:
            parse_ok, parsed_ast, _ = self.parse(sql)
            if not parse_ok:
                return False, errors

        for table in parsed_ast.find_all(exp.Table):
            parts = [str(p).lower() for p in (table.catalog, table.db, table.name) if p]
            for part in parts:
                if part in self.FORBIDDEN_CATALOGS:
                    errors.append(
                        f"Access to internal system catalog '{part}' is strictly forbidden."
                    )
                    break
        if errors:
            return False, errors

        function_errors = self._check_functions(parsed_ast)
        if function_errors:
            errors.extend(function_errors)
            return False, errors

        if not self.catalog_schema:
            return True, []

        cte_names = {c.alias.lower() for c in parsed_ast.find_all(exp.CTE)}
        for table in parsed_ast.find_all(exp.Table):
            if table.name.lower() in cte_names:
                continue
            if self._resolve_table(table) is None:
                display = ".".join(p for p in (table.db, table.name) if p)
                errors.append(f"Unknown table '{display}' not found in database schema catalogue.")

        ambiguity_ok, ambiguity_errors = self.check_ambiguity(parsed_ast)
        if not ambiguity_ok:
            errors.extend(ambiguity_errors)

        if not errors:
            columns_ok, column_errors = self.check_columns(parsed_ast)
            if not columns_ok:
                errors.extend(column_errors)
        return len(errors) == 0, errors

    @staticmethod
    def _normalize_function_name(name: str) -> str:
        """Strips schema quoting/prefixes so pg_catalog.pg_sleep matches pg_sleep."""
        return name.rsplit(".", 1)[-1].strip('"').upper()

    def _check_functions(self, parsed_ast: Any) -> List[str]:
        errors: List[str] = []
        for func_node in parsed_ast.find_all(exp.Anonymous):
            name = self._normalize_function_name(func_node.name)
            if name in self.DENIED_FUNCTIONS:
                errors.append(f"Forbidden function '{func_node.name}()' is not permitted.")
            elif name not in self.ALLOWED_FUNCTIONS:
                errors.append(f"Non-allowlisted function '{func_node.name}()' is not permitted.")
        return errors

    def _catalog_columns(self) -> Dict[str, set]:
        catalog = {}
        for table_key, info in self.catalog_schema.items():
            columns = set()
            for col in info.get("columns", []):
                name = col.get("name") if isinstance(col, dict) else col
                if name:
                    columns.add(str(name).lower())
            catalog[str(table_key).lower()] = columns
        return catalog

    def _scope_sources(self, scope) -> Tuple[Dict[str, str], bool]:
        """Resolves a scope's sources to catalogue keys."""
        sources: Dict[str, str] = {}
        has_derived_source = False
        for alias, source in scope.sources.items():
            if isinstance(source, exp.Table):
                resolved = self._resolve_table(source)
                sources[str(alias).lower()] = resolved or source.name.lower()
            else:
                has_derived_source = True
        return sources, has_derived_source

    def check_ambiguity(self, parsed_ast: Optional[Any]) -> Tuple[bool, List[str]]:
        """Find unqualified columns that match more than one table in their scope."""
        if not self.catalog_schema or parsed_ast is None:
            return True, []

        catalog = self._catalog_columns()
        errors: List[str] = []
        seen = set()

        def add_error(message: str) -> None:
            if message not in seen:
                seen.add(message)
                errors.append(message)

        try:
            scopes = list(traverse_scope(parsed_ast))
        except Exception as exc:  # fail closed: an unresolvable AST is not valid
            return False, [f"Ambiguity validation failed: {str(exc)}"]

        for scope in scopes:
            sources, has_derived_source = self._scope_sources(scope)
            if has_derived_source:
                continue

            select_aliases = {
                projection.alias.lower()
                for projection in scope.expression.expressions
                if isinstance(projection, exp.Alias) and projection.alias
            }

            for column in scope.columns:
                if column.find_ancestor(exp.Select) is not scope.expression:
                    continue
                name = (column.name or "").lower()
                if not name or name == "*" or name in select_aliases or column.table:
                    continue
                candidate_tables = sorted(
                    table_name
                    for table_name in set(sources.values())
                    if table_name in catalog and name in catalog[table_name]
                )
                if len(candidate_tables) > 1:
                    add_error(
                        f"Ambiguous column reference '{column.name}' across "
                        f"joined tables ({', '.join(candidate_tables)}). Must "
                        f"qualify with table name."
                    )
        return len(errors) == 0, errors

    def check_columns(self, parsed_ast: Optional[Any]) -> Tuple[bool, List[str]]:
        """Verify every column exists in a referenced base table."""
        if not self.catalog_schema or parsed_ast is None:
            return True, []

        catalog = self._catalog_columns()
        errors: List[str] = []
        seen = set()

        def add_error(message: str) -> None:
            if message not in seen:
                seen.add(message)
                errors.append(message)

        try:
            scopes = list(traverse_scope(parsed_ast))
        except Exception as exc:  # fail closed: an unresolvable AST is not valid
            return False, [f"Column validation failed: {str(exc)}"]

        for scope in scopes:
            sources, has_derived_source = self._scope_sources(scope)

            select_aliases = {
                projection.alias.lower()
                for projection in scope.expression.expressions
                if isinstance(projection, exp.Alias) and projection.alias
            }

            for column in scope.columns:
                if column.find_ancestor(exp.Select) is not scope.expression:
                    continue
                name = (column.name or "").lower()
                if not name or name == "*" or name in select_aliases:
                    continue

                qualifier = (column.table or "").lower()
                if qualifier:
                    table_name = sources.get(qualifier)
                    if table_name is None or table_name not in catalog:
                        continue
                    if name not in catalog[table_name]:
                        add_error(
                            f"Unknown column '{column.name}' not found in table '{table_name}'."
                        )
                    continue

                if has_derived_source:
                    continue
                candidate_tables = [
                    table_name for table_name in sources.values() if table_name in catalog
                ]
                if not candidate_tables:
                    continue
                if not any(name in catalog[table_name] for table_name in candidate_tables):
                    add_error(
                        f"Unknown column '{column.name}' not found in any "
                        f"referenced table ({', '.join(sorted(set(candidate_tables)))})."
                    )

        return len(errors) == 0, errors

    def validate(self, sql: str) -> Tuple[bool, List[str], List[Dict[str, Any]]]:
        trace = []
        errors = []
        clean_sql = self._clean_sql(sql)

        parse_ok, ast_node, parse_err = self.parse(clean_sql)
        if not parse_ok:
            errors.append(parse_err)
            trace.append({"step": "SQLGlot AST Parsing", "status": "FAILED", "detail": parse_err})
            return False, errors, trace

        trace.append(
            {
                "step": "SQLGlot AST Parsing",
                "status": "PASSED",
                "detail": "Valid PostgreSQL AST generated.",
            }
        )

        ro_ok, ro_err = self.is_read_only(clean_sql, ast_node)
        if not ro_ok:
            errors.append(ro_err)
            trace.append({"step": "Read-Only Security Check", "status": "FAILED", "detail": ro_err})
            return False, errors, trace

        trace.append(
            {
                "step": "Read-Only Security Check",
                "status": "PASSED",
                "detail": "Strictly read-only SELECT confirmed.",
            }
        )

        schema_ok, schema_errs = self.check_schema(clean_sql, ast_node)
        if not schema_ok:
            errors.extend(schema_errs)
            trace.append(
                {
                    "step": "Schema & Ambiguity Check",
                    "status": "FAILED",
                    "detail": "; ".join(schema_errs),
                }
            )
            return False, errors, trace

        trace.append(
            {
                "step": "Schema & Ambiguity Check",
                "status": "PASSED",
                "detail": "All tables and column references verified.",
            }
        )
        return True, [], trace

    @staticmethod
    def _clean_sql(sql: str) -> str:
        s = sql.strip()
        s = re.sub(r"^```(?:sql|postgresql|postgres)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
        s = s.strip()
        if s.endswith(";"):
            s = s[:-1].strip()
        return s
