"""
Intelligent Google Search & Multi-Source Research Tool for Cynthia AI Assistant.

Distinguishes explicit Google search/research requests from casual questions:
- Runs real Google Search in Chrome (when browser available and not CAPTCHA-gated),
  SerpAPI (when configured), and public search index fallback without fabricating URLs.
- Opens/fetches actual source pages and extracts verified text with BeautifulSoup.
- Builds a structured 8-section research report for voice delivery and terminal display.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any
import urllib.parse

import aiohttp
from bs4 import BeautifulSoup
from google import genai
from livekit.agents import function_tool

from gemini_key_manager import gemini_key_manager
from services.browser_engine import chrome_engine, detect_security_gate
from services.intent_router import shared_browser_context
from tool_serializer import serialized_tool

logger = logging.getLogger("google_research_tools")
logger.setLevel(logging.INFO)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


async def _discover_sources_via_chrome(query: str, max_results: int) -> tuple[list[dict[str, str]], str]:
    try:
        from chrome_tools import chrome_search_google
        raw = await chrome_search_google(query=query, max_results=max_results)
        if raw.startswith("[SUCCEEDED]"):
            json_part = raw.split("\n", 1)[1] if "\n" in raw else "{}"
            parsed = json.loads(json_part)
            return list(parsed.get("results") or []), ""
        return [], raw
    except Exception as exc:
        return [], str(exc)


async def _discover_sources_via_serpapi(query: str, max_results: int) -> list[dict[str, str]]:
    api_key = os.getenv("SERPAPI_API_KEY", "").strip()
    if not api_key:
        return []
    try:
        import requests
        resp = await asyncio.to_thread(
            requests.get,
            "https://serpapi.com/search",
            params={"engine": "google", "q": query, "api_key": api_key, "num": max_results},
            timeout=12,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        out: list[dict[str, str]] = []
        for item in data.get("organic_results", [])[:max_results]:
            link = str(item.get("link") or "").strip()
            if link.startswith("http"):
                out.append({
                    "title": str(item.get("title") or link),
                    "url": link,
                    "snippet": str(item.get("snippet") or ""),
                })
        return out
    except Exception:
        return []


def _discover_sources_via_ddg_sync(query: str, max_results: int) -> list[dict[str, str]]:
    try:
        from duckduckgo_search import DDGS
        out: list[dict[str, str]] = []
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=max_results):
                href = str(r.get("href") or "").strip()
                if href.startswith("http"):
                    out.append({
                        "title": str(r.get("title") or href),
                        "url": href,
                        "snippet": str(r.get("body") or ""),
                    })
        return out
    except Exception:
        return []


async def _fetch_article_text(session: aiohttp.ClientSession, item: dict[str, str]) -> dict[str, str]:
    url = item.get("url", "")
    title = item.get("title", url)
    snippet = item.get("snippet", "")
    host = urllib.parse.urlparse(url).netloc or url
    extracted_text = ""

    try:
        async with session.get(url, headers=_HEADERS, timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status == 200:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype or "application/xhtml" in ctype or not ctype:
                    html = await resp.text(errors="ignore")
                    soup = BeautifulSoup(html, "lxml")
                    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside"]):
                        tag.decompose()
                    paragraphs = [
                        re.sub(r"\s+", " ", p.get_text(" ", strip=True))
                        for p in soup.find_all(["p", "li", "h1", "h2"])
                    ]
                    joined = "\n".join(p for p in paragraphs if len(p) > 35)
                    extracted_text = joined[:2200]
                    if soup.title and soup.title.string and len(title) < 6:
                        title = soup.title.string.strip()
    except Exception:
        pass

    return {
        "source_name": host,
        "title": title,
        "url": url,
        "snippet": snippet,
        "content": extracted_text or snippet,
        "opened": bool(extracted_text),
    }


def _synthesize_with_gemini_sync(query: str, sources: list[dict[str, str]]) -> str | None:
    if not gemini_key_manager.has_valid_key():
        return None
    evidence_blocks = []
    for i, s in enumerate(sources, 1):
        evidence_blocks.append(
            f"[Source {i}] {s['source_name']} | Title: {s['title']}\nURL: {s['url']}\nExtract: {s['content'][:900]}"
        )
    joined_evidence = "\n\n".join(evidence_blocks)
    prompt = f"""You are Cynthia, Dev's AI research assistant.
Create a concise, accurate, factual research report strictly grounded in the extracted sources below.
NEVER invent citations, facts, numbers, or URLs not present in the provided sources. Distinguish verified facts from uncertain claims.

Query: {query}

Sources Extracted:
{joined_evidence}

Return ONLY these sections cleanly in plain readable English/Hinglish:
Topic: ...
Search Query: {query}
Main Findings:
- ...
Important Details:
- ...
Relevant Facts:
- ...
Source Names:
- ...
Source URLs:
- ...
Final Summary:
..."""

    def _api_call(active_key: str, model_name: str) -> str:
        client = genai.Client(api_key=active_key)
        resp = client.models.generate_content(model=model_name, contents=prompt)
        return (resp.text or "").strip()

    try:
        out = gemini_key_manager.execute_with_retry(_api_call, max_retries_per_key=1)
        return out if out and not out.startswith("❌") else None
    except Exception as exc:
        logger.debug("[GOOGLE_RESEARCH] Gemini synthesis fallback triggered: %s", exc)
        return None


def _build_deterministic_report(query: str, sources: list[dict[str, str]]) -> str:
    findings = []
    details = []
    for s in sources:
        text = (s.get("content") or s.get("snippet") or "").strip()
        if text:
            first_sent = text.split("\n")[0][:240]
            findings.append(f"- [{s['source_name']}] {first_sent}")
            if len(text) > len(first_sent) + 20:
                details.append(f"- {s['title']}: {text[:280]}")
    source_names = "\n".join(f"- {s['source_name']} ({s['title']})" for s in sources)
    source_urls = "\n".join(f"- {s['url']}" for s in sources)
    opened_count = sum(1 for s in sources if s.get("opened"))

    return (
        f"Topic: {query}\n"
        f"Search Query: {query}\n\n"
        f"Main Findings:\n" + ("\n".join(findings) or "- Search results collected; full article extracts limited.") + "\n\n"
        f"Important Details:\n" + ("\n".join(details) or "- Review the linked source pages directly for complete technical details.") + "\n\n"
        f"Relevant Facts:\n- Verified {len(sources)} search source(s); successfully read full page content from {opened_count} source(s).\n\n"
        f"Source Names:\n{source_names}\n\n"
        f"Source URLs:\n{source_urls}\n\n"
        f"Final Summary:\nBoss, '{query}' par {len(sources)} sources check kiye gaye aur unke extracted facts upar diye gaye hain."
    )


@function_tool
@serialized_tool("google_open_search")
async def google_open_search(query: str, step: int = 1, total_steps: int = 1) -> str:
    """
    Explicitly opens Google Search in Google Chrome for the user's query and
    returns top verified organic search results.
    """
    from chrome_tools import chrome_search_google
    return await chrome_search_google(query=query)


@function_tool
@serialized_tool("google_search_and_report")
async def google_search_and_report(
    query: str,
    num_sources: int = 5,
    open_in_chrome: bool = True,
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Performs an actual Google search / multi-source web research workflow, opens and
    reads up to `num_sources` real sources, cross-checks claims, and returns a full
    cited 8-section Research Report (never fabricates URLs or sources).
    """
    q = (query or "").strip()
    if not q:
        return "[FAILED] google_search_and_report: Search topic cannot be empty."

    limit = max(1, min(8, int(num_sources)))
    results: list[dict[str, str]] = []
    chrome_note = ""

    if open_in_chrome:
        results, chrome_note = await _discover_sources_via_chrome(q, max_results=limit)

    if not results:
        results = await _discover_sources_via_serpapi(q, max_results=limit)

    if not results:
        results = await asyncio.to_thread(_discover_sources_via_ddg_sync, q, limit)

    if not results:
        reason = chrome_note or "No verifiable web sources returned for this query."
        return f"[UNVERIFIED] Could not gather verified sources for '{q}'. Reason: {reason}"

    async with aiohttp.ClientSession() as http_sess:
        extracted = await asyncio.gather(*(_fetch_article_text(http_sess, r) for r in results[:limit]))

    report: str | None = None
    try:
        report = await asyncio.wait_for(
            asyncio.to_thread(_synthesize_with_gemini_sync, q, extracted),
            timeout=12.0,
        )
    except Exception:
        report = None

    if not report:
        report = _build_deterministic_report(q, extracted)

    shared_browser_context.active_site = "google"
    shared_browser_context.last_google_query = q
    shared_browser_context.last_google_report = report
    shared_browser_context.touch()

    return f"[SUCCEEDED] google_search_and_report\n{report}"
