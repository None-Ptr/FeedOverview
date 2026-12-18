"""Day-partitioned article cache with a JSON index of cached days."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .models import Article
from .textutil import as_utc, parse_datetime

logger = logging.getLogger(__name__)

DAY_VERSION = 1
INDEX_VERSION = 1
INDEX_NAME = "index.json"
_DAY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")


def article_to_dict(article: Article) -> dict:
    """Serialize an Article into a JSON-friendly mapping."""
    return {
        "title": article.title,
        "link": article.link,
        "normalized_link": article.normalized_link,
        "source_name": article.source_name,
        "source_weight": article.source_weight,
        "source_url": article.source_url,
        "category": article.category,
        "category_label": article.category_label,
        "published": article.published.isoformat() if article.published else None,
        "summary": article.summary,
        "content": article.content,
        "extraction_failed": article.extraction_failed,
        "score": article.score,
        "reason": article.reason,
        "difficulty": article.difficulty,
        "quality_score": article.quality_score,
        "refined_content": article.refined_content,
        "refined_title": article.refined_title,
        "refine_failed": article.refine_failed,
    }


def article_from_dict(data: dict) -> Article:
    """Rebuild an Article from a cached mapping; missing fields fall back to defaults."""
    published = data.get("published")
    moment = parse_datetime(published) if isinstance(published, str) else None
    weight = data.get("source_weight", 1.0)
    score = data.get("score")
    difficulty = data.get("difficulty")
    quality_score = data.get("quality_score")
    return Article(
        title=str(data.get("title") or ""),
        link=str(data.get("link") or ""),
        normalized_link=str(data.get("normalized_link") or data.get("link") or ""),
        source_name=str(data.get("source_name") or ""),
        source_weight=float(weight) if isinstance(weight, (int, float)) else 1.0,
        source_url=str(data.get("source_url") or ""),
        category=str(data.get("category") or ""),
        category_label=str(data.get("category_label") or ""),
        published=moment,
        summary=str(data.get("summary") or ""),
        content=str(data.get("content") or ""),
        extraction_failed=bool(data.get("extraction_failed", False)),
        score=float(score) if isinstance(score, (int, float)) else None,
        reason=str(data.get("reason")) if data.get("reason") is not None else None,
        difficulty=int(difficulty) if isinstance(difficulty, (int, float)) else None,
        quality_score=(
            float(quality_score) if isinstance(quality_score, (int, float)) else None
        ),
        refined_content=(
            str(data.get("refined_content"))
            if data.get("refined_content") is not None
            else None
        ),
        refined_title=(
            str(data.get("refined_title")) if data.get("refined_title") is not None else None
        ),
        refine_failed=bool(data.get("refine_failed", False)),
    )


class DailyArticleCache:
    """Store published articles in one JSON file per UTC day, plus an index."""

    def __init__(self, root: str | os.PathLike[str] = "cache/articles"):
        self.root = Path(root)

    def day_path(self, day: str | date) -> Path:
        key = day.isoformat() if isinstance(day, date) else str(day)
        return self.root / f"{key}.json"

    def save_articles(
        self,
        articles: Iterable[Article],
        when: Optional[datetime] = None,
    ) -> Optional[Path]:
        """Merge ``articles`` into today's cache file and refresh the index."""
        items = list(articles)
        if not items:
            return None

        moment = as_utc(when or datetime.now(timezone.utc))
        day = moment.date().isoformat()
        path = self.day_path(day)

        existing = self._load_day(path)
        merged: dict[str, Article] = {
            (article.normalized_link or article.link): article
            for article in existing
            if article.normalized_link or article.link
        }
        for article in items:
            key = article.normalized_link or article.link
            if key:
                merged[key] = article

        payload = {
            "version": DAY_VERSION,
            "date": day,
            "updated_at": moment.isoformat(timespec="seconds"),
            "articles": [article_to_dict(article) for article in merged.values()],
        }
        self._write_json(path, payload)
        logger.info("Cached %d articles for %s in %s", len(merged), day, path)
        self.update_index(moment)
        return path

    def load_articles(self, day: str | date) -> list[Article]:
        """Read back the cached articles for a single day."""
        return self._load_day(self.day_path(day))

    def update_index(self, when: Optional[datetime] = None) -> Path:
        """Rebuild ``index.json`` from the day files currently present."""
        days: list[dict] = []
        if self.root.is_dir():
            for path in sorted(self.root.glob("*.json")):
                if path.name == INDEX_NAME or not _DAY_FILE_RE.match(path.name):
                    continue
                payload = self._read_json(path)
                if not isinstance(payload, dict):
                    logger.warning("Skipping unreadable cache file %s", path)
                    continue
                day = str(payload.get("date") or path.stem)
                raw_articles = payload.get("articles")
                articles = raw_articles if isinstance(raw_articles, list) else []
                categories: dict[str, int] = {}
                for item in articles:
                    if not isinstance(item, dict):
                        continue
                    category = str(item.get("category") or "Uncategorized")
                    categories[category] = categories.get(category, 0) + 1
                days.append(
                    {
                        "date": day,
                        "file": path.name,
                        "count": len(articles),
                        "updated_at": payload.get("updated_at"),
                        "categories": dict(sorted(categories.items())),
                    }
                )

        days.sort(key=lambda entry: entry["date"], reverse=True)
        now = as_utc(when or datetime.now(timezone.utc))
        index_payload = {
            "version": INDEX_VERSION,
            "updated_at": now.isoformat(timespec="seconds"),
            "total_days": len(days),
            "total_articles": sum(entry["count"] for entry in days),
            "days": days,
        }
        path = self.root / INDEX_NAME
        self._write_json(path, index_payload)
        logger.info("Updated article cache index %s (%d days)", path, len(days))
        return path

    def _load_day(self, path: Path) -> list[Article]:
        payload = self._read_json(path)
        if not isinstance(payload, dict):
            if path.exists():
                logger.warning("Article cache file %s is unreadable, ignoring it", path)
            return []
        raw = payload.get("articles")
        if not isinstance(raw, list):
            return []
        articles: list[Article] = []
        for item in raw:
            if isinstance(item, dict):
                articles.append(article_from_dict(item))
        return articles

    @staticmethod
    def _read_json(path: Path) -> Optional[object]:
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None

    def _write_json(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.stem}-",
            suffix=".tmp",
            delete=False,
        )
        try:
            with handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(handle.name, path)
        except OSError:
            Path(handle.name).unlink(missing_ok=True)
            raise
