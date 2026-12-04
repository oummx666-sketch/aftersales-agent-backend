from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "aftersales-agent-backend"
    app_env: str = "dev"
    debug: bool = True

    db_path: str = "data/aftersales.db"
    checkpoint_db_path: str = "data/checkpoints.db"
    policy_dir: str = "data/policies"
    trace_log_path: str = "data/logs/agent_calls.jsonl"

    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"

    agent_max_steps: int = 5
    tool_timeout_seconds: float = 8.0
    auto_refund_limit: float = 50.0

    def _resolve(self, raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p

    @property
    def resolved_db_path(self) -> Path:
        return self._resolve(self.db_path)

    @property
    def resolved_checkpoint_db_path(self) -> Path:
        return self._resolve(self.checkpoint_db_path)

    @property
    def resolved_policy_dir(self) -> Path:
        return self._resolve(self.policy_dir)

    @property
    def resolved_trace_log_path(self) -> Path:
        return self._resolve(self.trace_log_path)


settings = Settings()
