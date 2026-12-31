import tempfile
import unittest
from pathlib import Path

from standalone_video import (
    safe_asin, source_allowed, make_script, research, is_retryable_research_folder
)
from app import web_search
from unittest.mock import patch


class StandaloneVideoTests(unittest.TestCase):
    def test_asin_validation(self):
        self.assertEqual(safe_asin("b07nqpygyd"), "B07NQPYGYD")
        with self.assertRaises(SystemExit):
            safe_asin("not-an-asin")

    def test_amazon_pages_are_never_research_sources(self):
        self.assertFalse(source_allowed("https://www.amazon.com/dp/B07NQPYGYD"))
        self.assertTrue(source_allowed("https://brand.example/products/widget"))

    def test_research_accepts_asin_in_fetched_product_page_body(self):
        asin = "B0GJS2MBLV"
        hits = [
            {"title": "Product details and specifications", "url": "https://brand.example/item",
             "description": "Official product information"}
        ]
        page = {
            "url": "https://brand.example/item",
            "title": "Example Widget | Brand",
            "text": f"ASIN: {asin}. This product has a durable outer shell for daily use. "
                    "The package includes a charging cable and setup guide. "
                    "The manufacturer lists a compact design for small spaces.",
            "product": {"product_name": "Example Widget", "description": "Official product page"}
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch("standalone_video.web_search.search_detailed", return_value={"results": hits, "diagnostics": []}), \
                 patch("standalone_video.web_search.fetch", return_value=page):
                facts = research(asin, Path(tmp))
        self.assertEqual(facts["product_name"], "Example Widget")
        self.assertEqual(len(facts["evidence"]), 3)

    def test_research_accepts_exact_asin_in_body_with_descriptive_page_title(self):
        asin = "B0GJS2MBLV"
        hits = [{"title": "Search result", "url": "https://brand.example/lisunar-warmer",
                 "description": "Brand product listing", "source": "bing"}]
        page = {
            "url": "https://brand.example/lisunar-warmer",
            "title": "LISUNAR Candle Warmer Lamp with Timer | Brand",
            "text": f"Product identifier: {asin}. This candle warmer includes an adjustable lamp head. "
                    "The manufacturer lists three brightness settings for the lamp. "
                    "The product package includes two replacement bulbs.",
            "product": {},
        }
        with tempfile.TemporaryDirectory() as tmp, \
             patch("standalone_video.web_search.search_detailed", return_value={"results": hits, "diagnostics": []}) as search, \
             patch("standalone_video.web_search.fetch", return_value=page):
            facts = research(asin, Path(tmp))
        search.assert_any_call(f'"{asin}"', 12, browser_fallback=True)
        self.assertEqual(facts["product_name"], "LISUNAR Candle Warmer Lamp with Timer | Brand")
        self.assertEqual(len(facts["evidence"]), 3)

    def test_research_inspects_candidates_beyond_the_old_18_page_limit(self):
        asin = "B0GJS2MBLV"
        hits = [
            {"title": f"Directory listing {i}", "url": f"https://catalog.example/item-{i}",
             "description": "Generic category page", "source": "bing"}
            for i in range(20)
        ]

        def page_for_url(url, render_js=False):
            if url.endswith("item-19"):
                return {
                    "url": url,
                    "title": "LISUNAR Candle Warmer Lamp with Timer | Product details",
                    "text": f"ASIN: {asin}. It has an adjustable lamp height for jar candles. "
                            "The lamp offers three brightness levels for fragrance release. "
                            "Two bulbs are included in the product package.",
                    "product": {},
                }
            return {
                "url": url, "title": "Catalog category listing",
                "text": "General home decor category without an ASIN or product details.",
                "product": {},
            }

        with tempfile.TemporaryDirectory() as tmp, \
             patch("standalone_video.web_search.search_detailed", return_value={"results": hits, "diagnostics": []}), \
             patch("standalone_video.web_search.fetch", side_effect=page_for_url) as fetch:
            facts = research(asin, Path(tmp))
        self.assertEqual(fetch.call_count, 20)
        self.assertIn("LISUNAR", facts["product_name"])

    def test_failed_identity_research_saves_debug_artifacts(self):
        asin = "B0GJS2MBLV"
        hits = [{"title": "Unrelated category page", "url": "https://catalog.example/category",
                 "description": "Generic listing", "source": "bing"}]
        page = {
            "url": "https://catalog.example/category", "title": "Home decor category",
            "text": "This page does not identify the requested product.",
            "product": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with patch("standalone_video.web_search.search_detailed", return_value={"results": hits, "diagnostics": []}), \
                 patch("standalone_video.web_search.fetch", return_value=page):
                with self.assertRaisesRegex(RuntimeError, "research_debug.json"):
                    research(asin, folder)
            self.assertTrue((folder / "search_diagnostics.json").is_file())
            self.assertTrue((folder / "search_candidates.json").is_file())
            self.assertTrue((folder / "research_sources.json").is_file())
            self.assertTrue((folder / "research_debug.json").is_file())

    def test_only_research_diagnostic_folder_is_safe_to_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "B0GJS2MBLV"
            folder.mkdir()
            (folder / "search_diagnostics.json").write_text("[]", encoding="utf-8")
            (folder / "research_debug.json").write_text("{}", encoding="utf-8")
            self.assertTrue(is_retryable_research_folder(folder))
            (folder / "facts.yaml").write_text("asin: B0GJS2MBLV", encoding="utf-8")
            self.assertFalse(is_retryable_research_folder(folder))

    def test_research_rejects_asin_only_substring_match(self):
        asin = "B0GJS2MBLV"
        hits = [{"title": "Unrelated page", "url": "https://brand.example/item",
                 "description": "Mentions B0GJS2MBLVX as an unrelated code"}]
        page = {"url": "https://brand.example/item", "title": "Unrelated page",
                "text": "This unrelated page contains enough words to look like content.",
                "product": {}}
        with tempfile.TemporaryDirectory() as tmp:
            with patch("standalone_video.web_search.search_detailed", return_value={"results": hits, "diagnostics": []}), \
                 patch("standalone_video.web_search.fetch", return_value=page):
                with self.assertRaisesRegex(RuntimeError, "Could not corroborate ASIN"):
                    research(asin, Path(tmp))

    def test_ddg_parser_extracts_organic_results(self):
        html = """
        <div class="result">
          <a class="result__a" href="https://brand.example/widget">Example Widget</a>
          <a class="result__snippet">Manufacturer product page</a>
        </div>
        """
        hits = web_search._parse_ddg_html(html, 5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["url"], "https://brand.example/widget")
        self.assertEqual(hits[0]["source"], "duckduckgo")

    def test_ddg_challenge_is_not_reported_as_no_results(self):
        class Response:
            status_code = 200
            text = "<html><title>Verify you are human</title><body>unusual traffic CAPTCHA</body></html>"
            def raise_for_status(self):
                return None

        with patch("app.web_search.requests.get", return_value=Response()):
            hits, diagnostic = web_search._ddg_search('"B0GJS2MBLV" product', 8)
        self.assertEqual(hits, [])
        self.assertEqual(diagnostic["status"], "blocked")
        self.assertNotEqual(diagnostic["status"], "no_results")

    def test_changed_ddg_html_is_reported_as_parse_error(self):
        class Response:
            status_code = 200
            text = "<html><body><div class='new-layout'>Search page changed</div></body></html>"
            def raise_for_status(self):
                return None

        with patch("app.web_search.requests.get", return_value=Response()):
            hits, diagnostic = web_search._ddg_search('"B0GJS2MBLV" product', 8)
        self.assertEqual(hits, [])
        self.assertEqual(diagnostic["status"], "parse_error")
        self.assertIn("no recognized organic result links", diagnostic["error"])

    def test_browser_fallback_runs_for_exact_asin_even_when_static_search_fails(self):
        browser_hit = {"title": "Brand product page", "url": "https://brand.example/product",
                       "description": "ASIN B0GJS2MBLV", "source": "google_chrome"}
        with patch.dict("os.environ", {}, clear=True), \
             patch("app.web_search._ddg_search", return_value=([], {
                 "provider": "duckduckgo", "status": "blocked", "result_count": 0})), \
             patch("app.web_search._bing_search", return_value=([], {
                 "provider": "bing", "status": "parse_error", "result_count": 0})), \
             patch("app.web_search._browser_search", return_value=([browser_hit], {
                 "provider": "browser_fallback", "status": "ok", "result_count": 1})) as browser:
            result = web_search.search_detailed('"B0GJS2MBLV" product', 8, browser_fallback=True)
        browser.assert_called_once()
        self.assertEqual(result["results"][0]["source"], "google_chrome")
        self.assertTrue(any(
            item.get("provider") == "duckduckgo" and item.get("status") == "blocked"
            for item in result["diagnostics"]
        ))

    def test_exact_asin_search_keeps_browser_results_when_static_limit_is_full(self):
        static_hits = [
            {"title": f"Static result {i}", "url": f"https://static.example/{i}",
             "description": "", "source": "duckduckgo"}
            for i in range(8)
        ]
        browser_hits = [
            {"title": f"Browser result {i}", "url": f"https://browser.example/{i}",
             "description": "", "source": "google_chrome"}
            for i in range(2)
        ]
        with patch.dict("os.environ", {}, clear=True), \
             patch("app.web_search._ddg_search", return_value=(static_hits, {
                 "provider": "duckduckgo", "status": "ok", "result_count": 8})), \
             patch("app.web_search._bing_search", return_value=([], {
                 "provider": "bing", "status": "no_results", "result_count": 0})), \
             patch("app.web_search._browser_search", return_value=(browser_hits, {
                 "provider": "browser_fallback", "status": "ok", "result_count": 2})):
            result = web_search.search_detailed('"B0GJS2MBLV" product', 8, browser_fallback=True)
        self.assertEqual(len(result["results"]), 8)
        self.assertEqual(
            sum(1 for item in result["results"] if item["source"] == "google_chrome"),
            2,
        )

    def test_search_returns_no_fake_placeholder_for_empty_results(self):
        with patch.dict("os.environ", {}, clear=True), \
             patch("app.web_search._ddg_search", return_value=([], {
                 "provider": "duckduckgo", "status": "no_results", "result_count": 0})), \
             patch("app.web_search._bing_search", return_value=([], {
                 "provider": "bing", "status": "no_results", "result_count": 0})), \
             patch("app.web_search._browser_search", return_value=([], {
                 "provider": "browser_fallback", "status": "unavailable", "result_count": 0})):
            result = web_search.search_detailed("a genuinely obscure product", 8, browser_fallback=True)
        self.assertEqual(result["results"], [])
        self.assertTrue(all("url" not in item for item in result["results"]))
        self.assertGreaterEqual(len(result["diagnostics"]), 3)

    def test_script_only_uses_supplied_evidence(self):
        facts = {"product_name": "Example Product", "evidence": [
            {"text": "It has a stainless steel housing.", "source_url": "https://brand.example/a"},
            {"text": "The manufacturer lists a 14 ounce capacity.", "source_url": "https://brand.example/b"},
            {"text": "The charging cable is included in the package.", "source_url": "https://brand.example/c"},
        ]}
        script = make_script(facts, "review")
        self.assertIn("Example Product", script[0]["narration"])
        self.assertTrue(any("14 ounce capacity" in s["narration"] for s in script))


if __name__ == "__main__":
    unittest.main()
