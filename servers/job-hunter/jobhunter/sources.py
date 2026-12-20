"""SourceAdapter protocol so additional job feeds drop in cleanly in v1.1."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from .models import JobAd


class SourceAdapter(Protocol):
    name: str

    def fetch_since(self, since_utc: datetime, max_ads: int = 500) -> list[JobAd]:
        """Fetch job ads published at or after since_utc."""
        ...
