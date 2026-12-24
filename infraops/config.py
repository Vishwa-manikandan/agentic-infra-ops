"""Deployment configuration, read once from the environment."""

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./data/infraops.db"
    public_url: str = "http://localhost:8080"
    setup_code: str = ""
    # Addresses of your reverse proxy, separated by commas. Only their X-Forwarded-For is believed.
    trusted_proxies: str = "127.0.0.1"

    prometheus_url: str = "http://localhost:9090"
    loki_url: str = "http://localhost:3100"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"
    ollama_embed_model: str = "nomic-embed-text"
    ollama_timeout_seconds: float = Field(default=180, gt=0)
    # tcp:// address of a restricted Docker API proxy, or unix:///var/run/docker.sock.
    # Empty turns off every action: the agent can then only advise.
    docker_host: str = ""

    # Slack-compatible incoming webhook. Empty turns notifications off.
    notify_webhook_url: str = ""

    session_days: int = Field(default=14, ge=1, le=90)
    recovery_timeout_seconds: int = Field(default=300, ge=60)

    @field_validator("public_url", "prometheus_url", "loki_url", "ollama_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")


@lru_cache
def get_config() -> Config:
    return Config()
