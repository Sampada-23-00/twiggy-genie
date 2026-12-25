"""Runtime settings, read from environment variables (or a .env file)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    # Postgres in production, e.g. postgresql+psycopg://user:pass@host/db?sslmode=require
    # Falls back to a local SQLite file so the project runs with zero setup.
    database_url: str = f"sqlite:///{(ROOT / 'twiggy.db').as_posix()}"
    public_url: str = "http://localhost:8000"
    data_dir: Path = ROOT / "data"

    # Auth
    token_ttl_hours: int = 24 * 30

    # Ordering rules
    confirmation_ttl_seconds: int = 300  # preview_order confirmation id lifetime
    high_value_threshold: int = 2000  # rupees; above this place_order needs a second, explicit ack
    delivery_fee: int = 30
    platform_fee: int = 5
    max_quantity_per_item: int = 20
    enforce_open_hours: bool = False  # is_open is always enforced; open_hours (IST) only when true

    # Order-status simulator: how many real seconds one simulated minute takes.
    sim_seconds_per_minute: float = 6.0

    # Delivery ETA model
    rider_speed_kmph: float = 20.0
    pickup_buffer_minutes: int = 5

    # LLM for Genie (any OpenAI-compatible endpoint: Groq, Gemini, OpenRouter...).
    # Empty api key -> Genie uses its deterministic rule-based planner.
    llm_api_key: str = ""
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "llama-3.3-70b-versatile"
    llm_input_cost_per_mtok: float = 0.59
    llm_output_cost_per_mtok: float = 0.79

    # Where Genie reaches the MCP server (itself, by default).
    mcp_url: str = ""

    @property
    def mcp_endpoint(self) -> str:
        return self.mcp_url or f"{self.public_url.rstrip('/')}/mcp"


@lru_cache
def get_settings() -> Settings:
    return Settings()
