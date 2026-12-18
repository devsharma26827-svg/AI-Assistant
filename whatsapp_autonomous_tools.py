"""
LiveKit Function Tools for Cynthia AI WhatsApp Autonomous Receptionist & Conversation Manager.

Registers all 12 mandatory tools cleanly without modifying or replacing Cynthia's
pre-existing manual WhatsApp Desktop tools (`whatsapp_tools.py`).
"""
from __future__ import annotations

import logging
from livekit.agents import function_tool
from tool_serializer import serialized_tool
from services.whatsapp_receptionist import (
    ConversationSummaryGenerator,
    SafetyAndPermissionController,
    whatsapp_agent,
)

logger = logging.getLogger("whatsapp_autonomous_tools")
logger.setLevel(logging.INFO)


@function_tool
async def whatsapp_get_status() -> str:
    """
    Checks live WhatsApp connection, Windows notification permissions, monitoring status,
    auto-reply state (OFF/STARTING/AUTO_REPLY_ON/PAUSED/BLOCKED/ERROR), sending adapter readiness,
    pending/active conversations, last successful dispatch timestamp, and any listener error.
    """
    st = await whatsapp_agent.status_dict()
    return (
        f"WhatsApp Autonomous Status:\n"
        f"- WhatsApp Notification Monitoring: {st['monitoring_status']} (policy={st['notification_policy']})\n"
        f"- WhatsApp Auto-Reply: {st['auto_reply_state']} (group_auto_reply={st['group_auto_reply']})\n"
        f"- WhatsApp Sending Adapter: {st['sending_adapter_status']} ({st['sending_adapter_detail']})\n"
        f"- Pending/Active Conversations: {st['pending_or_active_conversations']} (approvals={st['pending_approvals']}, total={st['recent_conversations']})\n"
        f"- Connection: {'Connected' if st['connection_ok'] else 'Disconnected'} ({st['connection_detail']})\n"
        f"- Last Verified Dispatch: {st['last_successful_dispatch']}\n"
        f"- Last Listener/Send Error: {st['last_listener_error']}"
    )


@function_tool
async def whatsapp_get_notifications(limit: int = 10, poll_now: bool = True) -> str:
    """
    Retrieves newly detected WhatsApp notifications (sender, group/individual, and preview).
    Honors privacy rules: never invents previews when notification content is hidden.
    """
    if poll_now:
        try:
            await whatsapp_agent.poll_and_process_once()
        except Exception as exc:
            return f"❌ WhatsApp notifications fetch nahi ho payi: {exc}"

    items = whatsapp_agent.store.notifications_log[-max(1, limit):]
    if not items:
        return "Boss, abhi koi nayi WhatsApp notification detect nahi hui hai."

    lines = []
    for n in reversed(items):
        tag = "[Important] " if n.get("important") else ""
        grp = f" (Group: {n['chat_title']})" if n.get("is_group") else ""
        preview = f": '{n['preview_text']}'" if n.get("preview_available") else " (preview hidden)"
        lines.append(f"- {tag}{n['sender_name']}{grp}{preview} [{n['received_at']}]")
    return "Recent WhatsApp Notifications:\n" + "\n".join(lines)


@function_tool
async def whatsapp_get_message_details(sender_name: str) -> str:
    """
    Retrieves available incoming message details and notification history for a specific sender.
    """
    rec = whatsapp_agent.store.find_by_name(sender_name)
    if not rec:
        return f"Boss, '{sender_name}' ka koi recorded WhatsApp message nahi mila."
    incoming = [m for m in rec.messages if m.role == "incoming"]
    if not incoming:
        return f"Boss, '{rec.display_name}' ke liye abhi koi readable message preview record nahi hua hai."
    lines = [f"- [{m.timestamp}] {m.text}" for m in incoming[-10:]]
    return f"Messages from {rec.display_name}:\n" + "\n".join(lines)


@function_tool
@serialized_tool("whatsapp_auto_reply_enable")
async def whatsapp_auto_reply_enable(owner_authorized: bool = True, step: int = 1, total_steps: int = 1) -> str:
    """
    Enables Cynthia's autonomous WhatsApp receptionist / auto-reply mode after explicit
    owner activation ('Cynthia, WhatsApp auto reply on kar do', 'behalf par handle karna').
    Verifies WhatsApp connection and notification permissions first.
    """
    res = await whatsapp_agent.enable_auto_reply(owner_authorized=owner_authorized)
    return res["message"]


@function_tool
@serialized_tool("whatsapp_auto_reply_disable")
async def whatsapp_auto_reply_disable(emergency_stop: bool = False, step: int = 1, total_steps: int = 1) -> str:
    """
    Immediately stops autonomous WhatsApp replies ('WhatsApp auto reply off kar do',
    'ab kisi ko reply mat karna', or 'Main wapas aa gaya hoon, band kar do').
    """
    res = whatsapp_agent.disable_auto_reply(emergency=emergency_stop)
    return res["message"]


@function_tool
@serialized_tool("whatsapp_emergency_stop")
async def whatsapp_emergency_stop(step: int = 1, total_steps: int = 1) -> str:
    """
    Emergency kill-switch for WhatsApp Auto-Reply. Immediately disables automatic
    WhatsApp replies and clears queued bursts while keeping Notification Monitoring alive.
    """
    res = whatsapp_agent.disable_auto_reply(emergency=True)
    return res["message"]


@function_tool
@serialized_tool("whatsapp_pause")
async def whatsapp_pause(step: int = 1, total_steps: int = 1) -> str:
    """Temporarily pauses automatic WhatsApp replies while keeping context intact."""
    res = whatsapp_agent.pause_auto_reply()
    return res["message"]


@function_tool
@serialized_tool("whatsapp_resume")
async def whatsapp_resume(owner_authorized: bool = True, step: int = 1, total_steps: int = 1) -> str:
    """Resumes a previously paused WhatsApp auto-reply session after owner authorization."""
    res = await whatsapp_agent.resume_auto_reply(owner_authorized=owner_authorized)
    return res["message"]


@function_tool
@serialized_tool("whatsapp_send_message")
async def whatsapp_send_message(
    recipient: str,
    message: str,
    owner_approved: bool = True,
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Sends an authorized WhatsApp reply through the verified dispatch engine,
    applying safety checks and verifying actual delivery state ('sent_verified' vs 'uncertain' vs 'failed').
    """
    safety = SafetyAndPermissionController.classify(
        message,
        require_approval_for_sensitive=not owner_approved,
    )
    if safety.requires_approval and not owner_approved:
        return f"[BLOCKED] Sensitive message ({safety.category}) requires explicit owner approval."

    dispatch = await whatsapp_agent.sender.send(recipient, message)
    rec = whatsapp_agent.store.get_or_create(recipient.lower().replace(" ", "_"), recipient)
    if dispatch.status == "sent_verified":
        from datetime import datetime, timezone
        from services.whatsapp_receptionist import MessageTurn
        rec.sent_replies.append(message)
        rec.add_turn(MessageTurn(
            role="cynthia",
            text=message,
            timestamp=datetime.now(timezone.utc).isoformat(),
            dispatch_status=dispatch.status,
        ))
        whatsapp_agent.store.save()
        return f"[SENT_VERIFIED] Message sent and verified to {dispatch.recipient} ({dispatch.verification_evidence})."

    rec.failed_or_uncertain_sends.append({
        "status": dispatch.status,
        "reason": dispatch.failure_reason,
    })
    whatsapp_agent.store.save()
    if dispatch.status == "uncertain":
        return f"[UNCERTAIN] Send triggered to {dispatch.recipient}, but confirmation failed ({dispatch.failure_reason}). Not resending automatically."
    return f"[{dispatch.status.upper()}] Could not send to {dispatch.recipient}: {dispatch.failure_reason}"


@function_tool
async def whatsapp_get_conversations() -> str:
    """
    Retrieves concise summaries of all recent WhatsApp conversations handled or detected.
    Use for queries like 'WhatsApp par kya conversations hui hain?' or 'kis kis ka message aaya tha?'.
    """
    return ConversationSummaryGenerator.build_activity_summary(whatsapp_agent.store)


@function_tool
async def whatsapp_get_conversation_details(sender_name: str) -> str:
    """
    Retrieves the complete conversation transcript, replies sent, pending questions,
    and approval notes for one specific contact (e.g. 'Rahul se kya baat hui?').
    """
    return ConversationSummaryGenerator.build_sender_detail(whatsapp_agent.store, sender_name)


@function_tool
async def whatsapp_get_pending_approvals() -> str:
    """
    Lists all WhatsApp requests (payments, OTPs, meeting confirmations, sensitive decisions)
    currently held for owner confirmation.
    """
    pending = [ap for ap in whatsapp_agent.store.approvals.values() if ap.status == "pending"]
    if not pending:
        return "Boss, abhi koi WhatsApp approval pending nahi hai."
    lines = [
        f"- [{ap.approval_id}] {ap.sender_name} ({ap.category}): '{ap.incoming_text[:100]}' — {ap.reason}"
        for ap in pending
    ]
    return "Pending WhatsApp Approvals:\n" + "\n".join(lines)


@function_tool
async def whatsapp_get_activity_report(clear_logs: bool = False) -> str:
    """
    Generates a full WhatsApp receptionist activity report (status + conversations + pending approvals).
    Pass clear_logs=True only if the owner explicitly asks to wipe stored conversation logs.
    """
    summary = ConversationSummaryGenerator.build_activity_summary(whatsapp_agent.store)
    st = await whatsapp_agent.status_dict()
    report = (
        f"WhatsApp Activity Report (state={st['auto_reply_state']}, "
        f"connection={'OK' if st['connection_ok'] else 'ERROR'}):\n{summary}"
    )
    if clear_logs:
        whatsapp_agent.store.clear_logs()
        report += "\n\n✅ Stored WhatsApp conversation logs cleared as requested."
    return report


@function_tool
@serialized_tool("whatsapp_set_notification_policy")
async def whatsapp_set_notification_policy(policy: str, step: int = 1, total_steps: int = 1) -> str:
    """
    Configures how Cynthia announces incoming WhatsApp messages:
    'all' (announce every message), 'important' (urgent/important only),
    'silent' (record quietly without speaking), or 'respect_meeting' (mute during meetings).
    """
    res = whatsapp_agent.set_notification_policy(policy)
    return res["message"]


@function_tool
async def whatsapp_teach_reply_style(incoming_sample: str, preferred_reply: str) -> str:
    """
    Teaches Cynthia an approved WhatsApp communication example in Dev's preferred style
    so her auto-replies stay natural and consistent while still identifying as Dev's AI assistant.
    """
    res = whatsapp_agent.responder.style_profile.add_sample(incoming_sample, preferred_reply)
    return res["message"]
