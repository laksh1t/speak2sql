import logging
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional
from urllib.parse import quote_plus

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from config import settings
from db.executor import QueryExecutor
from workflow.schema_source import FromDatabase, SchemaIntrospectionError
from workflow.sessions import SessionStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("speak2sql.api")

session_store = SessionStore()


def api_error(status_code: int, code: str, message: str) -> None:
    raise HTTPException(status_code=status_code, detail={"code": code, "message": message})


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting speak2sql API...")
    session_store.start_sweeper()
    yield
    session_store.stop_sweeper()
    session_store.clear()
    logger.info("Shutting down speak2sql API.")


app = FastAPI(
    title=settings.APP_NAME,
    description="speak2sql: agentic natural language to SQL",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class DBConnectPayload(BaseModel):
    connection_string: Optional[str] = Field(None, description="Standard PostgreSQL connection URL")
    host: Optional[str] = None
    port: Optional[int] = 5432
    database: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    sslmode: Optional[str] = "require"
    label: Optional[str] = None

    def explicit_url(self) -> Optional[str]:
        if self.connection_string and self.connection_string.strip():
            return self.connection_string.strip()
        if not (self.host or self.database or self.username):
            return None
        if not (self.host and self.database and self.username):
            raise ValueError(
                "Either connection_string or (host, database, username) must be provided."
            )
        pwd = quote_plus(self.password) if self.password else ""
        auth = f"{self.username}:{pwd}@" if pwd else f"{self.username}@"
        ssl = f"?sslmode={self.sslmode}" if self.sslmode else ""
        return f"postgresql://{auth}{self.host}:{self.port or 5432}/{self.database}{ssl}"


def resolve_connect_url(payload: DBConnectPayload) -> str:
    try:
        url = payload.explicit_url()
    except ValueError as exc:
        api_error(422, "INVALID_CONNECTION_PAYLOAD", str(exc))

    if url is not None:
        return url
    if not settings.ALLOW_SERVER_DEFAULT_DB:
        api_error(
            400,
            "SERVER_DEFAULT_DB_DISABLED",
            "An explicit connection_string is required because ALLOW_SERVER_DEFAULT_DB is disabled.",
        )
    default_url = settings.DATABASE_URL.strip()
    if not default_url:
        api_error(400, "SERVER_DEFAULT_DB_NOT_CONFIGURED", "DATABASE_URL is not configured.")
    return default_url


def get_session_or_404(session_id: str):
    session = session_store.get(session_id)
    if session is None:
        api_error(404, "SESSION_NOT_FOUND", "Session not found or expired.")
    return session


def session_status(session) -> Dict[str, Any]:
    tables = list(session.catalogue.keys())
    return {
        "connected": True,
        "mode": "database",
        "engine": "PostgreSQL",
        "is_custom": True,
        "database": session.metadata.get("database", "connected"),
        "user": session.metadata.get("user", "user"),
        "version": session.metadata.get("version", "PostgreSQL"),
        "tables": tables,
        "total_indexed_tables": len(tables),
        "table_count": len(tables),
    }


@app.post("/api/db/test")
async def test_database_connection(payload: DBConnectPayload):
    if not settings.ENABLE_DB_CONNECT:
        api_error(403, "DB_CONNECT_DISABLED", "Database connections are disabled.")
    url = resolve_connect_url(payload)
    res = QueryExecutor.test_connection(url)
    if not res["success"]:
        api_error(400, "CONNECTION_FAILED", res.get("error", "Connection failed"))
    return res


@app.post("/api/db/connect")
async def connect_database(payload: DBConnectPayload):
    if not settings.ENABLE_DB_CONNECT:
        api_error(403, "DB_CONNECT_DISABLED", "Database connections are disabled.")
    url = resolve_connect_url(payload)
    info = QueryExecutor.test_connection(url)
    if not info["success"]:
        api_error(400, "CONNECTION_FAILED", info.get("error", "Connection failed"))

    executor = QueryExecutor(url)
    try:
        catalogue = await run_in_threadpool(FromDatabase(executor).build)
    except SchemaIntrospectionError as exc:
        api_error(400, "INTROSPECTION_FAILED", str(exc))
    except Exception as exc:
        api_error(500, "DB_CONNECT_FAILED", str(exc))

    if not catalogue.tables:
        api_error(400, "NO_TABLES_FOUND", "No user tables were found in the database.")

    session = session_store.create(
        mode="database",
        catalogue=catalogue.tables,
        relationships=catalogue.relationships,
        executor=executor,
        metadata={
            "database": info.get("database"),
            "user": info.get("user"),
            "version": info.get("version"),
        },
    )
    tables = list(catalogue.tables.keys())
    return {
        "session_id": session.session_id,
        "status": "connected",
        "database": info.get("database"),
        "user": info.get("user"),
        "version": info.get("version"),
        "indexed_tables": tables,
        "table_count": len(tables),
    }


@app.delete("/api/session/{session_id}")
async def delete_session(session_id: str):
    if not session_store.remove(session_id):
        api_error(404, "SESSION_NOT_FOUND", "Session not found or expired.")
    return {"status": "removed"}


@app.get("/api/db/status")
async def get_db_status(session_id: Optional[str] = Query(None, max_length=200)):
    session = session_store.get(session_id) if session_id else None
    if session is None:
        return {
            "connected": False,
            "mode": None,
            "engine": "PostgreSQL",
            "database": "not connected",
            "tables": [],
            "total_indexed_tables": 0,
            "table_count": 0,
        }
    return session_status(session)


@app.get("/api/schema")
async def get_schema(session_id: Optional[str] = Query(None, max_length=200)):
    if not session_id:
        return {
            "catalogue": {},
            "relationships": [],
            "total_tables": 0,
            "connected": False,
            "mode": None,
        }
    session = get_session_or_404(session_id)
    return {
        "catalogue": session.catalogue,
        "relationships": session.relationships,
        "total_tables": len(session.catalogue),
        "connected": True,
        "mode": session.mode,
    }


@app.get("/api/health")
async def health_check():
    return {
        "status": "online",
        "app_name": settings.APP_NAME,
        "database": {
            "connected": False,
            "status": "session-based",
            "database_engine": "PostgreSQL",
            "connect_enabled": settings.ENABLE_DB_CONNECT,
            "server_default_allowed": settings.ALLOW_SERVER_DEFAULT_DB,
            "default_database_configured": bool(settings.DATABASE_URL),
        },
    }


@app.get("/")
def root():
    return {"message": "speak2sql API is operational.", "docs_url": "/docs"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
