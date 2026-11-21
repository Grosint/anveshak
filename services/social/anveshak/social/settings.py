from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings


class SocialSettings(BaseSettings):
    postgres_url: str = "postgresql://anveshak:anveshak@localhost:5432/anveshak"
    redis_url: str = "redis://localhost:6379"

    # Telegram
    telegram_api_id: Optional[int] = None
    telegram_api_hash: Optional[str] = None
    telegram_session_string: Optional[str] = None
    telegram_adapter_enabled: bool = False

    # Reddit
    reddit_client_id: Optional[str] = None
    reddit_client_secret: Optional[str] = None
    reddit_user_agent: str = "Anveshak OSINT Platform/1.0"
    reddit_adapter_enabled: bool = False

    # Bluesky
    bluesky_handle: Optional[str] = None
    bluesky_password: Optional[str] = None
    bluesky_adapter_enabled: bool = False
    bluesky_daily_call_cap: int = 7200  # Bluesky free API limit: 7200 calls/day

    # Instagram
    instagram_username: Optional[str] = None
    instagram_password: Optional[str] = None
    instagram_adapter_enabled: bool = False
    instagram_session_path: str = ""
    instagram_hourly_call_cap: int = 100  # conservative — Meta rate limits

    # X/Twitter — pay-per-use
    x_bearer_token: Optional[str] = None
    x_adapter_enabled: bool = False
    x_adapter_mode: str = "polling"  # polling | stream (stream requires Enterprise)
    # Monthly cap in post-read units: one unit is one post read at $0.005.
    # 40000 units is a $200/month budget. A user read is charged as
    # x_user_read_units units, so the cap bounds both kinds of read.
    x_monthly_read_cap: int = 40000
    x_poll_interval_s: int = 900  # 15 minutes
    # Items per recent-search call. 100 is the platform maximum. Cost is per
    # item, so a wider call is ten times the depth for the same spend, and the
    # monthly cap still bounds total reads.
    x_max_results: int = Field(default=100, ge=10, le=100)  # X accepts 10 to 100
    # Languages the recent-search query filters on. Empty list means no filter.
    # The search window reaches back seven days, so any language left out here
    # is permanently missing from the historical timeline.
    x_search_languages: list[str] = ["en", "hi"]
    # Post-read units one user read costs. X bills $0.010 per user read and
    # $0.005 per post read, and the search expands each tweet's author. The
    # pricing page does not say whether an expanded author is billed as a user
    # read, so the guard charges as if it is. Set 0 if X proves it is free.
    x_user_read_units: int = Field(default=2, ge=0)

    # YouTube — Data API v3 (free tier: 10K units/day)
    youtube_api_key: Optional[str] = None
    youtube_adapter_enabled: bool = False
    youtube_daily_quota_cap: int = 9000  # reserve 1K headroom from 10K limit
    youtube_poll_interval_s: int = 900  # 15 minutes
    youtube_fetch_comments: bool = True  # gate comment collection
    youtube_max_comments_per_video: int = 100  # limit per video per poll
    youtube_backfill_count: int = 50  # initial videos to fetch when channel added
    youtube_max_video_size_mb: int = 500  # on-demand video download limit

    # WhatsApp (Baileys bridge sidecar — QR auth, no API keys)
    whatsapp_adapter_enabled: bool = False
    whatsapp_bridge_url: str = "http://whatsapp-bridge:3002"
    whatsapp_bridge_token: str = ""  # Bearer token for bridge endpoint auth
    whatsapp_buffer_drain_max: int = 100

    poll_interval_s: int = 900  # default for all adapters

    # Circuit breaker — per-adapter failure tracking
    social_circuit_breaker_threshold: int = 5  # consecutive failures before opening
    social_circuit_breaker_cooldown_s: int = 900  # 15 min cooldown before probe

    # Prometheus metrics HTTP server port (8A.17)
    metrics_port: int = 8002  # matches SOCIAL_PORT in compose.yml

    # Phase 4: media download settings
    media_storage_root: str = "/app/media"  # shared volume with vision service (str for simplicity)
    media_max_size_mb: int = 50
    log_level: str = "INFO"
    model_config = {"env_prefix": "", "case_sensitive": False, "env_ignore_empty": True}


settings = SocialSettings()
