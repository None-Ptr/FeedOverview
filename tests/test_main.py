"""End-to-end pipeline behaviour without any LLM credentials."""

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import src.main as main_module
from src.categories import Category

from tests.helpers import FakeLLM, make_article

BODY = "A long enough extracted article body for the pipeline tests."


def _fake_enrich(articles, extract_cfg):
    """Simulate trafilatura: items without a body are flagged and get dropped."""
    for article in articles:
        if not article.content:
            article.extraction_failed = True


def _prepare(cfg, tmp_path, monkeypatch):
    cfg["output_path"] = str(tmp_path / "docs" / "feed.xml")
    cfg["seen_path"] = str(tmp_path / "cache" / "seen.json")
    cfg["article_cache_path"] = str(tmp_path / "cache" / "articles")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setattr(main_module, "enrich_all", _fake_enrich)


def test_run_without_llm_writes_valid_feed(cfg, tmp_path, monkeypatch):
    _prepare(cfg, tmp_path, monkeypatch)
    articles = [
        make_article(title="First", link="https://example.com/first", content=BODY),
        make_article(title="Second", link="https://example.com/second", content=BODY),
    ]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    assert main_module.run(cfg) == 0

    root = ET.parse(cfg["output_path"]).getroot()
    items = root.findall("./channel/item")
    assert len(items) == 2
    assert "AI 精简版" in items[0].findtext("description")

    seen = json.loads(open(cfg["seen_path"], encoding="utf-8").read())
    assert "https://example.com/first" in seen["seen"]

    cache_root = Path(cfg["article_cache_path"])
    day_files = sorted(path.name for path in cache_root.glob("*.json"))
    assert len(day_files) == 2 and "index.json" in day_files
    index = json.loads((cache_root / "index.json").read_text(encoding="utf-8"))
    assert index["total_articles"] == 2
    assert index["days"][0]["count"] == 2


def test_second_run_does_not_repeat_links(cfg, tmp_path, monkeypatch):
    _prepare(cfg, tmp_path, monkeypatch)
    articles = [make_article(title="First", link="https://example.com/first", content=BODY)]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    assert main_module.run(cfg) == 0
    assert len(ET.parse(cfg["output_path"]).getroot().findall("./channel/item")) == 1

    assert main_module.run(cfg) == 0
    assert ET.parse(cfg["output_path"]).getroot().findall("./channel/item") == []


def test_low_quality_articles_are_dropped(cfg, tmp_path, monkeypatch):
    _prepare(cfg, tmp_path, monkeypatch)
    cfg["llm"]["refine"]["enabled"] = False
    articles = [
        make_article(title="Junk", link="https://example.com/junk", content=BODY, category="News"),
        make_article(title="Good", link="https://example.com/good", content=BODY, category="News"),
    ]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    def responder(messages):
        return {
            "order": [
                {"index": 0, "score": 9.0, "reason": "clickbait", "difficulty": 20, "quality": 1.5},
                {"index": 1, "score": 8.0, "reason": "good", "difficulty": 50, "quality": 8.5},
            ]
        }

    fake = FakeLLM(responder)
    fake.model = "fake-model"
    monkeypatch.setattr(main_module, "LLMClient", lambda llm_cfg: fake)

    assert main_module.run(cfg) == 0

    root = ET.parse(cfg["output_path"]).getroot()
    assert [item.findtext("title") for item in root.findall("./channel/item")] == ["Good"]


def test_unscored_articles_are_dropped_when_ranking_is_partial(
    cfg, tmp_path, monkeypatch
):
    _prepare(cfg, tmp_path, monkeypatch)
    cfg["llm"]["refine"]["enabled"] = False
    articles = [
        make_article(title="Scored", link="https://example.com/scored", content=BODY, category="News"),
        make_article(title="Unscored", link="https://example.com/unscored", content=BODY, category="News"),
    ]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    def responder(messages):
        return {
            "order": [
                {"index": 0, "score": 8.0, "reason": "good", "difficulty": 50, "quality": 8.0},
            ]
        }

    fake = FakeLLM(responder)
    fake.model = "fake-model"
    monkeypatch.setattr(main_module, "LLMClient", lambda llm_cfg: fake)

    assert main_module.run(cfg) == 0

    root = ET.parse(cfg["output_path"]).getroot()
    assert [item.findtext("title") for item in root.findall("./channel/item")] == ["Scored"]


def test_article_without_body_is_dropped_not_summarised(cfg, tmp_path, monkeypatch):
    _prepare(cfg, tmp_path, monkeypatch)
    articles = [
        make_article(title="Ok", link="https://example.com/ok", content=BODY),
        make_article(title="No body", link="https://example.com/no-body", summary="RSS summary only."),
    ]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    assert main_module.run(cfg) == 0

    items = ET.parse(cfg["output_path"]).getroot().findall("./channel/item")
    assert len(items) == 1
    assert items[0].findtext("title") == "Ok"

    # The dropped link is not marked as seen, so a transient block can recover.
    seen = json.loads(open(cfg["seen_path"], encoding="utf-8").read())
    assert "https://example.com/no-body" not in seen["seen"]


def test_all_extraction_failures_still_produce_a_valid_feed(cfg, tmp_path, monkeypatch):
    _prepare(cfg, tmp_path, monkeypatch)
    articles = [make_article(title="Blocked", link="https://example.com/blocked", summary="Summary.")]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    assert main_module.run(cfg) == 0

    root = ET.parse(cfg["output_path"]).getroot()
    assert root.findall("./channel/item") == []
    assert root.findtext("./channel/title") == "Test Feed"


def test_writes_one_feed_per_category(cfg, tmp_path, monkeypatch):
    _prepare(cfg, tmp_path, monkeypatch)
    cfg["categories"] = [Category("News", "新闻"), Category("Science", "科学")]
    articles = [
        make_article(title="News story", link="https://example.com/news", content=BODY, category="News"),
        make_article(
            title="Science story", link="https://example.com/science", content=BODY, category="Science"
        ),
    ]
    monkeypatch.setattr(main_module, "fetch_all", lambda c: articles)

    assert main_module.run(cfg) == 0

    docs = Path(cfg["output_path"]).parent
    news = ET.parse(docs / "feeds" / "news.xml").getroot()
    science = ET.parse(docs / "feeds" / "science.xml").getroot()
    assert [item.findtext("title") for item in news.findall("./channel/item")] == ["News story"]
    assert [item.findtext("title") for item in science.findall("./channel/item")] == ["Science story"]
    assert news.findtext("./channel/title").endswith("新闻")
    assert science.findtext("./channel/title").endswith("科学")

    combined = ET.parse(cfg["output_path"]).getroot()
    assert len(combined.findall("./channel/item")) == 2
    assert (docs / "index.html").is_file()
