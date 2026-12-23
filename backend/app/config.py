from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, read from environment variables (see .env.example)."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    # Postgres
    database_url: str = "postgresql+psycopg://aicad:aicad@postgres:5432/aicad"

    # Neo4j
    neo4j_uri: str = "bolt://neo4j:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "aicad-graph-123"

    # MinIO
    minio_endpoint: str = "http://minio:9000"
    minio_access_key: str = "aicad"
    minio_secret_key: str = "aicad-secret-123"
    minio_bucket: str = "cad-artifacts"

    # Ollama (runs on the host)
    ollama_base_url: str = "http://host.docker.internal:11434"
    planner_model: str = "qwen3:8b"
    worker_model: str = "qwen3:4b"
    embed_model: str = "nomic-embed-text"

    # LLM client
    llm_timeout_seconds: float = 120.0
    llm_max_retries: int = Field(default=2, ge=0)
    llm_temperature: float = 0.2
    llm_think_planner: bool = True
    llm_think_worker: bool = True

    # Planner
    planner_num_ctx: int = Field(default=12_288, ge=2048)
    planner_candidates_k: int = Field(default=10, ge=1, le=50)
    # Read timeout of one planner attempt; a full-design plan takes ~40 s on qwen3:8b, more on a cold model.
    planner_timeout_seconds: float = Field(default=180.0, gt=0)
    # Runtime orchestrator: read timeout of one agent step attempt (worker model), and of one cad-mcp
    # tool call (a full export with STEP/IGES round trip takes ~10-20 s).
    orchestrator_step_timeout_seconds: float = Field(default=180.0, gt=0)
    orchestrator_tool_timeout_seconds: float = Field(default=300.0, gt=0)
    orchestrator_step_num_ctx: int = Field(default=8192, ge=2048)

    # Rules
    rules_path: str = "/config/rules.yaml"

    # Comma-separated list of origins
    cors_origins: str = "http://localhost:5173"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def ollama_models(self) -> list[str]:
        return [self.planner_model, self.worker_model, self.embed_model]


@lru_cache
def get_settings() -> Settings:
    return Settings()
