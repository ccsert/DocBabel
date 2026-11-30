import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SECRET_KEY = "change-me-in-production-use-a-long-random-string"


class Settings(BaseSettings):
    # Application
    APP_NAME: str = "BabelDOC Web"
    DEBUG: bool = False
    SECRET_KEY: str = DEFAULT_SECRET_KEY
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours
    CORS_ALLOW_ORIGINS: str = "*"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://babeldoc:babeldoc@localhost:5432/babeldoc"

    # File storage
    UPLOAD_DIR: str = str(_BACKEND_ROOT / "uploads")
    OUTPUT_DIR: str = str(_BACKEND_ROOT / "outputs")
    BABELDOC_OFFLINE_EXPORT_DIR: str | None = None
    MAX_UPLOAD_FILE_SIZE_MB: int = 100
    MAX_BATCH_UPLOAD_SIZE_MB: int = 500

    # Translation queue
    MAX_CONCURRENT_TRANSLATIONS: int = 2
    MAX_QUEUE_SIZE: int = 100

    # Translation settings
    DEFAULT_QPS: int = 4
    BABELDOC_OFFLINE_MODE: bool = False
    BABELDOC_OFFLINE_ASSETS_PACKAGE: str | None = None
    BABELDOC_PRECHECK_ASSETS_ON_STARTUP: bool = False
    BABELDOC_OFFLINE_ASSET_PROFILE: str = "full"

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    @property
    def offline_export_dir(self) -> str:
        if self.BABELDOC_OFFLINE_EXPORT_DIR:
            return self.BABELDOC_OFFLINE_EXPORT_DIR
        return os.path.join(self.OUTPUT_DIR, "offline-assets")

    @property
    def cors_origins_list(self) -> list[str]:
        origins = [origin.strip() for origin in self.CORS_ALLOW_ORIGINS.split(",") if origin.strip()]
        return origins or ["*"]

    @property
    def max_upload_file_size_bytes(self) -> int:
        return max(self.MAX_UPLOAD_FILE_SIZE_MB, 1) * 1024 * 1024

    @property
    def max_batch_upload_size_bytes(self) -> int:
        return max(self.MAX_BATCH_UPLOAD_SIZE_MB, 1) * 1024 * 1024


settings = Settings()
