import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List

from config import settings
from db.executor import QueryExecutor

logger = logging.getLogger("speak2sql.schema_source")

SYSTEM_SCHEMAS_SQL = """
    n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg_%'
"""


class SchemaSourceError(RuntimeError):
    pass


class SchemaIntrospectionError(SchemaSourceError):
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
