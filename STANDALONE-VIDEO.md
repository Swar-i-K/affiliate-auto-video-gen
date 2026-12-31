# Standalone ASIN-to-Video System

This is a separate workflow and code path: **Actions → Standalone ASIN-to-Video (Independent)**. It does not call `adagent`, does not use `video-from-project.yml`, and does not alter or overwrite `projects/`, the existing video engine, or existing pipeline state.

## Fresh-ASIN run

Enter a new 10-character ASIN. The system creates `standalone_projects/<ASIN>/` from zero and automatically:
1. Searches public non-Amazon sources using six query variants for the ASIN, product identity, brand/manufacturer, model/specifications and product features. It uses the optional Brave API, DuckDuckGo HTML, Bing HTML and a Playwright browser pass.
2. For exact-ASIN searches, opens public Google/Bing results in Playwright-controlled Google Chrome Stable. The workflow installs Chrome if the runner does not already have it; Playwright Chromium remains the browser fallback. It requests up to 12 results per query and inspects up to 30 candidate pages, while retaining strict exact-ASIN verification.
3. Extracts source-backed product statements and writes `facts.yaml` plus source records.
4. Creates a narration script and scene plan.
5. Discovers product image candidates from source-page metadata.
6. Uses discovered product media only if you confirm you have permission; otherwise it renders original typographic product-review visuals, not fabricated product photos.
7. Generates narration, renders an MP4 with FFmpeg, and verifies the output with ffprobe.

## Important source and CAPTCHA boundary

This system **does not scrape Amazon product pages or bypass CAPTCHA**. A CAPTCHA solved in your own Amazon browser is not shared with a GitHub-hosted runner. The browser fallback is ordinary headless Chrome/Chromium navigation to public search pages; it does not use stealth plugins, solve challenges, log in, or evade access controls. The ASIN is used as a search key; facts are gathered from independent public sources. If public sources cannot corroborate the ASIN and product identity, or cannot provide at least three evidence-backed statements, the workflow fails clearly rather than inventing facts.

The system can discover image URLs, but public visibility does not prove reuse rights. The workflow therefore asks you to confirm media rights before downloading and using them. If you leave that off, it still renders a complete MP4 using original text-led scenes. Do not confirm unless you have the necessary rights.

## Output

`standalone_projects/<ASIN>/` contains:
- `facts.yaml` — sourced claims and source links
- `research_sources.json` — fetched sources and extracted evidence
- `search_diagnostics.json` — provider-by-provider search outcomes, including blocked pages and HTML parse failures
- `search_candidates.json` — candidate titles, URLs, queries and search providers
- `research_debug.json` — pages inspected, pages fetched, exact-ASIN matches and research status. These diagnostic files are also saved and uploaded when identity verification fails, so failed runs can be investigated and safely retried.
- `script.md` / `script.json` — narration and scene plan
- `media_manifest.json` — candidate/used media and rights status
- `out/final.mp4` — finished video
- `run_report.json` — completion summary

The workflow uploads this folder as a GitHub Actions artifact. It does not commit generated projects into the existing project tree.

## Required secrets

- `BRAVE_SEARCH_API_KEY` is optional; when configured, Brave results are combined with DuckDuckGo and Bing.
- No Google/Chrome API key is required. The workflow ensures Google Chrome Stable is installed, then installs Playwright Chromium as a fallback. The research code launches the branded Chrome channel first and uses Playwright Chromium only if Chrome cannot launch.
- `GROQ_API_KEY` is currently reserved for later script-quality enrichment; this first independent version uses deterministic evidence-only narration and does not require it.

## Honest limitation

A fresh ASIN is not guaranteed to be researchable from public non-Amazon sources. The system deliberately stops when product identity or evidence is insufficient. This is preferable to fabricating product facts. For product-specific Amazon listing data and Amazon-provided media, use an authorized Amazon Associates API/feed workflow; manual CAPTCHA solving on a separate page does not grant the cloud runner access to that browser session.
