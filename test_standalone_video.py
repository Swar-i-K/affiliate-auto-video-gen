import tempfile
import unittest
from pathlib import Path

from standalone_video import safe_asin, source_allowed, make_script


class StandaloneVideoTests(unittest.TestCase):
    def test_asin_validation(self):
        self.assertEqual(safe_asin("b07nqpygyd"), "B07NQPYGYD")
        with self.assertRaises(SystemExit):
            safe_asin("not-an-asin")

    def test_amazon_pages_are_never_research_sources(self):
        self.assertFalse(source_allowed("https://www.amazon.com/dp/B07NQPYGYD"))
        self.assertTrue(source_allowed("https://brand.example/products/widget"))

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
