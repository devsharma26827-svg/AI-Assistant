"""
Intelligent Hinglish / Hindi / English Intent Router and Follow-Up Context Manager
for Cynthia AI Assistant.

Distinguishes Chrome control, website navigation, Amazon shopping & follow-ups,
explicit Google research vs normal conversational/knowledge questions, WhatsApp
autonomous receptionist commands, desktop automation, media, and system controls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any


class IntentCategory:
    AMAZON_SHOPPING = "AMAZON_SHOPPING"
    GOOGLE_RESEARCH = "GOOGLE_RESEARCH"
    CHROME_CONTROL = "CHROME_CONTROL"
    WEBSITE_NAVIGATION = "WEBSITE_NAVIGATION"
    BROWSER_AUTOMATION = "BROWSER_AUTOMATION"
    WHATSAPP_AUTONOMOUS = "WHATSAPP_AUTONOMOUS"
    GENERAL_QUESTION = "GENERAL_QUESTION"
    MEDIA_CONTROL = "MEDIA_CONTROL"
    DESKTOP_CONTROL = "DESKTOP_CONTROL"
    CAMERA_VISION = "CAMERA_VISION"
    SCHEDULER = "SCHEDULER"
    SYSTEM_CONTROL = "SYSTEM_CONTROL"
    GENERAL_CONVERSATION = "GENERAL_CONVERSATION"


@dataclass
class BrowserSessionContext:
    """Shared lightweight session context across Chrome, Amazon, and Google follow-ups."""

    active_site: str = ""  # amazon | google | chatgpt | youtube | github | gmail | generic
    active_url: str = ""
    active_title: str = ""
    last_amazon_query: str = ""
    last_amazon_results: list[dict[str, Any]] = field(default_factory=list)
    last_selected_product: dict[str, Any] = field(default_factory=dict)
    applied_filters: dict[str, Any] = field(default_factory=dict)
    sort_order: str = ""
    last_google_query: str = ""
    last_google_report: str = ""
    updated_at: str = ""

    def touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def set_amazon_state(
        self,
        *,
        url: str = "",
        title: str = "",
        query: str | None = None,
        results: list[dict[str, Any]] | None = None,
        filters: dict[str, Any] | None = None,
        sort_order: str | None = None,
    ) -> None:
        self.active_site = "amazon"
        if url:
            self.active_url = url
        if title:
            self.active_title = title
        if query is not None:
            self.last_amazon_query = query
        if results is not None:
            self.last_amazon_results = results
        if filters is not None:
            self.applied_filters = filters
        if sort_order is not None:
            self.sort_order = sort_order
        self.touch()


class IntentRouter:
    """Stateful command classifier supporting Hindi, Hinglish, and English follow-ups."""

    def __init__(self, browser_ctx: BrowserSessionContext | None = None):
        self.browser_ctx = browser_ctx or BrowserSessionContext()
        self.last_intent: str = IntentCategory.GENERAL_CONVERSATION

    @staticmethod
    def infer_intent_from_tools(tool_names: list[str]) -> str:
        joined = " ".join(t.lower() for t in (tool_names or []))
        if "amazon_" in joined:
            return IntentCategory.AMAZON_SHOPPING
        if "google_search_and_report" in joined or "google_open_search" in joined or "chrome_search_google" in joined or "serp_search" in joined:
            return IntentCategory.GOOGLE_RESEARCH
        if "chrome_" in joined:
            return IntentCategory.CHROME_CONTROL
        if "whatsapp_" in joined:
            return IntentCategory.WHATSAPP_AUTONOMOUS
        if "youtube_" in joined or "spotify_" in joined:
            return IntentCategory.MEDIA_CONTROL
        if "desktop_" in joined or "human_" in joined:
            return IntentCategory.DESKTOP_CONTROL
        if "autonomous_camera" in joined or "visual_observation" in joined or "camera_" in joined or "analyze_screen" in joined:
            return IntentCategory.CAMERA_VISION
        if "schedule_" in joined or "reminder" in joined:
            return IntentCategory.SCHEDULER
        if any(k in joined for k in ("volume", "brightness", "wifi", "power_", "open_app", "close_app", "folder", "defender")):
            return IntentCategory.SYSTEM_CONTROL
        return ""

    def classify(self, text: str, *, tool_names: list[str] | None = None) -> dict[str, Any]:
        raw = (text or "").strip()
        tl = raw.lower()

        # 1. If tools already selected by LLM, trust tool domain signal first
        tool_intent = self.infer_intent_from_tools(tool_names or [])
        if tool_intent:
            self.last_intent = tool_intent
            return {"intent": tool_intent, "reason": "matched_executed_tools", "follow_up": False}

        # 2. WhatsApp Autonomous & Messaging
        if any(k in tl for k in (
            "whatsapp", "auto reply", "auto-reply", "behalf pe", "behalf par",
            "conversations manage", "messages manage", "meri taraf se reply", "emergency stop",
        )):
            self.last_intent = IntentCategory.WHATSAPP_AUTONOMOUS
            return {"intent": IntentCategory.WHATSAPP_AUTONOMOUS, "reason": "whatsapp_keyword", "follow_up": False}

        # 3. Explicit Amazon shopping triggers
        if "amazon" in tl or any(k in tl for k in ("add to cart", "cart mein add", "cart dikhao", "cart open", "cart ka total")):
            self.last_intent = IntentCategory.AMAZON_SHOPPING
            return {"intent": IntentCategory.AMAZON_SHOPPING, "reason": "amazon_keyword", "follow_up": False}

        # 4. Follow-up awareness when active site is Amazon
        amazon_followup_signals = (
            "search karo", "filter", "sort", "stars se upar", "rating", "compare",
            "ke beech", "se kam", "under ", "price kya", "specifications", "reviews",
            "product open", "sabse achhi rating", "alternatives", "cart", "band", "brand ",
            "newest arrivals", "low to high", "high to low",
        )
        if self.browser_ctx.active_site == "amazon" and any(k in tl for k in amazon_followup_signals) and "google" not in tl:
            self.last_intent = IntentCategory.AMAZON_SHOPPING
            return {"intent": IntentCategory.AMAZON_SHOPPING, "reason": "amazon_followup_context", "follow_up": True}

        # 5. Explicit Google search & research vs current web lookup
        if "google" in tl or any(k in tl for k in (
            "research karo", "sources se research", "report padhkar sunao",
            "detailed report", "actual google search", "search karke batao",
            "latest ", "aaj ki news", "today news", "current ",
        )):
            # "chrome pe google open karo" -> website nav, whereas search/research/report -> GOOGLE_RESEARCH
            if re.search(r"\bgoogle\s+open\b|\bopen\s+google\b", tl) and "search" not in tl and "research" not in tl and "report" not in tl:
                self.last_intent = IntentCategory.CHROME_CONTROL
                return {"intent": IntentCategory.CHROME_CONTROL, "reason": "open_google_homepage", "follow_up": False}
            self.last_intent = IntentCategory.GOOGLE_RESEARCH
            return {"intent": IntentCategory.GOOGLE_RESEARCH, "reason": "explicit_google_or_current_research", "follow_up": False}

        # 6. Chrome browser & explicit website navigation
        if any(k in tl for k in (
            "chrome", "new tab", "switch tab", "close tab", "refresh", "scroll",
            "chatgpt", "github", "gmail", "localhost", "open kar", "open karo",
        )) and any(w in tl for w in ("chrome", "tab", "chatgpt", "github", "gmail", "localhost", "website", "url", "http")):
            site_intent = IntentCategory.WEBSITE_NAVIGATION if any(w in tl for w in ("chatgpt", "github", "gmail", "localhost")) else IntentCategory.CHROME_CONTROL
            self.last_intent = site_intent
            return {"intent": site_intent, "reason": "chrome_or_website_command", "follow_up": False}

        # 7. Conversational / Conceptual / General knowledge (avoid unnecessary browser launch!)
        if re.search(r"\b(what is|explain|kya hota hai|kya hoti hai|tell me about|samjhao|repeat karo|mera naam)\b", tl):
            self.last_intent = IntentCategory.GENERAL_QUESTION
            return {"intent": IntentCategory.GENERAL_QUESTION, "reason": "conceptual_or_direct_question", "follow_up": False}

        # 8. Other existing subsystems
        if any(k in tl for k in ("youtube", "spotify", "song", "gaana", "video")):
            self.last_intent = IntentCategory.MEDIA_CONTROL
            return {"intent": IntentCategory.MEDIA_CONTROL, "reason": "media_keyword", "follow_up": False}
        if any(k in tl for k in ("reminder", "schedule", "alarm", "time kya")):
            self.last_intent = IntentCategory.SCHEDULER
            return {"intent": IntentCategory.SCHEDULER, "reason": "scheduler_keyword", "follow_up": False}
        if any(k in tl for k in ("camera", "screen", "holding", "haath mein", "desk par", "paper")):
            self.last_intent = IntentCategory.CAMERA_VISION
            return {"intent": IntentCategory.CAMERA_VISION, "reason": "vision_keyword", "follow_up": False}

        self.last_intent = IntentCategory.GENERAL_CONVERSATION
        return {"intent": IntentCategory.GENERAL_CONVERSATION, "reason": "default_conversation", "follow_up": False}


shared_browser_context = BrowserSessionContext()
intent_router = IntentRouter(shared_browser_context)
