"""API service settings — all hardware-sensitive values from env vars."""

from typing import Optional

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database
    postgres_url: str = "postgresql+asyncpg://anveshak:anveshak@localhost:5432/anveshak"
    postgres_pool_size: int = 10

    # Redis / ARQ
    redis_url: str = "redis://localhost:6379"

    # Ollama
    ollama_host: str = "http://ollama:11434"
    ollama_report_model: str = "mistral:7b"  # see hardware.md
    ollama_cluster_model: str = "llama3.2:3b"  # see hardware.md
    ollama_keep_alive: str = "5m"  # see hardware.md
    llm_max_tokens: int = 2048

    # Sentiment Timeline — issue #29.
    # Daily buckets up to this range, weekly beyond it. A movement running
    # for months is unreadable at daily resolution.
    timeline_daily_bucket_max_days: int = 90
    # Platforms whose search window bounds how far back the chart reaches.
    # Before a constrained platform's earliest item, absence is a data gap
    # rather than silence, and the chart says so.
    timeline_constrained_platforms: list[str] = ["twitter", "instagram"]

    # Situation detail - issue #63, ADR 0008. The same SITUATION_BINDING_WEIGHTS
    # and SITUATION_BINDING_THRESHOLD the analyst worker binds on, read here to
    # show which shared identifiers took part in the join, and which of them
    # bind on their own. A type with no weight, such as a spaCy PERSON, never
    # binds, so it is never shown. The defaults must match the analyst's; a
    # unit test holds them equal.
    situation_binding_threshold: float = 1.0
    situation_binding_weights: dict[str, float] = {
        "UPI": 1.0,
        "PHONE_IN": 1.0,
        "PHONE_INTL": 1.0,
        "CRYPTO_BTC": 1.0,
        "CRYPTO_ETH": 1.0,
        "CRYPTO_TRC20": 1.0,
        "TELEGRAM_HANDLE": 1.0,
        "BANK_ACCOUNT": 1.0,
        "EMAIL": 0.6,
        "PAN": 0.6,
        "GSTIN": 0.6,
        "UDYAM": 0.6,
        "SEBI_REG": 0.6,
        "X_HANDLE": 0.15,
        "INSTAGRAM_HANDLE": 0.15,
        "FACEBOOK_HANDLE": 0.15,
        "URL_DOMAIN": 0.2,
        "IFSC": 0.15,
    }

    # Situation Phase - issue #64. Two windows, never one, because a single
    # window silently forces the smaller-delta direction. A Situation with no
    # signal and no member content published inside the quiet window is
    # quiet. It is resurgent when new convergence follows a silence longer
    # than the resurgent window, which must be at least the quiet window, so
    # nothing resurges that was never quiet; an invariant test holds this.
    situation_quiet_window_days: int = 14
    situation_resurgent_window_days: int = 28

    # Key Identifiers - issue #78. An identifier one news source (rss, web)
    # repeats on at least this many of its items in a topic is site chrome,
    # such as a shop link, a sponsored ad or a contact email, and that
    # source's mentions of it are left out of Key Identifiers. Payment
    # identifiers are never treated as chrome.
    identifier_boilerplate_min_items: int = 10

    # JWT Auth
    jwt_secret_key: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480  # 8 hours

    # CORS
    allowed_origins: list[str] = ["http://localhost:3000", "http://frontend:3000"]

    # Security headers
    hsts_enabled: bool = False  # enable when TLS is terminated upstream

    # Drishti bridge
    anveshak_drishti_bridge: bool = False
    drishti_redpanda_bootstrap: Optional[str] = None

    # X/Twitter
    x_adapter_enabled: bool = False
    x_bearer_token: Optional[str] = None
    x_monthly_read_cap: int = 40000

    # Internal service URLs
    analyst_service_url: str = "http://analyse-scheduler:8007"
    phash_duplicate_threshold: int = 8  # Hamming distance for reverse-image search

    # Vision file storage (absorbed from vision container)
    media_storage_root: str = "/app/media"
    vision_max_video_size_mb: int = 500

    # Report PDF serving (absorbed from reporter container)
    report_output_dir: str = "/app/reports"

    # Signal webhook notifications
    signal_webhook_enabled: bool = False
    signal_webhook_url: Optional[str] = None

    # Service
    debug: bool = False
    log_level: str = "INFO"

    model_config = {"env_prefix": "", "case_sensitive": False}


settings = Settings()
