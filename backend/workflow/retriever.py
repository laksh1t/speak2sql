import logging
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

from config import settings
from db.extractor import schema_extractor

logger = logging.getLogger("speak2sql.retriever")


class SchemaRetriever:
    """Retrieves the most relevant tables for a question from a session catalogue."""

    def __init__(
        self,
        catalogue: Dict[str, Any],
        relationships: Optional[List[Dict[str, Any]]] = None,
        top_k: Optional[int] = None,
    ):
        self.top_k = top_k or settings.TOP_K
        self.cached_schema = catalogue or {}
        self.relationships = relationships or []
        self.embedding_matrix: Optional[np.ndarray] = None
        self.embedding_keys: List[str] = []
        self._embed_catalogue()

    def _embed_catalogue(self) -> None:
        keys = list(self.cached_schema.keys())
        if not keys:
            return

        docs = [self._build_doc(self.cached_schema[key]) for key in keys]
        vectors = schema_extractor.embed_many(docs)
        self.embedding_keys = keys
        self.embedding_matrix = np.asarray(vectors, dtype=np.float32)

    def _build_doc(self, table_info: Dict[str, Any]) -> str:
        name = table_info.get("qualified_name") or table_info["table_name"]
        desc = table_info.get("description", "")
        cols = ", ".join([f"{c['name']} ({c['type']})" for c in table_info.get("columns", [])])
        return f"Table {name}: {desc}. Columns: {cols}."

    def embed(self, question: str) -> List[float]:
        return schema_extractor.embed_text(question)

    def search(self, question: str, k: Optional[int] = None) -> List[Tuple[str, float]]:
        k = k or self.top_k
        if self.embedding_matrix is None or not self.embedding_keys:
            return []

        q_vec = np.asarray(self.embed(question), dtype=np.float32)
        scores = self.embedding_matrix @ q_vec
        order = np.argsort(-scores)[:k]
        return [(self.embedding_keys[i], float(scores[i])) for i in order]

    def expandFK(self, selected_tables: List[str]) -> List[str]:
        expanded: Set[str] = set(selected_tables)
        selected = set(selected_tables)
        for rel in self.relationships:
            child = rel["child_key"]
            parent = rel["parent_key"]
            if child in selected and parent in self.cached_schema:
                expanded.add(parent)
            if parent in selected and child in self.cached_schema:
                expanded.add(child)
        return sorted(expanded)

    def get_pruned_schema(self, question: str, k: Optional[int] = None) -> Dict[str, Any]:
        k = k or self.top_k
        top_k = self.search(question, k=k)
        initial = [t[0] for t in top_k]
        final = self.expandFK(initial)
        tables = {t: self.cached_schema[t] for t in final if t in self.cached_schema}
        return {
            "retrieved_tables": initial,
            "expanded_tables": final,
            "tables": tables,
        }

    def format_schema_for_prompt(self, pruned_schema: Dict[str, Any]) -> str:
        lines = []
        for key, info in pruned_schema.get("tables", {}).items():
            name = info.get("qualified_name", key)
            lines.append(f"Table: {name}")
            lines.append(f"  Description: {info.get('description', '')}")
            for col in info.get("columns", []):
                col_str = f"    - {col['name']} ({col['type']})"
                if col.get("description"):
                    col_str += f" - {col['description']}"
                if col.get("sample"):
                    col_str += f" [sample: {col['sample']}]"
                lines.append(col_str)
            if info.get("foreign_keys"):
                fks = [
                    f"{fk['column']} -> {fk['ref_table']}.{fk['ref_column']}"
                    for fk in info["foreign_keys"]
                ]
                lines.append(f"  Foreign Keys: {', '.join(fks)}")
            lines.append("")
        return "\n".join(lines).strip()
