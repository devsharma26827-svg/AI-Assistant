"""
Hybrid Computer-Use Engine for Cynthia AI Assistant.

Integrates Vercel Labs Agent Desktop (`agent-desktop`) via its official MCP stdio
server and CLI interface as the primary semantic Windows UI Automation (UIA)
provider, while preserving Cynthia's existing Gemini Vision + PyAutoGUI/Win32
automation as an independent fallback provider.
"""
from __future__ import annotations

import asyncio
import atexit
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time
from typing import Any, Callable
import uuid

from services.task_verifier import (
    IndependentVerifier,
    StepOutcome,
    TaskExecutionReport,
    TaskStatus,
    VerificationEvidence,
)

logger = logging.getLogger("services.computer_use")
logger.setLevel(logging.INFO)

# Safe allowlist of official `agent-desktop mcp` tools needed by Cynthia's
# computer-use workflow. Sandbox, unbounded filesystem writes, and arbitrary
# global pointer-hijacking primitives are omitted on purpose.
ALLOWED_MCP_TOOLS: frozenset[str] = frozenset({
    "desktop_status",
    "desktop_version",
    "desktop_permissions",
    "desktop_list_windows",
    "desktop_list_apps",
    "desktop_list_displays",
    "desktop_list_surfaces",
    "desktop_snapshot",
    "desktop_find",
    "desktop_get",
    "desktop_is",
    "desktop_click",
    "desktop_double_click",
    "desktop_right_click",
    "desktop_set_value",
    "desktop_clear",
    "desktop_focus",
    "desktop_select",
    "desktop_toggle",
    "desktop_check",
    "desktop_uncheck",
    "desktop_expand",
    "desktop_collapse",
    "desktop_scroll",
    "desktop_scroll_to",
    "desktop_press",
    "desktop_launch",
    "desktop_close_app",
    "desktop_focus_window",
    "desktop_resize_window",
    "desktop_move_window",
    "desktop_minimize",
    "desktop_maximize",
    "desktop_restore",
    "desktop_wait",
    "desktop_session_start",
    "desktop_session_end",
})

DESTRUCTIVE_KEYWORDS: frozenset[str] = frozenset({
    "delete",
    "format",
    "purchase",
    "pay",
    "buy",
    "checkout",
    "permanently remove",
    "wipe",
    "drop database",
})

SECURE_PROMPT_KEYWORDS: tuple[str, ...] = (
    "user account control",
    "uac elevation",
    "secure desktop",
    "consent.exe",
    "credential ui",
    "windows security",
    "lock screen",
)

BROWSER_APP_HINTS: tuple[str, ...] = (
    "chrome",
    "msedge",
    "edge",
    "firefox",
    "brave",
    "opera",
)

BROWSER_DOM_HINTS: tuple[str, ...] = (
    "youtube",
    "webpage",
    "web page",
    "dom",
    "website",
    "http://",
    "https://",
    "tweet",
    "instagram",
    "gmail inbox",
    "search result link",
)

BROWSER_CHROME_HINTS: tuple[str, ...] = (
    "address bar",
    "url bar",
    "new tab",
    "close tab",
    "bookmark",
    "downloads",
    "extensions",
    "settings",
    "back button",
    "forward button",
    "reload",
    "refresh button",
    "minimize",
    "maximize",
    "close window",
)

# Roles commonly actionable semantically via UIA
SEMANTIC_ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "click": ("button", "menuitem", "tab", "link", "checkbox", "radiobutton", "listitem", "treeitem", "toggle", "combobox"),
    "set_value": ("textfield", "textarea", "combobox", "searchbox", "edit", "document"),
    "type": ("textfield", "textarea", "combobox", "searchbox", "edit", "document"),
    "clear": ("textfield", "textarea", "combobox", "searchbox", "edit"),
    "check": ("checkbox", "switch", "toggle", "menuitemcheckbox"),
    "uncheck": ("checkbox", "switch", "toggle", "menuitemcheckbox"),
    "toggle": ("checkbox", "switch", "toggle", "menuitemcheckbox"),
    "select": ("combobox", "listbox", "list", "listitem", "option", "tab"),
    "expand": ("treeitem", "combobox", "menuitem", "disclosure", "button"),
    "collapse": ("treeitem", "combobox", "menuitem", "disclosure", "button"),
    "scroll": ("scrollarea", "list", "listbox", "document", "pane", "table", "tree", "window"),
    "focus": ("textfield", "button", "combobox", "checkbox", "list", "pane", "tab"),
}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 500) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def _sanitize_for_log(text: str | None, max_len: int = 80) -> str:
    """Strips newlines/secrets and truncates descriptions so private UI contents do not leak into logs."""
    if not text:
        return ""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text)).strip()
    cleaned = re.sub(r"(AIza[0-9A-Za-z\-_]{10,}|Bearer\s+[0-9A-Za-z\-_.]+)", "[REDACTED]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def _log_event(event_type: str, **fields: Any) -> None:
    """Structured single-line observability log without dumping private desktop content."""
    safe_fields: dict[str, Any] = {}
    for k, v in fields.items():
        if v is None:
            continue
        if isinstance(v, str):
            safe_fields[k] = _sanitize_for_log(v)
        else:
            safe_fields[k] = v
    logger.info("[COMPUTER_USE] %s %s", event_type, json.dumps(safe_fields, ensure_ascii=False))


def check_destructive_safety(target_description: str) -> str | None:
    """Returns a blocking message if target appears destructive and unconfirmed."""
    desc_lower = (target_description or "").lower().strip()
    if any(k in desc_lower for k in DESTRUCTIVE_KEYWORDS) and not desc_lower.startswith("confirmed"):
        return (
            f"⛔ SAFETY BLOCK: '{target_description}' ek consequential/destructive action lagta hai.\n"
            f"Kya aap sach mein ise click karna chahte hain? Agar haan, to 'Proceed' ya 'Confirmed: {target_description}' bolein."
        )
    if any(k in desc_lower for k in SECURE_PROMPT_KEYWORDS):
        return (
            "⛔ SECURITY BLOCK: Windows UAC elevation prompts aur Secure Desktop dialogs ko "
            "automation se bypass ya control nahi kiya ja sakta. Kripya manually handle karein."
        )
    return None


def looks_like_browser_dom_target(target_description: str, app_name: str = "") -> bool:
    """
    Distinguishes web-page DOM content (handled by Cynthia's browser/YouTube/search flows)
    from native desktop or browser-chrome controls (e.g., Address bar, New Tab, Settings).
    """
    target_l = (target_description or "").lower()
    app_l = (app_name or "").lower()
    if any(h in target_l for h in BROWSER_DOM_HINTS):
        return True
    if any(b in app_l for b in BROWSER_APP_HINTS):
        if any(ch in target_l for ch in BROWSER_CHROME_HINTS):
            return False
        # Generic in-browser page requests with an explicit web URL/page marker skip UIA
        if any(w in target_l for w in ("web link", "web button", "webpage", "in page", "html")):
            return True
    return False


@dataclass
class ComputerUseConfig:
    provider: str = "auto"  # auto | agent_desktop | legacy
    agent_desktop_enabled: bool = True
    fallback_enabled: bool = True
    command: str = "agent-desktop"
    timeout_ms: int = 15000
    verify_actions: bool = True
    transport: str = "auto"  # auto | mcp | cli

    @classmethod
    def from_env(cls) -> "ComputerUseConfig":
        provider = os.getenv("COMPUTER_USE_PROVIDER", "auto").strip().lower()
        if provider not in {"auto", "agent_desktop", "legacy"}:
            provider = "auto"
        transport = os.getenv("AGENT_DESKTOP_TRANSPORT", "auto").strip().lower()
        if transport not in {"auto", "mcp", "cli"}:
            transport = "auto"
        return cls(
            provider=provider,
            agent_desktop_enabled=_env_bool("AGENT_DESKTOP_ENABLED", True),
            fallback_enabled=_env_bool("AGENT_DESKTOP_FALLBACK_ENABLED", True),
            command=os.getenv("AGENT_DESKTOP_COMMAND", "agent-desktop").strip() or "agent-desktop",
            timeout_ms=_env_int("AGENT_DESKTOP_TIMEOUT_MS", 15000, minimum=1000),
            verify_actions=_env_bool("COMPUTER_USE_VERIFY_ACTIONS", True),
            transport=transport,
        )


def resolve_agent_desktop_binary(command: str = "agent-desktop") -> str | None:
    """
    Resolves `agent-desktop` cleanly on Windows and POSIX.
    Prefers the native architecture `.exe` inside npm's package over `.cmd` wrappers
    so subprocess calls never require a shell and avoid PowerShell `@` splatting bugs.
    """
    raw = (command or "agent-desktop").strip()
    candidate_path = Path(raw)
    if candidate_path.is_file():
        return str(candidate_path)

    which_path = shutil.which(raw)
    if not which_path:
        # Check common npm global bin directory on Windows as a fallback
        if platform.system().lower() == "windows":
            appdata = os.getenv("APPDATA")
            if appdata:
                npm_cmd = Path(appdata) / "npm" / f"{raw}.cmd"
                if npm_cmd.is_file():
                    which_path = str(npm_cmd)

    if not which_path:
        return None

    which_p = Path(which_path)
    if platform.system().lower() == "windows" and which_p.suffix.lower() in {".cmd", ".bat", ".ps1"}:
        machine = platform.machine().lower()
        arch_tag = "arm64" if ("arm" in machine or "aarch64" in machine) else "x64"
        npm_bin_dir = which_p.parent
        native_candidates = [
            npm_bin_dir / "node_modules" / "agent-desktop" / "bin" / f"agent-desktop-win32-{arch_tag}.exe",
            npm_bin_dir / "node_modules" / "agent-desktop" / "node_modules" / f"@vercel-labs" / f"agent-desktop-win32-{arch_tag}" / f"agent-desktop-win32-{arch_tag}.exe",
        ]
        for exe in native_candidates:
            if exe.is_file():
                return str(exe)

    return which_path


@dataclass
class AgentDesktopResponse:
    ok: bool
    command: str
    data: Any = None
    error_code: str | None = None
    error_message: str | None = None
    disposition: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_envelope(cls, command: str, payload: dict[str, Any]) -> "AgentDesktopResponse":
        ok = bool(payload.get("ok", False))
        data = payload.get("data")
        err = payload.get("error") or {}
        disposition = {}
        if ok and isinstance(data, dict):
            disposition = data.get("disposition") or {}
        elif isinstance(err, dict):
            disposition = err.get("disposition") or {}
        return cls(
            ok=ok,
            command=payload.get("command", command),
            data=data,
            error_code=err.get("code") if isinstance(err, dict) else None,
            error_message=err.get("message") if isinstance(err, dict) else None,
            disposition=disposition if isinstance(disposition, dict) else {},
            raw=payload,
        )

    @property
    def delivery(self) -> str:
        return str(self.disposition.get("delivery", "") or "")

    @property
    def retry_disposition(self) -> str:
        return str(self.disposition.get("retry", "") or "")

    @property
    def is_safe_to_retry(self) -> bool:
        return self.retry_disposition == "safe"


def _win32_creation_flags() -> int:
    if platform.system().lower() == "windows":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


class AgentDesktopMcpClient:
    """
    Manages the official `agent-desktop mcp` stdio server lifecycle safely:
    - Single process per manager (no duplicates)
    - Bounded per-request timeouts
    - Clean startup & shutdown (including atexit)
    - Automatic fallback to direct `agent-desktop` CLI invocations if stdio MCP fails
    """

    def __init__(self, binary_resolver: Callable[[], str | None]):
        self._binary_resolver = binary_resolver
        self._proc: asyncio.subprocess.Process | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._req_id = 0
        self._initialized = False
        self._atexit_registered = False

    def _ensure_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock = asyncio.Lock()
            self._loop = loop
        return self._lock

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and self._initialized

    def _register_atexit(self) -> None:
        if not self._atexit_registered:
            atexit.register(self.terminate_sync)
            self._atexit_registered = True

    def terminate_sync(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is None:
            return
        if proc.returncode is None:
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
        _log_event("mcp_shutdown", status="closed")

    async def _start_locked(self, session_id: str | None, timeout_sec: float) -> None:
        if self._proc is not None and self._proc.returncode is None and self._initialized:
            return
        if self._proc is not None:
            await self.close()

        binary = self._binary_resolver()
        if not binary:
            raise FileNotFoundError("agent-desktop binary not found")

        cmd = [binary, "mcp"]
        if session_id:
            cmd.extend(["--session", session_id])

        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_win32_creation_flags(),
        )
        self._register_atexit()
        self._req_id = 0
        self._initialized = False

        init_resp = await self._rpc_locked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "cynthia-ai", "version": "1.0"},
            },
            timeout_sec=timeout_sec,
        )
        if "error" in init_resp:
            await self.close()
            raise RuntimeError(f"MCP initialize failed: {init_resp['error']}")

        await self._notify_locked("notifications/initialized", {})
        self._initialized = True
        _log_event("mcp_started", session_scoped=bool(session_id))

    async def _notify_locked(self, method: str, params: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError("MCP process stdin unavailable")
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        await self._proc.stdin.drain()

    async def _rpc_locked(self, method: str, params: dict[str, Any], timeout_sec: float) -> dict[str, Any]:
        if not self._proc or not self._proc.stdin or not self._proc.stdout:
            raise RuntimeError("MCP process pipes unavailable")
        self._req_id += 1
        req_id = self._req_id
        payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        await self._proc.stdin.drain()

        async def _read_until_response() -> dict[str, Any]:
            assert self._proc is not None and self._proc.stdout is not None
            while True:
                line_bytes = await self._proc.stdout.readline()
                if not line_bytes:
                    raise EOFError("MCP server closed stdout unexpectedly")
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == req_id:
                    return msg

        return await asyncio.wait_for(_read_until_response(), timeout=timeout_sec)

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        session_id: str | None = None,
        timeout_ms: int = 15000,
    ) -> dict[str, Any]:
        if tool_name not in ALLOWED_MCP_TOOLS:
            raise PermissionError(f"MCP tool '{tool_name}' is not in computer-use allowlist")

        timeout_sec = max(1.0, timeout_ms / 1000.0)
        lock = self._ensure_lock()
        async with lock:
            try:
                await self._start_locked(session_id, timeout_sec=timeout_sec)
                resp = await self._rpc_locked(
                    "tools/call",
                    {"name": tool_name, "arguments": arguments},
                    timeout_sec=timeout_sec,
                )
            except (asyncio.TimeoutError, EOFError, BrokenPipeError, RuntimeError):
                await self.close()
                raise

        if "error" in resp:
            err = resp["error"]
            return {
                "ok": False,
                "command": tool_name,
                "error": {
                    "code": "MCP_ERROR",
                    "message": str(err.get("message", err)),
                    "disposition": {"delivery": "not_delivered", "retry": "safe"},
                },
            }

        result = resp.get("result") or {}
        content_items = result.get("content") or []
        for item in content_items:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text", "")
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    pass
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        is_err = bool(result.get("isError", False))
        return {
            "ok": not is_err,
            "command": tool_name,
            "data": None if is_err else result,
            "error": {"code": "MCP_TOOL_ERROR", "message": "Unexpected MCP response"} if is_err else None,
        }


class AgentDesktopFallback(Exception):
    """Raised internally when semantic Agent Desktop execution should hand off to legacy fallback."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass
class SemanticElement:
    ref: str
    role: str
    name: str
    value: str = ""
    description: str = ""
    native_id: str = ""
    states: list[str] = field(default_factory=list)
    bounds: dict[str, Any] | None = None
    actions: list[str] = field(default_factory=list)
    parent_name: str = ""

    def label(self) -> str:
        return self.name or self.description or self.value or self.native_id or self.ref


@dataclass
class SnapshotState:
    snapshot_id: str
    app_name: str = ""
    window_id: str = ""
    window_title: str = ""
    window_bounds: dict[str, Any] | None = None
    surface: str = "window"
    captured_at: float = 0.0
    truncated: bool = False
    elements: list[SemanticElement] = field(default_factory=list)
    raw_surfaces: list[Any] = field(default_factory=list)


def _flatten_snapshot_elements(node: Any, parent_name: str = "") -> list[SemanticElement]:
    """Extracts elements from the official agent-desktop accessibility JSON tree."""
    out: list[SemanticElement] = []
    if isinstance(node, list):
        for item in node:
            out.extend(_flatten_snapshot_elements(item, parent_name=parent_name))
        return out
    if not isinstance(node, dict):
        return out

    ref = str(node.get("ref") or node.get("ref_id") or "")
    role = str(node.get("role") or node.get("control_type") or "").lower()
    name = str(node.get("name") or node.get("title") or node.get("label") or "")
    value = str(node.get("value") or "")
    desc = str(node.get("description") or "")
    native_id = str(node.get("native_id") or node.get("automation_id") or "")
    states = list(node.get("states") or [])
    actions = list(node.get("actions") or [])
    bounds = node.get("bounds") if isinstance(node.get("bounds"), dict) else None

    if ref:
        out.append(
            SemanticElement(
                ref=ref,
                role=role,
                name=name,
                value=value,
                description=desc,
                native_id=native_id,
                states=[str(s).lower() for s in states],
                bounds=bounds,
                actions=[str(a).lower() for a in actions],
                parent_name=parent_name,
            )
        )

    next_parent = name or parent_name
    for key in ("children", "nodes", "elements", "items"):
        children = node.get(key)
        if children:
            out.extend(_flatten_snapshot_elements(children, parent_name=next_parent))
    return out


class AgentDesktopProvider:
    """
    Semantic accessibility provider powered by Vercel Labs `agent-desktop`.
    Enforces Observe -> Validate -> Act -> Verify -> Recover without ever using
    unrequested `--headed` escalation or blind stale-ref reuse.
    """

    def __init__(self, config: ComputerUseConfig | None = None):
        self.config = config or ComputerUseConfig.from_env()
        self.mcp_client = AgentDesktopMcpClient(self.get_binary_path)
        self._session_id: str | None = None
        self._latest_snapshot: SnapshotState | None = None
        self._last_status_ok: bool | None = None

    def refresh_config(self) -> ComputerUseConfig:
        self.config = ComputerUseConfig.from_env()
        return self.config

    def get_binary_path(self) -> str | None:
        return resolve_agent_desktop_binary(self.config.command)

    async def shutdown(self) -> None:
        await self.mcp_client.close()

    async def _run_cli(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        timeout_ms: int | None = None,
    ) -> AgentDesktopResponse:
        binary = self.get_binary_path()
        if not binary:
            return AgentDesktopResponse(
                ok=False,
                command=args[0] if args else "agent-desktop",
                error_code="NOT_INSTALLED",
                error_message="agent-desktop CLI binary is not installed or not found on PATH.",
                disposition={"delivery": "not_delivered", "retry": "safe"},
            )

        cmd = [binary]
        if self._session_id and args and args[0] not in {"version", "status", "permissions", "skills", "session"}:
            cmd.extend(["--session", self._session_id])
        cmd.extend(args)

        timeout_sec = max(1.0, (timeout_ms or self.config.timeout_ms) / 1000.0)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=_win32_creation_flags(),
            )
            stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout_sec)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return AgentDesktopResponse(
                ok=False,
                command=args[0] if args else "agent-desktop",
                error_code="TIMEOUT",
                error_message=f"agent-desktop timed out after {int(timeout_sec)}s",
                disposition={"delivery": "unknown", "retry": "unsafe"},
            )
        except OSError as exc:
            return AgentDesktopResponse(
                ok=False,
                command=args[0] if args else "agent-desktop",
                error_code="SPAWN_FAILED",
                error_message=str(exc),
                disposition={"delivery": "not_delivered", "retry": "safe"},
            )

        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
                if isinstance(payload, dict):
                    return AgentDesktopResponse.from_envelope(args[0] if args else "", payload)
            except json.JSONDecodeError:
                continue

        return AgentDesktopResponse(
            ok=proc.returncode == 0,
            command=args[0] if args else "",
            error_code="INVALID_OUTPUT" if proc.returncode != 0 else None,
            error_message=stderr or stdout or f"Exited with code {proc.returncode}",
            disposition={"delivery": "not_delivered", "retry": "safe"},
        )

    async def execute(
        self,
        cli_args: list[str],
        *,
        mcp_tool: str | None = None,
        mcp_args: dict[str, Any] | None = None,
        stdin_text: str | None = None,
        timeout_ms: int | None = None,
    ) -> AgentDesktopResponse:
        """
        Executes a desktop command preferring `agent-desktop mcp` when configured,
        and cleanly falling back to direct binary invocation when stdin piping (`--stdin`)
        or CLI fallback is required.
        """
        use_mcp = (
            mcp_tool is not None
            and stdin_text is None
            and self.config.transport in {"auto", "mcp"}
        )
        if use_mcp and mcp_tool is not None:
            try:
                raw = await self.mcp_client.call_tool(
                    mcp_tool,
                    mcp_args or {},
                    session_id=self._session_id,
                    timeout_ms=timeout_ms or self.config.timeout_ms,
                )
                return AgentDesktopResponse.from_envelope(mcp_tool, raw)
            except Exception as exc:
                _log_event("mcp_fallback_to_cli", tool=mcp_tool, reason=str(exc))
                if self.config.transport == "mcp":
                    return AgentDesktopResponse(
                        ok=False,
                        command=mcp_tool,
                        error_code="MCP_UNAVAILABLE",
                        error_message=str(exc),
                        disposition={"delivery": "not_delivered", "retry": "safe"},
                    )

        return await self._run_cli(cli_args, stdin_text=stdin_text, timeout_ms=timeout_ms)

    async def get_status(self) -> AgentDesktopResponse:
        resp = await self.execute(["status"], mcp_tool="desktop_status", mcp_args={})
        self._last_status_ok = resp.ok
        return resp

    async def get_version(self) -> AgentDesktopResponse:
        return await self.execute(["version"], mcp_tool="desktop_version", mcp_args={})

    async def ensure_session(self) -> str | None:
        if self._session_id:
            return self._session_id
        resp = await self.execute(
            ["session", "start", "--name", "cynthia", "--no-trace"],
            mcp_tool="desktop_session_start",
            mcp_args={"name": "cynthia", "no_trace": True},
        )
        if resp.ok and isinstance(resp.data, dict):
            sid = resp.data.get("session_id") or resp.data.get("id")
            if sid:
                self._session_id = str(sid)
        return self._session_id

    async def is_ready(self) -> tuple[bool, str]:
        if not self.config.agent_desktop_enabled:
            return False, "AGENT_DESKTOP_ENABLED is false"
        if not self.get_binary_path():
            return False, "agent-desktop CLI is not installed"

        status_resp = await self.get_status()
        if not status_resp.ok:
            return False, status_resp.error_message or status_resp.error_code or "status check failed"

        data = status_resp.data if isinstance(status_resp.data, dict) else {}
        a11y_state = ((data.get("permissions") or {}).get("accessibility") or {}).get("state")
        if a11y_state and a11y_state != "granted":
            return False, f"Windows UIA accessibility permission state is '{a11y_state}'"

        privacy = data.get("state_root_privacy") or {}
        if privacy.get("ok") is False:
            return False, "agent-desktop state_root_privacy check failed"

        return True, "ok"

    async def list_windows(self, app_name: str = "") -> list[dict[str, Any]]:
        args = ["list-windows"]
        mcp_args: dict[str, Any] = {}
        if app_name:
            args.extend(["--app", app_name])
            mcp_args["app"] = app_name
        resp = await self.execute(args, mcp_tool="desktop_list_windows", mcp_args=mcp_args)
        if not resp.ok:
            raise AgentDesktopFallback(
                "window_discovery_failed",
                f"{resp.error_code or 'ERROR'}: {resp.error_message or 'could not list windows'}",
            )
        if isinstance(resp.data, list):
            return [w for w in resp.data if isinstance(w, dict)]
        if isinstance(resp.data, dict):
            windows = resp.data.get("windows") or []
            if isinstance(windows, list):
                return [w for w in windows if isinstance(w, dict)]
        return []

    def _select_unique_window(
        self,
        windows: list[dict[str, Any]],
        *,
        app_name: str = "",
        window_title: str = "",
        prefer_focused: bool = False,
    ) -> dict[str, Any] | None:
        if not windows:
            return None

        matches: list[dict[str, Any]] = []
        app_l = (app_name or "").strip().lower()
        title_l = (window_title or "").strip().lower()

        for w in windows:
            w_app = str(w.get("app") or w.get("app_name") or w.get("process") or "").lower()
            w_title = str(w.get("title") or w.get("name") or "").lower()
            if app_l and app_l not in w_app and app_l not in w_title:
                continue
            if title_l and title_l not in w_title and title_l not in w_app:
                continue
            matches.append(w)

        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            exact_title = [m for m in matches if title_l and str(m.get("title") or "").lower() == title_l]
            if len(exact_title) == 1:
                return exact_title[0]
            if prefer_focused and not title_l:
                focused = [m for m in matches if m.get("focused") or m.get("is_focused")]
                if len(focused) == 1:
                    return focused[0]
            raise AgentDesktopFallback(
                "ambiguous_window",
                f"Multiple ({len(matches)}) matching windows found for app='{app_name}' title='{window_title}'. Specify window_title to disambiguate.",
            )

        if app_l or title_l:
            return None

        focused = [w for w in windows if w.get("focused") or w.get("is_focused")]
        if len(focused) == 1:
            return focused[0]
        if len(windows) > 1:
            raise AgentDesktopFallback(
                "ambiguous_window",
                f"Multiple ({len(windows)}) windows open without target filter or unique focus.",
            )
        return None

    async def observe(
        self,
        *,
        app_name: str = "",
        window_title: str = "",
        window_id: str = "",
        surface: str = "window",
        interactive_only: bool = True,
        skeleton: bool = False,
        root_ref: str | None = None,
    ) -> SnapshotState:
        """STEP 1: Take a fresh accessibility snapshot with window identity verification."""
        await self.ensure_session()

        windows: list[dict[str, Any]] = []
        selected_win: dict[str, Any] | None = None
        if surface in {"window", "focused"}:
            windows = await self.list_windows(app_name=app_name if app_name and not window_title and not window_id else "")
            if window_id:
                selected_win = next((w for w in windows if str(w.get("id") or w.get("window_id") or "") == window_id), None)
            else:
                selected_win = self._select_unique_window(windows, app_name=app_name, window_title=window_title)
            if (app_name or window_title or window_id) and selected_win is None:
                raise AgentDesktopFallback(
                    "window_not_found",
                    f"No matching desktop window found for app='{app_name}' title='{window_title}' id='{window_id}'.",
                )

        win_id = str(selected_win.get("id") or selected_win.get("window_id") or "") if selected_win else ""
        win_app = str(selected_win.get("app") or selected_win.get("app_name") or app_name or "") if selected_win else app_name
        win_title = str(selected_win.get("title") or selected_win.get("name") or window_title or "") if selected_win else window_title
        win_bounds = selected_win.get("bounds") if isinstance(selected_win, dict) else None

        args = ["snapshot", "--compact", "--include-bounds", "--surface", surface]
        mcp_args: dict[str, Any] = {
            "compact": True,
            "include_bounds": True,
            "surface": surface,
        }
        if interactive_only:
            args.append("-i")
            mcp_args["interactive_only"] = True
        if skeleton:
            args.append("--skeleton")
            mcp_args["skeleton"] = True
        if win_id:
            args.extend(["--window-id", win_id])
            mcp_args["window_id"] = win_id
        elif win_app:
            args.extend(["--app", win_app])
            mcp_args["app"] = win_app
        if root_ref:
            args.extend(["--root", root_ref])
            mcp_args["root"] = root_ref

        resp = await self.execute(args, mcp_tool="desktop_snapshot", mcp_args=mcp_args)
        if not resp.ok or not isinstance(resp.data, dict):
            raise AgentDesktopFallback(
                "snapshot_failed",
                f"{resp.error_code or 'SNAPSHOT_ERROR'}: {resp.error_message or 'snapshot failed'}",
            )

        data = resp.data
        snap_id = str(data.get("snapshot_id") or "")
        tree = data.get("tree") if data.get("tree") is not None else data.get("elements") or data.get("nodes") or []
        elements = _flatten_snapshot_elements(tree)
        truncated = bool(data.get("truncated", False))
        surfaces = list(data.get("surfaces") or [])

        if not snap_id:
            raise AgentDesktopFallback("snapshot_incomplete", "Accessibility snapshot did not return a snapshot_id.")

        state = SnapshotState(
            snapshot_id=snap_id,
            app_name=win_app or str(data.get("app") or ""),
            window_id=win_id or str(data.get("window_id") or ""),
            window_title=win_title or str(data.get("title") or ""),
            window_bounds=win_bounds if isinstance(win_bounds, dict) else data.get("bounds"),
            surface=surface,
            captured_at=time.monotonic(),
            truncated=truncated,
            elements=elements,
            raw_surfaces=surfaces,
        )
        self._latest_snapshot = state
        _log_event(
            "snapshot_captured",
            snapshot_id=state.snapshot_id,
            app=state.app_name,
            window_id=state.window_id,
            elements=len(elements),
            truncated=truncated,
        )
        return state

    def _score_element(
        self,
        el: SemanticElement,
        query: str,
        action: str,
    ) -> int:
        """Scores an accessibility element strictly against a natural-language target query."""
        q = (query or "").strip().lower()
        if not q:
            return 0
        blocked_states = {"disabled", "offscreen", "hidden", "invisible"}
        if any(st in el.states for st in blocked_states):
            return 0

        text_fields = [el.name.lower(), el.description.lower(), el.native_id.lower(), el.value.lower()]
        primary = el.name.lower().strip()
        score = 0

        if primary and primary == q:
            score += 100
        elif primary and q in primary:
            score += 70
        elif any(q == f.strip() for f in text_fields if f):
            score += 85
        elif any(q in f for f in text_fields if f):
            score += 55
        else:
            stopwords = {"the", "button", "field", "box", "in", "on", "to", "option", "tab"}
            q_tokens = [t for t in re.findall(r"[a-z0-9]+", q) if t not in stopwords]
            if not q_tokens:
                return 0
            combined = " ".join(text_fields + [el.parent_name.lower(), el.role])
            hits = sum(1 for tok in q_tokens if re.search(rf"\b{re.escape(tok)}\b", combined) or tok in combined)
            # Strict requirement: ALL significant tokens must match so 'Save As' never clicks 'Save'
            if hits == len(q_tokens):
                score += 45 + min(15, hits * 4)
            else:
                return 0

        expected_roles = SEMANTIC_ROLE_ALIASES.get(action, ())
        if expected_roles and el.role in expected_roles:
            score += 18
        elif action in {"click", "toggle", "check", "uncheck"} and el.role in {"statictext", "label", "image"}:
            score -= 10

        return max(0, score)

    def _resolve_unique_element(
        self,
        snapshot: SnapshotState,
        target_description: str,
        action: str,
    ) -> SemanticElement:
        """STEP 2: Confirms the target element exists, is unique, and belongs to the snapshot."""
        if not snapshot.elements:
            raise AgentDesktopFallback(
                "no_accessible_elements",
                "Target window exposed no actionable accessibility elements.",
            )

        scored: list[tuple[int, SemanticElement]] = []
        for el in snapshot.elements:
            sc = self._score_element(el, target_description, action)
            if sc > 0:
                scored.append((sc, el))

        if not scored:
            if snapshot.truncated:
                raise AgentDesktopFallback(
                    "snapshot_incomplete",
                    f"Accessibility snapshot was truncated and '{target_description}' was not exposed in captured nodes.",
                )
            raise AgentDesktopFallback(
                "target_not_in_a11y_tree",
                f"Element '{target_description}' was not found in the accessibility tree.",
            )

        scored.sort(key=lambda item: item[0], reverse=True)
        top_score, best = scored[0]
        tied = [el for sc, el in scored[1:] if sc == top_score]
        if tied:
            raise AgentDesktopFallback(
                "ambiguous_target",
                f"Found {1 + len(tied)} identical/tied candidates for '{target_description}'. Refusing to guess.",
            )

        # Verify ref belongs to the active snapshot ID (or exact snapshot prefix)
        if not best.ref.startswith(f"@{snapshot.snapshot_id}:"):
            raise AgentDesktopFallback(
                "stale_or_unqualified_ref",
                f"Ref '{best.ref}' does not belong to active snapshot '@{snapshot.snapshot_id}'.",
            )

        return best

    async def _revalidate_window_if_changed(self, snapshot: SnapshotState) -> SnapshotState:
        """Detects window movement/resizing and refreshes the snapshot if bounds or focus shifted."""
        if not snapshot.window_id:
            return snapshot
        windows = await self.list_windows(app_name=snapshot.app_name)
        current = next((w for w in windows if str(w.get("id") or w.get("window_id") or "") == snapshot.window_id), None)
        if current is None:
            raise AgentDesktopFallback("window_closed_or_moved", "Previously observed window is no longer present.")

        if snapshot.window_bounds and current.get("bounds") and current.get("bounds") != snapshot.window_bounds:
            _log_event("window_moved_or_resized", window_id=snapshot.window_id, app=snapshot.app_name)
            return await self.observe(
                app_name=snapshot.app_name,
                window_title=snapshot.window_title,
                surface=snapshot.surface,
                interactive_only=True,
            )
        return snapshot

    @staticmethod
    def _snapshot_fingerprint(snapshot: SnapshotState) -> tuple[Any, ...]:
        return (
            snapshot.window_title,
            tuple(
                (el.role, el.name, el.value, el.description, tuple(sorted(el.states)))
                for el in snapshot.elements
            ),
        )

    @staticmethod
    def _snapshot_contains_text(snapshot: SnapshotState, expected_text: str) -> bool:
        needle = (expected_text or "").strip().lower()
        if not needle:
            return False
        if needle in (snapshot.window_title or "").lower():
            return True
        for el in snapshot.elements:
            blob = " ".join((el.name, el.value, el.description)).lower()
            if needle in blob:
                return True
        return False

    async def _verify_post_action(
        self,
        action: str,
        target: SemanticElement,
        resp: AgentDesktopResponse,
        *,
        expected_value: str = "",
        expected_text: str = "",
        expected_state: str = "",
        before_snapshot: SnapshotState,
    ) -> VerificationEvidence:
        """
        STEP 4: Independently verifies whether the requested UI change actually happened.
        Never blindly returns SUCCEEDED when readback or observable UI diff is missing.
        """
        if not self.config.verify_actions:
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary="Verification disabled (COMPUTER_USE_VERIFY_ACTIONS=false); action delivery cannot be confirmed as completed.",
                failure_reason="Post-action verification is disabled.",
            )

        data = resp.data if isinstance(resp.data, dict) else {}
        surfaces = data.get("surfaces") or []

        # Alert overlays indicate an unexpected modal/error popup that needs attention
        if any(str(s).lower() == "alert" for s in surfaces) and not expected_text:
            return VerificationEvidence(
                status=TaskStatus.BLOCKED,
                summary=f"Unexpected alert dialog opened after '{action}' on '{target.label()}'.",
                failure_reason=f"Unexpected alert overlay: {surfaces}",
            )

        # 1. Text-entry verification (`set_value` / `clear`)
        if action in {"set_value", "clear"}:
            want_val = "" if action == "clear" else expected_value
            if resp.delivery == "delivered_verified":
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified field value via delivery readback.",
                    checks=[f"delivery={resp.delivery}"],
                )
            get_resp = await self.execute(
                ["get", target.ref, "--property", "value"],
                mcp_tool="desktop_get",
                mcp_args={"ref_id": target.ref, "property": "value"},
            )
            if get_resp.ok and isinstance(get_resp.data, dict) and "value" in get_resp.data:
                actual = str(get_resp.data.get("value", ""))
                if actual == want_val:
                    return VerificationEvidence(
                        status=TaskStatus.SUCCEEDED,
                        summary="Verified field value readback matches expected text.",
                        checks=[f"value_len_verified={len(actual)}"],
                    )
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Post-action value mismatch (expected len={len(want_val)}, actual len={len(actual)}).",
                    failure_reason="Field value did not match expected input after delivery.",
                )
            # Fall back to fresh snapshot check for target element value
            fresh = await self.observe(
                app_name=before_snapshot.app_name,
                window_title=before_snapshot.window_title,
                surface=before_snapshot.surface,
                interactive_only=True,
            )
            matched = next(
                (el for el in fresh.elements if el.name == target.name and el.role == target.role),
                None,
            )
            if matched and matched.value == want_val:
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified field value matches in fresh snapshot.",
                    checks=[f"snapshot_value_verified={fresh.snapshot_id}"],
                )
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary="Field write sent, but post-action value readback was unavailable or unconfirmed.",
                failure_reason="Could not read back written field value.",
            )

        # 2. Checkbox / toggle verification
        if action in {"check", "uncheck", "toggle"}:
            want_checked: bool | None = None
            if action == "check":
                want_checked = True
            elif action == "uncheck":
                want_checked = False
            elif action == "toggle":
                if "checked" in target.states:
                    want_checked = False
                elif target.states is not None:
                    want_checked = True

            if expected_state.lower() in {"checked", "unchecked"}:
                want_checked = expected_state.lower() == "checked"

            if resp.delivery == "delivered_verified":
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary=f"Verified control state via {resp.delivery}.",
                    checks=[f"delivery={resp.delivery}"],
                )
            is_resp = await self.execute(
                ["is", target.ref, "--state", "checked"],
                mcp_tool="desktop_is",
                mcp_args={"ref_id": target.ref, "state": "checked"},
            )
            if is_resp.ok and isinstance(is_resp.data, dict) and "checked" in is_resp.data:
                actual_checked = bool(is_resp.data["checked"])
                if want_checked is None or actual_checked is want_checked:
                    return VerificationEvidence(
                        status=TaskStatus.SUCCEEDED,
                        summary=f"Verified checkbox state is checked={actual_checked}.",
                        checks=[f"checked={actual_checked}"],
                    )
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Control state checked={actual_checked} != expected {want_checked}.",
                    failure_reason="Checkbox/toggle state did not change to requested state.",
                )
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary="Toggle/check sent, but post-action state could not be read back.",
                failure_reason="Checkbox state readback unavailable.",
            )

        # 3. Dropdown / list selection verification
        if action == "select":
            if resp.delivery == "delivered_verified":
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified selected option via delivery readback.",
                    checks=[f"delivery={resp.delivery}"],
                )
            fresh = await self.observe(
                app_name=before_snapshot.app_name,
                window_title="" if before_snapshot.window_id else before_snapshot.window_title,
                window_id=before_snapshot.window_id,
                surface=before_snapshot.surface,
                interactive_only=True,
            )
            matched = next((el for el in fresh.elements if el.name == target.name and el.role == target.role), None)
            if matched and expected_value and expected_value.lower() in matched.value.lower():
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary=f"Verified selection value='{matched.value}'.",
                    checks=[f"selected_verified:{fresh.snapshot_id}"],
                )
            if self._snapshot_fingerprint(before_snapshot) != self._snapshot_fingerprint(fresh):
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified UI state changed after dropdown selection.",
                    checks=[f"ui_diff_verified:{fresh.snapshot_id}"],
                )
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary="Selection sent, but neither dropdown value nor UI tree showed an observable change.",
                failure_reason="Post-selection state unchanged.",
            )

        # 4. Expand / Collapse / Focus
        if action in {"expand", "collapse", "focus"}:
            if resp.delivery == "delivered_verified":
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary=f"Verified '{action}' via delivery readback.",
                    checks=[f"delivery={resp.delivery}"],
                )
            fresh = await self.observe(
                app_name=before_snapshot.app_name,
                window_title="" if before_snapshot.window_id else before_snapshot.window_title,
                window_id=before_snapshot.window_id,
                surface=before_snapshot.surface,
                interactive_only=True,
            )
            matched = next((el for el in fresh.elements if el.name == target.name and el.role == target.role), None)
            if action == "expand" and ((matched and "expanded" in matched.states) or bool(surfaces) or len(fresh.elements) > len(before_snapshot.elements)):
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified target expanded in fresh snapshot.",
                    checks=[f"expanded_verified:{fresh.snapshot_id}"],
                )
            if action == "collapse" and ((matched and "expanded" not in matched.states) or len(fresh.elements) < len(before_snapshot.elements)):
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified target collapsed in fresh snapshot.",
                    checks=[f"collapsed_verified:{fresh.snapshot_id}"],
                )
            if action == "focus" and matched and "focused" in matched.states:
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary="Verified target gained focus.",
                    checks=[f"focused_verified:{fresh.snapshot_id}"],
                )
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary=f"'{action}' returned ok, but post-action state could not confirm the transition.",
                failure_reason=f"No observable '{action}' transition.",
            )

        # 5. Click / Double-click / Right-click / Scroll
        try:
            fresh = await self.observe(
                app_name=before_snapshot.app_name,
                window_title="" if before_snapshot.window_id else before_snapshot.window_title,
                window_id=before_snapshot.window_id,
                surface=before_snapshot.surface,
                interactive_only=True,
            )
        except AgentDesktopFallback as exc:
            # Post-action observation failure MUST NOT trigger replay of an already delivered click
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary=f"Action '{action}' ran, but post-action window observation failed ({exc.reason}).",
                failure_reason=exc.detail,
            )

        if expected_text:
            if self._snapshot_contains_text(fresh, expected_text):
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary=f"Verified expected UI text '{expected_text}' after action.",
                    checks=[f"expected_text_found:{fresh.snapshot_id}"],
                )
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary=f"Action ran, but expected text '{expected_text}' was not found in post-action snapshot.",
                failure_reason=f"Missing expected post-action text '{expected_text}'.",
            )

        if resp.delivery == "delivered_verified":
            return VerificationEvidence(
                status=TaskStatus.SUCCEEDED,
                summary=f"Verified '{action}' via delivery confirmation (snapshot={fresh.snapshot_id}).",
                checks=[f"delivery={resp.delivery}", f"post_snap={fresh.snapshot_id}"],
            )
        if surfaces:
            return VerificationEvidence(
                status=TaskStatus.SUCCEEDED,
                summary=f"Verified UI overlay opened ({surfaces}).",
                checks=[f"overlay={surfaces}", f"post_snap={fresh.snapshot_id}"],
            )
        if self._snapshot_fingerprint(before_snapshot) != self._snapshot_fingerprint(fresh):
            return VerificationEvidence(
                status=TaskStatus.SUCCEEDED,
                summary=f"Verified observable UI state transition in fresh snapshot ({fresh.snapshot_id}).",
                checks=[f"ui_state_changed:{before_snapshot.snapshot_id}->{fresh.snapshot_id}"],
            )

        return VerificationEvidence(
            status=TaskStatus.UNVERIFIED,
            summary=f"'{action}' on '{target.label()}' executed, but before and after accessibility snapshots are identical.",
            failure_reason="No observable UI change occurred after action.",
        )

    async def interact(
        self,
        *,
        action: str,
        target: str,
        value: str = "",
        app_name: str = "",
        window_title: str = "",
        surface: str = "window",
        expected_text: str = "",
        expected_state: str = "",
    ) -> dict[str, Any]:
        """
        Full 5-step Observe-Validate-Act-Verify-Recover semantic execution.
        Raises `AgentDesktopFallback` whenever legacy visual/coordinate automation should take over
        (only BEFORE side effects or when retry/fallback is safe).
        """
        action_norm = (action or "click").strip().lower().replace("-", "_")
        if action_norm == "type":
            action_norm = "set_value"

        ready, reason = await self.is_ready()
        if not ready:
            raise AgentDesktopFallback("agent_desktop_unavailable", reason)

        # STEP 1: OBSERVE
        snapshot = await self.observe(
            app_name=app_name,
            window_title=window_title,
            surface=surface,
            interactive_only=True,
        )
        snapshot = await self._revalidate_window_if_changed(snapshot)

        # STEP 2: VALIDATE
        element = self._resolve_unique_element(snapshot, target, action_norm)
        _log_event(
            "target_validated",
            snapshot_id=snapshot.snapshot_id,
            ref=element.ref,
            role=element.role,
            target=element.label(),
            window=snapshot.window_title or snapshot.app_name,
        )

        # STEP 3: ACT (single safe retry ONLY on STALE_REF when delivery is not_delivered & retry=='safe')
        resp: AgentDesktopResponse | None = None
        for attempt in range(2):
            resp = await self._dispatch_element_action(action_norm, element.ref, value=value)
            if resp.ok:
                break

            code = (resp.error_code or "").upper()
            _log_event(
                "semantic_action_error",
                attempt=attempt + 1,
                error_code=code,
                delivery=resp.delivery,
                retry=resp.retry_disposition,
            )

            if code in {"STALE_REF", "WINDOW_MOVED"} and attempt == 0 and resp.is_safe_to_retry and resp.delivery in {"", "not_delivered"}:
                snapshot = await self.observe(
                    app_name=app_name,
                    window_title=window_title,
                    surface=surface,
                    interactive_only=True,
                )
                element = self._resolve_unique_element(snapshot, target, action_norm)
                continue

            if resp.delivery in {"delivered", "delivered_verified", "unknown"}:
                # Action may have already executed side effects; NEVER silently replay via legacy fallback!
                return {
                    "status": TaskStatus.UNVERIFIED.value,
                    "provider": "agent_desktop",
                    "action": action_norm,
                    "target": element.label(),
                    "role": element.role,
                    "ref": element.ref,
                    "app": snapshot.app_name,
                    "window": snapshot.window_title,
                    "verification": f"uncertain_delivery ({resp.error_code}: {resp.error_message})",
                    "failure_reason": resp.error_message or "Action outcome uncertain after delivery.",
                }

            raise AgentDesktopFallback(
                f"semantic_action_{code.lower() or 'failed'}",
                resp.error_message or "Semantic action failed",
            )

        assert resp is not None and resp.ok

        # STEP 4: VERIFY
        evidence = await self._verify_post_action(
            action_norm,
            element,
            resp,
            expected_value=value,
            expected_text=expected_text,
            expected_state=expected_state,
            before_snapshot=snapshot,
        )
        _log_event(
            "semantic_action_verified",
            action=action_norm,
            status=evidence.status.value,
            target=element.label(),
            ref=element.ref,
            verification=evidence.summary,
        )
        return {
            "status": evidence.status.value,
            "provider": "agent_desktop",
            "action": action_norm,
            "target": element.label(),
            "role": element.role,
            "ref": element.ref,
            "app": snapshot.app_name,
            "window": snapshot.window_title,
            "verification": evidence.summary,
            "checks": evidence.checks,
            "failure_reason": evidence.failure_reason,
        }

    async def _dispatch_element_action(self, action: str, ref: str, *, value: str = "") -> AgentDesktopResponse:
        if action in {"click", "press_button"}:
            return await self.execute(["click", ref], mcp_tool="desktop_click", mcp_args={"ref_id": ref})
        if action == "double_click":
            return await self.execute(["double-click", ref], mcp_tool="desktop_double_click", mcp_args={"ref_id": ref})
        if action == "right_click":
            return await self.execute(["right-click", ref], mcp_tool="desktop_right_click", mcp_args={"ref_id": ref})
        if action == "set_value":
            # Use CLI `--stdin` for CLI fallback or MCP set_value cleanly
            return await self.execute(
                ["set-value", ref, "--stdin"],
                mcp_tool="desktop_set_value",
                mcp_args={"ref_id": ref, "value": value},
                stdin_text=value,
            )
        if action == "clear":
            return await self.execute(["clear", ref], mcp_tool="desktop_clear", mcp_args={"ref_id": ref})
        if action == "check":
            return await self.execute(["check", ref], mcp_tool="desktop_check", mcp_args={"ref_id": ref})
        if action == "uncheck":
            return await self.execute(["uncheck", ref], mcp_tool="desktop_uncheck", mcp_args={"ref_id": ref})
        if action == "toggle":
            return await self.execute(["toggle", ref], mcp_tool="desktop_toggle", mcp_args={"ref_id": ref})
        if action == "select":
            return await self.execute(
                ["select", ref, value],
                mcp_tool="desktop_select",
                mcp_args={"ref_id": ref, "value": value},
            )
        if action == "expand":
            return await self.execute(["expand", ref], mcp_tool="desktop_expand", mcp_args={"ref_id": ref})
        if action == "collapse":
            return await self.execute(["collapse", ref], mcp_tool="desktop_collapse", mcp_args={"ref_id": ref})
        if action == "focus":
            return await self.execute(["focus", ref], mcp_tool="desktop_focus", mcp_args={"ref_id": ref})
        if action == "scroll":
            direction = value.lower() if value.lower() in {"up", "down", "left", "right"} else "down"
            return await self.execute(
                ["scroll", ref, "--direction", direction, "--amount", "3"],
                mcp_tool="desktop_scroll",
                mcp_args={"ref_id": ref, "direction": direction, "amount": 3},
            )
        if action == "scroll_to":
            return await self.execute(["scroll-to", ref], mcp_tool="desktop_scroll_to", mcp_args={"ref_id": ref})
        raise AgentDesktopFallback("unsupported_semantic_action", f"Unsupported action '{action}'")

    async def manage_window(
        self,
        *,
        action: str,
        app_name: str = "",
        window_title: str = "",
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        ready, reason = await self.is_ready()
        if not ready:
            raise AgentDesktopFallback("agent_desktop_unavailable", reason)

        action_l = (action or "").strip().lower()
        if action_l == "launch":
            if not app_name:
                raise AgentDesktopFallback("missing_app_name", "launch requires app_name")
            resp = await self.execute(
                ["launch", app_name],
                mcp_tool="desktop_launch",
                mcp_args={"app": app_name},
            )
            if not resp.ok:
                raise AgentDesktopFallback(
                    f"window_launch_{resp.error_code or 'failed'}".lower(),
                    resp.error_message or "Launch failed",
                )
            ev = VerificationEvidence(status=TaskStatus.FAILED, summary="No window appeared after launch.")
            for poll in range(4):
                wins = await self.list_windows(app_name=app_name)
                ev = IndependentVerifier.verify_window_present(wins, app_name=app_name, window_title=window_title)
                if ev.status == TaskStatus.SUCCEEDED:
                    break
                if poll < 3:
                    await asyncio.sleep(0.15)
            if ev.status != TaskStatus.SUCCEEDED:
                raise AgentDesktopFallback("window_not_appeared_after_launch", ev.failure_reason)
            return {
                "status": TaskStatus.SUCCEEDED.value,
                "provider": "agent_desktop",
                "action": "launch",
                "window_id": "",
                "app": app_name,
                "title": window_title or app_name,
                "verification": ev.summary,
            }

        windows = await self.list_windows(app_name=app_name if app_name and not window_title else "")
        if action_l == "list":
            return {"status": TaskStatus.SUCCEEDED.value, "provider": "agent_desktop", "action": "list", "windows": windows, "verification": f"listed {len(windows)} windows"}

        selected = self._select_unique_window(windows, app_name=app_name, window_title=window_title)
        if not selected:
            raise AgentDesktopFallback(
                "window_not_found",
                f"No unique window matched app='{app_name}' title='{window_title}'.",
            )

        win_id = str(selected.get("id") or selected.get("window_id") or "")
        win_app = str(selected.get("app") or selected.get("app_name") or app_name or "")
        win_title = str(selected.get("title") or window_title or "")

        cmd_map = {
            "focus": ("focus-window", "desktop_focus_window", {"window_id": win_id}),
            "minimize": ("minimize", "desktop_minimize", {"window_id": win_id}),
            "maximize": ("maximize", "desktop_maximize", {"window_id": win_id}),
            "restore": ("restore", "desktop_restore", {"window_id": win_id}),
            "close": ("close-app", "desktop_close_app", {"app": win_app} if win_app else {"window_id": win_id}),
        }

        if action_l in cmd_map:
            cli_cmd, mcp_tool, mcp_args = cmd_map[action_l]
            if cli_cmd == "close-app":
                cli_args = ["close-app", win_app or win_title]
            else:
                cli_args = [cli_cmd, "--window-id", win_id]
            resp = await self.execute(cli_args, mcp_tool=mcp_tool, mcp_args=mcp_args)
        elif action_l == "move" and x is not None and y is not None:
            resp = await self.execute(
                ["move-window", "--window-id", win_id, "--x", str(x), "--y", str(y)],
                mcp_tool="desktop_move_window",
                mcp_args={"window_id": win_id, "x": int(x), "y": int(y)},
            )
        elif action_l == "resize" and width is not None and height is not None:
            resp = await self.execute(
                ["resize-window", "--window-id", win_id, "--width", str(width), "--height", str(height)],
                mcp_tool="desktop_resize_window",
                mcp_args={"window_id": win_id, "width": int(width), "height": int(height)},
            )
        else:
            raise AgentDesktopFallback("unsupported_window_action", f"Window action '{action_l}' requires different arguments")

        if not resp.ok:
            raise AgentDesktopFallback(
                f"window_{action_l}_{resp.error_code or 'failed'}".lower(),
                resp.error_message or "Window action failed",
            )

        # Invalidate cached snapshot after geometry/focus change
        self._latest_snapshot = None

        # Independent post-action verification via fresh list_windows
        post_windows = await self.list_windows()
        if action_l == "close":
            ev = IndependentVerifier.verify_window_closed(post_windows, window_id=win_id, app_name=win_app, window_title=win_title)
        elif action_l == "move":
            ev = IndependentVerifier.verify_window_geometry(post_windows, win_id, expected_x=x, expected_y=y)
        elif action_l == "resize":
            ev = IndependentVerifier.verify_window_geometry(post_windows, win_id, expected_width=width, expected_height=height)
        elif action_l == "focus":
            ev = IndependentVerifier.verify_window_geometry(post_windows, win_id, expected_focused=True)
        elif action_l == "minimize":
            ev = IndependentVerifier.verify_window_geometry(post_windows, win_id, expected_minimized=True)
        elif action_l == "maximize":
            ev = IndependentVerifier.verify_window_geometry(post_windows, win_id, expected_maximized=True)
        elif action_l == "restore":
            ev = IndependentVerifier.verify_window_geometry(post_windows, win_id, expected_minimized=False)
        else:
            ev = VerificationEvidence(status=TaskStatus.UNVERIFIED, summary="No window verification rule defined.")

        return {
            "status": ev.status.value,
            "provider": "agent_desktop",
            "action": action_l,
            "window_id": win_id,
            "app": win_app,
            "title": win_title,
            "verification": ev.summary,
            "failure_reason": ev.failure_reason,
        }


class LegacyComputerUseProvider:
    """
    Preserves Cynthia's complete legacy visual + PyAutoGUI + Win32 desktop automation
    as a first-class independent provider and fallback, with real post-action visual
    change checking instead of blind optimistic success.
    """

    @staticmethod
    async def _capture_screen_hash() -> str | None:
        try:
            from vision_tools import _capture_screen_bytes
            data = await asyncio.to_thread(_capture_screen_bytes)
            if not data:
                return None
            return hashlib.sha256(data).hexdigest()
        except Exception:
            return None

    async def click_element(self, target_description: str, *, verify_actions: bool = True, expected_text: str = "") -> str:
        from human_computer_tools import _legacy_click_element

        before_hash = await self._capture_screen_hash() if verify_actions else None
        raw_res = await _legacy_click_element(target_description)
        if raw_res.startswith("⛔"):
            return f"[BLOCKED] {raw_res}"
        if raw_res.startswith("❌"):
            return f"[FAILED] {raw_res}"
        if not verify_actions:
            return f"[UNVERIFIED] {raw_res} (verification disabled)"

        if expected_text:
            try:
                from vision_tools import detect_ui_element
                det = await detect_ui_element(expected_text)
                if det.upper().startswith("YES"):
                    return f"[SUCCEEDED] {raw_res} Verified '{expected_text}' visible via legacy vision."
                return f"[FAILED] Clicked '{target_description}', but expected '{expected_text}' was not visible ({det})."
            except Exception as exc:
                return f"[UNVERIFIED] {raw_res} Expected text verification failed: {exc}"

        after_hash = await self._capture_screen_hash()
        if before_hash and after_hash:
            if before_hash != after_hash:
                return f"[SUCCEEDED] {raw_res} (Verified visual screen state changed)."
            return f"[UNVERIFIED] {raw_res} Screen pixels did not change after click; could not confirm effect."
        return f"[UNVERIFIED] {raw_res} Screen verification capture unavailable."

    async def type_text(self, text: str, *, verify_actions: bool = True) -> str:
        from human_computer_tools import _legacy_type_text
        before_hash = await self._capture_screen_hash() if verify_actions else None
        raw_res = await _legacy_type_text(text)
        if raw_res.startswith("❌"):
            return f"[FAILED] {raw_res}"
        if not verify_actions:
            return f"[UNVERIFIED] {raw_res} (verification disabled)"
        after_hash = await self._capture_screen_hash()
        if before_hash and after_hash and before_hash != after_hash:
            return f"[SUCCEEDED] {raw_res} (Verified visual screen state changed)."
        return f"[UNVERIFIED] {raw_res} Sent keystrokes via legacy input, but target field value could not be read back."

    async def press_shortcut(self, keys: str) -> str:
        from human_computer_tools import _legacy_press_shortcut
        return await _legacy_press_shortcut(keys)

    async def scroll(self, direction: str, amount: int = 500, *, verify_actions: bool = True) -> str:
        from human_computer_tools import _legacy_scroll
        before_hash = await self._capture_screen_hash() if verify_actions else None
        raw_res = await _legacy_scroll(direction, amount=amount)
        if raw_res.startswith("❌"):
            return f"[FAILED] {raw_res}"
        after_hash = await self._capture_screen_hash() if verify_actions else None
        if verify_actions and before_hash and after_hash and before_hash != after_hash:
            return f"[SUCCEEDED] {raw_res} (Verified screen content scrolled)."
        return f"[UNVERIFIED] {raw_res} Scroll sent, but viewport shift could not be confirmed."

    async def observe_screen(self) -> str:
        from vision_tools import summarize_screen_state
        return await summarize_screen_state()

    async def manage_window(self, action: str, target: str = "current") -> str:
        from system_control_tools import control_window
        raw = await control_window(action=action, target=target)
        if raw.startswith("❌"):
            return f"[FAILED] {raw}"
        if raw.startswith("⚠"):
            return f"[BLOCKED] {raw}"
        if action.lower() == "close" and raw.startswith("✅"):
            return f"[SUCCEEDED] {raw}"
        return f"[UNVERIFIED] {raw} (Legacy Win32 action without independent geometry readback)."


class ComputerUseRouter:
    """
    Intelligent automation router choosing between:
    1. Agent Desktop semantic Windows UIA (`AgentDesktopProvider`)
    2. Cynthia visual Set-of-Mark Gemini Vision (`LegacyComputerUseProvider`)
    3. Cynthia direct coordinate / keyboard / Win32 fallback (`LegacyComputerUseProvider`)
    """

    def __init__(
        self,
        agent_desktop: AgentDesktopProvider | None = None,
        legacy: LegacyComputerUseProvider | None = None,
    ):
        self.config = ComputerUseConfig.from_env()
        self.agent_desktop = agent_desktop or AgentDesktopProvider(self.config)
        self.legacy = legacy or LegacyComputerUseProvider()

    def reload_config(self) -> ComputerUseConfig:
        self.config = ComputerUseConfig.from_env()
        self.agent_desktop.config = self.config
        return self.config

    async def shutdown(self) -> None:
        await self.agent_desktop.shutdown()

    def _should_use_agent_desktop(self, target: str = "", app_name: str = "") -> tuple[bool, str]:
        cfg = self.reload_config()
        if cfg.provider == "legacy":
            return False, "COMPUTER_USE_PROVIDER=legacy"
        if not cfg.agent_desktop_enabled:
            return False, "AGENT_DESKTOP_ENABLED=false"
        if looks_like_browser_dom_target(target, app_name=app_name):
            return False, "target appears to be web-page DOM content (routed away from UIA)"
        return True, "eligible"

    async def status_report(self) -> dict[str, Any]:
        cfg = self.reload_config()
        binary = self.agent_desktop.get_binary_path()
        ready, detail = await self.agent_desktop.is_ready()
        win_enum_ok = False
        win_enum_err = ""
        if ready:
            try:
                wins = await self.agent_desktop.list_windows()
                win_enum_ok = True
                win_count = len(wins)
            except AgentDesktopFallback as exc:
                win_enum_err = exc.detail
                win_count = 0
        else:
            win_count = 0

        return {
            "configured_provider": cfg.provider,
            "agent_desktop_enabled": cfg.agent_desktop_enabled,
            "fallback_enabled": cfg.fallback_enabled,
            "verify_actions": cfg.verify_actions,
            "transport": cfg.transport,
            "binary_found": bool(binary),
            "binary_path": binary or "",
            "uia_ready": ready,
            "uia_status_detail": detail,
            "window_enumeration_ok": win_enum_ok,
            "visible_windows_count": win_count,
            "window_enumeration_error": win_enum_err,
            "mcp_server_running": self.agent_desktop.mcp_client.is_running,
            "legacy_fallback_ready": True,
        }

    async def observe(
        self,
        *,
        app_name: str = "",
        window_title: str = "",
        surface: str = "window",
        interactive_only: bool = True,
        skeleton: bool = False,
    ) -> str:
        use_ad, route_reason = self._should_use_agent_desktop(app_name=app_name)
        if use_ad:
            try:
                snap = await self.agent_desktop.observe(
                    app_name=app_name,
                    window_title=window_title,
                    surface=surface,
                    interactive_only=interactive_only,
                    skeleton=skeleton,
                )
                sample = [
                    f"- [{el.role or 'control'}] {el.label()} (ref={el.ref})"
                    for el in snap.elements[:25]
                ]
                header = (
                    f"✅ [Agent Desktop UIA] Window: '{snap.window_title or snap.app_name}' "
                    f"(snapshot={snap.snapshot_id}, elements={len(snap.elements)})"
                )
                return header + ("\n" + "\n".join(sample) if sample else "\n(No interactive controls returned)")
            except AgentDesktopFallback as fb:
                _log_event("observe_fallback", reason=fb.reason, detail=fb.detail)
                if not self.config.fallback_enabled and self.config.provider == "agent_desktop":
                    return f"❌ Agent Desktop observation failed ({fb.reason}): {fb.detail}"

        _log_event("observe_legacy", reason=route_reason)
        return await self.legacy.observe_screen()

    async def click_element(
        self,
        target_description: str,
        *,
        app_name: str = "",
        window_title: str = "",
        expected_text: str = "",
    ) -> str:
        safety_msg = check_destructive_safety(target_description)
        if safety_msg:
            return f"[BLOCKED] {safety_msg}"

        use_ad, route_reason = self._should_use_agent_desktop(target=target_description, app_name=app_name)
        if use_ad:
            try:
                res = await self.agent_desktop.interact(
                    action="click",
                    target=target_description,
                    app_name=app_name,
                    window_title=window_title,
                    expected_text=expected_text,
                )
                status = res.get("status", TaskStatus.UNVERIFIED.value)
                return (
                    f"[{status}] Clicked '{res['target']}' ({res['role']}) in '{res['window'] or res['app']}' "
                    f"via Agent Desktop ({res['verification']})."
                )
            except AgentDesktopFallback as fb:
                _log_event("click_fallback_to_legacy", reason=fb.reason, detail=fb.detail)
                if fb.reason in {"ambiguous_target", "ambiguous_window"}:
                    return (
                        f"[BLOCKED] Ambiguous desktop target ({fb.reason}): {fb.detail} "
                        "Not guessing. Tell me the exact element or window title."
                    )
                if not self.config.fallback_enabled and self.config.provider == "agent_desktop":
                    return f"[FAILED] Agent Desktop click failed ({fb.reason}): {fb.detail}"
        else:
            _log_event("click_routed_legacy", reason=route_reason)

        # Fresh visual Set-of-Mark fallback (never reuses stale coordinates)
        return await self.legacy.click_element(
            target_description,
            verify_actions=self.config.verify_actions,
            expected_text=expected_text,
        )

    async def interact(
        self,
        *,
        action: str,
        target: str,
        value: str = "",
        app_name: str = "",
        window_title: str = "",
        expected_text: str = "",
        expected_state: str = "",
    ) -> str:
        safety_msg = check_destructive_safety(f"{action} {target}")
        if safety_msg:
            return f"[BLOCKED] {safety_msg}"

        action_l = (action or "click").strip().lower()
        use_ad, route_reason = self._should_use_agent_desktop(target=target, app_name=app_name)

        if use_ad:
            try:
                res = await self.agent_desktop.interact(
                    action=action_l,
                    target=target,
                    value=value,
                    app_name=app_name,
                    window_title=window_title,
                    expected_text=expected_text,
                    expected_state=expected_state,
                )
                status = res.get("status", TaskStatus.UNVERIFIED.value)
                return (
                    f"[{status}] Action '{res['action']}' on '{res['target']}' ({res['role']}) "
                    f"in '{res['window'] or res['app']}' via Agent Desktop ({res['verification']})."
                )
            except AgentDesktopFallback as fb:
                _log_event("interact_fallback_to_legacy", action=action_l, reason=fb.reason, detail=fb.detail)
                if fb.reason in {"ambiguous_target", "ambiguous_window"}:
                    return (
                        f"[BLOCKED] Ambiguous desktop target ({fb.reason}): {fb.detail} "
                        "Refusing to guess."
                    )
                if not self.config.fallback_enabled and self.config.provider == "agent_desktop":
                    return f"[FAILED] Agent Desktop '{action_l}' failed ({fb.reason}): {fb.detail}"
        else:
            _log_event("interact_routed_legacy", action=action_l, reason=route_reason)

        # Graceful fallback per action kind using fresh visual/input pipeline with verification
        if action_l in {"set_value", "type"}:
            click_res = await self.legacy.click_element(target, verify_actions=self.config.verify_actions)
            if self._parse_status_prefix(click_res) in {TaskStatus.FAILED, TaskStatus.BLOCKED}:
                return click_res
            return await self.legacy.type_text(value, verify_actions=self.config.verify_actions)
        if action_l == "scroll":
            direction = value.lower() if value.lower() in {"up", "down"} else "down"
            return await self.legacy.scroll(direction=direction, verify_actions=self.config.verify_actions)
        if action_l in {"click", "press_button", "toggle", "check", "uncheck", "select", "expand", "collapse", "focus"}:
            return await self.legacy.click_element(
                target,
                verify_actions=self.config.verify_actions,
                expected_text=expected_text,
            )
        return f"[FAILED] Action '{action_l}' could not be completed semantically or via legacy fallback."

    async def type_text(self, text: str) -> str:
        _log_event("type_text_routed", provider="legacy_focus")
        return await self.legacy.type_text(text, verify_actions=self.config.verify_actions)

    async def press_shortcut(self, keys: str, app_name: str = "") -> str:
        _log_event("press_shortcut_routed", provider="legacy_hotkey", app=app_name)
        return await self.legacy.press_shortcut(keys)

    async def scroll(self, direction: str, amount: int = 500, app_name: str = "", target: str = "") -> str:
        if target:
            return await self.interact(action="scroll", target=target, value=direction, app_name=app_name)
        _log_event("scroll_routed", provider="legacy_scroll", direction=direction)
        return await self.legacy.scroll(direction, amount=amount, verify_actions=self.config.verify_actions)

    async def manage_window(
        self,
        *,
        action: str,
        app_name: str = "",
        window_title: str = "",
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> str:
        use_ad, route_reason = self._should_use_agent_desktop(app_name=app_name or window_title)
        if use_ad:
            try:
                res = await self.agent_desktop.manage_window(
                    action=action,
                    app_name=app_name,
                    window_title=window_title,
                    x=x,
                    y=y,
                    width=width,
                    height=height,
                )
                if res["action"] == "list":
                    wins = res["windows"]
                    if not wins:
                        return "[SUCCEEDED] No visible desktop windows found."
                    lines = [
                        f"- {w.get('app') or w.get('app_name') or 'App'}: {w.get('title') or '(untitled)'} (id={w.get('id') or w.get('window_id')})"
                        for w in wins[:20]
                    ]
                    return f"[SUCCEEDED] Open Windows ({len(wins)}) via Agent Desktop:\n" + "\n".join(lines)
                status = res.get("status", TaskStatus.UNVERIFIED.value)
                return f"[{status}] Window '{res['title'] or res['app']}' {res['action']} via Agent Desktop ({res.get('verification', '')})."
            except AgentDesktopFallback as fb:
                _log_event("window_fallback_to_legacy", action=action, reason=fb.reason, detail=fb.detail)
                if fb.reason == "ambiguous_window":
                    return f"[BLOCKED] Ambiguous window target: {fb.detail}"
                if not self.config.fallback_enabled and self.config.provider == "agent_desktop":
                    return f"[FAILED] Agent Desktop window action '{action}' failed ({fb.reason}): {fb.detail}"
        else:
            _log_event("window_routed_legacy", action=action, reason=route_reason)

        target = window_title or app_name or "current"
        if action.lower() in {"focus", "minimize", "maximize", "restore", "close"}:
            return await self.legacy.manage_window(action=action.lower(), target=target)
        return f"[BLOCKED] Window action '{action}' unavailable without active desktop window enumeration."

    @staticmethod
    def _parse_status_prefix(message: str) -> TaskStatus:
        if not isinstance(message, str):
            return TaskStatus.FAILED
        for st in (
            TaskStatus.SUCCEEDED,
            TaskStatus.PARTIALLY_SUCCEEDED,
            TaskStatus.BLOCKED,
            TaskStatus.UNVERIFIED,
            TaskStatus.FAILED,
        ):
            if message.startswith(f"[{st.value}]"):
                return st
        if message.startswith("⛔"):
            return TaskStatus.BLOCKED
        if message.startswith("❌"):
            return TaskStatus.FAILED
        return TaskStatus.UNVERIFIED

    async def execute_task_plan(
        self,
        steps: list[dict[str, Any]],
        *,
        objective: str = "",
        stop_on_failure: bool = True,
    ) -> TaskExecutionReport:
        """
        Executes a multi-step desktop/window/file task sequentially with independent
        post-step verification and strict TaskStatus state transitions.
        """
        report = TaskExecutionReport(
            task_id=f"task-{uuid.uuid4().hex[:8]}",
            objective=objective or f"{len(steps)}-step desktop workflow",
            status=TaskStatus.RUNNING,
        )
        if not steps:
            report.status = TaskStatus.FAILED
            report.failure_reason = "No steps specified in task plan."
            return report

        for idx, spec in enumerate(steps, start=1):
            kind = str(spec.get("kind") or "interact").strip().lower()
            action = str(spec.get("action") or "click").strip().lower()
            target = str(spec.get("target") or "")
            app_name = str(spec.get("app_name") or "")
            window_title = str(spec.get("window_title") or "")
            outcome = StepOutcome(
                step_index=idx,
                action=f"{kind}:{action}",
                target=target or app_name or window_title or str(spec.get("path") or ""),
                app_name=app_name,
                status=TaskStatus.RUNNING,
            )

            try:
                if kind == "interact":
                    msg = await self.interact(
                        action=action,
                        target=target,
                        value=str(spec.get("value") or ""),
                        app_name=app_name,
                        window_title=window_title,
                        expected_text=str(spec.get("expected_text") or ""),
                        expected_state=str(spec.get("expected_state") or ""),
                    )
                    outcome.status = self._parse_status_prefix(msg)
                    outcome.raw_message = msg
                    outcome.provider_used = "agent_desktop" if "Agent Desktop" in msg else "legacy"
                    outcome.actions_attempted.append(f"{action}({target})")
                    if outcome.status == TaskStatus.SUCCEEDED:
                        outcome.verification_evidence.append(msg)
                    else:
                        outcome.failure_reason = msg

                elif kind == "window":
                    msg = await self.manage_window(
                        action=action,
                        app_name=app_name,
                        window_title=window_title,
                        x=spec.get("x"),
                        y=spec.get("y"),
                        width=spec.get("width"),
                        height=spec.get("height"),
                    )
                    outcome.status = self._parse_status_prefix(msg)
                    outcome.raw_message = msg
                    outcome.provider_used = "agent_desktop" if "Agent Desktop" in msg else "legacy"
                    outcome.actions_attempted.append(f"window:{action}({app_name or window_title})")
                    if outcome.status == TaskStatus.SUCCEEDED:
                        outcome.verification_evidence.append(msg)
                    else:
                        outcome.failure_reason = msg

                elif kind == "verify_file":
                    ev = IndependentVerifier.verify_file_exists(
                        spec["path"],
                        expected_content=spec.get("expected_content"),
                        exact=bool(spec.get("exact", True)),
                    )
                    outcome.status = ev.status
                    outcome.provider_used = "filesystem_verifier"
                    outcome.actions_attempted.append(f"verify_file({Path(spec['path']).name})")
                    outcome.verification_evidence.extend(ev.checks)
                    outcome.failure_reason = ev.failure_reason
                    outcome.raw_message = ev.summary

                elif kind == "verify_dir":
                    ev = IndependentVerifier.verify_directory_exists(spec["path"])
                    outcome.status = ev.status
                    outcome.provider_used = "filesystem_verifier"
                    outcome.actions_attempted.append(f"verify_dir({Path(spec['path']).name})")
                    outcome.verification_evidence.extend(ev.checks)
                    outcome.failure_reason = ev.failure_reason
                    outcome.raw_message = ev.summary

                elif kind == "verify_copy":
                    ev = IndependentVerifier.verify_copy_and_source(
                        spec["src_path"],
                        spec["dst_path"],
                        expected_content=spec.get("expected_content"),
                    )
                    outcome.status = ev.status
                    outcome.provider_used = "filesystem_verifier"
                    outcome.actions_attempted.append("verify_copy")
                    outcome.verification_evidence.extend(ev.checks)
                    outcome.failure_reason = ev.failure_reason
                    outcome.raw_message = ev.summary

                elif kind == "verify_ui":
                    snap = await self.agent_desktop.observe(
                        app_name=app_name,
                        window_title=window_title,
                        interactive_only=True,
                    )
                    exp_txt = str(spec.get("expected_text") or "")
                    if exp_txt:
                        found = self.agent_desktop._snapshot_contains_text(snap, exp_txt)
                        if found:
                            outcome.status = TaskStatus.SUCCEEDED
                            outcome.verification_evidence.append(f"ui_text_verified:{exp_txt}@{snap.snapshot_id}")
                            outcome.raw_message = f"[SUCCEEDED] Verified UI contains '{exp_txt}'."
                        else:
                            outcome.status = TaskStatus.FAILED
                            outcome.failure_reason = f"UI text '{exp_txt}' not present in window snapshot."
                            outcome.raw_message = f"[FAILED] {outcome.failure_reason}"
                    else:
                        outcome.status = TaskStatus.SUCCEEDED
                        outcome.verification_evidence.append(f"ui_observed:{snap.snapshot_id}")
                        outcome.raw_message = f"[SUCCEEDED] Observed UI snapshot {snap.snapshot_id}."
                    outcome.provider_used = "agent_desktop"
                    outcome.actions_attempted.append("verify_ui")

                else:
                    outcome.status = TaskStatus.FAILED
                    outcome.failure_reason = f"Unsupported step kind '{kind}'."
            except Exception as exc:
                outcome.status = TaskStatus.FAILED
                outcome.failure_reason = str(exc)

            report.steps.append(outcome)
            if outcome.provider_used:
                report.provider_used = outcome.provider_used
            report.logs.append(f"step={idx} status={outcome.status.value} provider={outcome.provider_used}")

            if stop_on_failure and outcome.status != TaskStatus.SUCCEEDED:
                # Record remaining unexecuted steps as PLANNED so finalize() marks PARTIALLY_SUCCEEDED!
                for rem_idx, rem_spec in enumerate(steps[idx:], start=idx + 1):
                    report.steps.append(
                        StepOutcome(
                            step_index=rem_idx,
                            action=f"{rem_spec.get('kind', 'interact')}:{rem_spec.get('action', '')}",
                            target=str(rem_spec.get("target") or rem_spec.get("app_name") or rem_spec.get("path") or ""),
                            status=TaskStatus.PLANNED,
                            failure_reason=f"Skipped because step {idx} did not succeed ({outcome.status.value}).",
                        )
                    )
                break

        report.finalize()
        return report


computer_use_router = ComputerUseRouter()
