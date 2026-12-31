import tempfile
import unittest
from pathlib import Path

from standalone_video import safe_asin, source_allowed, make_script, research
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
        self.assertIn("no known result elements", diagnostic["error"])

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
