"""bpc-fetch fallback: strategy lookup, config parsing and content wiring."""

import pytest

import src.bpcfetch as bpcfetch
import src.content as content_module
from src.config import load_config
from src.content import enrich_article, fetch_with_bpc

from tests.helpers import make_article

BODY = "A recovered article body with enough text to pass the length floor. " * 6


class _FakeStrategy:
    domain = "example.com"

    def bypass_type(self) -> str:
        return "ua:googlebot"


class TestFindStrategy:
    def test_matches_known_domain(self):
        pytest.importorskip("bpc_fetch")
        strategy = bpcfetch.find_strategy("https://www.nytimes.com/2026/01/01/world/story.html")
        assert strategy is not None
        assert strategy.domain == "nytimes.com"

    def test_unknown_domain_returns_none(self):
        pytest.importorskip("bpc_fetch")
        assert bpcfetch.find_strategy("https://example.invalid/article") is None


class TestFetchArticle:
    def test_returns_none_when_dependency_missing(self, monkeypatch):
        monkeypatch.setattr(bpcfetch, "available", lambda: False)
        assert bpcfetch.fetch_article("https://example.com/a", {}) is None

    def test_returns_html_text_and_strategy(self, cfg, monkeypatch):
        monkeypatch.setattr(bpcfetch, "available", lambda: True)
        monkeypatch.setattr(bpcfetch, "find_strategy", lambda url: _FakeStrategy())

        async def fake_fetch(url, strategy, timeout, use_browser):
            return "<html>page</html>", 200, None

        monkeypatch.setattr(bpcfetch, "_fetch_async", fake_fetch)

        result = bpcfetch.fetch_article("https://example.com/a", cfg["extract"])

        assert result == {
            "html": "<html>page</html>",
            "text": "",
            "status": 200,
            "strategy": "ua:googlebot",
        }

    def test_returns_none_on_non_200(self, cfg, monkeypatch):
        monkeypatch.setattr(bpcfetch, "available", lambda: True)
        monkeypatch.setattr(bpcfetch, "find_strategy", lambda url: None)

        async def fake_fetch(url, strategy, timeout, use_browser):
            return "<html>denied</html>", 403, None

        monkeypatch.setattr(bpcfetch, "_fetch_async", fake_fetch)

        assert bpcfetch.fetch_article("https://example.com/a", cfg["extract"]) is None

    def test_returns_none_when_fetch_raises(self, cfg, monkeypatch):
        monkeypatch.setattr(bpcfetch, "available", lambda: True)
        monkeypatch.setattr(bpcfetch, "find_strategy", lambda url: None)

        async def boom(url, strategy, timeout, use_browser):
            raise RuntimeError("network down")

        monkeypatch.setattr(bpcfetch, "_fetch_async", boom)

        assert bpcfetch.fetch_article("https://example.com/a", cfg["extract"]) is None


class TestContentFallback:
    def test_uses_dom_text_from_fallback(self, cfg, monkeypatch):
        cfg["extract"]["bpc_fetch"]["enabled"] = True
        monkeypatch.setattr(content_module, "fetch_html", lambda url, extract_cfg: None)
        monkeypatch.setattr(
            bpcfetch,
            "fetch_article",
            lambda url, extract_cfg: {"html": "<html></html>", "text": BODY, "strategy": "block_js"},
        )

        article = enrich_article(make_article(), cfg["extract"])

        assert article.extraction_failed is False
        assert article.content.startswith("A recovered article body")

    def test_extracts_text_from_fallback_html(self, cfg, monkeypatch):
        cfg["extract"]["bpc_fetch"]["enabled"] = True
        monkeypatch.setattr(content_module, "fetch_html", lambda url, extract_cfg: None)
        monkeypatch.setattr(
            bpcfetch,
            "fetch_article",
            lambda url, extract_cfg: {"html": "<html>page</html>", "text": "", "strategy": "ua:googlebot"},
        )
        monkeypatch.setattr(content_module, "extract", lambda html, **kwargs: BODY)

        article = enrich_article(make_article(), cfg["extract"])

        assert article.extraction_failed is False
        assert article.content.startswith("A recovered article body")

    def test_disabled_by_default(self, cfg, monkeypatch):
        monkeypatch.setattr(content_module, "fetch_html", lambda url, extract_cfg: None)

        def fail(*args, **kwargs):
            raise AssertionError("bpc-fetch must not be called when disabled")

        monkeypatch.setattr(bpcfetch, "fetch_article", fail)

        article = enrich_article(make_article(), cfg["extract"])

        assert article.extraction_failed is True
        assert article.content == ""

    def test_unusable_fallback_still_drops(self, cfg, monkeypatch):
        cfg["extract"]["bpc_fetch"]["enabled"] = True
        monkeypatch.setattr(content_module, "fetch_html", lambda url, extract_cfg: None)
        monkeypatch.setattr(
            bpcfetch,
            "fetch_article",
            lambda url, extract_cfg: {"html": "<html>paywall</html>", "text": "short", "strategy": "x"},
        )
        monkeypatch.setattr(content_module, "extract", lambda html, **kwargs: "short")

        article = enrich_article(make_article(), cfg["extract"])

        assert article.extraction_failed is True
        assert article.content == ""

    def test_fetch_with_bpc_returns_none_when_missing(self, cfg, monkeypatch):
        cfg["extract"]["bpc_fetch"]["enabled"] = True
        monkeypatch.setattr(bpcfetch, "fetch_article", lambda url, extract_cfg: None)
        assert fetch_with_bpc("https://example.com/a", cfg["extract"]) is None


class TestConfig:
    def test_defaults_enable_bpc_fetch(self, tmp_path):
        cfg = load_config(tmp_path / "missing.yaml")
        assert cfg["extract"]["bpc_fetch"] == {
            "enabled": True,
            "use_browser": False,
            "timeout": 30.0,
        }

    def test_boolean_shorthand_disables_fallback(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text("extract:\n  bpc_fetch: false\n", encoding="utf-8")
        cfg = load_config(path)
        assert cfg["extract"]["bpc_fetch"]["enabled"] is False

    def test_timeout_is_clamped(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text(
            "extract:\n  bpc_fetch:\n    timeout: 999\n    use_browser: true\n",
            encoding="utf-8",
        )
        cfg = load_config(path)
        assert cfg["extract"]["bpc_fetch"]["timeout"] == 120.0
        assert cfg["extract"]["bpc_fetch"]["use_browser"] is True
