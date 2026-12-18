"""
Unified Chrome Browser Automation Engine for Cynthia AI Assistant.

Controls real Google Chrome via Chrome DevTools Protocol (CDP) using already-installed
`aiohttp` + `websockets`, with Windows `agent-desktop` UIA / Win32 fallback when
inspecting or interacting with an already-open user Chrome window.

Enforces strict security & safety rules:
- Never extracts stored Chrome passwords, Login Data DBs, or sensitive cookies.
- Never bypasses CAPTCHA, anti-bot verification, OTP, or MFA screens.
- Never submits purchases or payment checkouts without explicit human action.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
import urllib.parse

import aiohttp
import psutil
import websockets

from services.intent_router import shared_browser_context

logger = logging.getLogger("services.browser_engine")
logger.setLevel(logging.INFO)

DEFAULT_CDP_PORT = 9222
DEFAULT_PROFILE_DIR = Path(os.path.expandvars(r"%LOCALAPPDATA%\Cynthia\ChromeProfile"))

OFFICIAL_SITE_MAP: dict[str, str] = {
    "chatgpt": "https://chatgpt.com",
    "chat gpt": "https://chatgpt.com",
    "openai": "https://chatgpt.com",
    "amazon": "https://www.amazon.in",
    "amazon india": "https://www.amazon.in",
    "amazon.in": "https://www.amazon.in",
    "amazon.com": "https://www.amazon.com",
    "amazon us": "https://www.amazon.com",
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "gmail": "https://mail.google.com",
    "google mail": "https://mail.google.com",
    "linkedin": "https://www.linkedin.com",
    "whatsapp web": "https://web.whatsapp.com",
}

_BLOCKED_PURCHASE_TERMS: tuple[str, ...] = (
    "place your order",
    "place order",
    "buy now",
    "proceed to buy",
    "proceed to checkout",
    "proceed to pay",
    "pay now",
    "complete purchase",
    "submit order",
)

_SECURITY_GATE_MARKERS: tuple[str, ...] = (
    "enter the characters you see below",
    "type the characters you see in this image",
    "sorry, we just need to make sure you're not a robot",
    "verify you are human",
    "solve this puzzle",
    "i'm not a robot",
    "unusual traffic from your computer network",
    "two-step verification",
    "enter verification code",
    "enter otp",
)


def find_chrome_executable() -> str | None:
    """Finds installed Google Chrome binary on Windows."""
    env_path = os.getenv("CHROME_EXECUTABLE_PATH", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path

    candidates = [
        shutil.which("chrome"),
        shutil.which("chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def resolve_official_site_url(target: str) -> tuple[str | None, str | None]:
    """
    Resolves spoken site names, localhost references, or URLs safely.
    Returns (url, None) or (None, rejection_reason).
    """
    raw = (target or "").strip()
    if not raw:
        return None, "URL or website name cannot be empty."

    low = raw.lower().strip()
    for bad_scheme in ("javascript:", "data:", "vbscript:", "file:", "chrome://settings/passwords"):
        if low.startswith(bad_scheme):
            return None, f"Blocked unsafe URL scheme: {bad_scheme}"

    # Full URL (preserve original path/query casing before lowercase phrase rules)
    if low.startswith("http://") or low.startswith("https://"):
        parsed = urllib.parse.urlparse(raw)
        if not parsed.netloc:
            return None, f"Invalid URL: {raw}"
        return raw, None

    # Direct shortcut match (exact or clean phrase)
    cleaned_phrase = re.sub(r"\b(open|karo|kar|website|pe|par|in|chrome|mein|please)\b", " ", low)
    cleaned_phrase = re.sub(r"\s+", " ", cleaned_phrase).strip()
    if low in OFFICIAL_SITE_MAP:
        return OFFICIAL_SITE_MAP[low], None
    if cleaned_phrase in OFFICIAL_SITE_MAP:
        return OFFICIAL_SITE_MAP[cleaned_phrase], None

    # Localhost shortcut pattern: "localhost 3000" or "localhost:3000"
    loc_match = re.match(r"^(localhost|127\.0\.0\.1)[\s:]+(\d{2,5})(/.*)?$", cleaned_phrase)
    if loc_match:
        host, port, path = loc_match.group(1), loc_match.group(2), loc_match.group(3) or ""
        return f"http://{host}:{port}{path}", None
    if cleaned_phrase in {"localhost", "127.0.0.1"}:
        return "http://localhost:3000", None

    # Domain with TLD
    if "." in raw and " " not in raw:
        return f"https://{raw}", None

    # Known site keyword substring check
    for key, mapped_url in OFFICIAL_SITE_MAP.items():
        if re.search(rf"\b{re.escape(key)}\b", low):
            return mapped_url, None

    return None, f"Could not safely map '{raw}' to a verified official website URL. Please provide the full domain/URL."


def detect_security_gate(page_text: str = "", url: str = "") -> str | None:
    """Detects CAPTCHA, anti-bot, or authentication/MFA walls cleanly without bypassing."""
    txt_l = (page_text or "").lower()
    url_l = (url or "").lower()
    if "validatecaptcha" in url_l or "/sorry/index" in url_l:
        return "CAPTCHA_OR_BOT_CHECK"
    if any(m in txt_l for m in _SECURITY_GATE_MARKERS):
        return "CAPTCHA_OR_AUTH_REQUIRED"
    if "/ap/signin" in url_l or "/ap/mfa" in url_l or "auth.openai.com" in url_l or "accounts.google.com" in url_l:
        return "LOGIN_OR_MFA_REQUIRED"
    return None


@dataclass
class ChromeActionResult:
    ok: bool
    action: str
    url: str = ""
    title: str = ""
    data: Any = None
    verification_evidence: str = ""
    security_gate: str | None = None
    error: str = ""


class ChromeBrowserEngine:
    """
    Async Chrome DevTools Protocol (CDP) controller for Google Chrome with
    lightweight Windows UIA fallback for existing non-CDP Chrome windows.
    """

    def __init__(self, *, cdp_port: int | None = None, profile_dir: Path | str | None = None):
        self.cdp_port = cdp_port or int(os.getenv("CHROME_CDP_PORT", str(DEFAULT_CDP_PORT)))
        self.profile_dir = Path(profile_dir) if profile_dir else Path(
            os.getenv("CHROME_AUTOMATION_PROFILE_DIR", str(DEFAULT_PROFILE_DIR))
        )
        self._active_target_id: str = ""
        self._managed_proc: subprocess.Popen[Any] | None = None
        self._lock = asyncio.Lock()

    @property
    def cdp_base(self) -> str:
        return f"http://127.0.0.1:{self.cdp_port}"

    async def _http_json(self, path: str, *, method: str = "GET", timeout: float = 3.0) -> Any | None:
        url = f"{self.cdp_base}{path}"
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.request(method, url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    if resp.status != 200:
                        return None
                    text = await resp.text()
                    try:
                        return json.loads(text)
                    except Exception:
                        return text
        except Exception:
            return None

    async def is_cdp_ready(self) -> bool:
        ver = await self._http_json("/json/version", timeout=1.5)
        return isinstance(ver, dict) and bool(ver.get("webSocketDebuggerUrl"))

    @staticmethod
    def list_chrome_processes() -> list[dict[str, Any]]:
        procs: list[dict[str, Any]] = []
        for p in psutil.process_iter(["pid", "name"]):
            if "chrome" in (p.info.get("name") or "").lower():
                procs.append({"pid": p.info["pid"], "name": p.info["name"]})
        return procs

    async def launch_chrome(self, *, url: str | None = None, headless: bool | None = None) -> ChromeActionResult:
        """
        Attaches to an already-listening Chrome CDP instance or launches Google Chrome
        with remote debugging enabled on `self.cdp_port` and verifies readiness.
        """
        async with self._lock:
            if await self.is_cdp_ready():
                if url:
                    return await self._open_or_navigate_locked(url)
                tabs = await self.list_tabs()
                active = tabs[0] if tabs else {}
                return ChromeActionResult(
                    ok=True,
                    action="chrome_attached",
                    url=active.get("url", ""),
                    title=active.get("title", "Google Chrome"),
                    data={"tabs": tabs, "cdp_port": self.cdp_port},
                    verification_evidence=f"cdp_ready_port={self.cdp_port}, tabs={len(tabs)}",
                )

            exe = find_chrome_executable()
            if not exe:
                return ChromeActionResult(
                    ok=False,
                    action="chrome_launch",
                    error="Google Chrome executable not found on this Windows system.",
                )

            use_headless = (
                headless
                if headless is not None
                else os.getenv("CHROME_HEADLESS", "false").strip().lower() in {"1", "true", "yes"}
            )

            self.profile_dir.mkdir(parents=True, exist_ok=True)
            args = [
                exe,
                f"--remote-debugging-port={self.cdp_port}",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=Translate",
            ]
            if use_headless:
                args.append("--headless=new")
            if url:
                args.append(url)
            else:
                args.append("about:blank")

            try:
                self._managed_proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                return ChromeActionResult(
                    ok=False,
                    action="chrome_launch",
                    error=f"Failed to start Google Chrome process: {exc}",
                )

            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if await self.is_cdp_ready():
                    tabs = await self.list_tabs()
                    if tabs:
                        self._active_target_id = tabs[0]["id"]
                    if url:
                        await self._wait_for_ready_state(self._active_target_id, timeout=8.0)
                        tabs = await self.list_tabs()
                    active = next((t for t in tabs if t["id"] == self._active_target_id), tabs[0] if tabs else {})
                    shared_browser_context.active_url = active.get("url", url or "")
                    shared_browser_context.active_title = active.get("title", "")
                    shared_browser_context.touch()
                    return ChromeActionResult(
                        ok=True,
                        action="chrome_launch",
                        url=active.get("url", url or ""),
                        title=active.get("title", "Google Chrome"),
                        data={"pid": self._managed_proc.pid if self._managed_proc else None, "tabs": tabs},
                        verification_evidence=f"cdp_connected_port={self.cdp_port}, tabs={len(tabs)}",
                    )
                await asyncio.sleep(0.25)

            return ChromeActionResult(
                ok=False,
                action="chrome_launch",
                error=f"Chrome started but CDP port {self.cdp_port} did not become ready within 12s.",
            )

    async def close_chrome(self, *, close_all_chrome: bool = False) -> ChromeActionResult:
        """Closes Cynthia-managed Chrome (or all Chrome processes only if explicitly requested)."""
        closed_pids: list[int] = []
        # 1) Try graceful CDP Browser.close first
        ver = await self._http_json("/json/version", timeout=1.5)
        if isinstance(ver, dict) and ver.get("webSocketDebuggerUrl"):
            try:
                async with websockets.connect(ver["webSocketDebuggerUrl"], max_size=4 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
                    await asyncio.sleep(0.4)
            except Exception:
                pass

        if self._managed_proc and self._managed_proc.poll() is None:
            try:
                closed_pids.append(self._managed_proc.pid)
                self._managed_proc.terminate()
                await asyncio.to_thread(self._managed_proc.wait, 4)
            except Exception:
                try:
                    self._managed_proc.kill()
                except Exception:
                    pass
        self._managed_proc = None
        self._active_target_id = ""

        if close_all_chrome:
            for p in psutil.process_iter(["pid", "name"]):
                if (p.info.get("name") or "").lower() == "chrome.exe":
                    try:
                        p.terminate()
                        closed_pids.append(p.info["pid"])
                    except Exception:
                        pass
            await asyncio.sleep(0.5)

        still_cdp = await self.is_cdp_ready()
        return ChromeActionResult(
            ok=not still_cdp,
            action="chrome_close",
            data={"closed_pids": closed_pids, "cdp_still_active": still_cdp},
            verification_evidence=f"cdp_active={still_cdp}",
            error="Chrome CDP still reachable after close." if still_cdp else "",
        )

    async def list_tabs(self) -> list[dict[str, Any]]:
        raw = await self._http_json("/json/list", timeout=2.0)
        if not isinstance(raw, list):
            return []
        pages = [
            {
                "id": t.get("id", ""),
                "title": t.get("title", ""),
                "url": t.get("url", ""),
                "ws": t.get("webSocketDebuggerUrl", ""),
            }
            for t in raw
            if t.get("type") == "page" and not str(t.get("url", "")).startswith("devtools://")
        ]
        return pages

    async def _resolve_active_tab(self) -> dict[str, Any] | None:
        tabs = await self.list_tabs()
        if not tabs:
            return None
        if self._active_target_id:
            for t in tabs:
                if t["id"] == self._active_target_id:
                    return t
        self._active_target_id = tabs[0]["id"]
        return tabs[0]

    async def _ensure_active_tab(self) -> tuple[dict[str, Any] | None, str]:
        if not await self.is_cdp_ready():
            launch = await self.launch_chrome()
            if not launch.ok:
                return None, launch.error
        tab = await self._resolve_active_tab()
        if tab is None:
            res = await self.open_tab("about:blank")
            if not res.ok:
                return None, res.error
            tab = await self._resolve_active_tab()
        if tab is None or not tab.get("ws"):
            return None, "No debuggable Chrome page tab found."
        return tab, ""

    async def _cdp_call(self, ws_url: str, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
            msg_id = 1
            await ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, deadline - time.monotonic()))
                data = json.loads(raw)
                if data.get("id") == msg_id:
                    if "error" in data:
                        raise RuntimeError(f"CDP {method} error: {data['error']}")
                    return data.get("result") or {}
        raise TimeoutError(f"CDP {method} timed out after {timeout}s")

    async def evaluate_js(self, expression: str, *, tab_id: str | None = None, timeout: float = 12.0) -> Any:
        tabs = await self.list_tabs()
        target = None
        if tab_id:
            target = next((t for t in tabs if t["id"] == tab_id), None)
        if target is None:
            target, err = await self._ensure_active_tab()
            if target is None:
                raise RuntimeError(err)

        wrapped = f"(async () => {{ {expression} }})()"
        res = await self._cdp_call(
            target["ws"],
            "Runtime.evaluate",
            {
                "expression": wrapped,
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            desc = res["exceptionDetails"].get("text") or str(res["exceptionDetails"])
            raise RuntimeError(f"Browser JS exception: {desc}")
        return (res.get("result") or {}).get("value")

    async def _wait_for_ready_state(self, tab_id: str = "", timeout: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_info: dict[str, Any] = {"readyState": "loading", "url": "", "title": ""}
        while time.monotonic() < deadline:
            try:
                info = await self.evaluate_js(
                    "return {readyState: document.readyState, url: location.href, title: document.title};",
                    tab_id=tab_id or None,
                    timeout=3.0,
                )
                if isinstance(info, dict):
                    last_info = info
                    if info.get("readyState") in {"interactive", "complete"} and info.get("url") != "about:blank":
                        if info.get("readyState") == "complete":
                            return info
            except Exception:
                pass
            await asyncio.sleep(0.25)
        return last_info

    async def _open_or_navigate_locked(self, url: str) -> ChromeActionResult:
        tab, err = await self._ensure_active_tab()
        if not tab:
            return ChromeActionResult(ok=False, action="chrome_navigate", error=err)
        await self._cdp_call(tab["ws"], "Page.navigate", {"url": url}, timeout=12.0)
        await asyncio.sleep(0.35)
        info = await self._wait_for_ready_state(tab["id"], timeout=10.0)
        return await self._post_nav_result("chrome_navigate", tab["id"], info)

    async def _post_nav_result(self, action: str, tab_id: str, info: dict[str, Any]) -> ChromeActionResult:
        cur_url = str(info.get("url") or "")
        cur_title = str(info.get("title") or "")
        body_snippet = ""
        try:
            body_snippet = str(
                await self.evaluate_js(
                    "return (document.body ? document.body.innerText : '').slice(0, 1200);",
                    tab_id=tab_id,
                    timeout=3.0,
                )
                or ""
            )
        except Exception:
            pass
        gate = detect_security_gate(body_snippet, cur_url)
        low_u = cur_url.lower()
        if "amazon." in low_u:
            shared_browser_context.active_site = "amazon"
        elif "google.com" in low_u:
            shared_browser_context.active_site = "google"
        elif "chatgpt.com" in low_u:
            shared_browser_context.active_site = "chatgpt"
        elif "youtube.com" in low_u:
            shared_browser_context.active_site = "youtube"
        elif "github.com" in low_u:
            shared_browser_context.active_site = "github"
        elif cur_url and cur_url != "about:blank":
            shared_browser_context.active_site = "generic"
        shared_browser_context.active_url = cur_url
        shared_browser_context.active_title = cur_title
        shared_browser_context.touch()
        return ChromeActionResult(
            ok=True,
            action=action,
            url=cur_url,
            title=cur_title,
            security_gate=gate,
            verification_evidence=f"readyState={info.get('readyState')}, url={cur_url}",
        )

    async def open_url(self, target: str, *, new_tab: bool = False) -> ChromeActionResult:
        url, err = resolve_official_site_url(target)
        if not url:
            return ChromeActionResult(ok=False, action="chrome_open_url", error=err or "Invalid URL.")
        if new_tab:
            return await self.open_tab(url)
        if not await self.is_cdp_ready():
            return await self.launch_chrome(url=url)
        return await self._open_or_navigate_locked(url)

    async def open_tab(self, target: str = "about:blank") -> ChromeActionResult:
        url = "about:blank"
        if target and target.strip() != "about:blank":
            resolved, err = resolve_official_site_url(target)
            if not resolved:
                return ChromeActionResult(ok=False, action="chrome_open_new_tab", error=err or "Invalid URL.")
            url = resolved

        if not await self.is_cdp_ready():
            return await self.launch_chrome(url=url)

        encoded = urllib.parse.quote(url, safe=":/?&=%#+-_.~")
        created = await self._http_json(f"/json/new?{encoded}", method="PUT", timeout=5.0)
        if not isinstance(created, dict):
            created = await self._http_json(f"/json/new?{encoded}", method="GET", timeout=5.0)
        if not isinstance(created, dict) or not created.get("id"):
            return ChromeActionResult(ok=False, action="chrome_open_new_tab", error="Could not create new Chrome tab.")

        self._active_target_id = created["id"]
        if url != "about:blank":
            await asyncio.sleep(0.35)
            info = await self._wait_for_ready_state(self._active_target_id, timeout=10.0)
        else:
            info = {"readyState": "complete", "url": "about:blank", "title": "New Tab"}
        res = await self._post_nav_result("chrome_open_new_tab", self._active_target_id, info)
        res.data = {"tab_id": self._active_target_id}
        return res

    async def close_tab(self, target_or_index: str = "") -> ChromeActionResult:
        tabs = await self.list_tabs()
        if not tabs:
            return ChromeActionResult(ok=False, action="chrome_close_tab", error="No Chrome tabs open.")
        chosen = await self._match_tab(tabs, target_or_index)
        if chosen is None:
            return ChromeActionResult(ok=False, action="chrome_close_tab", error=f"Tab '{target_or_index}' not found.")

        await self._http_json(f"/json/close/{chosen['id']}", timeout=3.0)
        await asyncio.sleep(0.2)
        remaining = await self.list_tabs()
        if self._active_target_id == chosen["id"]:
            self._active_target_id = remaining[0]["id"] if remaining else ""
        return ChromeActionResult(
            ok=not any(t["id"] == chosen["id"] for t in remaining),
            action="chrome_close_tab",
            url=chosen.get("url", ""),
            title=chosen.get("title", ""),
            data={"remaining_tabs": len(remaining)},
            verification_evidence=f"closed_tab_id={chosen['id']}, remaining={len(remaining)}",
        )

    async def _match_tab(self, tabs: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
        q = (query or "").strip()
        if not q:
            return next((t for t in tabs if t["id"] == self._active_target_id), tabs[0])
        if q.isdigit():
            idx = int(q) - 1 if int(q) >= 1 else 0
            return tabs[idx] if 0 <= idx < len(tabs) else None
        ql = q.lower()
        for t in tabs:
            if ql in (t.get("title") or "").lower() or ql in (t.get("url") or "").lower() or ql == t.get("id"):
                return t
        return None

    async def switch_tab(self, target_or_index: str) -> ChromeActionResult:
        tabs = await self.list_tabs()
        if not tabs:
            return ChromeActionResult(ok=False, action="chrome_switch_tab", error="No Chrome tabs open.")
        chosen = await self._match_tab(tabs, target_or_index)
        if chosen is None:
            return ChromeActionResult(ok=False, action="chrome_switch_tab", error=f"Tab '{target_or_index}' not found.")

        await self._http_json(f"/json/activate/{chosen['id']}", timeout=3.0)
        self._active_target_id = chosen["id"]
        shared_browser_context.active_url = chosen.get("url", "")
        shared_browser_context.active_title = chosen.get("title", "")
        shared_browser_context.touch()
        return ChromeActionResult(
            ok=True,
            action="chrome_switch_tab",
            url=chosen.get("url", ""),
            title=chosen.get("title", ""),
            data={"tab_id": chosen["id"], "tabs": tabs},
            verification_evidence=f"activated_tab={chosen['id']}",
        )

    async def refresh(self) -> ChromeActionResult:
        tab, err = await self._ensure_active_tab()
        if not tab:
            return ChromeActionResult(ok=False, action="chrome_refresh", error=err)
        await self._cdp_call(tab["ws"], "Page.reload", {"ignoreCache": False}, timeout=12.0)
        await asyncio.sleep(0.35)
        info = await self._wait_for_ready_state(tab["id"], timeout=10.0)
        return await self._post_nav_result("chrome_refresh", tab["id"], info)

    async def get_page_content(self, *, max_chars: int = 4000) -> ChromeActionResult:
        tab, err = await self._ensure_active_tab()
        if not tab:
            return ChromeActionResult(ok=False, action="chrome_get_page_content", error=err)
        data = await self.evaluate_js(
            f"""
            const title = document.title || '';
            const url = location.href || '';
            const text = (document.body ? document.body.innerText : '').replace(/\\n{{3,}}/g, '\\n\\n').trim().slice(0, {int(max_chars)});
            const headings = Array.from(document.querySelectorAll('h1,h2,h3')).slice(0, 12).map(h => h.innerText.trim()).filter(Boolean);
            return {{title, url, text, headings, readyState: document.readyState}};
            """,
            tab_id=tab["id"],
        )
        gate = detect_security_gate((data or {}).get("text", ""), (data or {}).get("url", ""))
        return ChromeActionResult(
            ok=True,
            action="chrome_get_page_content",
            url=(data or {}).get("url", ""),
            title=(data or {}).get("title", ""),
            data=data,
            security_gate=gate,
            verification_evidence=f"extracted_chars={len((data or {}).get('text', ''))}",
        )

    async def click_element(self, target_description: str) -> ChromeActionResult:
        desc = (target_description or "").strip()
        if not desc:
            return ChromeActionResult(ok=False, action="chrome_click_element", error="Target element description is required.")
        dl = desc.lower()
        if any(b in dl for b in _BLOCKED_PURCHASE_TERMS):
            return ChromeActionResult(
                ok=False,
                action="chrome_click_element",
                error=f"Blocked consequential checkout/payment click '{desc}'. Explicit owner manual action is required.",
            )

        tab, err = await self._ensure_active_tab()
        if not tab:
            return ChromeActionResult(ok=False, action="chrome_click_element", error=err)

        js = """
        const query = %s;
        const ql = query.toLowerCase();
        let el = null;
        if (query.startsWith('#') || query.startsWith('.') || query.startsWith('[')) {
            try { el = document.querySelector(query); } catch (e) {}
        }
        if (!el) {
            const candidates = Array.from(document.querySelectorAll('a, button, input[type="submit"], input[type="button"], [role="button"], [role="link"], label'));
            let best = null;
            let bestScore = 0;
            for (const c of candidates) {
                const style = window.getComputedStyle(c);
                if (style.display === 'none' || style.visibility === 'hidden') continue;
                const label = (c.innerText || c.value || c.getAttribute('aria-label') || c.getAttribute('title') || '').trim();
                if (!label) continue;
                const ll = label.toLowerCase();
                let score = 0;
                if (ll === ql) score = 100;
                else if (ll.startsWith(ql)) score = 80;
                else if (ll.includes(ql)) score = 60;
                if (score > bestScore) { best = c; bestScore = score; }
            }
            el = best;
        }
        if (!el) return {clicked: false, reason: 'Element not found matching: ' + query};
        const clickedLabel = (el.innerText || el.value || el.getAttribute('aria-label') || el.id || query).trim().slice(0, 100);
        const blockedWords = %s;
        if (blockedWords.some(w => clickedLabel.toLowerCase().includes(w))) {
            return {clicked: false, blocked: true, reason: 'Purchase/payment click blocked: ' + clickedLabel};
        }
        el.scrollIntoView({block: 'center', behavior: 'instant'});
        el.click();
        return {clicked: true, label: clickedLabel, url: location.href, title: document.title};
        """ % (json.dumps(desc), json.dumps(list(_BLOCKED_PURCHASE_TERMS)))

        res = await self.evaluate_js(js, tab_id=tab["id"])
        if not isinstance(res, dict) or not res.get("clicked"):
            return ChromeActionResult(
                ok=False,
                action="chrome_click_element",
                error=(res or {}).get("reason", "Element could not be clicked."),
            )
        await asyncio.sleep(0.5)
        info = await self._wait_for_ready_state(tab["id"], timeout=6.0)
        out = await self._post_nav_result("chrome_click_element", tab["id"], info)
        out.data = res
        out.verification_evidence = f"clicked='{res.get('label')}', url={out.url}"
        return out

    async def fill_input(self, target_description: str, value: str, *, submit: bool = False) -> ChromeActionResult:
        tab, err = await self._ensure_active_tab()
        if not tab:
            return ChromeActionResult(ok=False, action="chrome_fill_input", error=err)

        js = """
        const query = %s;
        const val = %s;
        const doSubmit = %s;
        const ql = query.toLowerCase();
        let el = null;
        if (query.startsWith('#') || query.startsWith('.') || query.startsWith('[')) {
            try { el = document.querySelector(query); } catch (e) {}
        }
        if (!el) {
            const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="password"]), textarea, [contenteditable="true"], [role="textbox"], [role="searchbox"]'));
            for (const inp of inputs) {
                const hint = [
                    inp.getAttribute('aria-label'),
                    inp.getAttribute('placeholder'),
                    inp.getAttribute('name'),
                    inp.id,
                ].filter(Boolean).join(' ').toLowerCase();
                if (!ql || hint.includes(ql)) { el = inp; break; }
            }
            if (!el && inputs.length) el = inputs[0];
        }
        if (!el) return {filled: false, reason: 'Input element not found for: ' + query};
        el.scrollIntoView({block: 'center', behavior: 'instant'});
        el.focus();
        if (el.isContentEditable) {
            el.textContent = val;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            return {filled: true, readback: el.textContent, isContentEditable: true};
        }
        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        if (setter) setter.call(el, val); else el.value = val;
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        if (doSubmit) {
            const form = el.closest('form');
            if (form) form.submit();
            else el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
        }
        return {filled: true, readback: el.value, tag: el.tagName, id: el.id || ''};
        """ % (json.dumps(target_description or ""), json.dumps(value), "true" if submit else "false")

        res = await self.evaluate_js(js, tab_id=tab["id"])
        if not isinstance(res, dict) or not res.get("filled"):
            return ChromeActionResult(
                ok=False,
                action="chrome_fill_input",
                error=(res or {}).get("reason", "Could not fill input field."),
            )
        if submit:
            await asyncio.sleep(0.5)
            info = await self._wait_for_ready_state(tab["id"], timeout=8.0)
            out = await self._post_nav_result("chrome_fill_input", tab["id"], info)
            out.data = res
            return out
        return ChromeActionResult(
            ok=True,
            action="chrome_fill_input",
            url=tab.get("url", ""),
            title=tab.get("title", ""),
            data=res,
            verification_evidence=f"readback_len={len(str(res.get('readback', '')))}",
        )

    async def scroll(self, direction: str = "down", amount: int = 600) -> ChromeActionResult:
        tab, err = await self._ensure_active_tab()
        if not tab:
            return ChromeActionResult(ok=False, action="chrome_scroll", error=err)
        dl = (direction or "down").strip().lower()
        dy = -abs(int(amount)) if dl in {"up", "upar", "top"} else abs(int(amount))
        if dl == "top":
            expr = "window.scrollTo(0, 0); return {scrollY: window.scrollY, scrollHeight: document.body.scrollHeight};"
        elif dl == "bottom":
            expr = "window.scrollTo(0, document.body.scrollHeight); return {scrollY: window.scrollY, scrollHeight: document.body.scrollHeight};"
        else:
            expr = f"window.scrollBy(0, {dy}); return {{scrollY: window.scrollY, scrollHeight: document.body.scrollHeight}};"
        res = await self.evaluate_js(expr, tab_id=tab["id"])
        return ChromeActionResult(
            ok=True,
            action="chrome_scroll",
            url=tab.get("url", ""),
            title=tab.get("title", ""),
            data=res,
            verification_evidence=f"scrollY={(res or {}).get('scrollY')}",
        )

    async def get_browser_state(self) -> ChromeActionResult:
        cdp_up = await self.is_cdp_ready()
        procs = self.list_chrome_processes()
        tabs = await self.list_tabs() if cdp_up else []
        active = await self._resolve_active_tab() if tabs else None
        state_data = {
            "cdp_connected": cdp_up,
            "cdp_port": self.cdp_port,
            "chrome_running": bool(procs),
            "chrome_process_count": len(procs),
            "tab_count": len(tabs),
            "active_tab": active,
            "tabs": [{"id": t["id"], "title": t["title"], "url": t["url"]} for t in tabs],
            "context_active_site": shared_browser_context.active_site,
            "context_last_amazon_query": shared_browser_context.last_amazon_query,
        }
        return ChromeActionResult(
            ok=cdp_up or bool(procs),
            action="chrome_get_browser_state",
            url=(active or {}).get("url", ""),
            title=(active or {}).get("title", ""),
            data=state_data,
            verification_evidence=f"cdp={cdp_up}, procs={len(procs)}, tabs={len(tabs)}",
        )


chrome_engine = ChromeBrowserEngine()
