import tempfile
import unittest
from pathlib import Path

from standalone_video import safe_asin, source_allowed, make_script, research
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
            with patch("standalone_video.web_search.search", return_value=hits), \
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
            with patch("standalone_video.web_search.search", return_value=hits), \
                 patch("standalone_video.web_search.fetch", return_value=page):
                with self.assertRaisesRegex(RuntimeError, "Could not corroborate ASIN"):
                    research(asin, Path(tmp))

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
