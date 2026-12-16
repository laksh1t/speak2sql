import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from langgraph.graph import END, StateGraph

from config import settings
from workflow.agents import LLMUnavailableError, intent_agent, sql_generator
from workflow.state import QueryState

logger = logging.getLogger("speak2sql.graph")


@dataclass
class WorkflowAgents:
    intent: Any
    generator: Any


def default_agents() -> WorkflowAgents:
    return WorkflowAgents(
        intent=intent_agent,
        generator=sql_generator,
    )


def build_workflow(session: Any, agents: Optional[WorkflowAgents] = None):
    agents = agents or default_agents()
    retriever = session.retriever

    def intent_node(state: QueryState) -> Dict[str, Any]:
        question = state.get("question", "")
        intent, hints = agents.intent.classify(question)
        trace = [
            {
                "step": "Intent Classification",
                "status": "PASSED" if intent != "unsupported" else "FAILED",
                "detail": f"Goal identified as '{intent.upper()}'.",
            }
        ]
        if intent == "unsupported":
            trace.append(
                {
                    "step": "Intent Filter",
                    "status": "FAILED",
                    "detail": (
                        "Question classified as UNSUPPORTED or non-analytical. "
                        "SQL generation skipped."
                    ),
                }
            )
            return {
                "intent": intent,
                "intent_hints": hints,
                "validation_trace": trace,
            }

        return {
            "intent": intent,
            "intent_hints": hints,
            "validation_trace": trace,
        }

    def retrieval_node(state: QueryState) -> Dict[str, Any]:
        question = state.get("question", "")
        pruned = retriever.get_pruned_schema(question, k=settings.TOP_K)

        retrieved = ", ".join(pruned.get("retrieved_tables", []))
        expanded = ", ".join(pruned.get("expanded_tables", []))
        detail = f"Top-k tables: [{retrieved}]. Foreign-key expanded to: [{expanded}]."

        trace = state.get("validation_trace", [])
        trace.append({"step": "Contextual Schema Retrieval", "status": "PASSED", "detail": detail})

        return {
            "schema_context": pruned,
            "validation_trace": trace,
        }

    def generator_node(state: QueryState) -> Dict[str, Any]:
        question = state.get("question", "")
        intent = state.get("intent", "filter")
        hints = state.get("intent_hints", {})
        schema_ctx = state.get("schema_context", {})
        formatted_schema = retriever.format_schema_for_prompt(schema_ctx)

        sql = agents.generator.generate(question, intent, hints, formatted_schema)
        trace = state.get("validation_trace", [])
        trace.append(
            {
                "step": "SQL Candidate Generation",
                "status": "PASSED",
                "detail": "SQL preview synthesized from the retrieved schema.",
            }
        )
        return {"sql": sql, "validation_trace": trace}

    def response_node(state: QueryState) -> Dict[str, Any]:
        if state.get("intent") == "unsupported":
            return {
                "sql": "",
                "execution_status": "SKIPPED",
                "execution_note": "Question classified as unsupported; SQL generation skipped.",
            }

        return {
            "execution_status": "SKIPPED",
            "execution_note": (
                "SQL preview generated; validation and execution are not enabled yet."
            ),
        }

    def route_after_intent(state: QueryState) -> str:
        if state.get("intent") == "unsupported":
            return "response_node"
        return "retrieval_node"

    builder = StateGraph(QueryState)
    builder.add_node("intent_node", intent_node)
    builder.add_node("retrieval_node", retrieval_node)
    builder.add_node("generator_node", generator_node)
    builder.add_node("response_node", response_node)

    builder.set_entry_point("intent_node")
    builder.add_conditional_edges("intent_node", route_after_intent)
    builder.add_edge("retrieval_node", "generator_node")
    builder.add_edge("generator_node", "response_node")
    builder.add_edge("response_node", END)

    return builder.compile()


class QueryService:
    def __init__(self, agents: Optional[WorkflowAgents] = None):
        self.agents = agents

    def handle(self, session: Any, question: str) -> Dict[str, Any]:
        start = time.perf_counter()
        initial_state = {
            "question": question.strip(),
            "sql": "",
            "execution_status": "PENDING",
            "execution_error": None,
            "execution_note": None,
            "validation_trace": [],
        }
        workflow = build_workflow(session, self.agents)
        try:
            final_state = workflow.invoke(initial_state)
        except LLMUnavailableError:
            raise
        except Exception as e:
            final_state = dict(initial_state)
            final_state["execution_status"] = "ERROR"
            final_state["execution_error"] = str(e)

        final_state["latency_ms"] = round((time.perf_counter() - start) * 1000.0, 2)
        return {
            "question": final_state.get("question", ""),
            "mode": session.mode,
            "intent": final_state.get("intent", "lookup"),
            "sql": final_state.get("sql", ""),
            "validation_trace": final_state.get("validation_trace", []),
            "execution_status": final_state.get("execution_status", "SKIPPED"),
            "execution_error": final_state.get("execution_error"),
            "execution_note": final_state.get("execution_note"),
            "latency_ms": final_state.get("latency_ms", 0.0),
        }
