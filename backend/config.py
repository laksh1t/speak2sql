from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    APP_NAME: str = "speak2sql"

    GROQ_API_KEY: str = Field(default="", description="Groq API key for the LLM")
    GROQ_MODEL: str = Field(default="openai/gpt-oss-120b", description="LLM model name on Groq")
    GROQ_BASE_URL: str = Field(
        default="https://api.groq.com/openai/v1",
        description="Groq OpenAI-compatible API base URL",
    )

    DATABASE_URL: str = Field(default="", description="Main PostgreSQL connection URL")
    ENABLE_DB_CONNECT: bool = Field(
        default=True, description="Allow users to connect to their own PostgreSQL database"
    )
    ALLOW_SERVER_DEFAULT_DB: bool = Field(
        default=False, description="Allow /api/db/connect with an empty payload to use DATABASE_URL"
    )
    SESSION_TTL_SECONDS: int = Field(
        default=3600, description="Lifetime of an uploaded-schema or database session"
    )
    SESSION_SWEEP_INTERVAL_SECONDS: int = Field(
        default=60, description="Interval for the background session expiry sweep"
    )
    MAX_SESSIONS: int = Field(default=100, description="Maximum number of concurrent sessions")
    MAX_DDL_BYTES: int = Field(
        default=1_000_000, description="Maximum accepted DDL upload size in bytes"
    )
    MAX_DDL_TABLES: int = Field(
        default=200, description="Maximum number of tables parsed from uploaded DDL"
    )
    INCLUDE_SAMPLE_VALUES: bool = Field(
        default=False, description="Sample column values during introspection (expensive)"
    )
    EMBEDDING_MODEL_NAME: str = Field(
        default="sentence-transformers/all-MiniLM-L6-v2", description="FastEmbed embedding model"
    )
    TOP_K: int = Field(default=3, description="Top-k tables retrieved")
    STATEMENT_TIMEOUT_MS: int = Field(default=5000, description="Statement timeout in ms")
    INTERNAL_TIMEOUT_MS: int = Field(
        default=30000, description="Statement timeout for internal metadata queries"
    )
    ROW_LIMIT: int = Field(default=100, description="Max rows returned")
    MAX_ITERATIONS: int = Field(default=3, description="Max repair loop iterations")
    MAX_DB_ERROR_CHARS: int = Field(
        default=2000, description="Maximum length of the optional database error text"
    )

    model_config = SettingsConfigDict(
        env_file=[str(BASE_DIR / ".env"), str(BASE_DIR.parent / ".env")],
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
