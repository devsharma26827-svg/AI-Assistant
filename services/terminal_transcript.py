"""
Terminal Voice Transcript & Interaction Display Manager for Cynthia AI Assistant.

Restores clean, readable terminal visibility for:
- [USER SPEECH] / [TRANSCRIPTION] (Hindi, Hinglish, and English without truncation)
- [INTENT]
- [TOOL EXECUTION]
- [TOOL RESULT] / [TOOL ERROR]
- [CYNTHIA RESPONSE]

Designed to be:
- Non-blocking and thread-safe for LiveKit real-time audio pipelines
- Duplicate-free (deduplicates repeated partial/final/item callbacks)
- Secret-safe (redacts API keys, tokens, passwords, cookies, OTPs, CVVs)
"""
from __future__ import annotations

from collections import OrderedDict
import json
import os
import re
import sys
import threading
from typing import Any, TextIO

from services.intent_router import intent_router

_SECRET_VALUE_RE = re.compile(
    r"(AIza[0-9A-Za-z\-_]{10,}|sk-[0-9A-Za-z\-_]{12,}|Bearer\s+[0-9A-Za-z\-_.=]+|EAAG[0-9A-Za-z]+)",
    re.IGNORECASE,
)
_SENSITIVE_ASSIGN_RE = re.compile(
    r"((?:api[_\s-]?key|token|secret|password|passcode|cookie|session[_\s-]?id|otp|cvv)\s*[:=]\s*)([^\s,;\"'}\]]+)",
    re.IGNORECASE,
)
_SENSITIVE_ARG_KEYS = frozenset({
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passcode",
    "cookie",
    "cookies",
    "authorization",
    "otp",
    "cvv",
    "pin",
    "credential",
    "credentials",
})


def redact_sensitive_text(text: str | None) -> str:
    """Redacts API keys, tokens, passwords, cookies, and sensitive assignments from output."""
    if not text:
        return ""
    out = _SECRET_VALUE_RE.sub("[REDACTED]", str(text))
    out = _SENSITIVE_ASSIGN_RE.sub(r"\1[REDACTED]", out)
    return out


def format_safe_tool_call(tool_name: str, arguments: Any = None) -> str:
    """Formats a tool call concisely while redacting sensitive argument values."""
    name = (tool_name or "unknown_tool").strip()
    if arguments is None or arguments == "" or arguments == {}:
        return f"{name}()"

    parsed: Any = arguments
    if isinstance(arguments, str):
        stripped = arguments.strip()
        if not stripped or stripped == "{}":
            return f"{name}()"
        try:
            parsed = json.loads(stripped)
        except Exception:
            return f"{name}({redact_sensitive_text(stripped)})"

    if isinstance(parsed, dict):
        parts: list[str] = []
        for k, v in parsed.items():
            kl = str(k).lower()
            if any(sk in kl for sk in _SENSITIVE_ARG_KEYS):
                parts.append(f"{k}=[REDACTED]")
            else:
                val_str = redact_sensitive_text(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else repr(v))
                parts.append(f"{k}={val_str}")
        return f"{name}({', '.join(parts)})"

    return f"{name}({redact_sensitive_text(str(parsed))})"


def _normalize_dedup_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _safe_write_lines(stream: TextIO, text: str) -> None:
    try:
        stream.write(text)
        stream.flush()
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe = text.encode(enc, errors="backslashreplace").decode(enc, errors="ignore")
        stream.write(safe)
        stream.flush()
    except Exception:
        pass


class TerminalTranscriptManager:
    """
    Renders structured voice interaction blocks cleanly to the terminal without
    blocking the asyncio event loop or emitting duplicate user/assistant turns.
    """

    def __init__(self, *, stream: TextIO | None = None):
        self._lock = threading.Lock()
        self._stream = stream
        self._seen_items: OrderedDict[str, float] = OrderedDict()
        self._turn_open: bool = False
        self._last_user_norm: str = ""
        self._last_user_intent: str = ""
        self._enabled: bool = os.getenv("CYNTHIA_TERMINAL_TRANSCRIPTS", "true").strip().lower() in {"1", "true", "yes", "on"}

    def set_stream(self, stream: TextIO | None) -> None:
        with self._lock:
            self._stream = stream

    def _out(self) -> TextIO:
        return self._stream if self._stream is not None else sys.stdout

    def _remember_seen(self, key: str) -> bool:
        """Returns True if already seen (duplicate), False if fresh."""
        if not key:
            return False
        if key in self._seen_items:
            return True
        self._seen_items[key] = 1.0
        while len(self._seen_items) > 256:
            self._seen_items.popitem(last=False)
        return False

    def _write(self, block: str) -> None:
        if not self._enabled:
            return
        _safe_write_lines(self._out(), block)

    def _ensure_header(self) -> None:
        if not self._turn_open:
            self._turn_open = True
            self._write(
                "\n==================================================\n"
                "CYNTHIA VOICE INTERACTION\n"
                "==================================================\n"
            )

    def close_turn_block(self) -> None:
        with self._lock:
            if self._turn_open:
                self._turn_open = False
                self._write("\n==================================================\n")

    def on_user_transcript(
        self,
        transcript: str,
        *,
        is_final: bool = True,
        item_id: str | None = None,
        spoken_text: str | None = None,
    ) -> dict[str, Any]:
        """Displays recognized user speech, final transcription, and classified intent."""
        cleaned = (transcript or "").strip()
        if not cleaned or not is_final:
            return {"logged": False, "reason": "empty_or_nonfinal"}

        safe_transcript = redact_sensitive_text(cleaned)
        safe_speech = redact_sensitive_text((spoken_text or cleaned).strip())
        norm = _normalize_dedup_text(safe_transcript)
        dedup_key = f"user:{item_id}" if item_id else f"user_txt:{norm}"

        with self._lock:
            if self._remember_seen(dedup_key) or (item_id and self._last_user_norm == norm and self._turn_open):
                return {"logged": False, "reason": "duplicate"}
            # Also suppress plain duplicate user item callback right after user_input_transcribed
            if self._last_user_norm == norm and self._turn_open:
                return {"logged": False, "reason": "duplicate_turn_text"}

            if self._turn_open:
                # Close previous incomplete turn cleanly before starting a fresh user turn
                self._turn_open = False
                self._write("\n==================================================\n")

            classified = intent_router.classify(safe_transcript)
            intent_label = classified["intent"]
            self._last_user_norm = norm
            self._last_user_intent = intent_label

            self._ensure_header()
            self._write(
                f"\n[USER SPEECH]\n{safe_speech}\n"
                f"\n[TRANSCRIPTION]\n{safe_transcript}\n"
                f"\n[INTENT]\n{intent_label}\n"
            )
            return {"logged": True, "intent": intent_label, "transcript": safe_transcript}

    def on_tool_execution(
        self,
        tool_name: str,
        arguments: Any = None,
        *,
        call_id: str | None = None,
        result: str | None = None,
        is_error: bool = False,
        error: str | None = None,
    ) -> None:
        """Displays tool execution call, inferred intent update, and result/error cleanly."""
        safe_call = format_safe_tool_call(tool_name, arguments)
        exec_key = f"tool_exec:{call_id or safe_call}"

        with self._lock:
            self._ensure_header()
            inferred = intent_router.infer_intent_from_tools([tool_name])
            if inferred and inferred != self._last_user_intent:
                self._last_user_intent = inferred
                self._write(f"\n[INTENT]\n{inferred}\n")

            if not self._remember_seen(exec_key):
                self._write(f"\n[TOOL EXECUTION]\n{safe_call}\n")

            if error or is_error:
                err_txt = redact_sensitive_text(str(error or result or "Unknown tool error").strip())
                res_key = f"tool_res:{call_id or safe_call}:{err_txt}"
                if not self._remember_seen(res_key):
                    self._write(f"\n[TOOL ERROR]\n{err_txt}\n")
            elif result is not None:
                res_txt = redact_sensitive_text(str(result).strip())
                res_key = f"tool_res:{call_id or safe_call}:{res_txt[:120]}"
                if not self._remember_seen(res_key):
                    self._write(f"\n[TOOL RESULT]\n{res_txt}\n")

    def on_assistant_response(self, response_text: str, *, item_id: str | None = None) -> bool:
        """Displays Cynthia's full response and closes the voice interaction block cleanly."""
        cleaned = (response_text or "").strip()
        if not cleaned:
            return False

        safe_resp = redact_sensitive_text(cleaned)
        dedup_key = f"assistant:{item_id or _normalize_dedup_text(safe_resp)}"

        with self._lock:
            if self._remember_seen(dedup_key):
                return False
            self._ensure_header()
            self._write(f"\n[CYNTHIA RESPONSE]\n{safe_resp}\n")
            self._turn_open = False
            self._write("\n==================================================\n")
            return True

    def on_error(self, message: str, *, context: str = "RUNTIME") -> None:
        safe_msg = redact_sensitive_text(message)
        with self._lock:
            self._ensure_header()
            self._write(f"\n[{context} ERROR]\n{safe_msg}\n")


terminal_transcript = TerminalTranscriptManager()
