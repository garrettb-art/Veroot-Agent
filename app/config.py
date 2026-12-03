"""Settings, read from environment variables (see .env.example)."""
import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def _list(name: str, default: str) -> list[str]:
    return [x.strip().lower() for x in _env(name, default).split(",") if x.strip()]


def _bool(name: str, default: str) -> bool:
    return _env(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # Front AI agent credentials (Settings -> Company -> Agents)
    front_signing_secret: str = field(default_factory=lambda: _env("FRONT_SIGNING_SECRET"))
    front_oauth_url: str = field(default_factory=lambda: _env("FRONT_OAUTH_URL", "https://trident-logistics.frontapp.com/oauth/token"))
    front_client_id: str = field(default_factory=lambda: _env("FRONT_CLIENT_ID"))
    front_client_secret: str = field(default_factory=lambda: _env("FRONT_CLIENT_SECRET"))
    front_mcp_url: str = field(default_factory=lambda: _env("FRONT_MCP_URL", "https://mcp.frontapp.com/mcp"))

    # Tags the agent applies (create them in Front first; missing tags are skipped)
    tag_done: str = field(default_factory=lambda: _env("TAG_DONE", "Onboarded"))
    tag_needs_human: str = field(default_factory=lambda: _env("TAG_NEEDS_HUMAN", "Onboard Needs Review"))
    # Word a teammate writes when @mentioning the agent to approve
    approve_word: str = field(default_factory=lambda: _env("APPROVE_WORD", "approve").lower())

    # Claude
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL", "claude-opus-5-5"))

    # Veroot
    veroot_base: str = field(default_factory=lambda: _env("VEROOT_BASE", "https://app.veroot.com"))
    veroot_email: str = field(default_factory=lambda: _env("VEROOT_EMAIL"))
    veroot_password: str = field(default_factory=lambda: _env("VEROOT_PASSWORD"))
    veroot_facility_id: str = field(default_factory=lambda: _env("VEROOT_FACILITY_ID", "25303"))
    veroot_change10_training_id: str = field(default_factory=lambda: _env("VEROOT_CHANGE10_TRAINING_ID", "10001"))

    # Never accepted as the driver's email
    blocked_email_domains: list[str] = field(
        default_factory=lambda: _list("BLOCKED_EMAIL_DOMAINS", "tridentlogisticsllc.com,fracht.com"))

    # A teammate must @mention the agent with the approve word before Veroot is changed
    require_approval: bool = field(default_factory=lambda: _bool("REQUIRE_APPROVAL", "true"))
    # Dry run: do everything except click the final save/send buttons in Veroot
    dry_run: bool = field(default_factory=lambda: _bool("DRY_RUN", "true"))

    data_dir: str = field(default_factory=lambda: _env("DATA_DIR", "/data"))


def get_settings() -> Settings:
    return Settings()
