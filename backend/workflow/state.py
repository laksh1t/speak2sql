from typing import Any, Dict, List, Optional, TypedDict


class ValidationTraceStep(TypedDict):
    step: str
    status: str
    detail: str


class QueryState(TypedDict, total=False):
    question: str
    intent: str
    intent_hints: Dict[str, Any]
    schema_context: Dict[str, Any]
    sql: str
    is_valid: bool
    validation_errors: List[str]
    execution_status: str
    execution_error: Optional[str]
    execution_note: Optional[str]
    db_error: Optional[str]
    db_error_applied: bool
    rows: List[Dict[str, Any]]
    columns: List[str]
    row_count: int
    iteration: int
    max_iterations: int
    is_repaired: bool
    validation_trace: List[ValidationTraceStep]
    latency_ms: float
