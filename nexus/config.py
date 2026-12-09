"""Configuration management for NexusAgent."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


BASE_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(env_path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from a .env file into os.environ if not already set."""
    path = env_path or (BASE_DIR / ".env")
    loaded: dict[str, str] = {}
    if not path.exists():
        return loaded
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            loaded[key] = val
            os.environ.setdefault(key, val)
    return loaded


@dataclass
class NexusConfig:
    """Centralized runtime configuration, synced with env and persisted settings."""

    provider: str = "auto"
    model: str = ""
    gemini_api_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    anthropic_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"
    access_token: str = ""

    workspace_dir: Path = field(default_factory=lambda: BASE_DIR / "workspace")
    db_path: Path = field(default_factory=lambda: BASE_DIR / "data" / "nexus.db")
    safety_mode: str = "confirm_destructive"  # auto | confirm_destructive | strict
    host: str = "127.0.0.1"
    port: int = 8765
    allowed_origin: str = ""
    max_steps: int = 18
    command_timeout_sec: int = 45

    github_token: str = ""
    slack_webhook_url: str = ""
    discord_webhook_url: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "NexusConfig":
        """Build configuration from .env and environment variables."""
        load_dotenv(env_path)
        cfg = cls(
            provider=os.getenv("NEXUS_PROVIDER", "auto").strip().lower() or "auto",
            model=os.getenv("NEXUS_MODEL", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip(),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip(),
            access_token=os.getenv("NEXUS_ACCESS_TOKEN", "").strip(),
            workspace_dir=Path(os.getenv("NEXUS_WORKSPACE", str(BASE_DIR / "workspace"))).resolve(),
            db_path=Path(os.getenv("NEXUS_DB_PATH", str(BASE_DIR / "data" / "nexus.db"))).resolve(),
            safety_mode=os.getenv("NEXUS_SAFETY_MODE", "confirm_destructive").strip().lower(),
            host=os.getenv("NEXUS_HOST", "0.0.0.0" if os.getenv("PORT") else "127.0.0.1").strip(),
            port=int(os.getenv("PORT") or os.getenv("NEXUS_PORT", "8765")),
            allowed_origin=cls._https_origin(os.getenv("NEXUS_ALLOWED_ORIGIN", "")),
            max_steps=int(os.getenv("NEXUS_MAX_STEPS", "18")),
            command_timeout_sec=int(os.getenv("NEXUS_COMMAND_TIMEOUT", "45")),
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            slack_webhook_url=os.getenv("SLACK_WEBHOOK_URL", "").strip(),
            discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
            smtp_host=os.getenv("SMTP_HOST", "").strip(),
            smtp_port=int(os.getenv("SMTP_PORT", "587")),
            smtp_user=os.getenv("SMTP_USER", "").strip(),
            smtp_pass=os.getenv("SMTP_PASS", "").strip(),
            smtp_from=os.getenv("SMTP_FROM", "").strip(),
        )
        cfg.ensure_dirs()
        return cfg

    @staticmethod
    def _https_origin(value: str) -> str:
        """Validate and normalize the optional browser origin allowed by CORS."""
        value = value.strip()
        if not value:
            return ""
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("NEXUS_ALLOWED_ORIGIN must be an HTTPS origin without a path.")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("NEXUS_ALLOWED_ORIGIN contains an invalid port.") from exc
        return f"https://{parsed.netloc.lower()}"

    def ensure_dirs(self) -> None:
        """Ensure workspace and database parent directories exist."""
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def apply_overrides(self, overrides: dict[str, Any]) -> None:
        """Apply persisted UI/API setting overrides in-place."""
        str_fields = {
            "provider",
            "model",
            "gemini_api_key",
            "openai_api_key",
            "openai_base_url",
            "anthropic_api_key",
            "ollama_base_url",
            "safety_mode",
            "github_token",
            "slack_webhook_url",
            "discord_webhook_url",
            "smtp_host",
            "smtp_user",
            "smtp_pass",
            "smtp_from",
        }
        for key, value in overrides.items():
            if value is None:
                continue
            if key in str_fields:
                setattr(self, key, str(value).strip())
            elif key == "workspace_dir" and str(value).strip():
                self.workspace_dir = Path(str(value).strip()).resolve()
            elif key in {"max_steps", "smtp_port", "command_timeout_sec"}:
                try:
                    setattr(self, key, int(value))
                except (TypeError, ValueError):
                    pass
        self.ensure_dirs()

    def to_public_dict(self) -> dict[str, Any]:
        """Return settings safe for UI display (masking secrets)."""
        def mask(secret: str) -> str:
            if not secret:
                return ""
            if len(secret) <= 8:
                return "*" * len(secret)
            return f"{secret[:4]}...{secret[-4:]}"

        return {
            "provider": self.provider,
            "model": self.model,
            "gemini_api_key_set": bool(self.gemini_api_key),
            "gemini_api_key_masked": mask(self.gemini_api_key),
            "openai_api_key_set": bool(self.openai_api_key),
            "openai_api_key_masked": mask(self.openai_api_key),
            "openai_base_url": self.openai_base_url,
            "anthropic_api_key_set": bool(self.anthropic_api_key),
            "anthropic_api_key_masked": mask(self.anthropic_api_key),
            "ollama_base_url": self.ollama_base_url,
            "workspace_dir": str(self.workspace_dir),
            "db_path": str(self.db_path),
            "safety_mode": self.safety_mode,
            "max_steps": self.max_steps,
            "command_timeout_sec": self.command_timeout_sec,
            "github_token_set": bool(self.github_token),
            "slack_webhook_set": bool(self.slack_webhook_url),
            "discord_webhook_set": bool(self.discord_webhook_url),
            "smtp_configured": bool(self.smtp_host and self.smtp_user),
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_user": self.smtp_user,
            "smtp_from": self.smtp_from,
        }
