from functools import lru_cache
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = BACKEND_DIR.parent


def local_bypass_enabled(settings: Any) -> bool:
    """Share the same local-mode boundary for requests, storage and recovery."""
    if not getattr(settings, "am_bypass_local", False):
        return False
    origin = urlsplit(str(getattr(settings, "social_media_origin", "")).strip().rstrip("/"))
    return (
        origin.scheme in {"http", "https"}
        and origin.hostname in {"127.0.0.1", "localhost", "::1"}
    )


class Settings(BaseSettings):
    mongodb_uri: str = "mongodb://127.0.0.1:27018"
    mongodb_database: str = "social_media"
    storage_dir: str = "../local_media"
    skills_dir: str = "../.agents/skills"

    core_ai_gateway_base_url: str = (
        "https://core-ai-server.connexup-uat.net/api/gateway/v1"
    )
    core_ai_server_base_url: str = "https://core-ai-server.connexup-uat.net"
    core_ai_api_key: str = ""
    core_ai_prompt_agent_id: str = "9a7eb9c3-0d57-4841-83b2-ea9191ff8dd8"
    core_ai_prompt_agent_timeout_seconds: int = 900
    core_ai_image_agent_id: str = "5a162c34-f333-453f-9835-de6a4f96e3fb"
    core_ai_image_agent_timeout_seconds: int = 1800
    core_ai_test_agent_id: str = "5a162c34-f333-453f-9835-de6a4f96e3fb"
    core_ai_test_timeout_seconds: int = 1800
    # Original-photo replacements retain the existing environment variable names.
    core_ai_background_replace_agent_id: str = "5a162c34-f333-453f-9835-de6a4f96e3fb"
    core_ai_background_replace_agent_timeout_seconds: int = 2700
    # Opt-in poster series (cover + interior pages). Off in every environment until an
    # operator turns it on; single-poster requests keep their existing behaviour.
    poster_series_enabled: bool = False
    poster_series_default_pages: int = 2
    poster_series_max_pages: int = 12
    # Bounded retry for transient network errors while uploading a page's assets to Core AI.
    # Generation triggers are never retried: a duplicate trigger could render twice.
    poster_series_asset_upload_attempts: int = 3
    poster_series_asset_upload_retry_seconds: float = 1.0
    # Native Core AI Agent that plans and generates each page through generate_image.
    # Empty means series generation is unavailable (no silent direct-gateway fallback).
    core_ai_series_agent_id: str = ""
    core_ai_series_agent_timeout_seconds: int = 1800
    core_ai_image_model: str = "gpt-image-2.5-sunburst"
    core_ai_design_model: str = "gpt-6.1-sol"
    core_ai_image_quality: str = "high"
    core_ai_image_timeout_seconds: int = 300
    llm_timeout_seconds: int = 120

    # Asset library metadata: names/tags are recognised once, descriptions back the search index.
    # Both calls go through chat_json (chat.completions with image_url), which the default
    # design model does not serve: gpt-6.1-sol only registers the responses endpoint.
    asset_index_model: str = "gpt-6-luna"
    asset_index_timeout_seconds: int = 120
    asset_index_concurrency: int = 2
    asset_index_image_max_side: int = 1024
    asset_search_model: str = "gpt-6-luna"
    asset_search_timeout_seconds: int = 30
    # Uploads and metadata edits queue a description refresh; tests switch this off.
    asset_index_auto_describe: bool = True

    # Local SMB material filtering: its own model and limits, so poster models stay untouched.
    material_filter_model: str = "deepseek-v4-flash"
    material_filter_timeout_seconds: int = 120
    material_filter_concurrency: int = 2
    material_filter_max_files_per_run: int = 2000
    material_filter_max_source_bytes: int = 40_000_000
    material_filter_model_image_max_side: int = 1536
    # Deployed asset library used by the in-page "sync to UAT" button.
    material_filter_uat_base_url: str = "https://social-media.connexup-uat.net"
    material_filter_uat_max_body_mb: float = 9.0
    material_filter_uat_cookie: str = ""

    # Local video material filtering & slicing: decoupled from image filter settings.
    video_filter_model: str = "gpt-6-luna"
    video_filter_fallback_model: str = ""
    video_filter_timeout_seconds: int = 120
    video_filter_concurrency: int = 2
    video_filter_max_files_per_run: int = 2000
    video_filter_max_source_bytes: int = 4_000_000_000
    video_filter_model_image_max_side: int = 768
    video_filter_ffmpeg_timeout_seconds: int = 300
    video_proxy_hw_encoder: str = "auto"
    video_export_quality: str = "original"
    video_filter_uat_am_base_url: str = "https://am.connexup-uat.net"
    am_console_base_url: str = ""

    am_base_url: str = "https://am.connexup-uat.net"
    am_timeout_seconds: int = 30
    # /ajax/media-library/upload carries the image as base64 JSON and AM's ingress drops
    # bodies over ~10 MB with a bare 400 that never reaches the AM application.
    am_upload_max_body_bytes: int = 9_500_000
    am_media_storage_service_key: str = ""
    am_media_storage_base_path: str = "/fbr-uat/product"
    # Local development only: skips the AM Console session check so the
    # workspace can run without an AM login cookie. Never enable in UAT or
    # production; merchant scoping still applies to every query.
    am_bypass_local: bool = False
    am_bypass_merchant_id: str = ""
    social_media_origin: str = "https://social-media.connexup-uat.net"
    social_media_url: str = "https://social-media.connexup-uat.net"

    max_upload_bytes: int = 20_000_000
    image_compress_threshold_bytes: int = 10_000_000
    image_downscale_pixel_threshold: int = 25_000_000
    max_image_pixels: int = 60_000_000
    max_download_bytes: int = 30_000_000
    # Sized for self-contained HTML editors and result bundles.
    max_agent_artifact_bytes: int = 200_000_000

    image_host_base_url: str = "https://43.139.235.133:5002"
    image_host_upload_token: str = ""
    image_host_public_base_url: str = "https://43.139.235.133/img"
    image_host_timeout_seconds: int = 60

    cos_secret_id: str = ""
    cos_secret_key: str = ""
    cos_bucket: str = ""
    cos_region: str = ""
    cos_prefix: str = "social-media"
    cos_presign_expiry_seconds: int = 3600

    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def asset_index_model_name(self) -> str:
        return self.asset_index_model.strip() or self.core_ai_design_model

    @property
    def asset_search_model_name(self) -> str:
        return self.asset_search_model.strip() or self.core_ai_design_model

    @property
    def storage_path(self) -> Path:
        path = Path(self.storage_dir)
        return (path if path.is_absolute() else BACKEND_DIR / path).resolve()

    @property
    def skills_path(self) -> Path:
        path = Path(self.skills_dir)
        return (path if path.is_absolute() else BACKEND_DIR / path).resolve()

    @property
    def cos_enabled(self) -> bool:
        return bool(
            self.cos_bucket
            and self.cos_region
            and self.cos_secret_id
            and self.cos_secret_key
        )


@lru_cache
def get_settings() -> Settings:
    selected = os.environ.get("SOCIAL_MEDIA_ENV_FILE", "").strip()
    if selected:
        path = Path(selected)
        path = (path if path.is_absolute() else BACKEND_DIR / path).resolve()
        if not path.is_file():
            raise ValueError(f"SOCIAL_MEDIA_ENV_FILE 指定的配置文件不存在：{path}")
        # Explicit selection replaces .env; process environment still takes precedence.
        return Settings(_env_file=path)
    return Settings()
