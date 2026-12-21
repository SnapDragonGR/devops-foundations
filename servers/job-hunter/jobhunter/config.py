"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return float(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


@dataclass(frozen=True)
class Config:
    data_dir: Path
    db_path: Path
    baseline_path: Path
    artifacts_dir: Path
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_enable_thinking: bool
    llm_probe_timeout: float
    llm_read_timeout: float
    shortlist_min_score: int
    auto_draft_min_score: int
    auto_draft_daily_cap: int
    ingest_lookback_hours: int
    repost_suppress_days: int
    queue_stale_alert_hours: int
    drain_batch_limit: int
    max_score_attempts: int
    max_draft_attempts: int
    tg_bot_token: str
    tg_chat_id: str
    tz: str


def load_config(data_dir_override: Path | None = None) -> Config:
    """Load Config from environment variables with safe Slice 1 defaults."""
    data_dir = (
        data_dir_override
        if data_dir_override is not None
        else Path(os.environ.get("JOBHUNTER_DATA_DIR", "/data"))
    )
    db_raw = os.environ.get("JOBHUNTER_DB_PATH", "").strip()
    baseline_raw = os.environ.get("JOBHUNTER_BASELINE_PATH", "").strip()
    artifacts_raw = os.environ.get("JOBHUNTER_ARTIFACTS_DIR", "").strip()

    db_path = Path(db_raw) if db_raw else data_dir / "jobhunter.db"
    baseline_path = Path(baseline_raw) if baseline_raw else data_dir / "cv_baseline.yaml"
    artifacts_dir = Path(artifacts_raw) if artifacts_raw else data_dir / "artifacts"

    return Config(
        data_dir=data_dir,
        db_path=db_path,
        baseline_path=baseline_path,
        artifacts_dir=artifacts_dir,
        llm_base_url=os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1").strip(),
        llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
        llm_model=os.environ.get("LLM_MODEL", "").strip(),
        llm_enable_thinking=_env_bool("LLM_ENABLE_THINKING", False),
        llm_probe_timeout=_env_float("LLM_PROBE_TIMEOUT", 3.0),
        llm_read_timeout=_env_float("LLM_READ_TIMEOUT", 180.0),
        shortlist_min_score=_env_int("SHORTLIST_MIN_SCORE", 7),
        auto_draft_min_score=_env_int("AUTO_DRAFT_MIN_SCORE", 8),
        auto_draft_daily_cap=_env_int("AUTO_DRAFT_DAILY_CAP", 3),
        ingest_lookback_hours=_env_int("INGEST_LOOKBACK_HOURS", 36),
        repost_suppress_days=_env_int("REPOST_SUPPRESS_DAYS", 60),
        queue_stale_alert_hours=_env_int("QUEUE_STALE_ALERT_HOURS", 48),
        drain_batch_limit=_env_int("DRAIN_BATCH_LIMIT", 40),
        max_score_attempts=_env_int("MAX_SCORE_ATTEMPTS", 3),
        max_draft_attempts=_env_int("MAX_DRAFT_ATTEMPTS", 2),
        tg_bot_token=os.environ.get("JOBHUNTER_TG_BOT_TOKEN", "").strip(),
        tg_chat_id=os.environ.get("JOBHUNTER_TG_CHAT_ID", "").strip(),
        tz=os.environ.get("TZ", "Europe/Stockholm").strip() or "Europe/Stockholm",
    )
