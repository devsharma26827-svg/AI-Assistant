"""
Comprehensive Automated Test Suite for:
- Module 1: Terminal Voice Transcript Restoration & Logging Safety
- Module 2: WhatsApp Natural Communication Style & Learning
- Module 3: Amazon Autonomous Control (Real Chrome DOM E2E + Safety Gates)
- Module 4: Google Search & Multi-Source Research Reports
- Module 5: Chrome Browser Control (Real Chrome 158 CDP + URL Resolution)
- Module 6: Intelligent Hinglish/Hindi/English Intent Routing & Follow-Ups
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import socket
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import agent
import amazon_tools
import chrome_tools
import google_research_tools
import prompts
import whatsapp_autonomous_tools as wat
from services.browser_engine import (
    ChromeBrowserEngine,
    detect_security_gate,
    find_chrome_executable,
    resolve_official_site_url,
)
from services.intent_router import IntentCategory, IntentRouter, BrowserSessionContext, shared_browser_context
from services.terminal_transcript import TerminalTranscriptManager, redact_sensitive_text, format_safe_tool_call
from services.whatsapp_providers import AutoReplyState, DispatchResult, WhatsAppNotification, WhatsAppNotificationListener
from services.whatsapp_receptionist import (
    ConversationContextManager,
    SafetyAndPermissionController,
    WhatsAppAutonomousAgent,
    WhatsAppResponseGenerator,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ===========================================================================
# MODULE 1: TERMINAL VOICE TRANSCRIPTS & LOGGING TESTS
# ===========================================================================

def test_01_terminal_transcript_full_turn_english_hinglish_hindi():
    buf = io.StringIO()
    mgr = TerminalTranscriptManager(stream=buf)

    # 1. Hinglish turn with tool execution and response
    r1 = mgr.on_user_transcript("Open Amazon and search for wireless headphones.", is_final=True, item_id="u1")
    assert r1["logged"] is True
    assert r1["intent"] == IntentCategory.AMAZON_SHOPPING

    # Duplicate event for same turn MUST NOT double-print
    r1_dup = mgr.on_user_transcript("Open Amazon and search for wireless headphones.", is_final=True, item_id="u1")
    assert r1_dup["logged"] is False

    mgr.on_tool_execution(
        "amazon_search_products",
        {"query": "wireless headphones", "api_key": "AIzaSyTopSecret1234567890123"},
        call_id="c1",
        result="Search completed successfully.",
    )
    mgr.on_assistant_response(
        "Amazon par wireless headphones ke results mil gaye hain.",
        item_id="a1",
    )

    # 2. Long Hindi + English utterance must NOT be truncated
    long_hindi = "मेरा नाम देव शर्मा है और मुझे एक बहुत लंबा वाक्य परीक्षण करना है " + ("विस्तृत विवरण " * 30)
    mgr.on_user_transcript(long_hindi, is_final=True, item_id="u2")
    mgr.on_assistant_response("Ji Boss Dev Sharma, maine poora sentence note kar liya hai!", item_id="a2")

    out = buf.getvalue()
    assert "CYNTHIA VOICE INTERACTION" in out
    assert "[USER SPEECH]" in out
    assert "[TRANSCRIPTION]" in out
    assert "[INTENT]" in out
    assert "[TOOL EXECUTION]" in out
    assert "[TOOL RESULT]" in out
    assert "[CYNTHIA RESPONSE]" in out
    assert out.count("Open Amazon and search for wireless headphones.") == 2  # Once in USER SPEECH, once in TRANSCRIPTION
    assert "[REDACTED]" in out
    assert "AIzaSyTopSecret1234567890123" not in out
    assert long_hindi.strip() in out  # Not truncated!


def test_02_terminal_transcript_secret_redaction_and_error_logging():
    buf = io.StringIO()
    mgr = TerminalTranscriptManager(stream=buf)
    mgr.on_user_transcript("Check cookie=secret_cookie_99 token=abc12345 AIzaSyRealLookingKey9876543210", is_final=True)
    mgr.on_tool_execution("chrome_open_url", {"site_or_url": "bad://url"}, is_error=True, error="Blocked unsafe URL password=mysecret")
    mgr.on_error("Network error with Bearer header_secret_xyz", context="VOICE")
    out = buf.getvalue()
    assert "secret_cookie_99" not in out
    assert "abc12345" not in out
    assert "AIzaSyRealLookingKey9876543210" not in out
    assert "mysecret" not in out
    assert "header_secret_xyz" not in out
    assert "[TOOL ERROR]" in out
    assert "[VOICE ERROR]" in out
    assert "api_key=[REDACTED]" in format_safe_tool_call("test_fn", {"api_key": "xyz", "q": "ok"})


def test_03_agent_session_event_listeners_restore_terminal_output(monkeypatch):
    buf = io.StringIO()
    local_mgr = TerminalTranscriptManager(stream=buf)
    monkeypatch.setattr(agent, "terminal_transcript", local_mgr)

    class FakeSession:
        def __init__(self):
            self.handlers = {}

        def on(self, name):
            def _dec(fn):
                self.handlers[name] = fn
                return fn
            return _dec

    sess = FakeSession()
    agent._attach_session_transcript_listeners(sess)
    assert {"user_input_transcribed", "conversation_item_added", "function_tools_executed", "agent_state_changed"} <= set(sess.handlers)

    # Simulate LiveKit speech turn -> item added dedup -> tool execution -> assistant response
    sess.handlers["user_input_transcribed"](SimpleNamespace(is_final=True, transcript="Chrome open karo", item_id="item-1"))
    sess.handlers["conversation_item_added"](SimpleNamespace(item=SimpleNamespace(id="item-1", role="user", content=["Chrome open karo"])))
    sess.handlers["function_tools_executed"](SimpleNamespace(
        function_calls=[SimpleNamespace(name="chrome_launch", arguments="{}", call_id="call-1")],
        function_call_outputs=[SimpleNamespace(output="[SUCCEEDED] chrome_launch", is_error=False)],
    ))
    sess.handlers["conversation_item_added"](SimpleNamespace(item=SimpleNamespace(id="item-2", role="assistant", content=["Boss, Chrome open kar diya hai!"])))

    out = buf.getvalue()
    assert out.count("[USER SPEECH]") == 1
    assert "CHROME_CONTROL" in out
    assert "chrome_launch()" in out
    assert "[SUCCEEDED] chrome_launch" in out
    assert "Boss, Chrome open kar diya hai!" in out


def test_04_root_logging_deduplication():
    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    try:
        h1 = logging.StreamHandler()
        h2 = logging.StreamHandler()
        root.handlers = [h1, h2]
        agent._deduplicate_root_logging_handlers(async_queue=False)
        assert len(root.handlers) == 1
    finally:
        root.handlers = orig_handlers


# ===========================================================================
# MODULE 2: WHATSAPP STYLE & COMMUNICATION TESTS
# ===========================================================================

@pytest.mark.asyncio
async def test_05_whatsapp_natural_style_and_style_learning(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_BURST_DEBOUNCE_SECONDS", "0")
    monkeypatch.setenv("WHATSAPP_STORE_CONVERSATION_LOGS", "true")

    gen = WhatsAppResponseGenerator(use_llm=False)
    gen.style_profile.style_path = tmp_path / "style.json"
    store = ConversationContextManager(log_path=tmp_path / "wa.json")

    rec = store.get_or_create("rahul", "Rahul")
    r_intro = await gen.generate_reply(
        rec,
        "Hi Dev, kya kar raha hai?",
        safety=SafetyAndPermissionController.classify("Hi Dev, kya kar raha hai?"),
    )
    assert "cynthia" in r_intro["reply_text"].lower()
    assert "ai assistant" in r_intro["reply_text"].lower()
    assert "available nahi" in r_intro["reply_text"].lower()

    rec.introduced = True
    r_call = await gen.generate_reply(
        rec,
        "Dev ko bolna mujhe call kare.",
        safety=SafetyAndPermissionController.classify("Dev ko bolna mujhe call kare."),
    )
    assert "cynthia" not in r_call["reply_text"].lower()  # Never repeats intro!
    assert "pahucha dungi" in r_call["reply_text"].lower()

    r_college = await gen.generate_reply(
        rec,
        "College aa raha hai kya?",
        safety=SafetyAndPermissionController.classify("College aa raha hai kya?"),
    )
    assert "confirm nahi" in r_college["reply_text"].lower()

    # Teach custom style + block impersonation attempt
    ok_res = gen.style_profile.add_sample("Notes bhej", "Sure, Dev free hote hi notes bhej denge.")
    assert ok_res["ok"] is True and (tmp_path / "style.json").exists()
    bad_res = gen.style_profile.add_sample("Hi", "Main Dev bol raha hoon")
    assert bad_res["ok"] is False


# ===========================================================================
# MODULE 3 & 5: REAL GOOGLE CHROME + AMAZON DOM E2E TESTS
# ===========================================================================

def _start_mock_web_server():
    cart_items: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            path = self.path
            html = ""
            if path.startswith("/amazon/add/"):
                asin = path.rsplit("/", 1)[-1]
                title_map = {"B0TEST01": "boAt Rockerz 450 Wireless Headphones", "B0TEST02": "Sony WH-CH520 Headphones"}
                price_map = {"B0TEST01": "Rs. 1,499", "B0TEST02": "Rs. 4,490"}
                cart_items.append({"asin": asin, "title": title_map.get(asin, asin), "price": price_map.get(asin, "Rs. 1,499")})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
                return
            elif path.startswith("/amazon"):
                if "view.html" in path:
                    rows = "".join(
                        f'<div class="sc-list-item" data-asin="{it["asin"]}"><span class="sc-product-title">{it["title"]}</span>'
                        f'<span class="sc-product-price">{it["price"]}</span><select name="quantity"><option value="1" selected>1</option></select></div>'
                        for it in cart_items
                    )
                    html = f"""<html><head><title>Amazon.in Shopping Cart</title></head><body>
                    <span id="nav-cart-count">{len(cart_items)}</span>
                    <div id="sc-subtotal-amount-activecart"><span class="sc-price">Rs. {1499 * len(cart_items)}</span></div>
                    {rows}
                    </body></html>"""
                elif "/dp/" in path:
                    asin = "B0TEST01" if "B0TEST01" in path else "B0TEST02"
                    title = "boAt Rockerz 450 Wireless Headphones" if asin == "B0TEST01" else "Sony WH-CH520 Headphones"
                    price = "1,499" if asin == "B0TEST01" else "4,490"
                    rating = "4.3 out of 5 stars" if asin == "B0TEST01" else "4.5 out of 5 stars"
                    html = f"""<html><head><title>{title} : Amazon.in</title></head><body>
                    <span id="nav-cart-count">{len(cart_items)}</span>
                    <span id="nav-link-accountList-nav-line-1">Hello, sign in</span>
                    <span id="productTitle">{title}</span>
                    <a id="bylineInfo">Visit the Brand Store</a>
                    <span class="a-price"><span class="a-offscreen">Rs. {price}</span></span>
                    <span class="basisPrice"><span class="a-offscreen">Rs. 3,990</span></span>
                    <span class="savingsPercentage">-62%</span>
                    <span id="acrPopover">{rating}</span>
                    <span id="acrCustomerReviewText">12,450 ratings</span>
                    <div id="availability"><span>In stock</span></div>
                    <ul id="feature-bullets"><li><span class="a-list-item">Up to 15H Playback Bluetooth 5.0</span></li></ul>
                    <button id="add-to-cart-button" onclick="fetch('/amazon/add/{asin}').then(()=>{{document.getElementById('nav-cart-count').innerText='1';}})">Add to Cart</button>
                    <button>Buy Now</button>
                    </body></html>"""
                else:
                    # Search / Filtered view
                    max_p = 999999
                    if "high=2000" in path or "max=2000" in path:
                        max_p = 2000
                    sort_val = "review-rank" if "sort=review-rank" in path else "relevancy"
                    cards = ""
                    if max_p >= 1499:
                        cards += """
                        <div data-component-type="s-search-result" data-asin="B0TEST01">
                            <h2><a href="/amazon/dp/B0TEST01"><span>boAt Rockerz 450 Wireless Headphones</span></a></h2>
                            <span class="a-price"><span class="a-offscreen">Rs. 1,499</span></span>
                            <span class="a-price a-text-price"><span class="a-offscreen">Rs. 3,990</span></span>
                            <i class="a-icon a-icon-star-small a-star-small-4"><span class="a-icon-alt">4.3 out of 5 stars</span></i>
                            <a href="/amazon/dp/B0TEST01#customerReviews"><span>12,450</span></a>
                        </div>"""
                    if max_p >= 4490:
                        cards += """
                        <div data-component-type="s-search-result" data-asin="B0TEST02">
                            <h2><a href="/amazon/dp/B0TEST02"><span>Sony WH-CH520 Headphones</span></a></h2>
                            <span class="a-price"><span class="a-offscreen">Rs. 4,490</span></span>
                            <span class="a-price a-text-price"><span class="a-offscreen">Rs. 5,990</span></span>
                            <i class="a-icon a-icon-star-small a-star-small-4-5"><span class="a-icon-alt">4.5 out of 5 stars</span></i>
                            <a href="/amazon/dp/B0TEST02#customerReviews"><span>8,210</span></a>
                        </div>"""
                    html = f"""<html><head><title>Amazon.in : wireless headphones</title></head><body>
                    <input id="twotabsearchtextbox" value="wireless headphones" />
                    <button id="nav-search-submit-button" onclick="location.href='/amazon/search?k=' + encodeURIComponent(document.getElementById('twotabsearchtextbox').value)">Search</button>
                    <div id="s-refinements">
                        <form id="priceForm" onsubmit="event.preventDefault(); location.href='/amazon/search?k=wireless+headphones&low='+document.getElementById('low-price').value+'&high='+document.getElementById('high-price').value;">
                            <input id="low-price" name="low-price" />
                            <input id="high-price" name="high-price" />
                            <input type="submit" class="a-button-input" value="Go" />
                        </form>
                        <div id="reviewsRefinements"><a href="/amazon/search?k=wireless+headphones&high=2000" aria-label="4 Stars & Up">4 Stars & Up</a></div>
                        <div id="brandsRefinements"><a href="/amazon/search?k=wireless+headphones&high=2000&brand=boAt">boAt</a></div>
                    </div>
                    <select id="s-result-sort-select" onchange="location.href='/amazon/search?k=wireless+headphones&sort='+this.value">
                        <option value="relevancy" {'selected' if sort_val=='relevancy' else ''}>Featured</option>
                        <option value="price-asc-rank">Price: Low to High</option>
                        <option value="review-rank" {'selected' if sort_val=='review-rank' else ''}>Avg. Customer Review</option>
                    </select>
                    <div id="search">{cards}</div>
                    </body></html>"""
            elif path.startswith("/article"):
                html = """<html><head><title>AI Agents Research Overview</title></head><body>
                <h1>AI Agents 2026 Research</h1>
                <p>Autonomous multi-step AI agents combine tool calling, memory, and browser DOM verification for reliable task completion.</p>
                <p>Evaluating agents requires end-to-end state checks rather than relying solely on synthetic unit mocks.</p>
                </body></html>"""
            else:
                html = """<html><head><title>Cynthia Local Test Site</title></head><body>
                <h1>Welcome to Chrome Test</h1>
                <input aria-label="Search Box" placeholder="Type query..." />
                <button onclick="document.getElementById('status').innerText='BUTTON_CLICKED'">Click Me</button>
                <div id="status">READY</div>
                </body></html>"""

            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_06_official_url_resolution_and_security_gates():
    assert resolve_official_site_url("ChatGPT")[0] == "https://chatgpt.com"
    assert resolve_official_site_url("Amazon India")[0] == "https://www.amazon.in"
    assert resolve_official_site_url("localhost 3000")[0] == "http://localhost:3000"
    assert resolve_official_site_url("javascript:alert(1)")[0] is None
    assert resolve_official_site_url("file:///C:/Windows/System32")[0] is None
    assert detect_security_gate("Enter the characters you see below to continue", "https://www.amazon.in/errors/validateCaptcha") == "CAPTCHA_OR_BOT_CHECK"
    assert detect_security_gate("Please sign in", "https://www.amazon.in/ap/signin") == "LOGIN_OR_MFA_REQUIRED"


@pytest.mark.asyncio
async def test_07_real_chrome_cdp_and_amazon_dom_e2e(tmp_path, monkeypatch):
    """
    Launches REAL installed Google Chrome (headless CDP on an isolated port & temp profile)
    against a local HTTP test server verifying real Chrome tab management, DOM clicking/typing,
    Amazon search -> filter -> sort -> product details -> compare -> add to cart -> cart verification!
    """
    if not find_chrome_executable():
        pytest.skip("Google Chrome not installed on host")

    srv, http_port = _start_mock_web_server()
    cdp_port = _free_port()
    engine = ChromeBrowserEngine(cdp_port=cdp_port, profile_dir=tmp_path / "chrome_prof")
    monkeypatch.setattr(chrome_tools, "chrome_engine", engine)
    monkeypatch.setattr(amazon_tools, "chrome_engine", engine)

    try:
        # 1) Launch real Chrome
        launch = await engine.launch_chrome(headless=True, url=f"http://127.0.0.1:{http_port}/")
        assert launch.ok is True
        assert "Cynthia Local Test Site" in launch.title

        # 2) Fill input + Click element + Verify DOM mutation + Scroll + Tabs
        fill_res = await chrome_tools.chrome_fill_input("Search Box", "test value", submit=False)
        assert "[SUCCEEDED]" in fill_res and "test value" in fill_res
        click_res = await chrome_tools.chrome_click_element("Click Me")
        assert "[SUCCEEDED]" in click_res
        content_res = await chrome_tools.chrome_get_page_content()
        assert "BUTTON_CLICKED" in content_res

        tab2 = await chrome_tools.chrome_open_new_tab(f"http://127.0.0.1:{http_port}/article")
        assert "[SUCCEEDED]" in tab2 and "AI Agents Research Overview" in tab2
        sw = await chrome_tools.chrome_switch_tab("1")
        assert "[SUCCEEDED]" in sw
        ref = await chrome_tools.chrome_refresh()
        assert "[SUCCEEDED]" in ref

        # 3) Amazon DOM E2E workflow on local mock Amazon pages served over real Chrome CDP!
        shared_browser_context.last_amazon_results = []
        nav_amz = await engine.open_url(f"http://127.0.0.1:{http_port}/amazon/search")
        assert nav_amz.ok

        sr = await amazon_tools.amazon_search_products("wireless headphones")
        assert "[SUCCEEDED]" in sr
        assert "boAt Rockerz 450 Wireless Headphones" in sr
        assert "Sony WH-CH520 Headphones" in sr

        # Filter 1000..2000 + 4 stars -> must remove Sony (4,490) cleanly via real DOM controls!
        flt = await amazon_tools.amazon_apply_filters(min_price=1000, max_price=2000, min_rating=4)
        assert "[SUCCEEDED]" in flt
        assert "boAt Rockerz 450" in flt
        assert "Sony WH-CH520" not in flt

        # Non-existent brand filter must NOT claim false success!
        no_flt = await amazon_tools.amazon_apply_filters(brand="NonExistentBrandXYZ")
        assert "[UNVERIFIED]" in no_flt

        # Sort by customer review
        srt = await amazon_tools.amazon_sort_products("customer_reviews")
        assert "[SUCCEEDED]" in srt and "review-rank" in srt

        # Product details + Price + Compare + Safety block on Buy Now
        det = await amazon_tools.amazon_get_product_details("1")
        assert "[SUCCEEDED]" in det and "1,499" in det and "-62%" in det
        cmp_res = await amazon_tools.amazon_compare_products(count=2)
        assert "[SUCCEEDED]" in cmp_res and "boAt Rockerz 450" in cmp_res
        # Re-open product 1 and test Buy Now safety block + real Add to Cart
        det1 = await amazon_tools.amazon_get_product_details("1")
        assert "[SUCCEEDED]" in det1
        blocked_buy = await chrome_tools.chrome_click_element("Buy Now")
        assert "[FAILED]" in blocked_buy and "Blocked" in blocked_buy

        # Add to cart & verify cart contents independently via real #add-to-cart-button click
        add_res = await amazon_tools.amazon_add_to_cart()
        assert "[SUCCEEDED]" in add_res and "boAt Rockerz 450 Wireless Headphones" in add_res
        cart_res = await amazon_tools.amazon_get_cart()
        assert "[SUCCEEDED]" in cart_res and "boAt Rockerz 450 Wireless Headphones" in cart_res

        state_res = await chrome_tools.chrome_get_browser_state()
        assert "[SUCCEEDED]" in state_res
    finally:
        await engine.close_chrome()
        srv.shutdown()


# ===========================================================================
# MODULE 4: GOOGLE SEARCH & MULTI-SOURCE RESEARCH REPORT TESTS
# ===========================================================================

@pytest.mark.asyncio
async def test_08_google_search_and_report_cites_only_real_sources(monkeypatch):
    srv, http_port = _start_mock_web_server()
    try:
        fake_sources = [
            {"title": "AI Agents 2026 Research", "url": f"http://127.0.0.1:{http_port}/article", "snippet": "Multi-step verification"}
        ]
        monkeypatch.setattr(google_research_tools, "_discover_sources_via_chrome", AsyncMock(return_value=(fake_sources, "")))
        monkeypatch.setattr(google_research_tools, "_synthesize_with_gemini_sync", lambda q, s: None)

        rep = await google_research_tools.google_search_and_report("AI agents latest research", num_sources=3, open_in_chrome=True)
        assert "[SUCCEEDED]" in rep
        for section in (
            "Topic:",
            "Search Query:",
            "Main Findings:",
            "Important Details:",
            "Relevant Facts:",
            "Source Names:",
            "Source URLs:",
            "Final Summary:",
        ):
            assert section in rep
        assert f"http://127.0.0.1:{http_port}/article" in rep
        assert "browser DOM verification" in rep  # Proves actual HTML article text was extracted!
    finally:
        srv.shutdown()


# ===========================================================================
# MODULE 6: INTENT ROUTING, CONTEXT FOLLOW-UPS & REGISTRY TESTS
# ===========================================================================

def test_09_intent_router_distinguishes_modes_and_amazon_followups():
    ctx = BrowserSessionContext()
    router = IntentRouter(ctx)

    assert router.classify("Chrome open karo")["intent"] == IntentCategory.CHROME_CONTROL
    assert router.classify("Chrome pe ChatGPT open karo")["intent"] == IntentCategory.WEBSITE_NAVIGATION
    assert router.classify("Machine learning kya hoti hai?")["intent"] == IntentCategory.GENERAL_QUESTION
    assert router.classify("What is artificial intelligence?")["intent"] == IntentCategory.GENERAL_QUESTION
    assert router.classify("Google pe AI agents research karo aur report sunao")["intent"] == IntentCategory.GOOGLE_RESEARCH
    assert router.classify("WhatsApp auto reply ON kar do")["intent"] == IntentCategory.WHATSAPP_AUTONOMOUS
    assert router.classify("Main bahar ja raha hoon, meri conversations manage kar lena")["intent"] == IntentCategory.WHATSAPP_AUTONOMOUS

    # Multi-turn Amazon follow-up continuity
    assert router.classify("Amazon open karo")["intent"] == IntentCategory.AMAZON_SHOPPING
    ctx.set_amazon_state(url="https://www.amazon.in", query="headphones")
    follow = router.classify("Ab 1500 se kam wale filter karo")
    assert follow["intent"] == IntentCategory.AMAZON_SHOPPING and follow["follow_up"] is True
    follow2 = router.classify("Ab inmein se sabse achhi rating wala product open karo")
    assert follow2["intent"] == IntentCategory.AMAZON_SHOPPING and follow2["follow_up"] is True


def test_10_all_new_chrome_amazon_google_whatsapp_tools_registered_and_preserved():
    required_tools = [
        # Chrome (14)
        chrome_tools.chrome_launch,
        chrome_tools.chrome_close,
        chrome_tools.chrome_open_url,
        chrome_tools.chrome_open_new_tab,
        chrome_tools.chrome_close_tab,
        chrome_tools.chrome_switch_tab,
        chrome_tools.chrome_refresh,
        chrome_tools.chrome_navigate,
        chrome_tools.chrome_get_page_content,
        chrome_tools.chrome_click_element,
        chrome_tools.chrome_fill_input,
        chrome_tools.chrome_scroll,
        chrome_tools.chrome_get_browser_state,
        chrome_tools.chrome_search_google,
        # Amazon (13)
        amazon_tools.amazon_open,
        amazon_tools.amazon_search_products,
        amazon_tools.amazon_apply_filters,
        amazon_tools.amazon_sort_products,
        amazon_tools.amazon_get_search_results,
        amazon_tools.amazon_get_product_details,
        amazon_tools.amazon_compare_products,
        amazon_tools.amazon_get_price,
        amazon_tools.amazon_open_cart,
        amazon_tools.amazon_add_to_cart,
        amazon_tools.amazon_get_cart,
        amazon_tools.amazon_open_login,
        amazon_tools.amazon_get_page_state,
        # Google research + WhatsApp style
        google_research_tools.google_open_search,
        google_research_tools.google_search_and_report,
        wat.whatsapp_teach_reply_style,
    ]
    for fn in required_tools:
        assert fn in agent.CORE_TOOLS, f"{fn} missing from agent.CORE_TOOLS"

    rendered = prompts.build_agent_instructions()
    assert "amazon_search_products" in rendered
    assert "chrome_launch" in rendered
    assert "google_search_and_report" in rendered
