"""Day-partitioned article cache and its index."""

import json
from datetime import datetime, timezone

from src.articlecache import DailyArticleCache, article_from_dict, article_to_dict

from tests.helpers import make_article

DAY_ONE = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
DAY_TWO = datetime(2026, 12, 19, 9, 30, tzinfo=timezone.utc)


def _article(title: str, link: str, category: str = "News", content: str = "Body text."):
    article = make_article(
        title=title,
        link=link,
        category=category,
        content=content,
        published=DAY_ONE,
    )
    article.score = 8.4
    article.reason = "clear reporting"
    article.difficulty = 52
    article.quality_score = 8.0
    article.refined_content = "Refined body."
    return article


class TestSerialization:
    def test_roundtrip_preserves_fields(self):
        original = _article("First", "https://example.com/first")
        restored = article_from_dict(article_to_dict(original))

        assert restored.title == original.title
        assert restored.link == original.link
        assert restored.published == original.published
        assert restored.score == 8.4
        assert restored.reason == "clear reporting"
        assert restored.difficulty == 52
        assert restored.quality_score == 8.0
        assert restored.refined_content == "Refined body."
        assert restored.category == "News"

    def test_missing_fields_use_defaults(self):
        restored = article_from_dict({"title": "Bare", "link": "https://example.com/bare"})
        assert restored.source_weight == 1.0
        assert restored.published is None
        assert restored.score is None


class TestDailyCache:
    def test_saves_articles_in_day_file_and_index(self, tmp_path):
        cache = DailyArticleCache(tmp_path / "articles")
        path = cache.save_articles([_article("First", "https://example.com/first")], when=DAY_ONE)

        assert path == tmp_path / "articles" / "2026-12-18.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["date"] == "2026-12-18"
        assert len(payload["articles"]) == 1

        index = json.loads((tmp_path / "articles" / "index.json").read_text(encoding="utf-8"))
        assert index["total_days"] == 1
        assert index["total_articles"] == 1
        assert index["days"] == [
            {
                "date": "2026-12-18",
                "file": "2026-12-18.json",
                "count": 1,
                "updated_at": "2026-12-18T08:00:00+00:00",
                "categories": {"News": 1},
            }
        ]

    def test_same_day_merges_and_deduplicates(self, tmp_path):
        cache = DailyArticleCache(tmp_path / "articles")
        cache.save_articles([_article("First", "https://example.com/first")], when=DAY_ONE)
        cache.save_articles(
            [
                _article("First duplicate", "https://example.com/first"),
                _article("Second", "https://example.com/second"),
            ],
            when=DAY_ONE,
        )

        articles = cache.load_articles("2026-12-18")
        assert [item.title for item in articles] == ["First duplicate", "Second"]

    def test_different_days_get_separate_files_and_ordered_index(self, tmp_path):
        cache = DailyArticleCache(tmp_path / "articles")
        cache.save_articles([_article("Day one", "https://example.com/1")], when=DAY_ONE)
        cache.save_articles(
            [_article("Day two", "https://example.com/2", category="Science")], when=DAY_TWO
        )

        index = json.loads((tmp_path / "articles" / "index.json").read_text(encoding="utf-8"))
        assert [entry["date"] for entry in index["days"]] == ["2026-12-19", "2026-12-18"]
        assert index["total_days"] == 2
        assert index["total_articles"] == 2
        assert cache.day_path("2026-12-19").exists()

    def test_empty_input_writes_nothing(self, tmp_path):
        cache = DailyArticleCache(tmp_path / "articles")
        assert cache.save_articles([], when=DAY_ONE) is None
        assert not (tmp_path / "articles").exists()

    def test_corrupt_day_file_is_skipped_in_index(self, tmp_path):
        root = tmp_path / "articles"
        root.mkdir(parents=True)
        (root / "2026-12-17.json").write_text("{broken", encoding="utf-8")
        cache = DailyArticleCache(root)

        cache.save_articles([_article("Ok", "https://example.com/ok")], when=DAY_ONE)

        index = json.loads((root / "index.json").read_text(encoding="utf-8"))
        assert [entry["date"] for entry in index["days"]] == ["2026-12-18"]
        assert cache.load_articles("2026-12-17") == []
