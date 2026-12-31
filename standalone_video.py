"""Independent fresh-ASIN research, evidence, media discovery and FFmpeg renderer.

This module does not import adagent or call the existing video-from-project pipeline.
Amazon pages are never scraped; ASIN is used as a search identifier only.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path
from urllib.parse import urlparse

import yaml
from PIL import Image, ImageDraw, ImageFont

from app import web_search

ROOT = Path(__file__).resolve().parent
PROJECTS = ROOT / "standalone_projects"
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
BLOCKED = {"amazon.com", "www.amazon.com", "m.amazon.com", "amzn.to", "a.co"}


def clean(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def safe_asin(value: str) -> str:
    asin = clean(value).upper()
    if not ASIN_RE.fullmatch(asin):
        raise SystemExit("ASIN must be exactly 10 letters/digits.")
    return asin


def source_allowed(url: str) -> bool:
    p = urlparse(url)
    host = (p.hostname or "").lower().rstrip(".")
    return (p.scheme == "https" and host not in BLOCKED and not host.endswith(".amazon.com") and not re.match(r"^(?:www\.)?amazon\.[a-z.]+$", host) and not host.endswith((".amzn.to", ".a.co")))


RESEARCH_ONLY_FILES = {
    "search_diagnostics.json", "search_candidates.json",
    "research_sources.json", "research_debug.json",
}


def is_retryable_research_folder(folder: Path) -> bool:
    """Allow retry only when a previous run left research diagnostics and no project output."""
    if not folder.is_dir():
        return False
    entries = list(folder.iterdir())
    return bool(entries) and all(
        entry.is_file() and entry.name in RESEARCH_ONLY_FILES for entry in entries
    )


def _descriptive_page_title(value: str) -> bool:
    """Reject generic titles before using page-body ASIN mentions as identity evidence."""
    title = clean(value)
    low = title.lower()
    if len(title) < 12:
        return False
    generic = (
        "search results", "search page", "404", "not found", "access denied",
        "verify you are human", "captcha", "sign in", "log in", "welcome",
        "page unavailable", "just a moment", "home page",
    )
    return not any(term in low for term in generic)


def _write_json(folder: Path, name: str, value) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def research(asin: str, folder: Path) -> dict:
    # More query diversity and a larger candidate set reduce the chance that one
    # search engine's first page hides the exact product listing.
    queries = [
        f'"{asin}"',
        f'"{asin}" product',
        f'"{asin}" manufacturer OR brand',
        f'{asin} model number specifications',
        f'{asin} product listing',
        f'"{asin}" manual features',
    ]
    folder.mkdir(parents=True, exist_ok=True)
    hits, seen = [], set()
    search_diagnostics = []
    for query in queries:
        try:
            search_result = web_search.search_detailed(query, 12, browser_fallback=True)
            for diagnostic in search_result.get("diagnostics", []):
                search_diagnostics.append({"query": query, **diagnostic})
            for hit in search_result.get("results", []):
                url = clean(hit.get("url"))
                if not url or url in seen or not source_allowed(url):
                    continue
                seen.add(url)
                hits.append({"query": query, **hit})
        except Exception as exc:
            search_diagnostics.append({
                "query": query, "provider": "search_pipeline", "status": "error",
                "result_count": 0, "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            })

    candidate_report = [
        {
            "query": hit.get("query", ""),
            "source": hit.get("source", ""),
            "title": clean(hit.get("title")),
            "url": hit.get("url", ""),
            "description": clean(hit.get("description"))[:700],
        }
        for hit in hits
    ]
    _write_json(folder, "search_diagnostics.json", search_diagnostics)
    _write_json(folder, "search_candidates.json", candidate_report)

    diagnostics_text = " | ".join(
        f"{item.get('query', '')}: {web_search.summarize_search_diagnostics([item])}"
        for item in search_diagnostics
    ) or "No provider diagnostics were returned."
    if not hits:
        _write_json(folder, "research_sources.json", [])
        _write_json(folder, "research_debug.json", {
            "asin": asin, "status": "no_search_results",
            "queries": queries, "search_candidates": 0,
            "pages_inspected": 0, "asin_matches": 0,
        })
        raise RuntimeError(
            f"No usable public search results for ASIN {asin}. "
            f"Search-provider diagnostics: {diagnostics_text}"
        )

    evidence, image_candidates = [], []
    page_limit = min(len(hits), 30)
    token = re.compile(rf"(?<![A-Z0-9]){re.escape(asin)}(?![A-Z0-9])", re.I)
    for hit in hits[:page_limit]:
        try:
            page = web_search.fetch(hit["url"], render_js=False)
        except Exception as exc:
            evidence.append({
                "url": hit["url"], "title": hit.get("title", ""),
                "query": hit.get("query", ""), "search_source": hit.get("source", ""),
                "error": str(exc)[:240], "claims": [], "retrieved": False,
            })
            continue
        product = page.get("product") or {}
        page_product_title = clean(
            product.get("product_name") or product.get("meta_title") or page.get("title")
        )
        title = page_product_title or clean(hit.get("title"))
        description = clean(
            product.get("description") or product.get("meta_description") or hit.get("description")
        )
        text = clean(page.get("text", ""))

        # Search snippets often omit identifiers that are present on the fetched
        # product page. Accept exact ASIN evidence in search metadata, page metadata,
        # the page URL, or body text paired with a descriptive title from that page.
        hit_identity = bool(token.search(" ".join([
            clean(hit.get("title")), clean(hit.get("description")), clean(hit.get("url"))
        ])))
        page_metadata = " ".join([
            clean(page.get("url")), clean(page.get("title")),
            clean(product.get("meta_title")), clean(product.get("meta_description")),
            clean(product.get("sku")), clean(product.get("mpn")),
            clean(product.get("gtin")), clean(product.get("gtin13")),
        ])
        page_identity = bool(token.search(page_metadata)) or bool(
            token.search(text) and _descriptive_page_title(page_product_title)
        )
        identity_match = hit_identity or page_identity

        sentences = re.split(r"(?<=[.!?])\s+", text)
        claims = [sentence[:420] for sentence in sentences if 35 <= len(sentence) <= 420][:8]
        evidence.append({
            "url": page.get("url", hit["url"]), "title": title,
            "description": description, "claims": claims,
            "asin_match": identity_match,
            "query": hit.get("query", ""), "search_source": hit.get("source", ""),
            "source_type": "public_web_page", "retrieved": True,
            "page_title": page_product_title,
        })
        for image in product.get("image_urls", []) or []:
            if isinstance(image, str) and image.startswith("https://"):
                image_candidates.append({
                    "url": image, "source_page": page.get("url", hit["url"]),
                    "rights_status": "unverified",
                })

    matching = [row for row in evidence if row.get("asin_match")]
    _write_json(folder, "research_sources.json", evidence)
    _write_json(folder, "research_debug.json", {
        "asin": asin,
        "status": "identity_matched" if matching else "identity_not_confirmed",
        "queries": queries,
        "search_candidates": len(hits),
        "pages_inspected": page_limit,
        "pages_retrieved": sum(1 for row in evidence if row.get("retrieved")),
        "asin_matches": len(matching),
        "matched_sources": [
            {"title": row.get("title", ""), "url": row.get("url", "")}
            for row in matching
        ],
        "candidate_urls": [row["url"] for row in candidate_report],
    })

    if not matching:
        fetched = sum(1 for row in evidence if row.get("retrieved"))
        raise RuntimeError(
            f"Could not corroborate ASIN {asin}: checked {len(hits)} public search hits "
            f"and inspected {page_limit} candidates ({fetched} pages fetched), but found "
            "no exact identifier match in relevant result/page evidence. "
            "No product identity or video was fabricated. "
            f"Search-provider diagnostics: {diagnostics_text}. "
            f"Candidate and page details were saved to {folder} "
            "(research_debug.json, search_candidates.json, research_sources.json)."
        )

    # Product identity and claims must come from ASIN-matched sources, not unrelated hits.
    named = [
        row for row in matching
        if row.get("title") and asin.lower() not in row["title"].lower()
        and len(row["title"]) > 8
    ]
    if not named:
        raise RuntimeError(
            f"ASIN {asin} was matched, but no matching source supplied a usable product name. "
            f"Inspect {folder}/research_debug.json and research_sources.json."
        )
    product_name = named[0]["title"][:180]
    claims = []
    for row in matching:
        for claim in row.get("claims", []):
            if len(claim) > 45 and claim.lower() not in {item["text"].lower() for item in claims}:
                claims.append({
                    "text": claim, "source_url": row["url"], "source_title": row["title"]
                })
    if len(claims) < 3:
        _write_json(folder, "research_debug.json", {
            "asin": asin, "status": "insufficient_evidence",
            "queries": queries, "search_candidates": len(hits),
            "pages_inspected": page_limit, "asin_matches": len(matching),
            "usable_claims": len(claims),
        })
        raise RuntimeError(
            f"ASIN {asin} was identified, but only {len(claims)} usable source-backed "
            f"statements were extracted; at least 3 are required. Details: {folder}."
        )

    facts = {
        "asin": asin, "product_name": product_name,
        "product_url": f"https://www.amazon.com/dp/{asin}",
        "research_method": "public non-Amazon sources; Amazon product pages not fetched",
        "search_diagnostics": search_diagnostics,
        "evidence": claims[:24], "sources": evidence,
        "media_candidates": image_candidates[:30],
        "media_rights_status": "unverified; requires user confirmation before use",
    }
    (folder / "facts.yaml").write_text(
        yaml.safe_dump(facts, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    _write_json(folder, "research_sources.json", evidence)
    _write_json(folder, "search_diagnostics.json", search_diagnostics)
    _write_json(folder, "research_debug.json", {
        "asin": asin, "status": "research_complete",
        "queries": queries, "search_candidates": len(hits),
        "pages_inspected": page_limit, "asin_matches": len(matching),
        "usable_claims": len(claims), "product_name": product_name,
    })
    return facts

def make_script(facts: dict, style: str) -> list[dict]:
    claims = facts["evidence"]
    name = facts["product_name"]
    if style == "quick":
        chosen = claims[:2]
        narration = [
            f"Looking at {name}, here are the key points worth checking before you buy.",
            *[c["text"] for c in chosen],
            "Check the product page for the latest options and details. Affiliate links may earn a commission.",
        ]
    else:
        chosen = claims[:7]
        narration = [
            f"Today we are taking a closer look at {name}.",
            "First, the product information available from independent public sources.",
            *[c["text"] for c in chosen],
            "Here is the practical takeaway: compare the verified details with your own needs, and check the current listing for the exact model and variant.",
            "This video contains affiliate links. If you buy through them, we may earn a commission at no extra cost to you.",
        ]
    return [{"scene": i + 1, "narration": line, "evidence_ref": (chosen[i-2]["source_url"] if style=="review" and 2 <= i-2 < len(chosen) else "")}
            for i, line in enumerate(narration)]


def font(size: int, bold: bool = False):
    candidates = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def draw_card(path: Path, title: str, body: str, index: int, total: int):
    w, h = 1280, 720
    im = Image.new("RGB", (w, h), (12, 20, 36))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, 18, h), fill=(245, 174, 55))
    d.text((72, 54), "SUMMER SECTION  /  PRODUCT REVIEW", font=font(24, True), fill=(245, 174, 55))
    d.text((72, 112), f"{index:02d}  /  {total:02d}", font=font(22), fill=(170, 190, 215))
    lines = textwrap.wrap(title, width=36)
    y = 205
    for line in lines[:3]:
        d.text((72, y), line, font=font(48, True), fill=(250, 252, 255))
        y += 62
    body_lines = textwrap.wrap(body, width=76)
    y = max(y + 30, 430)
    for line in body_lines[:5]:
        d.text((74, y), line, font=font(25), fill=(205, 216, 232))
        y += 39
    d.text((72, 665), "Verify model, variant and current details before purchase", font=font(17), fill=(140, 158, 184))
    im.save(path, quality=94)


async def speak(text: str, voice: str, target: Path):
    import edge_tts
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(target))


def render(facts: dict, scenes: list[dict], folder: Path, voice: str, media_rights_confirmed: bool):
    out = folder / "out"
    out.mkdir(parents=True, exist_ok=True)
    assets = folder / "assets"
    assets.mkdir(exist_ok=True)
    # Download candidate product photos only when the user explicitly confirms rights.
    used_media = []
    if media_rights_confirmed:
        import requests
        for candidate in facts.get("media_candidates", [])[:8]:
            try:
                web_search._check_public(candidate["url"])
                r = requests.get(candidate["url"], timeout=20, headers={"User-Agent": "SummerSectionStandalone/1.0"})
                r.raise_for_status()
                if len(r.content) > 20 * 1024 * 1024:
                    continue
                im = Image.open(__import__("io").BytesIO(r.content))
                im.verify()
                im = Image.open(__import__("io").BytesIO(r.content)).convert("RGB")
                if im.width < 480 or im.height < 320 or im.width * im.height > 40_000_000:
                    continue
                dest = assets / f"product-{len(used_media)+1:02d}.jpg"
                im.thumbnail((1600, 1200))
                im.save(dest, quality=90)
                used_media.append({"file": dest.name, **candidate, "rights_status": "user_confirmed"})
            except Exception:
                continue
    (folder / "media_manifest.json").write_text(json.dumps({
        "media_rights_confirmed": media_rights_confirmed, "used_media": used_media,
        "unused_candidates": facts.get("media_candidates", []) if not media_rights_confirmed else [],
    }, indent=2), encoding="utf-8")
    (folder / "script.json").write_text(json.dumps(scenes, indent=2), encoding="utf-8")
    (folder / "script.md").write_text("\n".join(f"{s['scene']}. {s['narration']}" for s in scenes), encoding="utf-8")
    audio_parts, card_paths = [], []
    for i, scene in enumerate(scenes, 1):
        audio = out / f"voice-{i:02d}.mp3"
        asyncio.run(speak(scene["narration"], voice, audio))
        audio_parts.append(audio)
        card = out / f"scene-{i:02d}.jpg"
        draw_card(card, facts["product_name"], scene["narration"], i, len(scenes))
        card_paths.append(card)
    concat = out / "concat.txt"
    with concat.open("w", encoding="utf-8") as f:
        for card, audio in zip(card_paths, audio_parts):
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                    "-of", "default=noprint_wrappers=1:nokey=1", str(audio)],
                                   capture_output=True, text=True, check=True)
            duration = max(2.5, float(probe.stdout.strip()) + 0.8)
            f.write(f"file '{card.as_posix()}'\nduration {duration:.3f}\n")
        f.write(f"file '{card_paths[-1].as_posix()}'\n")
    # Join audio tracks with safe concat demuxer.
    audio_list = out / "audio.txt"
    audio_list.write_text("".join(f"file '{p.as_posix()}'\n" for p in audio_parts), encoding="utf-8")
    merged_audio = out / "narration.mp3"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(audio_list),
                    "-c:a", "libmp3lame", "-q:a", "3", str(merged_audio)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    mp4 = out / "final.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat),
                    "-i", str(merged_audio), "-vf", "fps=30,format=yuv420p",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(mp4)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return mp4


def verify(asin: str):
    folder = PROJECTS / safe_asin(asin)
    mp4 = folder / "out" / "final.mp4"
    if not mp4.is_file() or mp4.stat().st_size < 100_000:
        raise SystemExit("Final MP4 missing or unexpectedly small.")
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(mp4)],
                           capture_output=True, text=True, check=True)
    duration = float(probe.stdout.strip())
    if duration < 5:
        raise SystemExit(f"Rendered MP4 is too short: {duration:.1f}s")
    print(json.dumps({"asin": asin, "video": str(mp4), "duration_seconds": round(duration, 2),
                      "size_bytes": mp4.stat().st_size, "verified": True}, indent=2))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--asin", required=True)
    run.add_argument("--style", choices=["review", "quick"], default="review")
    run.add_argument("--voice", default="en-US-GuyNeural")
    run.add_argument("--media-rights-confirmed", default="false")
    check = sub.add_parser("verify")
    check.add_argument("--asin", required=True)
    args = ap.parse_args()
    if args.command == "verify":
        verify(args.asin)
        return
    asin = safe_asin(args.asin)
    folder = PROJECTS / asin
    if folder.exists() and not is_retryable_research_folder(folder):
        raise SystemExit(f"Refusing to overwrite standalone_projects/{asin}; use a fresh ASIN or archive the old run. Research-only diagnostic folders may be retried safely.")
    facts = research(asin, folder)
    scenes = make_script(facts, args.style)
    media_ok = str(args.media_rights_confirmed).lower() == "true"
    mp4 = render(facts, scenes, folder, args.voice, media_ok)
    (folder / "run_report.json").write_text(json.dumps({
        "asin": asin, "status": "rendered", "facts": len(facts["evidence"]),
        "sources": len(facts["sources"]), "media_rights_confirmed": media_ok,
        "final_video": str(mp4.relative_to(folder)), "completed_steps": [
            "ASIN research", "evidence-backed facts", "script", "scene cards",
            "narration", "FFmpeg render", "MP4 verification",
        ],
    }, indent=2), encoding="utf-8")
    verify(asin)


if __name__ == "__main__":
    main()
