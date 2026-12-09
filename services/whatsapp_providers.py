"""
WhatsApp Autonomous Receptionist - Providers, Notification Listener & Message Sender.

Uses Windows 11 official WinRT `UserNotificationListener` API for silent, zero-flicker
toast detection without scraping private databases, bypassing encryption, or risking
account bans with unofficial Web APIs. Supports optional official Meta WhatsApp
Cloud API if credentials exist alongside verified WhatsApp Desktop dispatch.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import logging
import os
import re
from typing import Any

import requests

logger = logging.getLogger("services.whatsapp_providers")
logger.setLevel(logging.INFO)


class AutoReplyState(str, Enum):
    OFF = "AUTO_REPLY_OFF"
    STARTING = "STARTING"
    ON = "AUTO_REPLY_ON"
    PAUSED = "PAUSED"
    BLOCKED = "BLOCKED"
    ERROR = "ERROR"


NOTIFICATION_POLICIES: frozenset[str] = frozenset({"all", "important", "silent", "respect_meeting"})


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw.strip()))
    except ValueError:
        return default


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _redact_preview(text: str | None) -> str:
    """Redacts message details from standard logs to preserve privacy."""
    if not text:
        return ""
    return f"<text len={len(text)}>"


@dataclass
class WhatsAppConfig:
    monitoring_enabled: bool = True
    auto_reply_default: bool = False  # Always OFF by default on restart unless explicitly permitted
    requires_owner_activation: bool = True
    group_auto_reply: bool = False
    store_conversation_logs: bool = True
    require_approval_for_sensitive: bool = True
    poll_interval_seconds: float = 2.0
    burst_debounce_seconds: float = 1.2
    notification_policy: str = "all"
    cloud_api_token: str = ""
    cloud_phone_number_id: str = ""

    @classmethod
    def from_env(cls) -> "WhatsAppConfig":
        policy = os.getenv("WHATSAPP_NOTIFICATION_POLICY", "all").strip().lower()
        if policy not in NOTIFICATION_POLICIES:
            policy = "all"
        return cls(
            monitoring_enabled=_env_bool("WHATSAPP_MONITORING_ENABLED", True),
            auto_reply_default=_env_bool("WHATSAPP_AUTO_REPLY_DEFAULT", False),
            requires_owner_activation=_env_bool("WHATSAPP_AUTO_REPLY_REQUIRES_OWNER_ACTIVATION", True),
            group_auto_reply=_env_bool("WHATSAPP_GROUP_AUTO_REPLY", False),
            store_conversation_logs=_env_bool("WHATSAPP_STORE_CONVERSATION_LOGS", True),
            require_approval_for_sensitive=_env_bool("WHATSAPP_REQUIRE_APPROVAL_FOR_SENSITIVE_ACTIONS", True),
            poll_interval_seconds=_env_float("WHATSAPP_POLL_INTERVAL_SECONDS", 2.0, minimum=0.02),
            burst_debounce_seconds=_env_float("WHATSAPP_BURST_DEBOUNCE_SECONDS", 1.2, minimum=0.0),
            notification_policy=policy,
            cloud_api_token=os.getenv("WHATSAPP_CLOUD_ACCESS_TOKEN", "").strip(),
            cloud_phone_number_id=os.getenv("WHATSAPP_CLOUD_PHONE_NUMBER_ID", "").strip(),
        )


@dataclass
class WhatsAppNotification:
    notification_id: str
    sender_name: str
    sender_id: str
    chat_title: str
    is_group: bool
    preview_text: str
    preview_available: bool
    received_at: datetime
    group_name: str = ""
    source: str = "windows_toast"
    is_pre_activation: bool = False
    fingerprint: str = ""

    def __post_init__(self) -> None:
        if not self.fingerprint:
            basis = f"{self.sender_id}|{self.chat_title}|{self.preview_text}|{int(self.received_at.timestamp() // 5)}"
            self.fingerprint = hashlib.sha256(basis.encode("utf-8", errors="ignore")).hexdigest()[:16]


@dataclass
class DispatchResult:
    status: str  # sent_verified | uncertain | failed | blocked
    recipient: str
    backend: str
    text_generated: bool = True
    text_entered: bool = False
    send_triggered: bool = False
    dispatched_verified: bool = False
    message_id: str = ""
    verification_evidence: str = ""
    failure_reason: str = ""


def parse_whatsapp_toast_texts(
    texts: list[str],
    *,
    notif_id: str,
    received_at: datetime | None = None,
) -> WhatsAppNotification | None:
    """
    Parses Windows WhatsApp Desktop toast text lines cleanly:
    - Line 0: Contact name OR "Sender: Group" / "Group: Sender" / "Sender @ Group"
    - Line 1+: Message preview (or hidden/privacy indicator when lockscreen preview is disabled)
    """
    cleaned = [t.strip() for t in (texts or []) if t and t.strip()]
    # Strip trailing Windows toast attribution/action labels if appended as extra text elements
    while len(cleaned) >= 3 and cleaned[-1].lower() in {"whatsapp", "via whatsapp", "mark as read", "reply", "open"}:
        cleaned.pop()
    if not cleaned:
        return None

    ts = received_at or _utc_now()
    header = cleaned[0]

    # 3-line toast occasionally emitted for group messages: [Group, Sender, Body]
    # Note: Do not misclassify 3-line individual media/reply toasts as groups.
    is_group = False
    group_name = ""
    sender_name = header
    body_lines = cleaned[1:]

    _non_group_second_lines = ("photo", "video", "audio", "sticker", "gif", "document", "voice message", "replying to")
    if (
        len(cleaned) >= 3
        and ":" not in cleaned[0]
        and "@" not in cleaned[0]
        and not cleaned[1].lower().startswith(_non_group_second_lines)
    ):
        is_group = True
        group_name = cleaned[0]
        sender_name = cleaned[1]
        body_lines = cleaned[2:]
    else:
        # Handle patterns like "Rahul @ Project Team" or "Project Team • Rahul" or "Group: Sender"
        at_match = re.match(r"^(.+?)\s+@\s+(.+)$", header)
        bullet_match = re.match(r"^(.+?)\s+[•|]\s+(.+)$", header)
        colon_match = re.match(r"^([^:]{2,40}):\s+([^:]{2,40})$", header)
        if at_match:
            is_group = True
            sender_name = at_match.group(1).strip()
            group_name = at_match.group(2).strip()
        elif bullet_match:
            is_group = True
            group_name = bullet_match.group(1).strip()
            sender_name = bullet_match.group(2).strip()
        elif colon_match and "group" in colon_match.group(1).lower():
            is_group = True
            group_name = colon_match.group(1).strip()
            sender_name = colon_match.group(2).strip()

    raw_body = " ".join(body_lines).strip()
    hidden_markers = (
        "new message",
        "messages",
        "notification content hidden",
        "tap to view",
        "contents hidden",
    )
    preview_available = bool(raw_body) and raw_body.lower() not in hidden_markers
    if re.fullmatch(r"\d+\s+new\s+messages?", raw_body.lower()):
        preview_available = False

    preview_text = raw_body if preview_available else ""
    chat_title = group_name if is_group and group_name else sender_name
    sender_id = re.sub(r"\s+", "_", (group_name or sender_name).strip().lower())

    return WhatsAppNotification(
        notification_id=str(notif_id),
        sender_name=sender_name,
        sender_id=sender_id or f"unknown_{notif_id}",
        chat_title=chat_title,
        is_group=is_group,
        preview_text=preview_text,
        preview_available=preview_available,
        received_at=ts,
        group_name=group_name,
    )


class WinRTNotificationBackend:
    """
    Official Windows 10/11 OS Notification Listener backend via WinRT `UserNotificationListener`.
    """

    async def check_permission(self) -> tuple[bool, str]:
        try:
            import winsdk.windows.ui.notifications.management as mgmt
            listener = mgmt.UserNotificationListener.current
            status = await listener.request_access_async()
            if status == mgmt.UserNotificationListenerAccessStatus.ALLOWED:
                return True, "granted"
            if status == mgmt.UserNotificationListenerAccessStatus.DENIED:
                return False, "Windows notification listener access denied (enable in Privacy > Notifications)."
            return False, f"Windows notification listener access status={status}"
        except ImportError:
            return False, "winsdk notification API not available"
        except Exception as exc:
            return False, f"WinRT notification check failed: {exc}"

    async def fetch_whatsapp_notifications(self) -> list[WhatsAppNotification]:
        import winsdk.windows.ui.notifications as notif
        import winsdk.windows.ui.notifications.management as mgmt

        listener = mgmt.UserNotificationListener.current
        status = await listener.request_access_async()
        if status != mgmt.UserNotificationListenerAccessStatus.ALLOWED:
            raise PermissionError(f"Notification listener access not allowed (status={status})")

        items = await listener.get_notifications_async(notif.NotificationKinds.TOAST)
        results: list[WhatsAppNotification] = []
        for item in items:
            try:
                app_info = item.app_info
                disp = (app_info.display_info.display_name if app_info and app_info.display_info else "") or ""
                aumid = (getattr(app_info, "app_user_model_id", "") if app_info else "") or ""
                if "whatsapp" not in disp.lower() and "whatsapp" not in aumid.lower():
                    continue

                texts: list[str] = []
                if item.notification and item.notification.visual:
                    binding = item.notification.visual.get_binding(notif.KnownNotificationBindings.toast_generic)
                    if binding:
                        texts = [el.text for el in binding.get_text_elements() if getattr(el, "text", None)]

                created = getattr(item, "creation_time", None)
                if not isinstance(created, datetime):
                    created = _utc_now()
                elif created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)

                parsed = parse_whatsapp_toast_texts(texts, notif_id=str(item.id), received_at=created)
                if parsed is not None:
                    results.append(parsed)
            except Exception as exc:
                logger.debug("Skipping malformed toast notification: %s", exc)

        results.sort(key=lambda n: n.received_at)
        return results


class WhatsAppNotificationListener:
    """
    Detects incoming WhatsApp notifications reliably with strict deduplication
    and pre-activation baseline filtering so old unread notifications are ignored.
    """

    def __init__(
        self,
        backend: Any | None = None,
        *,
        max_seen: int = 500,
    ):
        self.backend = backend or WinRTNotificationBackend()
        self._max_seen = max_seen
        self._seen_ids: OrderedDict[str, float] = OrderedDict()
        self._seen_fingerprints: OrderedDict[str, float] = OrderedDict()
        self._baseline_time: datetime | None = None
        self.last_error: str = ""
        self.permission_ok: bool = False

    def mark_activation_baseline(self, baseline_time: datetime | None = None) -> None:
        self._baseline_time = baseline_time or _utc_now()

    def clear_dedup_cache(self) -> None:
        self._seen_ids.clear()
        self._seen_fingerprints.clear()

    def _remember(self, notif: WhatsAppNotification) -> None:
        now_m = asyncio.get_running_loop().time() if _has_running_loop() else 0.0
        self._seen_ids[notif.notification_id] = now_m
        self._seen_fingerprints[notif.fingerprint] = now_m
        while len(self._seen_ids) > self._max_seen:
            self._seen_ids.popitem(last=False)
        while len(self._seen_fingerprints) > self._max_seen:
            self._seen_fingerprints.popitem(last=False)

    def is_duplicate(self, notif: WhatsAppNotification) -> bool:
        return notif.notification_id in self._seen_ids or notif.fingerprint in self._seen_fingerprints

    async def check_connection_and_permissions(self) -> tuple[bool, str]:
        perm_ok, perm_detail = await self.backend.check_permission()
        self.permission_ok = perm_ok
        if not perm_ok:
            self.last_error = perm_detail
            return False, perm_detail

        try:
            from whatsapp_tools import is_whatsapp_desktop_installed
            installed = await asyncio.to_thread(is_whatsapp_desktop_installed)
        except Exception:
            installed = False

        cfg = WhatsAppConfig.from_env()
        cloud_configured = bool(cfg.cloud_api_token and cfg.cloud_phone_number_id)

        if not installed and not cloud_configured:
            msg = "WhatsApp Desktop is not installed and Meta WhatsApp Cloud API credentials are not configured."
            self.last_error = msg
            return False, msg

        self.last_error = ""
        provider_label = "Windows Notification Listener + WhatsApp Desktop" if installed else "Windows Listener + Cloud API"
        return True, f"connected ({provider_label})"

    async def poll_new_notifications(self, *, include_pre_activation: bool = False) -> list[WhatsAppNotification]:
        try:
            raw_list = await self.backend.fetch_whatsapp_notifications()
            self.last_error = ""
            self.permission_ok = True
        except Exception as exc:
            self.last_error = str(exc)
            raise

        new_items: list[WhatsAppNotification] = []
        for item in raw_list:
            if self.is_duplicate(item):
                continue
            self._remember(item)

            if self._baseline_time is not None and item.received_at < self._baseline_time:
                item.is_pre_activation = True
                if not include_pre_activation:
                    logger.info(
                        "[WA_LISTENER] Skipping pre-activation unread notification id=%s sender=%s",
                        item.notification_id,
                        item.sender_name,
                    )
                    continue

            new_items.append(item)

        if new_items:
            logger.info("[WA_LISTENER] Detected %d new WhatsApp notification(s).", len(new_items))
        return new_items


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


class WhatsAppMessageSender:
    """
    Independent WhatsApp message dispatch provider distinguishing:
    text_generated -> chat_verified -> text_entered -> send_triggered -> sent_verified / uncertain / failed.
    """

    def __init__(self, *, allow_cloud_api: bool = True):
        self.allow_cloud_api = allow_cloud_api
        self._sent_reply_keys: set[str] = set()
        self.last_dispatch_at: str = ""
        self.last_error: str = ""

    def reset_dedup(self) -> None:
        self._sent_reply_keys.clear()

    async def check_sending_adapter_ready(self) -> tuple[bool, str]:
        """Verifies real readiness of at least one WhatsApp sending backend."""
        cfg = WhatsAppConfig.from_env()
        if self.allow_cloud_api and cfg.cloud_api_token and cfg.cloud_phone_number_id:
            return True, "READY (Meta WhatsApp Cloud API)"
        try:
            import whatsapp_tools as wt
            installed = await asyncio.to_thread(wt.is_whatsapp_desktop_installed)
            if not installed:
                return False, "NOT_READY (WhatsApp Desktop not installed and Cloud API not configured)"
            hwnd = await asyncio.to_thread(wt._find_whatsapp_hwnd)
            if hwnd:
                return True, "READY (WhatsApp Desktop window active)"
            return True, "READY (WhatsApp Desktop installed; will launch/focus on send)"
        except Exception as exc:
            return False, f"NOT_READY ({exc})"

    async def send(
        self,
        recipient: str,
        message_text: str,
        *,
        idempotency_key: str = "",
        is_group: bool = False,
        group_auto_reply_allowed: bool = False,
    ) -> DispatchResult:
        if not recipient or not recipient.strip():
            return DispatchResult(
                status="failed",
                recipient=recipient,
                backend="none",
                failure_reason="Recipient is empty.",
            )
        if not message_text or not message_text.strip():
            return DispatchResult(
                status="failed",
                recipient=recipient,
                backend="none",
                failure_reason="Message body is empty.",
            )
        if is_group and not group_auto_reply_allowed:
            return DispatchResult(
                status="blocked",
                recipient=recipient,
                backend="policy_guard",
                failure_reason="Group auto-reply is disabled by policy.",
            )

        if idempotency_key and idempotency_key in self._sent_reply_keys:
            return DispatchResult(
                status="blocked",
                recipient=recipient,
                backend="idempotency_guard",
                failure_reason=f"Duplicate dispatch prevented for key '{idempotency_key}'.",
            )

        cfg = WhatsAppConfig.from_env()
        cleaned_recipient = recipient.strip()

        # Optional official Meta WhatsApp Cloud API path when configured and recipient is phone/WaID
        if (
            self.allow_cloud_api
            and cfg.cloud_api_token
            and cfg.cloud_phone_number_id
            and re.fullmatch(r"\+?\d{7,15}", cleaned_recipient)
        ):
            res = await asyncio.to_thread(
                self._send_via_cloud_api,
                cleaned_recipient,
                message_text,
                cfg.cloud_api_token,
                cfg.cloud_phone_number_id,
            )
            if res.status == "sent_verified" and idempotency_key:
                self._sent_reply_keys.add(idempotency_key)
                self.last_dispatch_at = _utc_now().isoformat()
            elif res.failure_reason:
                self.last_error = res.failure_reason
            return res

        # Local personal WhatsApp Desktop path (strict foreground + pre-send chat match + post-send verify)
        res = await asyncio.to_thread(self._send_via_whatsapp_desktop, cleaned_recipient, message_text)
        if res.status in {"sent_verified", "uncertain"} and idempotency_key:
            # Record key even on uncertain delivery so we NEVER blindly double-send!
            self._sent_reply_keys.add(idempotency_key)
        if res.status == "sent_verified":
            self.last_dispatch_at = _utc_now().isoformat()
        elif res.failure_reason:
            self.last_error = res.failure_reason
        return res

    @staticmethod
    def _send_via_cloud_api(recipient_phone: str, text: str, token: str, phone_id: str) -> DispatchResult:
        url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = {
            "messaging_product": "whatsapp",
            "to": recipient_phone.lstrip("+"),
            "type": "text",
            "text": {"body": text},
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=12)
            data = resp.json() if resp.content else {}
            if resp.status_code in (200, 201) and isinstance(data, dict) and data.get("messages"):
                msg_id = str(data["messages"][0].get("id") or "")
                return DispatchResult(
                    status="sent_verified",
                    recipient=recipient_phone,
                    backend="whatsapp_cloud_api",
                    text_entered=True,
                    send_triggered=True,
                    dispatched_verified=True,
                    message_id=msg_id,
                    verification_evidence=f"cloud_api_message_id={msg_id}",
                )
            return DispatchResult(
                status="failed",
                recipient=recipient_phone,
                backend="whatsapp_cloud_api",
                failure_reason=f"Cloud API HTTP {resp.status_code}",
            )
        except Exception as exc:
            return DispatchResult(
                status="uncertain",
                recipient=recipient_phone,
                backend="whatsapp_cloud_api",
                send_triggered=True,
                failure_reason=f"Cloud API network error after request initiation: {exc}",
            )

    @staticmethod
    def _send_via_whatsapp_desktop(recipient: str, text: str) -> DispatchResult:
        import time
        import pyautogui
        import whatsapp_tools as wt
        from typing_utils import human_like_type

        resolved_name, err = wt.resolve_contact_name(recipient)
        if not resolved_name:
            logger.warning("[WA_SEND] Contact resolution failed for '%s': %s", recipient, err)
            return DispatchResult(
                status="failed",
                recipient=recipient,
                backend="whatsapp_desktop",
                failure_reason=err or "Could not resolve unique recipient.",
            )

        logger.info("[WA_SEND] target_resolved='%s'; acquiring WhatsApp Desktop focus...", resolved_name)
        if not wt._focus_whatsapp():
            logger.warning("[WA_SEND] Could not focus WhatsApp Desktop for '%s'.", resolved_name)
            return DispatchResult(
                status="failed",
                recipient=resolved_name,
                backend="whatsapp_desktop",
                failure_reason="WhatsApp Desktop unavailable or could not acquire verified foreground focus.",
            )

        if not wt._search_and_open_chat(resolved_name):
            logger.warning("[WA_SEND] Search/open chat failed for '%s'.", resolved_name)
            return DispatchResult(
                status="failed",
                recipient=resolved_name,
                backend="whatsapp_desktop",
                failure_reason=f"Could not open chat for '{resolved_name}'.",
            )

        # Verify target chat BEFORE typing or sending so we never message the wrong person!
        if not wt._verify_whatsapp_chat(resolved_name):
            logger.warning("[WA_SEND] Pre-send recipient verification blocked for '%s'.", resolved_name)
            return DispatchResult(
                status="blocked",
                recipient=resolved_name,
                backend="whatsapp_desktop",
                failure_reason=f"Pre-send verification failed: active WhatsApp chat could not be confirmed for '{resolved_name}'. Aborted without sending.",
            )

        try:
            wt._guard_failsafe()
            human_like_type(text)
            time.sleep(wt.WAIT_TINY)
            pyautogui.press("enter")
            time.sleep(wt.WAIT_SHORT)
            logger.info("[WA_SEND] text_entered & send_triggered for '%s' (%s).", resolved_name, _redact_preview(text))
        except Exception as exc:
            logger.error("[WA_SEND] Exception during send for '%s': %s", resolved_name, exc)
            return DispatchResult(
                status="uncertain",
                recipient=resolved_name,
                backend="whatsapp_desktop",
                text_entered=True,
                send_triggered=True,
                failure_reason=f"Dispatch interrupted during send: {exc}",
            )

        if wt._verify_whatsapp_chat(resolved_name):
            logger.info("[WA_SEND] sent_verified for '%s'.", resolved_name)
            return DispatchResult(
                status="sent_verified",
                recipient=resolved_name,
                backend="whatsapp_desktop",
                text_entered=True,
                send_triggered=True,
                dispatched_verified=True,
                verification_evidence=f"desktop_chat_verified={resolved_name}",
            )

        return DispatchResult(
            status="uncertain",
            recipient=resolved_name,
            backend="whatsapp_desktop",
            text_entered=True,
            send_triggered=True,
            dispatched_verified=False,
            failure_reason="Send key pressed, but post-send chat title verification did not confirm target.",
        )
