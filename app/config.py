"""Service configuration loaded from environment / `.env`."""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

AuthMode = Literal["bot", "user"]
AdminCopy = Literal["all", "moderation_only", "off"]
SubscribeMode = Literal["open", "invite", "approve"]
_INLINE_COMMENT = re.compile(r"\s+#.*$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # `TG_DEFAULT_CHAT_ID=` -> default (None)
        extra="ignore",
        case_sensitive=False,
    )

    # --- Fluxer ---------------------------------------------------------------
    fluxer_token: str = ""
    fluxer_auth_mode: AuthMode = "bot"
    # Both hosts are live; the instance discovery document (/.well-known/fluxer)
    # currently advertises https://fluxer.com/api + wss://gateway.fluxer.com as well.
    fluxer_api_base: str = "https://api.fluxer.app/v1"
    fluxer_gateway: str = "wss://gateway.fluxer.app/?v=1&encoding=json"
    fluxer_web_base: str = "https://web.fluxer.app"  # for "open in Fluxer" links
    fluxer_proxy: str = ""              # REST + gateway via this proxy, e.g. socks5://127.0.0.1:10808

    # --- Telegram -------------------------------------------------------------
    tg_bot_token: str = ""
    tg_proxy: str = ""                  # e.g. socks5://127.0.0.1:10808 if api.telegram.org is blocked
    tg_default_chat_id: int | None = None
    tg_default_topic_id: int | None = None
    admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    admin_copy: AdminCopy = "moderation_only"
    subscribe_mode: SubscribeMode = "approve"
    tg_global_rate: float = 25.0        # messages / second, all chats
    tg_chat_interval: float = 1.0       # seconds between messages to one chat
    tg_group_per_minute: int = 20       # messages / minute to one group/channel

    # --- LLM (DeepSeek) ---------------------------------------------------------
    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-flash"
    deepseek_base_url: str = "https://api.deepseek.com"
    llm_timeout_sec: float = 20.0
    llm_retries: int = 2
    llm_max_tokens: int = 400
    llm_temperature: float = 0.2
    llm_debounce_sec: float = 4.0       # wait for follow-up parts before summarising an instant post
    llm_workers: int = 2
    # USD per 1M tokens, OFF-PEAK prices (api-docs.deepseek.com/quick_start/pricing).
    llm_price_input_hit: float = 0.003
    llm_price_input_miss: float = 0.15
    llm_price_output: float = 0.6
    llm_peak_multiplier: float = 2.0    # 01-04 & 06-10 UTC Mon-Fri

    # --- GitHub releases (/github) ----------------------------------------------
    github_token: str = ""              # optional: 5000 API requests/h instead of 60
    github_poll_minutes: int = 10

    # --- Processing -------------------------------------------------------------
    merge_window_sec: int = 90
    digest_interval_hours: int = 6
    dedup_days: int = 7
    sent_items_keep: int = 15           # "already sent" items passed to the LLM
    backfill_max_messages: int = 500    # per channel per run
    backfill_burst_threshold: int = 20  # > N missed -> one summary instead of N pushes
    polling_fallback_after_sec: int = 120
    polling_interval_sec: int = 15
    alert_ws_down_sec: int = 600
    auto_verify: bool = False
    auto_verify_max_mb: int = 2048

    # --- Misc ---------------------------------------------------------------------
    db_path: str = "data/bot.db"
    log_level: str = "INFO"

    @model_validator(mode="before")
    @classmethod
    def _strip_inline_comments(cls, data: object) -> object:
        """`FLUXER_AUTH_MODE=bot   # bot | user` -> "bot" even if the env loader kept the comment."""
        if isinstance(data, dict):
            return {k: (_INLINE_COMMENT.sub("", v).strip() if isinstance(v, str) else v) for k, v in data.items()}
        return data

    @field_validator("admin_ids", mode="before")
    @classmethod
    def _split_ids(cls, v: object) -> object:
        if isinstance(v, str):
            return [int(x) for x in v.replace(";", ",").split(",") if x.strip()]
        if isinstance(v, int):
            return [v]
        return v

    @field_validator("tg_default_chat_id", "tg_default_topic_id", mode="before")
    @classmethod
    def _empty_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("fluxer_api_base", "fluxer_web_base")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.deepseek_api_key)

    def is_admin(self, tg_id: int | None) -> bool:
        return tg_id is not None and tg_id in self.admin_ids


@lru_cache
def get_settings() -> Settings:
    return Settings()
