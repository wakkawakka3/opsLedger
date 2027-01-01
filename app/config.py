import os
import tempfile
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


def _default_database_url() -> str:
    if os.getenv("VERCEL") == "1":
        database_path = Path(tempfile.gettempdir()) / "opsledger.db"
    else:
        database_path = BASE_DIR / "data" / "opsledger.db"
    return f"sqlite:///{database_path.as_posix()}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_use_vertexai: bool = False
    gemini_input_cost_per_1m: float = 0.30
    gemini_output_cost_per_1m: float = 2.50

    retrieval_mode: str = "hybrid_rrf"  # keyword | hybrid_rrf

    database_url: str = Field(default_factory=_default_database_url)

    app_env: str = "development"
    log_level: str = "INFO"

    chaos_mode_default: bool = False
    chaos_max_retries: int = 3
    chaos_base_backoff_seconds: float = 0.25

    agent_max_steps: int = 8
    approval_token_ttl_minutes: int = 15
    allowed_origins: str = "*"

    policies_dir: Path = BASE_DIR / "app" / "policies"
    frontend_dir: Path = BASE_DIR / "frontend"

    @property
    def is_gemini_configured(self) -> bool:
        return bool(self.gemini_api_key and self.gemini_api_key.strip())


settings = Settings()
