import unittest
from unittest.mock import Mock, patch

from app import web_search


class WebSearchTests(unittest.TestCase):
    @patch("app.web_search.requests.get")
    def test_duckduckgo_search_parses_results_without_api_key(self, get):
        get.return_value = Mock(
            status_code=200,
            text='<div class="result"><a class="result__a" href="https://example.com/p">Example product</a><a class="result__snippet">Useful detail</a></div>',
        )
        with patch.dict("os.environ", {}, clear=True):
            hits = web_search.search("example product")
        self.assertEqual(hits[0]["title"], "Example product")
        self.assertEqual(hits[0]["url"], "https://example.com/p")
        self.assertEqual(hits[0]["source"], "duckduckgo")

    def test_firecrawl_is_not_used_for_broad_non_asin_queries(self):
        with patch("app.web_search._firecrawl_search") as firecrawl, \
             patch("app.web_search._ddg_search", return_value=([{
                 "title": "Example product", "url": "https://example.com/p",
                 "description": "Useful detail", "source": "duckduckgo",
             }], {"provider": "duckduckgo", "status": "ok", "result_count": 1})):
            result = web_search.search_detailed("example product")
        firecrawl.assert_not_called()
        self.assertEqual(result["results"][0]["source"], "duckduckgo")

    def test_bing_tracking_redirect_is_unwrapped(self):
        import base64
        from urllib.parse import urlencode

        destination = "https://manufacturer.example/products/widget"
        encoded = "a1" + base64.urlsafe_b64encode(destination.encode()).decode().rstrip("=")
        tracking = "https://www.bing.com/ck/a?" + urlencode({"u": encoded})
        self.assertEqual(web_search._normalize_search_url(tracking), destination)

    def test_bing_tracking_redirect_rejects_non_public_or_bing_destinations(self):
        import base64
        from urllib.parse import urlencode

        for destination in ("javascript:alert(1)", "https://www.bing.com/search?q=x",
                            "http://127.0.0.1/admin"):
            encoded = "a1" + base64.urlsafe_b64encode(destination.encode()).decode().rstrip("=")
            tracking = "https://www.bing.com/ck/a?" + urlencode({"u": encoded})
            self.assertEqual(web_search._normalize_search_url(tracking), tracking)

    def test_bing_parser_unwraps_urls_and_rejects_unrelated_asin_results(self):
        import base64
        from urllib.parse import urlencode

        target = "https://manufacturer.example/products/widget"
        encoded = "a1" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
        tracking = "https://www.bing.com/ck/a?" + urlencode({"u": encoded})
        html = f"""
        <ol>
          <li class="b_algo"><h2><a href="{tracking}">San Francisco weather forecast</a></h2>
            <div class="b_caption"><p>Current weather and local forecast</p></div></li>
          <li class="b_algo"><h2><a href="{tracking}">B0GJS2MBLV Product Manual</a></h2>
            <div class="b_caption"><p>Manual and product specifications for B0GJS2MBLV</p></div></li>
        </ol>
        """
        hits = web_search._parse_bing_html(
            html, 10, query='"B0GJS2MBLV" product manual'
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["url"], target)
        self.assertEqual(hits[0]["raw_url"], tracking)


    def test_duckduckgo_parser_supports_testid_result_markup(self):
        html = """
        <article data-testid="result">
          <a data-testid="result-title-a" href="https://maker.example/widget">Widget product</a>
          <div data-testid="result-snippet">Manufacturer product details</div>
        </article>
        """
        hits = web_search._parse_ddg_html(html, 5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["title"], "Widget product")
        self.assertEqual(hits[0]["url"], "https://maker.example/widget")

    def test_bing_parser_supports_results_container_without_b_algo_class(self):
        html = """
        <ol id="b_results">
          <li><h2><a href="https://maker.example/widget">B0GJS2MBLV product guide</a></h2>
          <p>Details for ASIN B0GJS2MBLV</p></li>
        </ol>
        """
        hits = web_search._parse_bing_html(html, 5, query="B0GJS2MBLV product guide")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["url"], "https://maker.example/widget")

    def test_search_page_debug_is_bounded_and_reports_selector_counts(self):
        html = "<html><head><title>Search page</title></head><body>" + ("visible result " * 500) + "</body></html>"
        debug = web_search._search_page_debug(html, "https://search.example/", 200, "test")
        self.assertEqual(debug["page_title"], "Search page")
        self.assertIn("bing_result", debug["selector_counts"])
        self.assertLessEqual(len(debug["visible_text_prefix"]), 900)
        self.assertLessEqual(len(debug["html_excerpt"]), 1200)

    def test_duckduckgo_duck_image_challenge_is_classified_as_blocked(self):
        self.assertTrue(web_search._is_challenge_page(
            "Unfortunately, bots use DuckDuckGo too. Select all squares containing a duck."
        ))

    def test_bing_raw_result_count_distinguishes_irrelevant_asin_results(self):
        html = """
        <ol id="b_results">
          <li class="b_algo"><h2><a href="https://example.com/unrelated">Unrelated result</a></h2></li>
          <li class="b_algo"><h2><a href="https://example.com/another">Another unrelated result</a></h2></li>
        </ol>
        """
        self.assertEqual(web_search._bing_organic_link_count(html), 2)
        self.assertEqual(web_search._parse_bing_html(html, 10, query="B0GJS2MBLV product"), [])

    @patch("app.web_search.requests.get")
    def test_bing_reports_no_relevant_results_when_asin_filter_rejects_parsed_serp(self, get):
        get.return_value = Mock(
            status_code=200,
            url="https://www.bing.com/search?q=B0GJS2MBLV",
            text='<ol id="b_results"><li class="b_algo"><h2><a href="https://example.com/unrelated">Unrelated product</a></h2></li></ol>',
        )
        hits, diagnostic = web_search._bing_search("B0GJS2MBLV", 10)
        self.assertEqual(hits, [])
        self.assertEqual(diagnostic["status"], "no_relevant_results")
        self.assertEqual(diagnostic["raw_organic_link_count"], 1)

    @patch("app.web_search.requests.post")
    def test_firecrawl_search_uses_keyless_api_and_filters_exact_asin(self, post):
        post.return_value = Mock(
            status_code=200,
            json=lambda: {"success": True, "data": {"web": [
                {"title": "Unrelated product page", "url": "https://example.com/unrelated",
                 "description": "A different item"},
                {"title": "B0GJS2MBLV Product Manual", "url": "https://maker.example/manual",
                 "description": "Manual for ASIN B0GJS2MBLV"},
            ]}},
        )
        with patch.dict("os.environ", {}, clear=True):
            hits, diagnostic = web_search._firecrawl_search("B0GJS2MBLV product", 10)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["url"], "https://maker.example/manual")
        self.assertEqual(hits[0]["source"], "firecrawl")
        self.assertEqual(diagnostic["status"], "ok")
        self.assertEqual(diagnostic["raw_result_count"], 2)
        self.assertNotIn("Authorization", post.call_args.kwargs["headers"])

    @patch("app.web_search.requests.post")
    def test_firecrawl_reports_when_exact_asin_filter_rejects_every_result(self, post):
        post.return_value = Mock(
            status_code=200,
            json=lambda: {"success": True, "data": {"web": [
                {"title": "Unrelated page", "url": "https://example.com/a",
                 "description": "No matching identifier"},
            ]}},
        )
        hits, diagnostic = web_search._firecrawl_search("B0GJS2MBLV", 10)
        self.assertEqual(hits, [])
        self.assertEqual(diagnostic["status"], "no_relevant_results")

    def test_challenge_detection_includes_security_checks(self):
        self.assertTrue(web_search._is_challenge_page("Security check: prove you are not a robot"))

    @patch("app.web_search.socket.getaddrinfo")
    def test_private_addresses_are_rejected(self, getaddrinfo):
        getaddrinfo.return_value = [(None, None, None, None, ("127.0.0.1", 80))]
        with self.assertRaises(ValueError):
            web_search._check_public("http://localhost/admin")


    def test_product_jsonld_and_image_metadata_are_extracted(self):
        html = """<html><head><title>Listing</title>
        <script type="application/ld+json">
        {"@type":"Product","name":"Sample Lamp","brand":{"@type":"Brand","name":"Sample"},"image":["https://cdn.example/item.jpg"],"description":"A test product"}
        </script></head><body></body></html>"""
        from bs4 import BeautifulSoup
        data = web_search._page_metadata(BeautifulSoup(html, "html.parser"))
        self.assertEqual(data["product_name"], "Sample Lamp")
        self.assertEqual(data["brand"], "Sample")
        self.assertIn("https://cdn.example/item.jpg", data["image_urls"])

    @patch("app.web_search._fetch_static")
    def test_js_render_is_only_attempted_for_sparse_pages(self, fetch_static):
        fetch_static.return_value = {"url": "https://example.com", "status": 200,
                                     "title": "", "text": "short", "rendered": False}
        with patch("app.web_search._fetch_playwright", return_value={"rendered": True}) as browser:
            result = web_search.fetch("https://example.com", render_js=True)
        browser.assert_called_once()
        self.assertTrue(result["rendered"])

    @patch("app.web_search._fetch_static")
    def test_js_render_skipped_for_sufficient_static_content(self, fetch_static):
        fetch_static.return_value = {"url": "https://example.com", "status": 200,
                                     "title": "", "text": "x" * 600, "rendered": False}
        with patch("app.web_search._fetch_playwright") as browser:
            result = web_search.fetch("https://example.com", render_js=True)
        browser.assert_not_called()
        self.assertFalse(result["rendered"])


if __name__ == "__main__":
    unittest.main()
