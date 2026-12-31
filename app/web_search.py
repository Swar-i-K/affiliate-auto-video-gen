"""Free, GitHub-Actions-native web search and page extraction.

Search: optional Brave API, DuckDuckGo and Bing HTML, then a visible-policy Playwright Chrome/Chromium browser fallback.
Page fetch: requests + BeautifulSoup, with optional Playwright rendering for JS pages.
This uses public pages only; it does not solve CAPTCHAs, log in, or bypass access controls.
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import re
import socket
import time
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BRAVE = "https://api.search.brave.com/res/v1/web/search"
DDG = "https://html.duckduckgo.com/html/"
USER_AGENT = "AffiliateControlCenterResearch/1.0 (+https://github.com/Swar-i-K/affiliate-control-center)"
TIMEOUT = int(os.getenv("WEB_FETCH_TIMEOUT", "20"))
MAX_BODY = 3_000_000


def _check_public(url: str) -> None:
    """Reject non-HTTP and non-public destinations, including redirect targets."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise ValueError("Only public HTTP(S) URLs are supported")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve host: {p.hostname}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("Refusing to fetch a non-public address")



def _product_jsonld(soup: BeautifulSoup) -> dict:
    """Find Product JSON-LD without assuming a single schema layout."""
    def walk(value):
        if isinstance(value, list):
            for child in value:
                yield from walk(child)
        elif isinstance(value, dict):
            kind = value.get("@type", [])
            kinds = kind if isinstance(kind, list) else [kind]
            if any(str(k).lower() == "product" for k in kinds):
                yield value
            for key in ("@graph", "mainEntity", "itemListElement"):
                if key in value:
                    yield from walk(value[key])
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.string or node.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        for product in walk(data):
            brand = product.get("brand", {})
            if isinstance(brand, dict):
                brand = brand.get("name", "")
            images = product.get("image", [])
            if isinstance(images, str):
                images = [images]
            return {
                "product_name": product.get("name", ""),
                "brand": brand or "",
                "description": product.get("description", ""),
                "image_urls": images if isinstance(images, list) else [],
                "sku": product.get("sku", ""),
                "gtin": product.get("gtin13") or product.get("gtin") or "",
            }
    return {}


def _page_metadata(soup: BeautifulSoup) -> dict:
    def meta(*names):
        for name in names:
            node = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
            if node and node.get("content"):
                return node["content"].strip()
        return ""
    product = _product_jsonld(soup)
    images = list(product.get("image_urls", []))
    for value in (meta("og:image", "twitter:image"),):
        if value:
            images.append(value)
    for img in soup.select("#landingImage, #imgTagWrapperId img, img[data-old-hires]"):
        value = img.get("data-old-hires") or img.get("src")
        if value:
            images.append(value)
    for img in soup.select("[data-a-dynamic-image]"):
        raw = img.get("data-a-dynamic-image", "")
        try:
            images.extend(json.loads(raw).keys())
        except (json.JSONDecodeError, TypeError):
            pass
    product["image_urls"] = list(dict.fromkeys(
        url for url in images if isinstance(url, str) and url.startswith(("https://", "http://"))
    ))[:20]
    product["meta_title"] = meta("og:title", "twitter:title")
    product["meta_description"] = meta("og:description", "description")
    return product

def _clean_text(soup: BeautifulSoup) -> str:
    for node in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        node.decompose()
    return re.sub(r"\n{3,}", "\n\n", soup.get_text("\n", strip=True))[:30000]


def _firecrawl_search(query: str, count: int) -> tuple[list[dict], dict]:
    """Search via Firecrawl's API; keyless access is supported with bounded free limits."""
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": USER_AGENT}
    key = os.getenv("FIRECRAWL_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        response = requests.post(
            "https://api.firecrawl.dev/v2/search",
            json={"query": query, "limit": min(max(count, 1), 20), "sources": ["web"]},
            headers=headers, timeout=TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        rows = (payload.get("data") or {}).get("web") or []
        raw_count = len(rows)
        hits = []
        for item in rows:
            url = item.get("url", "")
            title = item.get("title", "")
            description = item.get("description", "") or item.get("snippet", "")
            if (url.startswith(("https://", "http://"))
                    and _asin_result_is_relevant(title, description, query)):
                hits.append({"title": title, "url": url, "description": description,
                             "source": "firecrawl"})
        if hits:
            status, error = "ok", ""
        elif raw_count:
            status = "no_relevant_results"
            error = "Firecrawl returned web results, but none contained the exact requested ASIN; results were safely rejected"
        else:
            status, error = "no_results", ""
        return hits[:count], {"provider": "firecrawl", "status": status,
                              "http_status": response.status_code,
                              "raw_result_count": raw_count, "result_count": len(hits),
                              **({"error": error} if error else {})}
    except Exception as exc:
        return [], {"provider": "firecrawl", "status": "unavailable",
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}", "result_count": 0}


def _brave_search(query: str, count: int) -> tuple[list[dict], dict]:
    key = os.getenv("BRAVE_SEARCH_API_KEY")
    if not key:
        return [], {"provider": "brave", "status": "not_configured", "result_count": 0}
    try:
        response = requests.get(
            BRAVE, params={"q": query, "count": min(max(count, 1), 20)},
            headers={"X-Subscription-Token": key, "Accept": "application/json",
                     "User-Agent": USER_AGENT}, timeout=TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        hits = [
            {"title": item.get("title", ""), "url": item.get("url", ""),
             "description": item.get("description", ""), "source": "brave"}
            for item in data.get("web", {}).get("results", [])
            if item.get("url")
        ]
        return hits, {"provider": "brave", "status": "ok" if hits else "no_results",
                      "http_status": response.status_code, "result_count": len(hits)}
    except Exception as exc:
        return [], {"provider": "brave", "status": "unavailable",
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}", "result_count": 0}


def _is_challenge_page(text: str) -> bool:
    low = (text or "").lower()
    markers = (
        "captcha", "unusual traffic", "automated requests", "verify you are human",
        "robot check", "access denied", "temporarily blocked", "consent.google.com",
        "security check", "too many requests", "anomaly detected", "prove you are not",
        "unfortunately, bots use duckduckgo too", "select all squares containing a duck",
        "select all images containing", "complete the following challenge",
    )
    return any(marker in low for marker in markers)


def _search_page_debug(html: str, final_url: str, status_code: int, provider: str) -> dict:
    """Bounded, secret-free evidence for diagnosing SERP markup drift or blocking."""
    soup = BeautifulSoup(html or "", "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    visible = BeautifulSoup(html or "", "html.parser")
    for node in visible(["script", "style", "noscript", "svg"]):
        node.decompose()
    text = re.sub(r"\s+", " ", visible.get_text(" ", strip=True))[:900]
    selectors = {
        "ddg_result": ".result", "ddg_result_link": "a.result__a",
        "ddg_testid": "[data-testid='result-title-a']",
        "bing_result": "li.b_algo", "bing_result_heading": "li.b_algo h2 a",
        "bing_results_container": "#b_results",
        "generic_heading_link": "h2 a[href]",
    }
    counts = {}
    for name, selector in selectors.items():
        try:
            counts[name] = len(soup.select(selector))
        except Exception:
            counts[name] = -1
    # Do not retain scripts, form fields, cookies, or the full provider response.
    for node in soup(["form", "input", "button", "textarea", "select"]):
        node.decompose()
    excerpt = str(soup)[:1200]
    excerpt = re.sub(r"(?is)<(script|style|noscript).*?</\1>", "", excerpt)
    excerpt = re.sub(r"(?i)(value|token|nonce|csrf)=['\"][^'\"]*['\"]", r"\1=[redacted]", excerpt)
    return {
        "provider": provider, "http_status": status_code, "final_url": (final_url if isinstance(final_url, str) else "")[:500],
        "content_length": len(html or ""), "page_title": title[:180],
        "selector_counts": counts, "visible_text_prefix": text,
        "html_excerpt": excerpt[:1200],
    }


def _parse_ddg_html(html: str, count: int) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict] = []
    containers = soup.select(".result, .web-result, article[data-testid='result'], li[data-testid='result']")
    if not containers:
        # Current and legacy DDG layouts expose result-title links differently.
        containers = []
        for link in soup.select("a.result__a[href], a[data-testid='result-title-a'][href]"):
            parent = link.find_parent(["article", "li", "div"])
            if parent:
                containers.append(parent)
            else:
                containers.append(link)
    seen = set()
    for item in containers:
        link = item.select_one("a.result__a[href], a[data-testid='result-title-a'][href], h2 a[href]")
        if not link and getattr(item, "name", None) == "a" and item.get("href"):
            link = item
        if not link or not link.get("href"):
            continue
        url = link["href"]
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith(("https://", "http://")) or url in seen:
            continue
        seen.add(url)
        snippet = item.select_one(".result__snippet, [data-testid='result-snippet'], .snippet, p")
        results.append({
            "title": link.get_text(" ", strip=True), "url": url,
            "description": snippet.get_text(" ", strip=True) if snippet else "",
            "source": "duckduckgo",
        })
        if len(results) >= min(max(count, 1), 20):
            break
    return results



def _normalize_search_url(url: str) -> str:
    """Unwrap Bing's client-side tracking redirect without fetching the Bing interstitial."""
    try:
        parsed = urlparse(unquote(url))
        host = (parsed.hostname or "").lower()
        if not (host == "bing.com" or host.endswith(".bing.com")):
            return url
        if not parsed.path.startswith("/ck/a"):
            return url
        params = parse_qs(parsed.query)
        encoded = (params.get("u") or [""])[0]
        if not encoded:
            return url
        if encoded.startswith("a1"):
            encoded = encoded[2:]
        encoded += "=" * (-len(encoded) % 4)
        decoded = base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8")
        destination = urlparse(decoded)
        destination_host = (destination.hostname or "").lower()
        if (destination.scheme not in ("http", "https") or not destination_host
                or destination.username or destination.password
                or destination_host == "bing.com" or destination_host.endswith(".bing.com")
                or destination_host.endswith(".localhost") or destination_host.endswith(".local")):
            return url
        try:
            if not ipaddress.ip_address(destination_host).is_global:
                return url
        except ValueError:
            pass
        return decoded
    except (ValueError, UnicodeError, binascii.Error):
        return url


def _asin_result_is_relevant(title: str, description: str, query: str) -> bool:
    """For ASIN searches, only keep SERP entries that visibly carry the exact identifier."""
    match = re.search(r"(?<![A-Z0-9])([A-Z0-9]{10})(?![A-Z0-9])", query, re.I)
    if not match:
        return True
    asin = match.group(1).upper()
    visible = f"{title or ''} {description or ''}"
    return bool(re.search(rf"(?<![A-Z0-9]){re.escape(asin)}(?![A-Z0-9])", visible, re.I))

def _bing_organic_link_count(html: str) -> int:
    """Count raw organic Bing result links before exact-ASIN relevance filtering."""
    soup = BeautifulSoup(html or "", "html.parser")
    links = soup.select("li.b_algo h2 a[href], #b_results h2 a[href], main h2 a[href]")
    return len(links)


def _parse_bing_html(html: str, count: int, source: str = "bing", query: str | None = None) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict] = []
    containers = soup.select("li.b_algo, #b_results > li, li[data-bm]")
    if not containers:
        containers = [heading.find_parent(["li", "article", "div"]) or heading.parent
                      for heading in soup.select("#b_results h2 a[href], main h2 a[href]")]
    seen = set()
    for item in containers:
        link = item.select_one("h2 a[href], a[href] h2")
        if not link:
            continue
        raw_url = link.get("href", "")
        url = _normalize_search_url(raw_url)
        if not url.startswith(("https://", "http://")) or url in seen:
            continue
        snippet = item.select_one(".b_caption p, .b_snippet, p")
        title = link.get_text(" ", strip=True)
        description = snippet.get_text(" ", strip=True) if snippet else ""
        if query and not _asin_result_is_relevant(title, description, query):
            continue
        seen.add(url)
        result = {"title": title, "url": url, "description": description, "source": source}
        if raw_url != url:
            result["raw_url"] = raw_url
        results.append(result)
        if len(results) >= min(max(count, 1), 20):
            break
    return results


def _ddg_search(query: str, count: int) -> tuple[list[dict], dict]:
    try:
        response = requests.get(
            DDG, params={"q": query}, headers={"User-Agent": USER_AGENT,
            "Accept": "text/html"}, timeout=TIMEOUT,
        )
        response.raise_for_status()
        body = response.text or ""
        debug = _search_page_debug(body, getattr(response, "url", DDG), response.status_code, "duckduckgo")
        if _is_challenge_page(body):
            return [], {"provider": "duckduckgo", "status": "blocked",
                        "http_status": response.status_code, "result_count": 0,
                        "debug": debug,
                        "error": "Search page presented a challenge or access-denied response"}
        hits = _parse_ddg_html(body, count)
        if hits:
            status = "ok"
        elif "no results" in body.lower() or "no result" in body.lower():
            status = "no_results"
        else:
            status = "parse_error"
        return hits, {"provider": "duckduckgo", "status": status,
                      "http_status": response.status_code, "result_count": len(hits),
                      **({"debug": debug,
                          "error": "HTML loaded but no recognized organic result links were parsed"}
                         if status == "parse_error" else {})}
    except Exception as exc:
        return [], {"provider": "duckduckgo", "status": "unavailable",
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}", "result_count": 0}


def _bing_search(query: str, count: int) -> tuple[list[dict], dict]:
    try:
        response = requests.get(
            "https://www.bing.com/search",
            params={"q": query, "count": min(max(count, 1), 20)},
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"}, timeout=TIMEOUT,
        )
        response.raise_for_status()
        body = response.text or ""
        debug = _search_page_debug(body, getattr(response, "url", "https://www.bing.com/search"), response.status_code, "bing")
        if _is_challenge_page(body):
            return [], {"provider": "bing", "status": "blocked",
                        "http_status": response.status_code, "result_count": 0,
                        "debug": debug,
                        "error": "Search page presented a challenge or access-denied response"}
        raw_link_count = _bing_organic_link_count(body)
        hits = _parse_bing_html(body, count, query=query)
        if hits:
            status, error = "ok", ""
        elif raw_link_count and re.search(r"(?<![A-Z0-9])[A-Z0-9]{10}(?![A-Z0-9])", query, re.I):
            status = "no_relevant_results"
            error = "Bing organic results were parsed, but none contained the exact requested ASIN; results were safely rejected"
        elif "there are no results" in body.lower() or "no results found" in body.lower():
            status, error = "no_results", ""
        else:
            status = "parse_error"
            error = "HTML loaded but no recognized organic result links were parsed"
        return hits, {"provider": "bing", "status": status,
                      "http_status": response.status_code, "result_count": len(hits),
                      "raw_organic_link_count": raw_link_count,
                      **({"debug": debug, "error": error} if error else {})}
    except Exception as exc:
        return [], {"provider": "bing", "status": "unavailable",
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}", "result_count": 0}


def _browser_search(query: str, count: int) -> tuple[list[dict], dict]:
    """Search public SERPs in a real browser engine; never solve or evade challenges."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return [], {"provider": "chrome_chromium", "status": "unavailable",
                    "error": f"Playwright is not installed: {str(exc)[:120]}", "result_count": 0}

    hits: list[dict] = []
    diagnostics: list[dict] = []
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
                browser_name = "chrome"
            except Exception:
                browser = p.chromium.launch(headless=True)
                browser_name = "playwright_chromium"
            try:
                # Use the browser's own user agent. The crawler UA used for static fetches
                # can cause SERPs to serve a bot/challenge page to an otherwise real browser.
                page = browser.new_page()
                page.set_default_navigation_timeout(35000)
                page.set_default_timeout(10000)

                def guard_route(route):
                    try:
                        request_url = route.request.url
                        if request_url.startswith(("http://", "https://")):
                            _check_public(request_url)
                        route.continue_()
                    except Exception:
                        route.abort()

                page.route("**/*", guard_route)
                engines = [
                    ("google", f"https://www.google.com/search?q={quote_plus(query)}&num={min(max(count, 1), 20)}"),
                    ("bing_browser", f"https://www.bing.com/search?q={quote_plus(query)}&count={min(max(count, 1), 20)}"),
                ]
                for provider, url in engines:
                    if len(hits) >= count:
                        break
                    try:
                        response = page.goto(url, wait_until="domcontentloaded")
                        status_code = response.status if response else None
                        page.wait_for_timeout(900)
                        html = page.content()
                        if _is_challenge_page(html):
                            diagnostics.append({
                                "provider": f"{provider}_{browser_name}", "status": "blocked",
                                "http_status": status_code, "result_count": 0,
                                "error": "Browser received a challenge or access-denied page",
                            })
                            continue
                        if provider == "google":
                            soup = BeautifulSoup(html, "html.parser")
                            found = []
                            for link in soup.select("a"):
                                heading = link.select_one("h3")
                                href = link.get("href", "")
                                if heading and href.startswith(("https://", "http://")):
                                    parent = link.parent
                                    snippet = parent.get_text(" ", strip=True) if parent else ""
                                    found.append({
                                        "title": heading.get_text(" ", strip=True), "url": href,
                                        "description": snippet[:500], "source": f"google_{browser_name}",
                                    })
                                    if len(found) >= count:
                                        break
                        else:
                            raw_link_count = _bing_organic_link_count(html)
                            found = _parse_bing_html(html, count, source=f"bing_{browser_name}", query=query)
                        # Search pages sometimes repeat the same URL in sponsored and organic areas.
                        known = {x["url"] for x in hits}
                        found = [x for x in found if x["url"] not in known]
                        hits.extend(found)
                        if found:
                            engine_status, engine_error = "ok", ""
                        elif provider != "google" and raw_link_count and re.search(
                            r"(?<![A-Z0-9])[A-Z0-9]{10}(?![A-Z0-9])", query, re.I
                        ):
                            engine_status = "no_relevant_results"
                            engine_error = "Organic results were parsed, but none contained the exact requested ASIN; results were safely rejected"
                        else:
                            engine_status = "parse_error"
                            engine_error = "Browser loaded a page but no organic result links were parsed"
                        diagnostics.append({
                            "provider": f"{provider}_{browser_name}",
                            "status": engine_status,
                            "http_status": status_code, "result_count": len(found),
                            **({"raw_organic_link_count": raw_link_count} if provider != "google" else {}),
                            **({"error": engine_error} if engine_error else {}),
                        })
                    except Exception as exc:
                        diagnostics.append({
                            "provider": f"{provider}_{browser_name}", "status": "unavailable",
                            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                            "result_count": 0,
                        })
            finally:
                browser.close()
    except Exception as exc:
        diagnostics.append({
            "provider": "chrome_chromium", "status": "unavailable",
            "error": f"{type(exc).__name__}: {str(exc)[:180]}", "result_count": 0,
        })
    return hits[:max(1, count)], {
        "provider": "browser_fallback",
        "status": "ok" if hits else "unavailable",
        "result_count": len(hits),
        "engines": diagnostics,
    }


def search_detailed(query: str, count: int = 8, browser_fallback: bool = False) -> dict:
    """Aggregate public search providers; browser fallback is opt-in for standalone ASIN runs."""
    if not query or not query.strip():
        raise ValueError("Search query cannot be empty")
    count = min(max(int(count), 1), 20)
    diagnostics: list[dict] = []
    provider_hits: list[tuple[str, list[dict]]] = []

    # Firecrawl is used only for exact-ASIN research. Its general web-search
    # results are not sufficiently constrained for broad queries and can swamp
    # ordinary searches with unrelated pages.
    asin_query = bool(re.search(r"(?<![A-Z0-9])[A-Z0-9]{10}(?![A-Z0-9])", query, re.I))
    attempts = [_firecrawl_search] if asin_query else []
    if os.getenv("BRAVE_SEARCH_API_KEY"):
        attempts.append(_brave_search)
    else:
        diagnostics.append({
            "provider": "brave", "status": "not_configured", "result_count": 0,
            "note": "Optional BRAVE_SEARCH_API_KEY is not configured",
        })
    attempts.append(_ddg_search)
    if browser_fallback:
        attempts.append(_bing_search)
    for provider_fn in attempts:
        hits, diagnostic = provider_fn(query.strip(), count)
        diagnostics.append(diagnostic)
        if hits:
            provider_hits.append((diagnostic["provider"], hits))

    merged: list[dict] = []
    seen: set[str] = set()
    # Round-robin across providers so one provider cannot crowd out independent sources.
    max_rows = max((len(items) for _, items in provider_hits), default=0)
    for index in range(max_rows):
        for _, items in provider_hits:
            if index >= len(items):
                continue
            hit = items[index]
            url = hit.get("url", "")
            if not url.startswith(("https://", "http://")) or url in seen:
                continue
            seen.add(url)
            merged.append(hit)
            if len(merged) >= count:
                break
        if len(merged) >= count:
            break

    # Exact-ASIN queries always get a browser pass, even when static HTML returned links.
    # Put browser discoveries first so an independent live SERP is not crowded out
    # by a provider's cached or weakly ranked matches.
    if browser_fallback and (asin_query or len(merged) < count):
        browser_hits, browser_diagnostic = _browser_search(query.strip(), count)
        diagnostics.append(browser_diagnostic)
        independent_browser_hits = []
        for hit in browser_hits:
            url = hit.get("url", "")
            if url.startswith(("https://", "http://")) and url not in seen:
                seen.add(url)
                independent_browser_hits.append(hit)
        if asin_query and independent_browser_hits:
            # Reserve up to two leading result slots for the independent browser pass.
            reserve = min(2, len(independent_browser_hits), count)
            merged = independent_browser_hits[:reserve] + merged[:count - reserve]
        else:
            merged.extend(independent_browser_hits[:max(0, count - len(merged))])

    return {"query": query, "results": merged[:count], "diagnostics": diagnostics}


def search(query: str, count: int = 8) -> list[dict]:
    """Compatibility wrapper returning only public search hits (never placeholder URLs)."""
    return search_detailed(query, count)["results"]


def summarize_search_diagnostics(diagnostics: list[dict]) -> str:
    """Compact, secret-free diagnostics suitable for GitHub Actions logs."""
    parts = []
    for item in diagnostics:
        provider = item.get("provider", "unknown")
        status = item.get("status", "unknown")
        count = item.get("result_count", 0)
        detail = item.get("error", "")
        if item.get("http_status") is not None:
            detail = f"HTTP {item['http_status']}" + (f"; {detail}" if detail else "")
        if provider == "browser_fallback" and item.get("engines"):
            nested = ", ".join(
                f"{x.get('provider')}={x.get('status')}({x.get('result_count', 0)})"
                for x in item["engines"]
            )
            detail = f"{detail}; {nested}" if detail else nested
        parts.append(f"{provider}={status}({count})" + (f": {detail}" if detail else ""))
    return "; ".join(parts) if parts else "no providers were attempted"


def _fetch_static(url: str) -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    current = _normalize_search_url(url)
    response = None
    for _ in range(6):
        _check_public(current)
        response = requests.get(current, headers=headers, timeout=TIMEOUT,
                                allow_redirects=False, stream=True)
        if response.is_redirect and response.headers.get("Location"):
            next_url = urljoin(current, response.headers["Location"])
            response.close()
            current = next_url
            continue
        break
    else:
        raise ValueError("Too many redirects")
    assert response is not None
    try:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "")
        if "html" not in content_type.lower() and "text" not in content_type.lower():
            raise ValueError(f"Unsupported content type: {content_type or 'unknown'}")
        body = response.raw.read(MAX_BODY + 1, decode_content=True)
        if len(body) > MAX_BODY:
            raise ValueError("Page exceeded the 3 MB extraction limit")
        encoding = response.encoding or "utf-8"
        html = body.decode(encoding, errors="replace")
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        metadata = _page_metadata(soup)
        return {"url": current, "status": response.status_code,
                "title": title, "text": _clean_text(soup), "rendered": False,
                "product": metadata}
    finally:
        response.close()


def _fetch_playwright(url: str) -> dict:
    """Optional JS renderer. It does not log in, solve CAPTCHAs or evade access controls."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed; enable the browser dependency in Actions.") from exc
    _check_public(url)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=USER_AGENT)
            def guard_route(route):
                try:
                    _check_public(route.request.url)
                    route.continue_()
                except Exception:
                    route.abort()
            page.route("**/*", guard_route)
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if response is None:
                raise RuntimeError("The browser did not receive a page response")
            if response.status >= 400:
                raise RuntimeError(f"Page returned HTTP {response.status}")
            final_url = page.url
            _check_public(final_url)
            page.wait_for_timeout(1200)
            html = page.content()
            soup = BeautifulSoup(html, "html.parser")
            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            metadata = _page_metadata(soup)
            return {"url": final_url, "status": response.status,
                    "title": title, "text": _clean_text(soup), "rendered": True,
                    "product": metadata}
        finally:
            browser.close()


def fetch(url: str, render_js: bool | None = None) -> dict:
    """Extract a public page; optionally render JavaScript pages with Playwright."""
    result = _fetch_static(url)
    use_browser = render_js if render_js is not None else os.getenv("WEB_RENDER_JS", "").lower() in ("1", "true", "yes")
    if use_browser and len(result.get("text", "").strip()) < 500:
        try:
            return _fetch_playwright(result["url"])
        except Exception as exc:
            result["render_warning"] = str(exc)
    result["fetched_at"] = int(time.time())
    return result

def extract_product(url: str, render_js: bool | None = None) -> dict:
    """Extract evidence-backed product identity and image candidates from a public product page."""
    result = fetch(url, render_js=render_js)
    product = result.get("product") or {}
    asin_match = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)", result["url"], re.I)
    name = product.get("product_name") or product.get("meta_title") or result.get("title", "")
    description = product.get("description") or product.get("meta_description", "")
    status = "needs_review" if not name or result.get("status", 500) >= 400 else "extracted"
    return {
        "asin": asin_match.group(1).upper() if asin_match else "",
        "product_name": name,
        "brand": product.get("brand", ""),
        "description": description,
        "image_urls": product.get("image_urls", []),
        "source_url": result["url"],
        "http_status": result.get("status"),
        "rendered": result.get("rendered", False),
        "extraction_status": status,
        "evidence_note": "Page metadata/schema extraction only; verify claims against the cited source before publishing.",
    }



def research(query: str, count: int = 8, fetch_top: int = 3) -> dict:
    """Search and fetch a small, bounded set of public source pages with provider diagnostics."""
    result = search_detailed(query, count)
    pages = []
    for hit in result["results"]:
        url = hit.get("url", "")
        if not url.startswith(("https://", "http://")) or len(pages) >= max(0, min(fetch_top, 5)):
            continue
        try:
            pages.append(fetch(url))
        except Exception as exc:
            pages.append({"url": url, "extraction_status": "failed", "error": str(exc)})
    return {
        "query": query,
        "search_results": result["results"],
        "search_diagnostics": result["diagnostics"],
        "fetched_sources": pages,
    }


if __name__ == "__main__":
    import argparse
    import json as _json

    parser = argparse.ArgumentParser(description="Free web search and product-page extraction")
    parser.add_argument("--query", help="Search the public web")
    parser.add_argument("--url", help="Fetch a public page")
    parser.add_argument("--research", action="store_true", help="Search and fetch a bounded set of source pages")
    parser.add_argument("--extract-product", action="store_true", help="Extract product metadata and image candidates")
    parser.add_argument("--render-js", action="store_true", help="Use Playwright when the static page is sparse")
    parser.add_argument("--count", type=int, default=8)
    args = parser.parse_args()
    if args.query and args.research:
        output = research(args.query, args.count)
    elif args.query:
        output = search(args.query, args.count)
    elif args.url and args.extract_product:
        output = extract_product(args.url, render_js=args.render_js)
    elif args.url:
        output = fetch(args.url, render_js=args.render_js)
    else:
        parser.error("Provide --query or --url")
    print(_json.dumps(output, ensure_ascii=False, indent=2))
