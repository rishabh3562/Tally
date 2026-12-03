"""Configuration management for Personal Finance OS."""

from functools import lru_cache

from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Environment
    environment: str = "development"
    debug: bool = True

    # Supabase
    supabase_url: str
    # Server-side secret key. New projects: sb_secret_... from
    # Dashboard -> Settings -> API Keys. Legacy projects: service_role JWT.
    supabase_key: str
    # Only needed for LEGACY projects that still sign user tokens with a shared
    # HS256 secret. Projects migrated to asymmetric signing keys (ES256/RS256)
    # verify via JWKS and never use this — hence optional.
    supabase_jwt_secret: Optional[str] = None

    # API
    api_port: int = 8000
    api_host: str = "0.0.0.0"
    cors_origins: str = "http://localhost:3000,http://localhost:8000"

    # LLM providers.
    # Primary path is Google Gemini (Google AI Studio) with KEY ROTATION: put
    # several free-tier keys in GEMINI_API_KEYS (comma-separated); the client
    # round-robins and advances on quota/429. When every Gemini key is cooling
    # down, it falls back to OpenRouter's free Nemotron model. See llm_client.py.
    gemini_api_keys: str = ""  # comma-separated Google AI Studio keys
    gemini_api_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_model: str = "gemini-2.0-flash"

    openrouter_api_key: Optional[str] = None
    openrouter_api_url: str = "https://openrouter.ai/api/v1"
    # OpenRouter fallback model. Free tier keeps categorization cost at zero.
    # Verified slug (a made-up slug 404s): nvidia/nemotron-3-ultra-550b-a55b:free
    openrouter_model: str = "nvidia/nemotron-3-ultra-550b-a55b:free"

    # Kept for backwards-compat with existing chat_service.py references.
    primary_llm_model: str = "nvidia/nemotron-3-ultra-550b-a55b:free"

    # --- AI access control (RBAC) + OpenRouter rotation (see app/core/rbac.py) ---
    # Owner pool: extra OpenRouter keys (comma-separated). Merged with the singular
    # OPENROUTER_API_KEY above, de-duplicated. ONLY owners ever use these keys.
    openrouter_api_keys: str = ""
    # Pro pool: keys that `pro`/`admin` users draw on. Empty = pro users see
    # "AI temporarily unavailable" instead of silently spending the owner's keys.
    pro_openrouter_api_keys: str = ""
    # Ordered rotation of FREE models (best first). A model that rate-limits
    # upstream / 404s / returns nothing is cooled down and the next one is tried.
    # `openrouter/free` is OpenRouter's own free-model router, kept as last resort.
    openrouter_models: str = (
        "nvidia/nemotron-3-ultra-550b-a55b:free,"
        "nvidia/nemotron-3.5-super-vl:free,"
        "google/gemma-4-31b-it:free,"
        "baidu/ernie-5.5-flash-preview:free,"
        "google/gemma-4-26b-a4b-it:free,"
        "openrouter/free"
    )
    # Which providers to try and in what order (gemini only applies to owners).
    llm_provider_order: str = "openrouter,gemini"
    # Supabase auth user ids (UUIDs, comma-separated) that are OWNERS: full AI on
    # the owner key pool + can grant roles. Env-only — never stored in the DB.
    llm_owner_user_ids: str = ""
    # Per-user daily AI call cap for non-owners (pro/admin). 0 = AI off for them.
    llm_pro_daily_limit: int = 200
    # Seconds a role lookup is cached (a revoke takes effect within this window).
    rbac_cache_seconds: int = 60

    # File Upload
    max_file_size_mb: int = 50
    upload_timeout_seconds: int = 300
    allowed_file_types: str = "pdf,csv,xlsx,xls,txt"
    # Private Supabase Storage bucket where original statements are archived for
    # reprocess/audit/provenance. Create it once (private) in the dashboard.
    supabase_statements_bucket: str = "statements"
    # Fernet key that encrypts saved statement-password details (migration 014).
    # Empty -> that feature is off. Generate: python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"
    pdf_secrets_key: str = ""

    # Feature Flags
    enable_ocr: bool = False  # MVP: no OCR
    enable_llm_categorization: bool = True
    enable_event_summarization: bool = True

    # Monitoring (optional for MVP)
    sentry_dsn: Optional[str] = None
    sentry_environment: str = "development"
    langsmith_api_key: Optional[str] = None
    langsmith_project: str = "Personal Finance OS"

    # Logging
    log_level: str = "INFO"

    class Config:
        env_file = ".env"
        case_sensitive = False
        # Ignore unrelated / leftover env vars (e.g. old JWT_* keys) instead of
        # refusing to boot — keeps startup resilient to stale .env entries.
        extra = "ignore"

    @property
    def allowed_extensions(self) -> set[str]:
        """Get allowed file extensions."""
        return set(ext.lower() for ext in self.allowed_file_types.split(","))

    @property
    def cors_origins_list(self) -> list[str]:
        """Get CORS origins as list."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def is_production(self) -> bool:
        """True when deployed. Drives the few behaviours that must differ from a
        laptop — interactive API docs are exposed to anyone who finds the URL, and
        the browsable schema is a map of every endpoint."""
        return self.environment.strip().lower() in {"production", "prod"}

    @property
    def gemini_keys_list(self) -> list[str]:
        """Google AI Studio keys for rotation (empty list disables Gemini)."""
        return [k.strip() for k in self.gemini_api_keys.split(",") if k.strip()]

    @staticmethod
    def _csv(value: Optional[str]) -> list[str]:
        out: list[str] = []
        for item in (value or "").split(","):
            item = item.strip()
            if item and item not in out:
                out.append(item)
        return out

    @property
    def owner_openrouter_keys(self) -> list[str]:
        """Owner key pool: OPENROUTER_API_KEYS + the singular OPENROUTER_API_KEY."""
        keys = self._csv(self.openrouter_api_keys)
        for k in self._csv(self.openrouter_api_key):
            if k not in keys:
                keys.append(k)
        return keys

    @property
    def pro_openrouter_keys(self) -> list[str]:
        return self._csv(self.pro_openrouter_api_keys)

    @property
    def openrouter_models_list(self) -> list[str]:
        models = self._csv(self.openrouter_models)
        return models or self._csv(self.openrouter_model)

    @property
    def llm_owner_ids(self) -> set[str]:
        return {u.lower() for u in self._csv(self.llm_owner_user_ids)}

    @property
    def llm_provider_order_list(self) -> list[str]:
        return [p.lower() for p in self._csv(self.llm_provider_order)] or ["openrouter", "gemini"]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get application settings singleton (cached; env is read once at first use)."""
    return Settings()
