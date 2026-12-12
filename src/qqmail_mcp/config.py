"""Configuration, read only from environment variables (never from the repo)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(RuntimeError):
    pass


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class MailConfig:
    address: str
    auth_code: str = field(repr=False)
    display_name: str = ""
    imap_host: str = "imap.qq.com"
    imap_port: int = 993
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    timeout: float = 30.0
    enable_send: bool = True

    @classmethod
    def from_env(cls) -> "MailConfig":
        address = os.environ.get("QQMAIL_ADDRESS", "").strip()
        auth_code = os.environ.get("QQMAIL_AUTH_CODE", "").strip()
        if not address or not auth_code:
            raise ConfigError(
                "QQMAIL_ADDRESS and QQMAIL_AUTH_CODE must be set "
                "(the authorization code from QQ Mail settings, not your QQ password)."
            )
        return cls(
            address=address,
            auth_code=auth_code,
            display_name=os.environ.get("QQMAIL_DISPLAY_NAME", "").strip(),
            imap_host=os.environ.get("QQMAIL_IMAP_HOST", "imap.qq.com"),
            imap_port=int(os.environ.get("QQMAIL_IMAP_PORT", "993")),
            smtp_host=os.environ.get("QQMAIL_SMTP_HOST", "smtp.qq.com"),
            smtp_port=int(os.environ.get("QQMAIL_SMTP_PORT", "465")),
            timeout=float(os.environ.get("QQMAIL_TIMEOUT", "30")),
            enable_send=_bool("QQMAIL_ENABLE_SEND", True),
        )


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8000
    auth_token: str = field(default="", repr=False)
    allow_no_auth: bool = False
    allowed_hosts: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "ServerConfig":
        cfg = cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
            auth_token=os.environ.get("MCP_AUTH_TOKEN", "").strip(),
            allow_no_auth=_bool("MCP_ALLOW_NO_AUTH", False),
            allowed_hosts=_list("MCP_ALLOWED_HOSTS"),
        )
        if not cfg.auth_token and not cfg.allow_no_auth:
            raise ConfigError(
                "MCP_AUTH_TOKEN is not set. Without it anyone who finds the URL can read and "
                "send your mail. Generate one with `python -c \"import secrets; "
                "print(secrets.token_urlsafe(32))\"`, or set MCP_ALLOW_NO_AUTH=1 if the server "
                "is only reachable from a trusted network."
            )
        if cfg.auth_token and len(cfg.auth_token) < 24:
            raise ConfigError("MCP_AUTH_TOKEN is too short; use at least 24 random characters.")
        return cfg
