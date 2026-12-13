"""Configuration settings loaded from environment / .env without exposing secrets."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CAPSTONE_ROOT = Path(__file__).resolve().parent.parent
DEV_SESSION_SECRET = "kenari-dev-session-secret-change-in-prod"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(CAPSTONE_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    sim_url: str = "http://localhost:8090"
    practice_mode: bool = True
    live_mode: bool = False

    llm_provider: str = "fallback"  # gemini | openai | fallback | mock
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    llm_base_url: str = "https://api.openai.com/v1"

    session_secret: str = DEV_SESSION_SECRET
    live_viewer_password: SecretStr = SecretStr("")
    live_planner_password: SecretStr = SecretStr("")
    live_approver_password: SecretStr = SecretStr("")
    db_path: str = str(CAPSTONE_ROOT / "planner.db")
    history_dir: str = str(CAPSTONE_ROOT / "factory-sim" / "history")

    ot_approval_threshold_rm: float = 360.0
    purchase_approval_threshold_rm: float = 20000.0
    fact_confidence_threshold: float = 0.7
    max_purchase_value_rm: float = 750000.0
    max_expedite_premium_rm: float = 35000.0

    sim_timeout_sec: float = 5.0
    llm_timeout_sec: float = 8.0
    replan_budget_sec: float = 20.0
    auto_cutoff_min_sec: float = 3.0
    auto_cutoff_pct: float = 0.10

    prompt_version: str = "extract_v1"
    schema_version: str = "1.0"
    extractor_version: str = "1.0"

    @model_validator(mode="after")
    def _enforce_live_mode(self) -> "Settings":
        if self.live_mode:
            self.practice_mode = False
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
