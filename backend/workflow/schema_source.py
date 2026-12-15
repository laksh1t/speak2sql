import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp

from config import settings
from db.executor import QueryExecutor

logger = logging.getLogger("speak2sql.schema_source")

ALLOWED_DIALECTS = {"postgres", "mysql", "sqlite"}

SYSTEM_SCHEMAS_SQL = """
    n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg_%'
"""

_IDENT = r'(?:"[^"]+"|`[^`]+`|[A-Za-z_][\w$]*)'
_QUALIFIED = rf"{_IDENT}(?:\s*\.\s*{_IDENT})?"

_CREATE_TABLE_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|UNLOGGED|VIRTUAL)\s+)?TABLE\b",
    re.IGNORECASE,
)
_ALTER_TABLE_FK_RE = re.compile(
    r"^\s*ALTER\s+TABLE\b[\s\S]*\bADD\s+(?:CONSTRAINT\b|FOREIGN\s+KEY\b)",
    re.IGNORECASE,
)
_COPY_STDIN_RE = re.compile(r"^\s*COPY\b[\s\S]*\bFROM\s+stdin\b", re.IGNORECASE)

_PARTITION_OF_RE = re.compile(
    rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<child>{_QUALIFIED})"
    rf"\s+PARTITION\s+OF\s+(?P<parent>{_QUALIFIED})",
    re.IGNORECASE,
)
_ATTACH_PARTITION_RE = re.compile(
    rf"ALTER\s+TABLE\s+(?:ONLY\s+|IF\s+EXISTS\s+)?(?P<parent>{_QUALIFIED})"
    rf"\s+ATTACH\s+PARTITION\s+(?P<child>{_QUALIFIED})",
    re.IGNORECASE,
)
_INHERITS_RE = re.compile(
    rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<child>{_QUALIFIED})"
    rf"[\s\S]*?\bINHERITS\s*\(\s*(?P<parents>{_QUALIFIED}(?:\s*,\s*{_QUALIFIED})*)\s*\)",
    re.IGNORECASE,
)
_CREATE_TABLE_LABEL_RE = re.compile(
    rf"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|UNLOGGED|VIRTUAL)\s+)?"
    rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_QUALIFIED})",
    re.IGNORECASE,
)
_ALTER_TABLE_LABEL_RE = re.compile(
    rf"ALTER\s+TABLE\s+(?:ONLY\s+|IF\s+EXISTS\s+)?(?P<name>{_QUALIFIED})",
    re.IGNORECASE,
)
_MYSQL_TABLE_OPTIONS_RE = re.compile(
    r"(\n?\))\s*(?:ENGINE|AUTO_INCREMENT|DEFAULT\s+CHARSET|DEFAULT\s+COLLATE|CHARSET|"
    r"COLLATE|ROW_FORMAT|COMMENT|KEY_BLOCK_SIZE|TABLESPACE|AVG_ROW_LENGTH|MAX_ROWS|"
    r"MIN_ROWS|PACK_KEYS|CHECKSUM|DELAY_KEY_WRITE|STATS_[A-Z_]+|PASSWORD|CONNECTION|"
    r"INSERT_METHOD|UNION|DATA\s+DIRECTORY|INDEX\s+DIRECTORY)\b[\s\S]*$",
    re.IGNORECASE,
)


def _split_qualified_ref(ref: str) -> Tuple[str, str]:
    parts = re.split(r"\s*\.\s*", ref.strip())
    cleaned = [part.strip().strip('"`') for part in parts]
    if len(cleaned) == 1:
        return "public", cleaned[0]
    return cleaned[-2], cleaned[-1]


def _split_ddl_statements(ddl: str) -> List[str]:
    """Splits DDL on semicolons while respecting quotes and skipping COPY data."""
    statements: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(ddl)
    quote: Optional[str] = None
    dollar: Optional[str] = None
    copy_mode = False

    while i < n:
        if copy_mode:
            line_end = ddl.find("\n", i)
            if line_end == -1:
                line_end = n
            if ddl[i:line_end].strip() == "\\.":
                copy_mode = False
            i = line_end + 1 if line_end < n else n
            continue

        ch = ddl[i]
        if dollar:
            if ddl.startswith(dollar, i):
                buf.append(dollar)
                i += len(dollar)
                dollar = None
                continue
            buf.append(ch)
            i += 1
            continue

        if quote:
            if ch == "\\" and quote in ("'", '"') and i + 1 < n:
                buf.append(ch)
                buf.append(ddl[i + 1])
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and ddl[i + 1] == quote:
                    buf.append(ch)
                    buf.append(ch)
                    i += 2
                    continue
                quote = None
            buf.append(ch)
            i += 1
            continue

        if ch == "-" and i + 1 < n and ddl[i + 1] == "-":
            line_end = ddl.find("\n", i)
            i = n if line_end == -1 else line_end + 1
            buf.append("\n")
            continue

        if ch == "/" and i + 1 < n and ddl[i + 1] == "*":
            end = ddl.find("*/", i + 2)
            i = n if end == -1 else end + 2
            buf.append(" ")
            continue

        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue

        if ch == "$":
            match = re.match(r"\$[A-Za-z_0-9]*\$", ddl[i:])
            if match:
                dollar = match.group(0)
                buf.append(dollar)
                i += len(dollar)
                continue

        if ch == ";":
            statement = "".join(buf)
            buf = []
            statements.append(statement)
            if _COPY_STDIN_RE.search(statement):
                copy_mode = True
                line_end = ddl.find("\n", i)
                i = n if line_end == -1 else line_end + 1
            else:
                i += 1
            continue

        buf.append(ch)
        i += 1

    trailing = "".join(buf)
    if trailing.strip():
        statements.append(trailing)
    return statements


def _statement_label(statement: str) -> str:
    compact = re.sub(r"\s+", " ", statement.strip())
    match = _CREATE_TABLE_LABEL_RE.match(compact)
    if match:
        return f"CREATE TABLE {match.group('name')}"
    match = _ALTER_TABLE_LABEL_RE.match(compact)
    if match:
        return f"ALTER TABLE {match.group('name')}"
    return compact[:80]


def _contains_table_create(statements: List[Any]) -> bool:
    for statement in statements:
        if statement is None:
            continue
        for create in statement.find_all(exp.Create):
            if str(create.args.get("kind") or "").upper() != "TABLE":
                continue
            table = create.this
            if isinstance(table, exp.Schema):
                table = table.this
            if isinstance(table, exp.Table) and table.name:
                return True
    return False


def _strip_mysql_table_options(statement: str) -> str:
    return _MYSQL_TABLE_OPTIONS_RE.sub(r"\1", statement)


class SchemaSourceError(RuntimeError):
    pass


class SchemaIntrospectionError(SchemaSourceError):
    pass


class SchemaParseError(ValueError):
    pass


class SchemaLimitError(ValueError):
    pass


def table_key(schema: str, table_name: str) -> str:
    """Public tables use their bare name; other schemas are qualified."""
    return table_name if schema == "public" else f"{schema}.{table_name}"


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class Catalog:
    tables: Dict[str, Any] = field(default_factory=dict)
    relationships: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


class FromDatabase:
    """Builds a catalogue from PostgreSQL system catalogs."""

    def __init__(self, executor: QueryExecutor):
        self.executor = executor

    def build(self) -> Catalog:
        tables_res = self.executor.execute_internal(f"""
            SELECT n.nspname AS schema, c.relname AS table_name,
                   pg_catalog.obj_description(c.oid, 'pg_class') AS description
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
              AND {SYSTEM_SCHEMAS_SQL}
            ORDER BY n.nspname, c.relname;
        """)
        if tables_res.get("status") != "SUCCESS":
            raise SchemaIntrospectionError(f"Table introspection failed: {tables_res.get('error')}")

        columns_res = self.executor.execute_internal(f"""
            SELECT n.nspname AS schema, c.relname AS table_name,
                   a.attname AS column_name,
                   pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                   NOT a.attnotnull AS is_nullable,
                   pg_catalog.col_description(c.oid, a.attnum) AS description
            FROM pg_catalog.pg_attribute a
            JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
              AND a.attnum > 0
              AND NOT a.attisdropped
              AND {SYSTEM_SCHEMAS_SQL}
            ORDER BY n.nspname, c.relname, a.attnum;
        """)

        pk_res = self.executor.execute_internal(f"""
            SELECT n.nspname AS schema, c.relname AS table_name, a.attname AS pk_column
            FROM pg_catalog.pg_constraint con
            JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a
                ON a.attrelid = c.oid AND a.attnum = ANY(con.conkey)
            WHERE con.contype = 'p'
              AND {SYSTEM_SCHEMAS_SQL}
            ORDER BY n.nspname, c.relname, a.attnum;
        """)

        fk_res = self.executor.execute_internal(f"""
            SELECT cn.nspname AS child_schema, cc.relname AS child_table,
                   ca.attname AS fk_column,
                   pn.nspname AS parent_schema, pc.relname AS parent_table,
                   pa.attname AS pk_column
            FROM pg_catalog.pg_constraint con
            JOIN pg_catalog.pg_class cc ON cc.oid = con.conrelid
            JOIN pg_catalog.pg_namespace cn ON cn.oid = cc.relnamespace
            JOIN pg_catalog.pg_class pc ON pc.oid = con.confrelid
            JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
            JOIN LATERAL generate_subscripts(con.conkey, 1) AS s(idx) ON true
            JOIN pg_catalog.pg_attribute ca
                ON ca.attrelid = cc.oid AND ca.attnum = con.conkey[s.idx]
            JOIN pg_catalog.pg_attribute pa
                ON pa.attrelid = pc.oid AND pa.attnum = con.confkey[s.idx]
            WHERE con.contype = 'f'
              AND {SYSTEM_SCHEMAS_SQL}
            ORDER BY cn.nspname, cc.relname, s.idx;
        """)

        for res, label in (
            (columns_res, "columns"),
            (pk_res, "primary keys"),
            (fk_res, "foreign keys"),
        ):
            if res.get("status") != "SUCCESS":
                logger.warning(f"{label} introspection failed: {res.get('error')}")

        tables: Dict[str, Any] = {}
        for row in tables_res.get("rows", []):
            schema = row["schema"]
            name = row["table_name"]
            key = table_key(schema, name)
            tables[key] = {
                "table_name": name,
                "schema": schema,
                "qualified_name": f"{schema}.{name}",
                "description": row.get("description")
                or f"Relational entity '{key}' in connected database",
                "columns": [],
                "primary_keys": [],
                "foreign_keys": [],
            }

        for row in columns_res.get("rows", []):
            key = table_key(row["schema"], row["table_name"])
            if key not in tables:
                continue
            tables[key]["columns"].append(
                {
                    "name": row["column_name"],
                    "type": row["data_type"],
                    "nullable": bool(row["is_nullable"]),
                    "description": row.get("description")
                    or f"Column {row['column_name']} ({row['data_type']})",
                    "sample": None,
                }
            )

        for row in pk_res.get("rows", []):
            key = table_key(row["schema"], row["table_name"])
            if key in tables:
                tables[key]["primary_keys"].append(row["pk_column"])

        relationships: List[Dict[str, Any]] = []
        for row in fk_res.get("rows", []):
            child_key = table_key(row["child_schema"], row["child_table"])
            parent_key = table_key(row["parent_schema"], row["parent_table"])
            rel = {
                "child_key": child_key,
                "child_schema": row["child_schema"],
                "child_table": row["child_table"],
                "fk_column": row["fk_column"],
                "parent_key": parent_key,
                "parent_schema": row["parent_schema"],
                "parent_table": row["parent_table"],
                "pk_column": row["pk_column"],
            }
            relationships.append(rel)
            if child_key in tables:
                tables[child_key]["foreign_keys"].append(
                    {
                        "column": row["fk_column"],
                        "ref_table": parent_key,
                        "ref_column": row["pk_column"],
                    }
                )

        if settings.INCLUDE_SAMPLE_VALUES:
            self._attach_sample_values(tables)

        return Catalog(tables=tables, relationships=relationships)

    def _attach_sample_values(self, tables: Dict[str, Any]) -> None:
        for info in tables.values():
            schema = info["schema"]
            table = info["table_name"]
            sample_res = self.executor.execute_internal(
                f"SELECT * FROM {quote_ident(schema)}.{quote_ident(table)} LIMIT 1;"
            )
            if sample_res.get("status") != "SUCCESS" or not sample_res.get("rows"):
                continue
            first_row = sample_res["rows"][0]
            for col in info["columns"]:
                value = first_row.get(col["name"])
                if value is not None:
                    col["sample"] = str(value)[:50]


@dataclass
class _ForeignKeySpec:
    child_key: str
    child_schema: str
    child_table: str
    child_columns: List[str]
    parent_key: str
    parent_schema: str
    parent_table: str
    parent_columns: List[str]


class FromDDL:
    """Parses CREATE TABLE and ALTER TABLE foreign-key DDL without executing it."""

    def __init__(
        self,
        ddl: str,
        dialect: str,
        max_bytes: Optional[int] = None,
        max_tables: Optional[int] = None,
    ):
        self.ddl = ddl or ""
        self.dialect = (dialect or "").strip().lower()
        self.max_bytes = max_bytes if max_bytes is not None else settings.MAX_DDL_BYTES
        self.max_tables = max_tables if max_tables is not None else settings.MAX_DDL_TABLES

    def build(self) -> Catalog:
        if self.dialect not in ALLOWED_DIALECTS:
            raise SchemaParseError(
                f"Unsupported dialect '{self.dialect}'. Use one of: "
                f"{', '.join(sorted(ALLOWED_DIALECTS))}."
            )
        if len(self.ddl.encode("utf-8")) > self.max_bytes:
            raise SchemaLimitError(f"DDL exceeds the maximum size of {self.max_bytes} bytes.")

        raw_statements = _split_ddl_statements(self.ddl)
        partition_parents = self._partition_parents(raw_statements)

        statements: List[Any] = []
        skipped: List[Tuple[str, str]] = []
        for raw_statement in raw_statements:
            is_create = bool(_CREATE_TABLE_RE.match(raw_statement))
            is_alter_fk = bool(_ALTER_TABLE_FK_RE.match(raw_statement))
            if not (is_create or is_alter_fk):
                continue
            try:
                parsed = self._parse_statement(raw_statement)
            except Exception as exc:
                skipped.append(
                    (_statement_label(raw_statement), str(exc).splitlines()[0][:200])
                )
                continue
            if is_create and not _contains_table_create(parsed):
                skipped.append(
                    (
                        _statement_label(raw_statement),
                        "statement did not parse into a CREATE TABLE",
                    )
                )
                continue
            statements.extend(parsed)

        tables: Dict[str, Any] = {}
        fk_specs: List[_ForeignKeySpec] = []

        for statement in statements:
            if statement is None:
                continue
            for create in statement.find_all(exp.Create):
                if str(create.args.get("kind") or "").upper() != "TABLE":
                    continue
                table = self._unwrap_table(create.this)
                if table is None or not table.name:
                    continue
                schema = table.db or "public"
                name = table.name
                key = table_key(schema, name)
                if key in tables:
                    continue

                table_info = {
                    "table_name": name,
                    "schema": schema,
                    "qualified_name": f"{schema}.{name}",
                    "description": f"Relational entity '{key}' from uploaded DDL",
                    "columns": [],
                    "primary_keys": [],
                    "foreign_keys": [],
                }

                for column in create.find_all(exp.ColumnDef):
                    col_info = self._column_info(column)
                    table_info["columns"].append(col_info)
                    if col_info["primary_key"]:
                        table_info["primary_keys"].append(col_info["name"])
                    reference = column.find(exp.Reference)
                    if reference is not None:
                        parent = self._unwrap_table(reference.this)
                        if parent is not None and parent.name:
                            parent_schema, parent_name = parent.db or "public", parent.name
                            fk_specs.append(
                                _ForeignKeySpec(
                                    child_key=key,
                                    child_schema=schema,
                                    child_table=name,
                                    child_columns=[col_info["name"]],
                                    parent_key=table_key(parent_schema, parent_name),
                                    parent_schema=parent_schema,
                                    parent_table=parent_name,
                                    parent_columns=self._reference_columns(reference),
                                )
                            )

                for primary_key in create.find_all(exp.PrimaryKey):
                    for column in primary_key.expressions:
                        if column.name and column.name not in table_info["primary_keys"]:
                            table_info["primary_keys"].append(column.name)

                for foreign_key in create.find_all(exp.ForeignKey):
                    spec = self._foreign_key_spec(foreign_key, key, schema, name)
                    if spec is not None:
                        fk_specs.append(spec)

                for col_info in table_info["columns"]:
                    col_info.pop("primary_key", None)

                tables[key] = table_info

            for alter in statement.find_all(exp.Alter):
                child = self._unwrap_table(alter.this)
                if child is None or not child.name:
                    continue
                child_schema, child_name = child.db or "public", child.name
                child_key = table_key(child_schema, child_name)
                for foreign_key in alter.find_all(exp.ForeignKey):
                    spec = self._foreign_key_spec(foreign_key, child_key, child_schema, child_name)
                    if spec is not None:
                        fk_specs.append(spec)

        parent_lookup = {key.lower(): key for key in tables}
        collapsed_children: List[str] = []
        for child_key, (parent_key, _parent_schema, _parent_table) in partition_parents.items():
            actual_child = next(
                (key for key in tables if key.lower() == child_key), None
            )
            actual_parent = parent_lookup.get(parent_key.lower())
            if actual_child is None or actual_parent is None or actual_child == actual_parent:
                continue
            collapsed_children.append(actual_child)

        for child in collapsed_children:
            tables.pop(child, None)

        for spec in fk_specs:
            target = partition_parents.get(spec.child_key.lower())
            if target is None:
                continue
            parent_key, parent_schema, parent_table = target
            actual_parent = parent_lookup.get(parent_key.lower())
            if actual_parent is not None and actual_parent != spec.child_key:
                spec.child_key = actual_parent
                spec.child_schema = parent_schema
                spec.child_table = parent_table

        if len(tables) > self.max_tables:
            raise SchemaLimitError(f"DDL contains more than {self.max_tables} tables.")

        warnings: List[str] = []
        if skipped:
            details = "; ".join(f"{name}: {reason}" for name, reason in skipped)
            warnings.append(f"{len(skipped)} statements skipped: {details}")
        if not tables and skipped:
            raise SchemaParseError(warnings[0])

        relationships = self._resolve_relationships(tables, fk_specs)
        return Catalog(tables=tables, relationships=relationships, warnings=warnings)

    def _parse_statement(self, statement: str) -> List[Any]:
        is_create = bool(_CREATE_TABLE_RE.match(statement))
        candidates = [statement]
        if self.dialect == "postgres" and re.search(r"\bVIRTUAL\b", statement, re.IGNORECASE):
            candidates.append(re.sub(r"\bVIRTUAL\b", "STORED", statement, flags=re.IGNORECASE))
        if self.dialect == "mysql":
            sanitized = _strip_mysql_table_options(statement)
            if sanitized != statement:
                candidates.append(sanitized)

        last_error: Optional[Exception] = None
        for candidate in candidates:
            try:
                parsed = sqlglot.parse(candidate, read=self.dialect)
            except Exception as exc:
                last_error = exc
                continue
            if is_create and not _contains_table_create(parsed):
                last_error = ValueError("statement did not parse into a CREATE TABLE")
                continue
            return parsed

        if last_error is not None:
            raise last_error
        return []

    def _partition_parents(
        self, statements: List[str]
    ) -> Dict[str, Tuple[str, str, str]]:
        mapping: Dict[str, Tuple[str, str, str]] = {}

        def add(child_ref: str, parent_ref: str) -> None:
            child_schema, child_name = _split_qualified_ref(child_ref)
            parent_schema, parent_name = _split_qualified_ref(parent_ref)
            child_key = table_key(child_schema, child_name)
            parent_key = table_key(parent_schema, parent_name)
            mapping.setdefault(child_key.lower(), (parent_key, parent_schema, parent_name))

        for statement in statements:
            stripped = statement.strip()
            for regex in (_PARTITION_OF_RE, _ATTACH_PARTITION_RE):
                match = regex.match(stripped)
                if match:
                    add(match.group("child"), match.group("parent"))
            match = _INHERITS_RE.match(stripped)
            if match and match.group("parents"):
                first_parent = re.split(r"\s*,\s*", match.group("parents"))[0]
                add(match.group("child"), first_parent)
        return mapping

    def _column_info(self, column: exp.ColumnDef) -> Dict[str, Any]:
        kind = column.args.get("kind")
        data_type = kind.sql(dialect=self.dialect) if kind is not None else "UNKNOWN"
        primary_key = bool(
            column.find(exp.PrimaryKeyColumnConstraint) or column.find(exp.PrimaryKey)
        )
        return {
            "name": column.name,
            "type": data_type,
            "nullable": not bool(column.find(exp.NotNullColumnConstraint)),
            "description": f"Column {column.name} ({data_type})",
            "sample": None,
            "primary_key": primary_key,
        }

    @staticmethod
    def _unwrap_table(node: Any) -> Optional[exp.Table]:
        if isinstance(node, exp.Schema):
            node = node.this
        return node if isinstance(node, exp.Table) else None

    @staticmethod
    def _reference_columns(reference: exp.Reference) -> List[str]:
        target = reference.this
        if isinstance(target, exp.Schema):
            return [column.name for column in target.expressions if column.name]
        return []

    def _foreign_key_spec(
        self,
        foreign_key: exp.ForeignKey,
        child_key: str,
        child_schema: str,
        child_table: str,
    ) -> Optional[_ForeignKeySpec]:
        reference = foreign_key.find(exp.Reference)
        if reference is None:
            return None
        parent = self._unwrap_table(reference.this)
        if parent is None or not parent.name:
            return None
        parent_schema, parent_name = parent.db or "public", parent.name
        return _ForeignKeySpec(
            child_key=child_key,
            child_schema=child_schema,
            child_table=child_table,
            child_columns=[column.name for column in foreign_key.expressions if column.name],
            parent_key=table_key(parent_schema, parent_name),
            parent_schema=parent_schema,
            parent_table=parent_name,
            parent_columns=self._reference_columns(reference),
        )

    @staticmethod
    def _resolve_relationships(
        tables: Dict[str, Any], specs: List[_ForeignKeySpec]
    ) -> List[Dict[str, Any]]:
        relationships: List[Dict[str, Any]] = []
        seen = set()
        for spec in specs:
            if not spec.child_columns:
                continue
            parent_columns = list(spec.parent_columns)
            parent_info = tables.get(spec.parent_key)
            if not parent_columns and parent_info:
                parent_columns = list(parent_info.get("primary_keys", []))
            if len(parent_columns) == 1 and len(spec.child_columns) > 1:
                parent_columns = parent_columns * len(spec.child_columns)
            if len(parent_columns) != len(spec.child_columns):
                continue

            for child_column, parent_column in zip(spec.child_columns, parent_columns):
                signature = (spec.child_key, child_column, spec.parent_key, parent_column)
                if signature in seen:
                    continue
                seen.add(signature)
                relationships.append(
                    {
                        "child_key": spec.child_key,
                        "child_schema": spec.child_schema,
                        "child_table": spec.child_table,
                        "fk_column": child_column,
                        "parent_key": spec.parent_key,
                        "parent_schema": spec.parent_schema,
                        "parent_table": spec.parent_table,
                        "pk_column": parent_column,
                    }
                )
                child_info = tables.get(spec.child_key)
                if child_info is not None:
                    child_info["foreign_keys"].append(
                        {
                            "column": child_column,
                            "ref_table": spec.parent_key,
                            "ref_column": parent_column,
                        }
                    )
        return relationships
