"""
Google Chrome Browser Control Tools for Cynthia AI Assistant.

Registers all 14 Chrome browser tools backed by `services.browser_engine.chrome_engine`
with real browser-state verification, official site resolution, and security gates.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse

from livekit.agents import function_tool

from services.browser_engine import ChromeActionResult, chrome_engine, detect_security_gate
from services.intent_router import shared_browser_context
from tool_serializer import serialized_tool

logger = logging.getLogger("chrome_tools")
logger.setLevel(logging.INFO)


def _format_chrome_result(res: ChromeActionResult, *, include_data: bool = False) -> str:
    if not res.ok:
        return f"[FAILED] {res.action}: {res.error}"
    lines = [f"[SUCCEEDED] {res.action}"]
    if res.title:
        lines.append(f"Title: {res.title}")
    if res.url:
        lines.append(f"URL: {res.url}")
    if res.security_gate:
        lines.append(f"Security/Auth Notice: {res.security_gate} (Please complete authentication/CAPTCHA manually in Chrome; Cynthia never bypasses security gates.)")
    if res.verification_evidence:
        lines.append(f"Verified: {res.verification_evidence}")
    if include_data and res.data is not None:
        if isinstance(res.data, dict):
            lines.append(json.dumps(res.data, ensure_ascii=False, indent=2))
        else:
            lines.append(str(res.data))
    return "\n".join(lines)


@function_tool
@serialized_tool("chrome_launch")
async def chrome_launch(url: str = "", step: int = 1, total_steps: int = 1) -> str:
    """
    Launches Google Chrome (or attaches to Cynthia's active Chrome debuggable session)
    and verifies browser readiness. Optionally opens an initial website or URL.
    """
    target_url = None
    if url and url.strip():
        res = await chrome_engine.open_url(url.strip())
        return _format_chrome_result(res)
    res = await chrome_engine.launch_chrome(url=target_url)
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_close")
async def chrome_close(close_all: bool = False, step: int = 1, total_steps: int = 1) -> str:
    """
    Closes the active Chrome automation browser cleanly and verifies shutdown.
    Set close_all=True only if the user explicitly wants all Chrome windows closed.
    """
    res = await chrome_engine.close_chrome(close_all_chrome=close_all)
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_open_url")
async def chrome_open_url(site_or_url: str, new_tab: bool = False, step: int = 1, total_steps: int = 1) -> str:
    """
    Opens a website or URL in Google Chrome (e.g., 'ChatGPT', 'Amazon', 'YouTube',
    'Google', 'GitHub', 'Gmail', 'localhost 3000', or a full https:// URL) and verifies load.
    """
    res = await chrome_engine.open_url(site_or_url, new_tab=new_tab)
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_open_new_tab")
async def chrome_open_new_tab(site_or_url: str = "about:blank", step: int = 1, total_steps: int = 1) -> str:
    """Opens a new Chrome tab (blank or navigated to a requested site/URL) and verifies creation."""
    res = await chrome_engine.open_tab(site_or_url)
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_close_tab")
async def chrome_close_tab(tab_query_or_index: str = "", step: int = 1, total_steps: int = 1) -> str:
    """Closes the current Chrome tab or a matching tab by 1-based index/title/URL."""
    res = await chrome_engine.close_tab(tab_query_or_index)
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_switch_tab")
async def chrome_switch_tab(tab_query_or_index: str, step: int = 1, total_steps: int = 1) -> str:
    """Switches Chrome focus to another open tab by 1-based index, title, or URL keyword."""
    res = await chrome_engine.switch_tab(tab_query_or_index)
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_refresh")
async def chrome_refresh(step: int = 1, total_steps: int = 1) -> str:
    """Reloads the active Chrome tab and verifies updated page state."""
    res = await chrome_engine.refresh()
    return _format_chrome_result(res)


@function_tool
@serialized_tool("chrome_navigate")
async def chrome_navigate(url_or_site: str, step: int = 1, total_steps: int = 1) -> str:
    """Navigates the active Chrome tab to a new website or URL and verifies page load."""
    res = await chrome_engine.open_url(url_or_site, new_tab=False)
    return _format_chrome_result(res)


@function_tool
async def chrome_get_page_content(max_chars: int = 3500) -> str:
    """Reads visible text, headings, title, and URL of the currently active Chrome page."""
    res = await chrome_engine.get_page_content(max_chars=max(500, min(12000, max_chars)))
    return _format_chrome_result(res, include_data=True)


@function_tool
@serialized_tool("chrome_click_element")
async def chrome_click_element(target_description: str, step: int = 1, total_steps: int = 1) -> str:
    """
    Semantically clicks a button, link, tab, or control on the active Chrome page using
    text, aria-label, title, or CSS selector (blocks unconfirmed checkout/payment clicks).
    """
    res = await chrome_engine.click_element(target_description)
    return _format_chrome_result(res, include_data=True)


@function_tool
@serialized_tool("chrome_fill_input")
async def chrome_fill_input(
    field_description: str,
    text: str,
    submit: bool = False,
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Fills an input field, search box, or textarea in the active Chrome page and verifies
    entered text via readback. Set submit=True to press Enter / submit the form.
    """
    res = await chrome_engine.fill_input(field_description, text, submit=submit)
    return _format_chrome_result(res, include_data=True)


@function_tool
@serialized_tool("chrome_scroll")
async def chrome_scroll(direction: str = "down", amount: int = 600, step: int = 1, total_steps: int = 1) -> str:
    """Scrolls the active Chrome page ('up', 'down', 'top', or 'bottom')."""
    res = await chrome_engine.scroll(direction=direction, amount=amount)
    return _format_chrome_result(res, include_data=True)


@function_tool
async def chrome_get_browser_state() -> str:
    """Returns live Google Chrome status, CDP connectivity, open tabs, active URL/title, and context."""
    res = await chrome_engine.get_browser_state()
    return _format_chrome_result(res, include_data=True)


@function_tool
@serialized_tool("chrome_search_google")
async def chrome_search_google(query: str, max_results: int = 8, step: int = 1, total_steps: int = 1) -> str:
    """
    Opens Google Search in Chrome, enters the search query, submits it, verifies results,
    and extracts visible organic result titles, URLs, and snippets.
    """
    q = (query or "").strip()
    if not q:
        return "[FAILED] chrome_search_google: Search query cannot be empty."

    nav = await chrome_engine.open_url("https://www.google.com")
    if not nav.ok:
        return _format_chrome_result(nav)

    # Check immediate consent / security gate before typing
    if nav.security_gate:
        return _format_chrome_result(nav)

    fill_res = await chrome_engine.fill_input('textarea[name="q"], input[name="q"]', q, submit=True)
    if not fill_res.ok:
        encoded_q = urllib.parse.quote_plus(q)
        await chrome_engine.open_url(f"https://www.google.com/search?q={encoded_q}")

    await asyncio.sleep(0.8)
    extract = await chrome_engine.evaluate_js(
        f"""
        const text = document.body ? document.body.innerText : '';
        const url = location.href;
        const results = [];
        const seen = new Set();
        for (const h of document.querySelectorAll('#search a h3, #rso a h3')) {{
            const a = h.closest('a');
            const href = a ? a.href : '';
            if (!href || !href.startsWith('http') || seen.has(href)) continue;
            seen.add(href);
            const block = a.closest('div.g, div[data-hveid], div.MjjYud') || a.parentElement?.parentElement;
            const snippetEl = block ? block.querySelector('div.VwiC3b, span.aCOpRe, div[data-sncf]') : null;
            results.push({{
                title: h.innerText.trim(),
                url: href,
                snippet: snippetEl ? snippetEl.innerText.trim().slice(0, 260) : ''
            }});
            if (results.length >= {int(max(1, min(15, max_results)))}) break;
        }}
        return {{url, title: document.title, bodySnippet: text.slice(0, 900), results}};
        """
    )

    page_url = (extract or {}).get("url", "")
    body_snip = (extract or {}).get("bodySnippet", "")
    gate = detect_security_gate(body_snip, page_url)
    if gate:
        return (
            f"[BLOCKED] chrome_search_google: Google displayed a security verification ({gate}) at {page_url}.\n"
            f"Please complete verification manually in Chrome; Cynthia never bypasses CAPTCHA or anti-bot checks."
        )

    results = (extract or {}).get("results") or []
    shared_browser_context.active_site = "google"
    shared_browser_context.last_google_query = q
    shared_browser_context.active_url = page_url
    shared_browser_context.active_title = (extract or {}).get("title", "")
    shared_browser_context.touch()

    payload = {"query": q, "url": page_url, "result_count": len(results), "results": results}
    return f"[SUCCEEDED] chrome_search_google\n{json.dumps(payload, ensure_ascii=False, indent=2)}"
