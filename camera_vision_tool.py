"""
Autonomous Live Camera Vision Tool for Cynthia AI Assistant.
Exposes real-world visual perception through the connected camera as an independent tool
module integrated cleanly with LiveKit's tool-calling architecture.

Key Design Principles:
1. Autonomous Selection: Clear tool schema + contextual intent evaluator so Cynthia decides
   when visual information is needed WITHOUT requiring explicit "open camera" commands.
2. Privacy-First: Requires explicit user camera permission, enforces enable/disable controls,
   emits clear active/inactive status indicators, never writes raw images to disk.
3. Session Visual Context: Supports natural follow-up questions ("What color is the bottle?")
   using recent scene summaries when fresh, or re-captures when details are missing/stale.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

from livekit.agents import function_tool

from services.live_camera import (
    CameraHardwareError,
    CameraPrivacyError,
    LiveCameraService,
    VisualObservation,
    live_camera_service,
)

logger = logging.getLogger("camera_vision_tool")
logger.setLevel(logging.INFO)


def evaluate_visual_intent(
    query: str,
    recent_obs: Optional[VisualObservation] = None,
    ttl_seconds: float = 20.0,
) -> Dict[str, Any]:
    """
    Context-aware visual reasoning helper (not a brittle keyword gate).
    Helps distinguish:
    - Whether the query is about general knowledge / computer screen vs physical surroundings
    - Whether OCR/text reading vs object/scene inspection is needed
    - Whether an immediate follow-up can reuse fresh visual context or needs a fresh frame
    """
    text = (query or "").strip()
    low = text.lower()

    # Detect follow-up deictic / possessive / attribute references when recent visual context exists
    has_recent = recent_obs is not None and recent_obs.age_seconds() <= ttl_seconds
    follow_up_cues = (
        r"\b(it|its|that|this one|the bottle|the paper|the book|the mug|the cup|that object|"
        r"what color|which color|uska colour|uska color|kiska hai|kya likha hai uspar|"
        r"uska naam|wo kya tha|close to|next to|left|right)\b"
    )
    is_follow_up_phrase = bool(re.search(follow_up_cues, low))
    asks_fresh_state = bool(
        re.search(r"\b(now|abhi|again|dobara|changed|moved|hata|nikala|naya|new)\b", low)
    )

    # Check if recent visual observation already contains sufficient answer cues (e.g. colors/text)
    can_reuse_recent = False
    if has_recent and is_follow_up_phrase and not asks_fresh_state and recent_obs is not None:
        recent_corpus = " ".join([
            recent_obs.scene_description,
            recent_obs.object_descriptions,
            recent_obs.colors_and_characteristics,
            " ".join(recent_obs.main_objects),
        ]).lower()
        noun_match = re.search(r"\bthe\s+(bottle|paper|book|mug|cup|phone|object)\b", low)
        referenced_entity_present = (noun_match.group(1) in recent_corpus) if noun_match else True

        if referenced_entity_present:
            if any(tok in low for tok in ("color", "colour", "rang")) and recent_obs.colors_and_characteristics:
                can_reuse_recent = True
            elif any(tok in low for tok in ("text", "read", "likha", "written")) and (
                recent_obs.visible_text and recent_obs.visible_text.lower() not in ("none", "n/a")
            ):
                can_reuse_recent = True
            elif any(tok in low for tok in ("where", "kahan", "side", "left", "right")) and recent_obs.spatial_relationships:
                can_reuse_recent = True
            elif len(recent_obs.scene_description) > 15 and not recent_obs.quality_warnings:
                can_reuse_recent = True

    # Detect OCR / text reading goal vs object identification goal
    is_text_goal = bool(
        re.search(
            r"\b(read|text|written|paper|note|page|book|label|letter|sign|board|whiteboard|"
            r"handwriting|document|receipt|kya likha|padh|padho|likha hai)\b",
            low,
        )
    )
    is_object_goal = bool(
        re.search(
            r"\b(object|holding|desk|table|room|bottle|cup|phone|what is this|ye kya hai|"
            r"mere haath|samne|in front|used for|identify)\b",
            low,
        )
    )

    # Non-visual / computer-screen exclusions (advisory metadata; LLM decides final tool call)
    is_screen_query = bool(re.search(r"\b(on my screen|my monitor|browser tab|vs code|terminal|window)\b", low))
    is_general_knowledge = bool(
        re.search(
            r"^(what is the capital of|explain |define |who invented |how does .* work|"
            r"write a python|solve \d)",
            low,
        )
    ) and not is_object_goal and not is_text_goal

    recommended_mode = "read_text" if is_text_goal else ("object_focus" if is_object_goal else "auto")

    return {
        "needs_physical_camera": (not is_screen_query and not is_general_knowledge),
        "recommended_mode": recommended_mode,
        "has_fresh_recent_context": has_recent,
        "can_reuse_recent": can_reuse_recent,
        "reason": (
            "Follow-up references recent visual scene"
            if can_reuse_recent
            else (
                "Screen-focused query belongs to screen vision"
                if is_screen_query
                else (
                    "General knowledge query does not require camera"
                    if is_general_knowledge
                    else "Physical real-world visual perception required"
                )
            )
        ),
    }


def _format_observation_output(obs: VisualObservation, reused_context: bool) -> str:
    source_tag = (
        f"Recent Session Context ({obs.age_seconds():.1f}s ago, Device #{obs.device_index})"
        if reused_context
        else f"Fresh Camera Capture (Device #{obs.device_index} at {obs.formatted_time})"
    )
    return (
        f"📷 [CAMERA VISION — {source_tag}]\n"
        f"{obs.to_compact_summary()}"
    )


def _format_permission_guidance(err: CameraPrivacyError, status: Dict[str, Any]) -> str:
    if err.code == "PERMISSION_REQUIRED":
        return (
            "🔒 [PERMISSION_REQUIRED] Camera access abhi authorized nahi hai. "
            "Boss se politely poochhein: 'Boss, isko dekhne ke liye mujhe aapke camera ki permission chahiye — "
            "kya main ek baar camera use kar loon?' Jab wo haan bolein, tab `set_camera_permission(granted=True)` call karein."
        )
    if err.code == "PERMISSION_DENIED":
        return (
            "🔒 [PERMISSION_DENIED] Camera permission currently denied hai. "
            "Main aapki privacy settings ke bina camera open nahi karungi. "
            "Jab aap allow karna chahein, bas boliye 'camera allow karo'."
        )
    return (
        f"🔒 [{err.code}] Camera vision abhi disabled hai (enabled={status.get('enabled')}). "
        "Enable karne ke liye boliye 'camera enable karo'."
    )


async def _run_vision_query(
    service: LiveCameraService,
    query: str,
    mode: str = "auto",
    device_index: Optional[int] = None,
    force_fresh: bool = False,
) -> str:
    try:
        service.ensure_authorized()
    except CameraPrivacyError as err:
        return _format_permission_guidance(err, service.get_status_snapshot())

    recent = service.visual_context.latest()
    intent = evaluate_visual_intent(
        query,
        recent_obs=recent,
        ttl_seconds=service.config.visual_context_ttl_seconds,
    )
    effective_mode = mode if mode != "auto" else intent["recommended_mode"]
    allow_recent = bool((not force_fresh) and intent["can_reuse_recent"])

    try:
        obs, reused = await service.capture_and_analyze(
            query=query,
            mode=effective_mode,
            device_index=device_index,
            allow_recent_context=allow_recent,
        )
        return _format_observation_output(obs, reused_context=reused)
    except CameraPrivacyError as err:
        return _format_permission_guidance(err, service.get_status_snapshot())
    except (CameraHardwareError, RuntimeError, Exception) as err:
        logger.warning(f"Camera vision error: {err}")
        return f"❌ {service.format_error_message(err)}"


@function_tool
async def autonomous_camera_vision(
    query: str,
    operation: str = "auto",
    device_index: Optional[int] = None,
    force_fresh: bool = False,
) -> str:
    """
    AUTONOMOUS REAL-WORLD CAMERA VISION TOOL.
    Use this AUTOMATICALLY whenever the user asks a question that requires seeing the physical
    world through the device camera — even if the user does NOT say "open camera" or "use vision".

    When to invoke automatically:
    - Object identification: "What is this?", "What object is lying in front of me?", "Tell me what I am holding and what it's used for."
    - Scene & desk checks: "Is there a bottle on my desk?", "What is behind me?", "Describe my surroundings."
    - Physical text / OCR: "What is written on this paper?", "Read the text in front of me.", "Read this label/book."
    - Visual follow-up Q&A: "What color is the bottle?", "Read the second line on that page." (set force_fresh=False to reuse fresh context or force_fresh=True if changed).

    When NOT to invoke:
    - General knowledge ("Explain machine learning", "What's the capital of Japan?").
    - Computer screen contents ("What is on my screen?", "Read terminal error") -> use `analyze_screen` / `read_screen_text`.
    - Specifically inspecting Dev's mood, tiredness, or outfit -> use `look_at_boss`.

    Parameters:
    - query: The user's visual question or what to inspect in front of the camera.
    - operation: "auto" (default on-demand capture/context-aware Q&A), "read_text", "analyze",
                 "check", "start_observation", "stop_observation", "status".
    - device_index: Optional integer camera index when user selects a specific camera (None = auto).
    - force_fresh: Set True when user implies scene/object changed now and needs a brand-new frame.
    """
    op = (operation or "auto").strip().lower()

    if op in ("check", "availability"):
        return await _check_camera_availability_impl(live_camera_service)
    if op in ("status",):
        st = live_camera_service.get_status_snapshot()
        return (
            f"📷 Camera Status: enabled={st['enabled']}, permission={st['permission_status']}, "
            f"active={st['camera_active']}, live_observing={st['live_observing']}, "
            f"recent_context_age={st['recent_visual_context_age_seconds']}s"
        )
    if op in ("start_observation", "start_live", "observe"):
        return await _start_visual_observation_impl(
            live_camera_service,
            interval_seconds=live_camera_service.config.frame_interval_seconds,
            max_duration_seconds=live_camera_service.config.max_observation_seconds,
            device_index=device_index,
        )
    if op in ("stop_observation", "stop_live", "stop"):
        return await _stop_visual_observation_impl(live_camera_service)
    if op == "capture":
        return await _capture_camera_frame_impl(live_camera_service, device_index=device_index)

    mode = "read_text" if op in ("read_text", "ocr") else ("auto" if op in ("auto", "analyze", "follow_up") else "auto")
    return await _run_vision_query(
        live_camera_service,
        query=query,
        mode=mode,
        device_index=device_index,
        force_fresh=force_fresh,
    )


async def _check_camera_availability_impl(service: LiveCameraService) -> str:
    import asyncio
    status = service.get_status_snapshot()
    try:
        loop = asyncio.get_running_loop()
        devices = await loop.run_in_executor(None, service.detect_cameras)
    except Exception as e:
        devices = []
        logger.debug(f"Camera detection error: {e}")

    if not status["cv2_installed"]:
        return "❌ OpenCV (`opencv-python`) install nahi hai, isliye camera access available nahi hai."

    if not devices:
        return (
            f"📷 Koi connected camera detect nahi hua. "
            f"(enabled={status['enabled']}, permission={status['permission_status']})"
        )

    dev_list = ", ".join(
        f"[{d.index}] {d.name}" + (f" ({d.resolution[0]}x{d.resolution[1]})" if d.resolution else "")
        for d in devices
    )
    return (
        f"📷 Available Camera(s): {dev_list}\n"
        f"Status: enabled={status['enabled']}, permission={status['permission_status']}, "
        f"camera_active={status['camera_active']}, live_observing={status['live_observing']}"
    )


async def _capture_camera_frame_impl(
    service: LiveCameraService,
    device_index: Optional[int] = None,
) -> str:
    try:
        frame = await service.capture_frame(device_index=device_index)
    except CameraPrivacyError as err:
        return _format_permission_guidance(err, service.get_status_snapshot())
    except Exception as err:
        return f"❌ {service.format_error_message(err)}"

    warn_str = f" | Warnings: {', '.join(frame.quality.warnings)}" if frame.quality.warnings else ""
    return (
        f"📸 Camera frame captured in memory (Device #{frame.device_index}, "
        f"{frame.width}x{frame.height}, {len(frame.image_bytes)} bytes, "
        f"brightness={frame.quality.mean_brightness}, blur={frame.quality.blur_score}{warn_str}). "
        f"Raw image not saved to disk."
    )


async def _start_visual_observation_impl(
    service: LiveCameraService,
    interval_seconds: float = 1.0,
    max_duration_seconds: int = 30,
    device_index: Optional[int] = None,
    show_preview: bool = False,
) -> str:
    try:
        res = await service.start_observation(
            interval_seconds=interval_seconds,
            max_duration_seconds=max_duration_seconds,
            device_index=device_index,
            show_preview=show_preview,
        )
    except CameraPrivacyError as err:
        return _format_permission_guidance(err, service.get_status_snapshot())
    except Exception as err:
        return f"❌ {service.format_error_message(err)}"

    if res.get("already_running"):
        return f"🔴 Live camera observation pehle se Device #{res['device_index']} par active hai."
    return (
        f"🔴 Live camera observation started on Device #{res['device_index']} "
        f"(interval={res['interval_seconds']}s, auto-stop after {res['max_duration_seconds']}s). "
        f"Aap jab chahein 'stop camera' bol kar turant band kar sakte hain."
    )


async def _stop_visual_observation_impl(service: LiveCameraService) -> str:
    res = await service.stop_observation()
    if res.get("was_running"):
        return "⚪ Live camera observation turant band kar diya gaya hai aur camera release ho gaya hai."
    return "⚪ Camera pehle se inactive hai."


@function_tool
async def check_camera_availability() -> str:
    """
    Checks connected cameras, camera permission status, and whether live observation is currently active.
    Does not transmit or save any image data.
    """
    return await _check_camera_availability_impl(live_camera_service)


@function_tool
async def capture_camera_frame(device_index: Optional[int] = None) -> str:
    """
    Captures and validates a single frame in memory from an authorized camera and releases hardware immediately.
    Never saves raw images to disk. Requires explicit user camera permission.
    """
    return await _capture_camera_frame_impl(live_camera_service, device_index=device_index)


@function_tool
async def analyze_current_view(
    query: str = "Describe what is currently visible in front of the camera.",
    read_text: bool = False,
    device_index: Optional[int] = None,
) -> str:
    """
    Explicitly captures a fresh authorized camera frame and runs structured real-world visual or OCR analysis.
    """
    mode = "read_text" if read_text else "auto"
    return await _run_vision_query(
        live_camera_service,
        query=query,
        mode=mode,
        device_index=device_index,
        force_fresh=True,
    )


@function_tool
async def start_visual_observation(
    interval_seconds: float = 1.0,
    max_duration_seconds: int = 30,
    device_index: Optional[int] = None,
    show_preview: bool = False,
) -> str:
    """
    Starts a bounded, short-lived live visual observation session with controlled frame sampling.
    Requires explicit camera permission and automatically releases the camera after max_duration_seconds.
    """
    return await _start_visual_observation_impl(
        live_camera_service,
        interval_seconds=interval_seconds,
        max_duration_seconds=max_duration_seconds,
        device_index=device_index,
        show_preview=show_preview,
    )


@function_tool
async def stop_visual_observation() -> str:
    """
    Immediately stops any running live visual observation session, releases camera hardware,
    and clears transient live frames from memory.
    """
    return await _stop_visual_observation_impl(live_camera_service)


@function_tool
async def set_camera_permission(granted: bool, enabled: bool = True) -> str:
    """
    Updates user camera privacy settings when Dev explicitly grants, denies, enables, or disables camera access.
    Call this ONLY in direct response to Dev explicitly granting or revoking camera permission
    (e.g., 'Haan camera allow karo', 'Yes you can use the camera', 'Disable camera', 'Camera permission band karo').
    """
    snapshot = live_camera_service.set_permission(granted=granted, enabled=enabled)
    if snapshot["authorized"]:
        return "🔓 Camera permission granted! Ab main zaroorat padne par real-world vision use kar sakti hoon."
    if not snapshot["enabled"]:
        return "🔒 Camera vision disabled by user. Camera ab bilkul inaccessible hai."
    return "🔒 Camera permission denied. Main bina permission ke camera bilkul activate nahi karungi."


async def stop_camera_on_shutdown() -> None:
    """Called during assistant shutdown to guarantee camera release."""
    try:
        await live_camera_service.stop_observation(clear_visual_context=True)
    except Exception as e:
        logger.debug(f"Camera shutdown cleanup ignored: {e}")
