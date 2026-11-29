from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, read from ``ORTOPOL_*`` environment variables or ``.env``."""

    model_config = SettingsConfigDict(
        env_prefix="ORTOPOL_", env_file=".env", extra="ignore"
    )

    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "info"
    database_url: str = "postgresql://ortopol:ortopol@localhost:5432/ortopol"

    # Storage. ``tmp_dir`` needs up to 12.5 GB per concurrent conversion and is
    # best kept off the output volume; see docs/architecture.md. A worker claims
    # nothing while either directory is under its minimum free space (Ingest
    # step 1): ``min_free_bytes`` for ``tmp_dir``, ``min_free_data_bytes`` for
    # ``data_dir``, which covers the COGs in flight (~525 MB each at most).
    data_dir: Path = Path("./data")
    tmp_dir: Path = Path("./tmp")
    min_free_bytes: int = 15 * 1024**3
    min_free_data_bytes: int = 20 * 1024**3
    # ``ortopol gc`` deletes a replaced COG only once it was replaced this long
    # ago, so requests that read its path just before finish on it.
    gc_grace: timedelta = timedelta(days=1)

    # COG encoding. These feed ``profile_version``, so changing one invalidates
    # every sheet converted with the previous value (decisions D7-D10).
    cog_webp_level: int = 85
    cog_add_alpha: bool = True
    # The storage zoom cap is not a setting: it is ``ortopol.zoom.MAX_ZOOM``,
    # shared with the API so the two can't disagree (D9).


@lru_cache
def get_settings() -> Settings:
    return Settings()
