"""
Autonomous Amazon Website Control Tools for Cynthia AI Assistant.

Registers all 13 Amazon tools backed by real Chrome DOM automation (`services.browser_engine.chrome_engine`),
preserving follow-up context across search -> filter -> sort -> compare -> cart without
URL-spoofing filters, fabricating product data, bypassing CAPTCHA/MFA, or placing purchases.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from livekit.agents import function_tool

from services.browser_engine import chrome_engine, detect_security_gate
from services.intent_router import shared_browser_context
from tool_serializer import serialized_tool

logger = logging.getLogger("amazon_tools")
logger.setLevel(logging.INFO)

_AMAZON_CATEGORIES: dict[str, str] = {
    "electronics": "Electronics",
    "mobile": "Mobiles",
    "mobiles": "Mobiles",
    "mobile phones": "Mobiles",
    "phones": "Mobiles",
    "laptop": "Laptops",
    "laptops": "Computers",
    "computers": "Computers",
    "fashion": "Fashion",
    "home": "Home & Kitchen",
    "appliances": "Appliances",
    "books": "Books",
    "deals": "Today's Deals",
}


def _amazon_base_url(region: str = "in") -> str:
    reg = (region or "in").strip().lower()
    if reg in {"us", "com", "usa"}:
        return "https://www.amazon.com"
    active_u = shared_browser_context.active_url or ""
    if "amazon.com" in active_u.lower():
        return "https://www.amazon.com"
    if "/amazon" in active_u.lower():
        m = re.match(r"^(https?://[^/]+/amazon)", active_u, re.IGNORECASE)
        if m:
            return m.group(1)
    return "https://www.amazon.in"


def _parse_numeric_price(raw: str | None) -> float | None:
    if not raw:
        return None
    cleaned = re.sub(r"[^\d.]", "", str(raw).replace(",", ""))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def _parse_numeric_rating(raw: str | None) -> float | None:
    if not raw:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:out of|/|stars?)?", str(raw))
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


async def _ensure_on_amazon(region: str = "in") -> str | None:
    """Ensures active Chrome tab is on Amazon; navigates cleanly if not."""
    state = await chrome_engine.get_browser_state()
    cur_url = (state.url or "").lower()
    if state.ok and state.data and state.data.get("cdp_connected") and ("amazon." in cur_url or "/amazon" in cur_url):
        return None
    res = await chrome_engine.open_url(_amazon_base_url(region))
    if not res.ok:
        return res.error
    if res.security_gate:
        return f"Amazon security check detected ({res.security_gate}). Please complete it manually in Chrome."
    return None


async def _extract_amazon_search_dom(limit: int = 10) -> dict[str, Any]:
    return await chrome_engine.evaluate_js(
        f"""
        const url = location.href;
        const title = document.title;
        const bodySnippet = (document.body ? document.body.innerText : '').slice(0, 1000);
        const cards = Array.from(document.querySelectorAll('[data-component-type="s-search-result"][data-asin]'));
        const items = [];
        for (const c of cards) {{
            const asin = (c.getAttribute('data-asin') || '').trim();
            if (!asin) continue;
            const titleEl = c.querySelector('h2 a span, h2 span');
            const linkEl = c.querySelector('h2 a, a.a-link-normal.s-no-outline');
            const priceEl = c.querySelector('.a-price:not(.a-text-price) .a-offscreen') || c.querySelector('.a-price-whole');
            const mrpEl = c.querySelector('.a-price.a-text-price .a-offscreen');
            const ratingEl = c.querySelector('i[class*="a-star-"] span.a-icon-alt, span[aria-label*="out of 5 stars"]');
            const reviewEl = c.querySelector('a[href*="#customerReviews"] span, span[aria-label$="ratings"]');
            const itemTitle = titleEl ? titleEl.innerText.trim() : '';
            if (!itemTitle) continue;
            let href = linkEl ? linkEl.getAttribute('href') || '' : '';
            if (href && href.startsWith('/')) href = location.origin + href;
            items.push({{
                index: items.length + 1,
                asin,
                title: itemTitle,
                price: priceEl ? priceEl.innerText.trim() : '',
                original_price: mrpEl ? mrpEl.innerText.trim() : '',
                rating: ratingEl ? (ratingEl.innerText || ratingEl.getAttribute('aria-label') || '').trim() : '',
                reviews: reviewEl ? reviewEl.innerText.trim() : '',
                url: href || (location.origin + '/dp/' + asin),
            }});
            if (items.length >= {int(max(1, min(25, limit)))}) break;
        }}
        const sortSel = document.querySelector('#s-result-sort-select');
        const activeSort = sortSel ? sortSel.value : '';
        const selectedRefinements = Array.from(document.querySelectorAll('#s-refinements a.a-link-normal .a-text-bold, #s-refinements input[type="checkbox"]:checked'))
            .map(el => (el.innerText || el.closest('a,li')?.innerText || '').trim())
            .filter(Boolean).slice(0, 12);
        return {{url, title, bodySnippet, items, activeSort, selectedRefinements}};
        """
    )


async def _resolve_product_url(product_ref: str) -> tuple[str | None, dict[str, Any] | None, str]:
    ref = (product_ref or "").strip()
    if ref.startswith("http://") or ref.startswith("https://"):
        return ref, None, ""

    results = shared_browser_context.last_amazon_results
    if not results:
        try:
            dom = await _extract_amazon_search_dom(limit=12)
            results = (dom or {}).get("items") or []
            if results:
                shared_browser_context.set_amazon_state(results=results)
        except Exception:
            results = []

    if not results:
        return None, None, "No Amazon search results available in session yet."

    rl = ref.lower()
    if not ref or ref == "1":
        item = results[0]
        return item.get("url"), item, ""

    if ref.isdigit():
        idx = int(ref) - 1
        if 0 <= idx < len(results):
            item = results[idx]
            return item.get("url"), item, ""
        return None, None, f"Product index {ref} out of range (1..{len(results)})."

    if any(k in rl for k in ("best rating", "highest rating", "sabse achhi rating", "top rated")):
        scored = [(r, _parse_numeric_rating(r.get("rating")) or 0.0) for r in results]
        scored.sort(key=lambda x: x[1], reverse=True)
        best = scored[0][0]
        return best.get("url"), best, ""

    if any(k in rl for k in ("cheapest", "lowest price", "sabse sasta")):
        priced = [(r, _parse_numeric_price(r.get("price")) or 1e12) for r in results]
        priced.sort(key=lambda x: x[1])
        best = priced[0][0]
        return best.get("url"), best, ""

    for r in results:
        if rl in str(r.get("title", "")).lower() or rl == str(r.get("asin", "")).lower():
            return r.get("url"), r, ""

    return None, None, f"Could not match product '{product_ref}' against current Amazon results."


@function_tool
@serialized_tool("amazon_open")
async def amazon_open(region: str = "in", category: str = "", step: int = 1, total_steps: int = 1) -> str:
    """
    Opens Amazon (defaults to Amazon India `amazon.in`), verifies page load, and optionally
    navigates to a requested category (e.g. 'electronics', 'mobile phones', 'laptops').
    """
    base = _amazon_base_url(region)
    res = await chrome_engine.open_url(base)
    if not res.ok:
        return f"[FAILED] amazon_open: {res.error}"
    if res.security_gate:
        return f"[BLOCKED] amazon_open: Security gate ({res.security_gate}) at {res.url}. Please complete verification manually."

    shared_browser_context.set_amazon_state(url=res.url, title=res.title)

    cat = (category or "").strip()
    if cat:
        mapped = _AMAZON_CATEGORIES.get(cat.lower(), cat)
        clicked = await chrome_engine.click_element(mapped)
        if not clicked.ok:
            # Fallback to Amazon category navigation via search bar if top nav doesn't list nested category
            return await amazon_search_products(query=mapped)
        shared_browser_context.set_amazon_state(url=clicked.url, title=clicked.title)
        return f"[SUCCEEDED] amazon_open (category={mapped})\nTitle: {clicked.title}\nURL: {clicked.url}\nVerified: {clicked.verification_evidence}"

    return f"[SUCCEEDED] amazon_open\nTitle: {res.title}\nURL: {res.url}\nVerified: {res.verification_evidence}"


@function_tool
@serialized_tool("amazon_search_products")
async def amazon_search_products(query: str, limit: int = 10, step: int = 1, total_steps: int = 1) -> str:
    """
    Opens Amazon if not already open, enters the query into Amazon's search bar, submits it,
    verifies results loaded in the DOM, and returns extracted product listings.
    """
    q = (query or "").strip()
    if not q:
        return "[FAILED] amazon_search_products: Product query cannot be empty."

    err = await _ensure_on_amazon()
    if err:
        return f"[FAILED] amazon_search_products: {err}"

    fill_res = await chrome_engine.fill_input('#twotabsearchtextbox, input[name="field-keywords"]', q, submit=False)
    if not fill_res.ok:
        return f"[FAILED] amazon_search_products: Could not locate Amazon search box ({fill_res.error})."

    click_res = await chrome_engine.click_element("#nav-search-submit-button")
    if not click_res.ok:
        await chrome_engine.fill_input('#twotabsearchtextbox, input[name="field-keywords"]', q, submit=True)

    await asyncio.sleep(0.8)
    dom = await _extract_amazon_search_dom(limit=limit)
    url = (dom or {}).get("url", "")
    title = (dom or {}).get("title", "")
    gate = detect_security_gate((dom or {}).get("bodySnippet", ""), url)
    if gate:
        return f"[BLOCKED] amazon_search_products: Amazon security gate ({gate}) at {url}. Please verify manually."

    items = (dom or {}).get("items") or []
    shared_browser_context.set_amazon_state(url=url, title=title, query=q, results=items, filters={})

    payload = {
        "query": q,
        "url": url,
        "title": title,
        "result_count": len(items),
        "products": items,
    }
    return f"[SUCCEEDED] amazon_search_products\n{json.dumps(payload, ensure_ascii=False, indent=2)}"


@function_tool
@serialized_tool("amazon_apply_filters")
async def amazon_apply_filters(
    min_price: int | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    brand: str = "",
    keyword_filter: str = "",
    discount_only: bool = False,
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Applies Amazon sidebar filters using REAL website DOM controls (#s-refinements,
    price boxes, star ratings, brands, discounts, specs) and verifies resulting page state.
    Never modifies URLs artificially or claims a missing filter was applied.
    """
    state = await chrome_engine.get_browser_state()
    cur_url = (state.url or "").lower()
    if "amazon." not in cur_url and "/amazon" not in cur_url:
        return "[FAILED] amazon_apply_filters: No active Amazon page is open. Search for a product on Amazon first."

    applied: list[str] = []
    unavailable: list[str] = []

    # 1. Price Range via real #low-price / #high-price inputs or #priceRefinements links
    if min_price is not None or max_price is not None:
        price_res = await chrome_engine.evaluate_js(
            f"""
            const minP = {json.dumps(str(min_price) if min_price is not None else '')};
            const maxP = {json.dumps(str(max_price) if max_price is not None else '')};
            const lowEl = document.querySelector('#low-price');
            const highEl = document.querySelector('#high-price');
            if (lowEl && highEl) {{
                const setVal = (el, v) => {{
                    const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                    if (s) s.call(el, v); else el.value = v;
                    el.dispatchEvent(new Event('input', {{bubbles: true}}));
                    el.dispatchEvent(new Event('change', {{bubbles: true}}));
                }};
                if (minP) setVal(lowEl, minP);
                if (maxP) setVal(highEl, maxP);
                const goBtn = lowEl.closest('form')?.querySelector('input[type="submit"], button[type="submit"], .a-button-input');
                if (goBtn) {{ goBtn.click(); return {{applied: true, method: 'price_inputs'}}; }}
            }}
            const links = Array.from(document.querySelectorAll('#priceRefinements a'));
            for (const a of links) {{
                const txt = (a.innerText || '').toLowerCase();
                if (maxP && (txt.includes('under') || txt.includes(maxP))) {{
                    a.click();
                    return {{applied: true, method: 'price_refinement_link', label: a.innerText.trim()}};
                }}
            }}
            return {{applied: false, reason: 'Price refinement controls not found on current Amazon page.'}};
            """
        )
        if isinstance(price_res, dict) and price_res.get("applied"):
            applied.append(f"price({min_price or 0}-{max_price or 'any'}) via {price_res.get('method')}")
            await asyncio.sleep(1.0)
        else:
            unavailable.append(f"price({min_price or 0}-{max_price or 'any'})")

    # 2. Rating filter via real #reviewsRefinements DOM control
    if min_rating is not None:
        star_res = await chrome_engine.evaluate_js(
            f"""
            const minR = {float(min_rating)};
            const links = Array.from(document.querySelectorAll('#reviewsRefinements a, a[aria-label*="Stars & Up"], a[aria-label*="stars & up"]'));
            const targetInt = Math.floor(minR);
            for (const a of links) {{
                const label = (a.getAttribute('aria-label') || a.innerText || '').toLowerCase();
                if (label.includes(targetInt + ' star')) {{
                    a.click();
                    return {{applied: true, label: a.getAttribute('aria-label') || a.innerText.trim()}};
                }}
            }}
            return {{applied: false}};
            """
        )
        if isinstance(star_res, dict) and star_res.get("applied"):
            applied.append(f"rating>={min_rating} ({star_res.get('label')})")
            await asyncio.sleep(1.0)
        else:
            unavailable.append(f"rating>={min_rating}")

    # 3. Brand filter via real #brandsRefinements DOM control
    if brand and brand.strip():
        b_res = await chrome_engine.evaluate_js(
            """
            const brandQ = %s.toLowerCase();
            const links = Array.from(document.querySelectorAll('#brandsRefinements a, #s-refinements a'));
            for (const a of links) {
                const label = (a.innerText || a.getAttribute('aria-label') || '').trim();
                if (label.toLowerCase() === brandQ || label.toLowerCase().includes(brandQ)) {
                    a.click();
                    return {applied: true, label};
                }
            }
            return {applied: false};
            """ % json.dumps(brand.strip())
        )
        if isinstance(b_res, dict) and b_res.get("applied"):
            applied.append(f"brand={b_res.get('label')}")
            await asyncio.sleep(1.0)
        else:
            unavailable.append(f"brand={brand.strip()}")

    # 4. Keyword/spec filter (e.g. '16GB RAM') via real #s-refinements DOM links
    if keyword_filter and keyword_filter.strip():
        k_res = await chrome_engine.evaluate_js(
            """
            const kw = %s.toLowerCase();
            const links = Array.from(document.querySelectorAll('#s-refinements a'));
            for (const a of links) {
                const label = (a.innerText || a.getAttribute('aria-label') || '').trim();
                if (label.toLowerCase().includes(kw)) {
                    a.click();
                    return {applied: true, label};
                }
            }
            return {applied: false};
            """ % json.dumps(keyword_filter.strip())
        )
        if isinstance(k_res, dict) and k_res.get("applied"):
            applied.append(f"spec={k_res.get('label')}")
            await asyncio.sleep(1.0)
        else:
            unavailable.append(f"spec={keyword_filter.strip()}")

    # 5. Discount filter via real #s-refinements discount links
    if discount_only:
        d_res = await chrome_engine.evaluate_js(
            """
            const links = Array.from(document.querySelectorAll('#s-refinements a'));
            for (const a of links) {
                const label = (a.innerText || '').toLowerCase();
                if (label.includes('% off') || label.includes('all discounts') || label.includes('discount')) {
                    a.click();
                    return {applied: true, label: a.innerText.trim()};
                }
            }
            return {applied: false};
            """
        )
        if isinstance(d_res, dict) and d_res.get("applied"):
            applied.append(f"discount={d_res.get('label')}")
            await asyncio.sleep(1.0)
        else:
            unavailable.append("discount")

    if not applied:
        return (
            f"[UNVERIFIED] amazon_apply_filters: None of the requested filters were available in Amazon's DOM controls on this page "
            f"({', '.join(unavailable)})."
        )

    dom = await _extract_amazon_search_dom(limit=10)
    url = (dom or {}).get("url", "")
    title = (dom or {}).get("title", "")
    items = (dom or {}).get("items") or []
    selected_refs = (dom or {}).get("selectedRefinements") or []
    shared_browser_context.set_amazon_state(
        url=url,
        title=title,
        results=items,
        filters={"applied": applied, "dom_selected": selected_refs, "unavailable": unavailable},
    )

    payload = {
        "applied_filters": applied,
        "unavailable_filters": unavailable,
        "dom_selected_refinements": selected_refs,
        "url": url,
        "result_count": len(items),
        "products": items,
    }
    return f"[SUCCEEDED] amazon_apply_filters\n{json.dumps(payload, ensure_ascii=False, indent=2)}"


@function_tool
@serialized_tool("amazon_sort_products")
async def amazon_sort_products(sort_by: str, step: int = 1, total_steps: int = 1) -> str:
    """
    Sorts active Amazon search results using the real #s-result-sort-select website control:
    'price_low_to_high', 'price_high_to_low', 'customer_reviews', 'newest_arrivals', 'featured'.
    """
    sl = (sort_by or "").strip().lower()
    mapping = {
        "price_low_to_high": "price-asc-rank",
        "low_to_high": "price-asc-rank",
        "price-asc-rank": "price-asc-rank",
        "price_high_to_low": "price-desc-rank",
        "high_to_low": "price-desc-rank",
        "price-desc-rank": "price-desc-rank",
        "customer_reviews": "review-rank",
        "reviews": "review-rank",
        "avg_customer_review": "review-rank",
        "review-rank": "review-rank",
        "newest_arrivals": "date-desc-rank",
        "newest": "date-desc-rank",
        "date-desc-rank": "date-desc-rank",
        "featured": "relevancy",
    }
    target_val = mapping.get(sl)
    if not target_val:
        if "low" in sl:
            target_val = "price-asc-rank"
        elif "high" in sl:
            target_val = "price-desc-rank"
        elif "review" in sl or "rating" in sl:
            target_val = "review-rank"
        elif "new" in sl:
            target_val = "date-desc-rank"
        else:
            return f"[FAILED] amazon_sort_products: Unsupported sort option '{sort_by}'."

    res = await chrome_engine.evaluate_js(
        """
        const val = %s;
        const sel = document.querySelector('#s-result-sort-select');
        if (!sel) return {sorted: false, reason: 'Sort dropdown #s-result-sort-select not found on page.'};
        const hasOpt = Array.from(sel.options).some(o => o.value === val);
        if (!hasOpt) return {sorted: false, reason: 'Requested sort option not available on this Amazon page: ' + val};
        sel.value = val;
        sel.dispatchEvent(new Event('change', {bubbles: true}));
        return {sorted: true, activeSort: sel.value};
        """ % json.dumps(target_val)
    )
    if not isinstance(res, dict) or not res.get("sorted"):
        return f"[FAILED] amazon_sort_products: {(res or {}).get('reason', 'Sort failed.')}"

    await asyncio.sleep(1.0)
    dom = await _extract_amazon_search_dom(limit=10)
    items = (dom or {}).get("items") or []
    actual_sort = (dom or {}).get("activeSort") or res.get("activeSort")
    shared_browser_context.set_amazon_state(
        url=(dom or {}).get("url", ""),
        title=(dom or {}).get("title", ""),
        results=items,
        sort_order=str(actual_sort),
    )
    payload = {"sort_verified": actual_sort, "url": (dom or {}).get("url", ""), "products": items}
    return f"[SUCCEEDED] amazon_sort_products\n{json.dumps(payload, ensure_ascii=False, indent=2)}"


@function_tool
async def amazon_get_search_results(limit: int = 10) -> str:
    """Extracts the currently visible Amazon search result listings from Chrome DOM."""
    dom = await _extract_amazon_search_dom(limit=limit)
    items = (dom or {}).get("items") or []
    if not items:
        return "[UNVERIFIED] amazon_get_search_results: No Amazon search results found on active page."
    shared_browser_context.set_amazon_state(url=(dom or {}).get("url", ""), title=(dom or {}).get("title", ""), results=items)
    return f"[SUCCEEDED] amazon_get_search_results\n{json.dumps({'result_count': len(items), 'products': items}, ensure_ascii=False, indent=2)}"


async def _extract_current_product_dom() -> dict[str, Any]:
    return await chrome_engine.evaluate_js(
        """
        const text = sel => (document.querySelector(sel)?.innerText || '').trim();
        const title = text('#productTitle');
        const price = text('.a-price:not(.a-text-price) .a-offscreen') || text('#priceblock_ourprice') || text('#corePriceDisplay_desktop_feature_div .a-price-whole');
        const original_price = text('.basisPrice .a-offscreen') || text('.a-price.a-text-price .a-offscreen');
        const discount = text('.savingsPercentage');
        const rating = text('#acrPopover') || text('span[data-hook="rating-out-of-text"]');
        const reviews = text('#acrCustomerReviewText');
        const brand = text('#bylineInfo');
        const availability = text('#availability span') || text('#availability');
        const specs = Array.from(document.querySelectorAll('#feature-bullets li span.a-list-item, #productDetails_techSpec_section_1 tr'))
            .map(el => el.innerText.replace(/\\s+/g, ' ').trim())
            .filter(Boolean).slice(0, 8);
        const hasAddToCart = Boolean(document.querySelector('#add-to-cart-button'));
        return {
            url: location.href,
            title,
            price,
            original_price,
            discount,
            rating,
            reviews,
            brand,
            availability,
            specifications: specs,
            has_add_to_cart: hasAddToCart,
            bodySnippet: (document.body ? document.body.innerText : '').slice(0, 800),
        };
        """
    )


@function_tool
@serialized_tool("amazon_get_product_details")
async def amazon_get_product_details(product_ref: str = "1", step: int = 1, total_steps: int = 1) -> str:
    """
    Opens a product from current Amazon results (by 1-based index like '1', 'best_rating',
    'cheapest', title keyword, or product URL) and extracts verified title, prices,
    discount, rating, reviews, specs, availability, and URL. Never invents unavailable fields.
    """
    url, matched_summary, err = await _resolve_product_url(product_ref)
    if err and product_ref:
        # Check if already viewing a product page directly
        cur = await _extract_current_product_dom()
        if isinstance(cur, dict) and cur.get("title"):
            shared_browser_context.last_selected_product = cur
            return f"[SUCCEEDED] amazon_get_product_details\n{json.dumps(cur, ensure_ascii=False, indent=2)}"
        return f"[FAILED] amazon_get_product_details: {err}"

    if url:
        nav = await chrome_engine.open_url(url)
        if not nav.ok:
            return f"[FAILED] amazon_get_product_details: {nav.error}"
        await asyncio.sleep(0.5)

    details = await _extract_current_product_dom()
    if not isinstance(details, dict) or not details.get("title"):
        gate = detect_security_gate((details or {}).get("bodySnippet", ""), (details or {}).get("url", ""))
        if gate:
            return f"[BLOCKED] amazon_get_product_details: Security gate ({gate}) prevented reading product page."
        if matched_summary:
            return f"[PARTIALLY_SUCCEEDED] amazon_get_product_details (search summary only)\n{json.dumps(matched_summary, ensure_ascii=False, indent=2)}"
        return "[UNVERIFIED] amazon_get_product_details: Product title not found on page."

    details.pop("bodySnippet", None)
    shared_browser_context.last_selected_product = details
    shared_browser_context.active_site = "amazon"
    shared_browser_context.active_url = details.get("url", "")
    shared_browser_context.touch()
    return f"[SUCCEEDED] amazon_get_product_details\n{json.dumps(details, ensure_ascii=False, indent=2)}"


@function_tool
@serialized_tool("amazon_compare_products")
async def amazon_compare_products(count: int = 3, indices: str = "", step: int = 1, total_steps: int = 1) -> str:
    """
    Compares top N (or specified comma-separated indices) Amazon products across price,
    original price, discount, rating, review count, brand, key specs, and availability.
    """
    results = shared_browser_context.last_amazon_results
    if not results:
        dom = await _extract_amazon_search_dom(limit=10)
        results = (dom or {}).get("items") or []
        if results:
            shared_browser_context.set_amazon_state(results=results)
    if not results:
        return "[FAILED] amazon_compare_products: No Amazon search results loaded to compare."

    chosen_idxs: list[int] = []
    if indices and indices.strip():
        for part in re.split(r"[,\s]+", indices.strip()):
            if part.isdigit() and 1 <= int(part) <= len(results):
                chosen_idxs.append(int(part))
    if not chosen_idxs:
        chosen_idxs = list(range(1, min(max(2, int(count)), len(results)) + 1))

    compared: list[dict[str, Any]] = []
    for idx in chosen_idxs[:5]:
        item = results[idx - 1]
        entry = dict(item)
        # Visit product page briefly to enrich specs/brand/discount/availability cleanly
        try:
            nav = await chrome_engine.open_url(item["url"])
            if nav.ok and not nav.security_gate:
                det = await _extract_current_product_dom()
                if isinstance(det, dict) and det.get("title"):
                    det.pop("bodySnippet", None)
                    entry.update({k: v for k, v in det.items() if v})
        except Exception:
            pass
        compared.append(entry)

    return f"[SUCCEEDED] amazon_compare_products\n{json.dumps({'compared_count': len(compared), 'comparison': compared}, ensure_ascii=False, indent=2)}"


@function_tool
async def amazon_get_price(product_ref: str = "") -> str:
    """Gets current displayed price, original MRP, discount, and availability for the active or referenced Amazon product."""
    if not product_ref:
        det = await _extract_current_product_dom()
        if isinstance(det, dict) and (det.get("price") or det.get("title")):
            return f"[SUCCEEDED] amazon_get_price\n{json.dumps({'title': det.get('title'), 'price': det.get('price'), 'original_price': det.get('original_price'), 'discount': det.get('discount'), 'availability': det.get('availability'), 'url': det.get('url')}, ensure_ascii=False)}"
    return await amazon_get_product_details(product_ref=product_ref or "1")


@function_tool
@serialized_tool("amazon_open_cart")
async def amazon_open_cart(step: int = 1, total_steps: int = 1) -> str:
    """Opens the Amazon Shopping Cart page and verifies it loaded."""
    res = await chrome_engine.open_url(f"{_amazon_base_url()}/gp/cart/view.html")
    if not res.ok:
        return f"[FAILED] amazon_open_cart: {res.error}"
    return f"[SUCCEEDED] amazon_open_cart\nTitle: {res.title}\nURL: {res.url}"


@function_tool
@serialized_tool("amazon_add_to_cart")
async def amazon_add_to_cart(product_ref: str = "", step: int = 1, total_steps: int = 1) -> str:
    """
    Adds the active or specified Amazon product to the Shopping Cart by clicking the real
    #add-to-cart-button control and independently verifying cart count/contents. Never purchases.
    """
    if product_ref and product_ref.strip():
        det_res = await amazon_get_product_details(product_ref=product_ref.strip())
        if det_res.startswith("[FAILED]") or det_res.startswith("[BLOCKED]"):
            return det_res

    before_state = await chrome_engine.evaluate_js(
        """
        const title = (document.querySelector('#productTitle')?.innerText || '').trim();
        const cntRaw = (document.querySelector('#nav-cart-count')?.innerText || '0').trim();
        const btn = document.querySelector('#add-to-cart-button');
        return {title, countBefore: parseInt(cntRaw, 10) || 0, hasBtn: Boolean(btn), url: location.href};
        """
    )
    if not isinstance(before_state, dict) or not before_state.get("hasBtn"):
        return "[FAILED] amazon_add_to_cart: #add-to-cart-button not found on active page (open an in-stock product page first)."

    click_res = await chrome_engine.click_element("#add-to-cart-button")
    if not click_res.ok:
        return f"[FAILED] amazon_add_to_cart: {click_res.error}"

    await asyncio.sleep(1.2)
    cart_summary = await amazon_get_cart()
    product_title = before_state.get("title", "")
    before_count = int(before_state.get("countBefore") or 0)
    if cart_summary.startswith("[SUCCEEDED]"):
        try:
            cart_json = json.loads(cart_summary.split("\n", 1)[1])
            items = cart_json.get("items") or []
            nav_cnt = int(cart_json.get("nav_cart_count") or 0)
            title_head = product_title[:25].lower()
            in_cart = bool(title_head) and any(title_head in str(it.get("title", "")).lower() for it in items)
            if nav_cnt > before_count or in_cart:
                return (
                    f"[SUCCEEDED] amazon_add_to_cart: Added '{product_title[:80]}' and verified item in cart.\n"
                    f"{cart_summary}"
                )
        except Exception:
            pass
    return f"[UNVERIFIED] amazon_add_to_cart: Clicked Add to Cart for '{product_title[:80]}', but cart contents did not confirm item addition:\n{cart_summary}"


@function_tool
async def amazon_get_cart() -> str:
    """Opens/reads the Amazon Shopping Cart DOM to return verified item count, titles, quantities, and subtotal."""
    res = await chrome_engine.open_url(f"{_amazon_base_url()}/gp/cart/view.html")
    if not res.ok:
        return f"[FAILED] amazon_get_cart: {res.error}"
    data = await chrome_engine.evaluate_js(
        """
        const countEl = document.querySelector('#nav-cart-count');
        const subtotalEl = document.querySelector('#sc-subtotal-amount-activecart .sc-price, #sc-subtotal-amount-buybox .sc-price');
        const rows = Array.from(document.querySelectorAll('.sc-list-item[data-asin]'));
        const items = rows.map(r => ({
            asin: r.getAttribute('data-asin') || '',
            title: (r.querySelector('.sc-product-title, .a-truncate-full')?.innerText || '').trim(),
            price: (r.querySelector('.sc-product-price')?.innerText || '').trim(),
            quantity: r.querySelector('select[name="quantity"]')?.value || (r.querySelector('.a-dropdown-prompt')?.innerText || '1').trim(),
        })).filter(i => i.title);
        return {
            url: location.href,
            nav_cart_count: countEl ? countEl.innerText.trim() : String(items.length),
            subtotal: subtotalEl ? subtotalEl.innerText.trim() : '',
            items,
        };
        """
    )
    return f"[SUCCEEDED] amazon_get_cart\n{json.dumps(data, ensure_ascii=False, indent=2)}"


@function_tool
@serialized_tool("amazon_open_login")
async def amazon_open_login(region: str = "in", step: int = 1, total_steps: int = 1) -> str:
    """
    Opens Amazon's official Sign-In page so Dev can authenticate manually if not already signed in.
    Never stores credentials or bypasses OTP/CAPTCHA/MFA.
    """
    base = _amazon_base_url(region)
    # First open base cleanly to check if existing Chrome session is already authenticated
    res = await chrome_engine.open_url(base)
    if not res.ok:
        return f"[FAILED] amazon_open_login: {res.error}"
    acct = await chrome_engine.evaluate_js(
        "return (document.querySelector('#nav-link-accountList-nav-line-1')?.innerText || '').trim();"
    )
    acct_str = str(acct or "")
    if acct_str and "sign in" not in acct_str.lower():
        return f"[SUCCEEDED] amazon_open_login: Already signed into Amazon session ({acct_str}) at {res.url}."

    login_url = f"{base}/ap/signin?openid.pape.max_auth_age=0&openid.return_to={base}%2F&openid.mode=checkid_setup&openid.ns=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0"
    login_res = await chrome_engine.open_url(login_url)
    return (
        f"[SUCCEEDED] amazon_open_login: Opened Amazon Sign-In page at {login_res.url}.\n"
        "Please complete login / OTP / MFA manually in Chrome (Cynthia never stores passwords or bypasses security gates)."
    )


@function_tool
async def amazon_get_page_state() -> str:
    """Inspects current Amazon page type, URL, title, query, filters, sort order, account state, and cart count."""
    state = await chrome_engine.evaluate_js(
        """
        const url = location.href;
        const title = document.title;
        let pageType = 'other';
        if (url.includes('/gp/cart/')) pageType = 'cart';
        else if (url.includes('/ap/signin') || url.includes('/ap/mfa')) pageType = 'signin';
        else if (document.querySelector('#productTitle')) pageType = 'product';
        else if (document.querySelector('[data-component-type="s-search-result"]')) pageType = 'search';
        else if (url.includes('amazon.')) pageType = 'home';
        const account = (document.querySelector('#nav-link-accountList-nav-line-1')?.innerText || '').trim();
        const cartCount = (document.querySelector('#nav-cart-count')?.innerText || '0').trim();
        const searchBoxVal = document.querySelector('#twotabsearchtextbox')?.value || '';
        const sortOrder = document.querySelector('#s-result-sort-select')?.value || '';
        const bodySnippet = (document.body ? document.body.innerText : '').slice(0, 700);
        return {url, title, pageType, account, cartCount, searchBoxVal, sortOrder, bodySnippet};
        """
    )
    gate = detect_security_gate((state or {}).get("bodySnippet", ""), (state or {}).get("url", ""))
    if isinstance(state, dict):
        state.pop("bodySnippet", None)
        state["security_gate"] = gate
        state["session_context"] = {
            "last_amazon_query": shared_browser_context.last_amazon_query,
            "cached_results_count": len(shared_browser_context.last_amazon_results),
            "applied_filters": shared_browser_context.applied_filters,
        }
    return f"[SUCCEEDED] amazon_get_page_state\n{json.dumps(state, ensure_ascii=False, indent=2)}"
