"""
Cynthia AI Assistant - Main LiveKit Voice Agent Entry Point.
Coordinates WebRTC voice streams, real-time input configuration (VAD), 
Gemini model execution, tool invocation, and memory synchronization.
"""
import os
import sys
import copy
import queue
import atexit
import asyncio
import logging
from logging.handlers import QueueHandler, QueueListener
import subprocess
from typing import Any
from dotenv import load_dotenv
from datetime import datetime
from prompts import INSTRUCTIONS_PROMPT, REPLY_PROMPT, PERSONALITY_PROFILE_PROMPT, build_agent_instructions
from mood_system import mood_manager, CynthiaMood
from study_guardian import study_guardian, study_mode_control
from proactive_manager import proactive_manager
from livekit import agents, rtc
from livekit.agents import AgentServer, AgentSession, Agent, room_io
from livekit.plugins import (
    google,
    noise_cancellation,
)
from gemini_key_manager import gemini_key_manager
import google.genai.types as genai_types

load_dotenv(".env.local", override=True)
gemini_key_manager.reload_keys()

# Pre-warm the SSL default context with a cached wrapper synchronously.
# This eliminates the 683ms "event loop blocked" stall at ssl.py create_default_context
# when the Gemini Realtime client initializes, caching both no-arg and certifi-specific contexts.
import ssl as _ssl
import threading as _threading
import certifi

_orig_create_default_context = _ssl.create_default_context
_ssl_cache = {}
_ssl_cache_lock = _threading.Lock()

def _make_ssl_cache_key(*args, **kwargs):
    try:
        kw_items = tuple(sorted((k, str(v)) for k, v in kwargs.items()))
        return (args, kw_items)
    except Exception:
        return None

def _cached_create_default_context(*args, **kwargs):
    key = _make_ssl_cache_key(*args, **kwargs)
    if key is not None and key in _ssl_cache:
        return _ssl_cache[key]
    with _ssl_cache_lock:
        if key is not None and key in _ssl_cache:
            return _ssl_cache[key]
        ctx = _orig_create_default_context(*args, **kwargs)
        if key is not None:
            _ssl_cache[key] = ctx
        return ctx

_ssl.create_default_context = _cached_create_default_context

def _warmup_ssl_sync():
    """Synchronously pre-warm SSL contexts so the event loop never stalls on TLS initialization."""
    try:
        _ssl.create_default_context()
        cafile = os.environ.get("SSL_CERT_FILE", certifi.where())
        capath = os.environ.get("SSL_CERT_DIR")
        _ssl.create_default_context(cafile=cafile, capath=capath)
    except Exception:
        pass

_warmup_ssl_sync()

ASSISTANT_NAME = os.getenv("ASSISTANT_NAME", "Cynthia")
ASSISTANT_VOICE = os.getenv("ASSISTANT_VOICE", "Aoede")
ASSISTANT_LANGUAGE = os.getenv("ASSISTANT_LANGUAGE", "").strip()
def _realtime_voice_options() -> dict[str, str]:
    opts = {"voice": ASSISTANT_VOICE}
    if ASSISTANT_LANGUAGE:
        opts["language"] = ASSISTANT_LANGUAGE
    return opts

# The Gemini Live/Realtime model. We pin this explicitly instead of relying
# on the plugin's built-in default: Google regularly retires dated preview
# Live models every few months (this is exactly what caused your
# "1008 policy violation: Requested entity was not found" crash — the old
# default, gemini-2.5-flash-native-audio-preview-12-2025, is no longer being
# served). gemini-3.8-live is the recommended model for Live API use cases.
# If Google renames/retires this one too in the future, you can switch it
# without touching code via .env.local:
#   GEMINI_LIVE_MODEL=whatever-the-new-model-is-called
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live").strip()

from livekit.plugins.google.realtime.realtime_api import RealtimeModel, RealtimeSession
from livekit.plugins.google import utils as _google_utils
from livekit.agents.voice.agent_session import (
    CloseReason,
    CloseEvent,
    UserInputTranscribedEvent,
    AgentStateChangedEvent,
)
from livekit.agents.voice.events import (
    ConversationItemAddedEvent,
    FunctionToolsExecutedEvent,
)
from livekit.agents import APIConnectionError, utils, llm
from services.terminal_transcript import terminal_transcript

# Pre-warm modules and Pydantic schemas synchronously BEFORE the asyncio loop starts
# to eliminate "event loop blocked" latency stalls on first connection.
try:
    import anyio._core._sockets
    import anyio.abc._eventloop
    genai_types.LiveConnectConfig()
    genai_types.FunctionDeclaration(name="warmup", description="warmup")
    genai_types.RealtimeInputConfig()
    genai_types.LiveClientContent()
except Exception:
    pass


class _AsyncSafeQueueHandler(QueueHandler):
    """QueueHandler that preserves log record fields/exc_info without blocking the event loop."""

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # Shallow-copy so downstream handler formatting happens on the listener thread,
        # never touching Rich/Windows console locks inside the asyncio loop.
        return copy.copy(record)


_LOG_LISTENER_LOCK = _threading.Lock()
_ACTIVE_LOG_LISTENER: QueueListener | None = None
_LOG_ATEXIT_REGISTERED = False


def _stop_active_log_listener() -> None:
    global _ACTIVE_LOG_LISTENER
    with _LOG_LISTENER_LOCK:
        if _ACTIVE_LOG_LISTENER is not None:
            try:
                _ACTIVE_LOG_LISTENER.stop()
            except Exception:
                pass
            _ACTIVE_LOG_LISTENER = None


def _is_plain_basicconfig_handler(handler: logging.Handler) -> bool:
    return (
        type(handler) is logging.StreamHandler
        and getattr(handler, "stream", None) is getattr(sys, "stderr", None)
        and handler.formatter is not None
        and "%(levelname)s:%(name)s:%(message)s" in str(getattr(handler.formatter, "_fmt", ""))
    )


def _is_test_capture_handler(handler: logging.Handler) -> bool:
    cls = type(handler)
    return cls.__module__.startswith("_pytest.") or "CaptureHandler" in cls.__name__


def _deduplicate_root_logging_handlers(async_queue: bool = True) -> None:
    """
    Ensures the root logger never emits duplicate lines when LiveKit attaches
    its own StreamHandler/RichHandler on top of an existing root handler, and
    offloads console/Rich formatting onto a background QueueListener so terminal
    rendering never blocks the asyncio event loop.
    """
    global _ACTIVE_LOG_LISTENER, _LOG_ATEXIT_REGISTERED

    root = logging.getLogger()

    with _LOG_LISTENER_LOCK:
        # Collect real handlers (unwrapping any existing _AsyncSafeQueueHandler so re-entry is idempotent)
        passthrough_handlers: list[logging.Handler] = []
        target_handlers: list[logging.Handler] = []

        for h in list(root.handlers):
            if isinstance(h, _AsyncSafeQueueHandler):
                if _ACTIVE_LOG_LISTENER is not None:
                    for inner in _ACTIVE_LOG_LISTENER.handlers:
                        if inner not in target_handlers:
                            target_handlers.append(inner)
            elif _is_test_capture_handler(h):
                passthrough_handlers.append(h)
            else:
                if h not in target_handlers:
                    target_handlers.append(h)

        if len(target_handlers) > 1:
            non_plain = [h for h in target_handlers if not _is_plain_basicconfig_handler(h)]
            target_handlers = [non_plain[-1]] if non_plain else [target_handlers[-1]]

        if async_queue and target_handlers:
            if _ACTIVE_LOG_LISTENER is not None:
                try:
                    _ACTIVE_LOG_LISTENER.stop()
                except Exception:
                    pass
                _ACTIVE_LOG_LISTENER = None

            log_queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
            q_handler = _AsyncSafeQueueHandler(log_queue)
            listener = QueueListener(log_queue, *target_handlers, respect_handler_level=True)
            listener.start()
            _ACTIVE_LOG_LISTENER = listener

            if not _LOG_ATEXIT_REGISTERED:
                atexit.register(_stop_active_log_listener)
                _LOG_ATEXIT_REGISTERED = True

            root.handlers[:] = [*passthrough_handlers, q_handler]
        else:
            root.handlers[:] = [*passthrough_handlers, *target_handlers]

    # Quiet down noisy HTTP libraries unless debug diagnostics are active
    if root.level > logging.DEBUG or root.level == logging.NOTSET:
        for noisy in ("httpx", "httpcore", "urllib3", "urllib3.connectionpool"):
            lg = logging.getLogger(noisy)
            if lg.level == logging.NOTSET:
                lg.setLevel(logging.WARNING)


_PREBUILT_TOOLS_CONFIG_CACHE: dict[tuple[Any, ...], Any] = {}
_PREBUILT_TOOLS_CACHE_LOCK = _threading.Lock()


def _tools_cache_key(tool_ctx: llm.ToolContext, behavior: Any) -> tuple[Any, ...]:
    fn_keys = tuple(sorted((name, id(fn)) for name, fn in tool_ctx.function_tools.items()))
    prov_keys = tuple((type(t).__qualname__, id(t)) for t in tool_ctx.provider_tools)
    return (fn_keys, prov_keys, behavior)


def _prewarm_tools_config_sync(tools: list[Any], behavior: Any = agents.NOT_GIVEN) -> None:
    try:
        tool_ctx = llm.ToolContext(tools)
        key = _tools_cache_key(tool_ctx, behavior)
        with _PREBUILT_TOOLS_CACHE_LOCK:
            if key in _PREBUILT_TOOLS_CONFIG_CACHE:
                return
        tools_config, _ = _google_utils.create_tools_config(
            tool_ctx,
            tool_behavior=behavior,
            use_parameters_json_schema=False,
        )
        with _PREBUILT_TOOLS_CACHE_LOCK:
            _PREBUILT_TOOLS_CONFIG_CACHE[key] = tools_config
    except Exception:
        pass


class ResilientRealtimeSession(RealtimeSession):
    """
    Subclassed RealtimeSession providing self-healing session resumption and
    offloaded tool-schema compilation:
    1. Resets stale _session_resumption_handle on retry to prevent 1011 -> 1008 rejection loops.
    2. Pre-builds and caches Gemini tool declarations off the event loop so connecting/reconnecting
       does not block the asyncio loop for 150-400ms.
    3. Signals connected status to model via _report_connection_acquired.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cached_tools_config: Any = None
        self._cached_tools_ref: Any = None
        self._cached_tools_behavior: Any = None

    async def _prebuild_tools_config(self, tool_ctx: llm.ToolContext | None = None) -> None:
        target_ctx = tool_ctx or self._tools
        if target_ctx is None:
            return
        behavior = self._opts.tool_behavior
        if (
            self._cached_tools_config is not None
            and self._cached_tools_ref is target_ctx
            and self._cached_tools_behavior == behavior
        ):
            return

        cache_key = _tools_cache_key(target_ctx, behavior)
        with _PREBUILT_TOOLS_CACHE_LOCK:
            prebuilt = _PREBUILT_TOOLS_CONFIG_CACHE.get(cache_key)
        if prebuilt is not None:
            self._cached_tools_config = prebuilt
            self._cached_tools_ref = target_ctx
            self._cached_tools_behavior = behavior
            return

        tools_config, _ = await asyncio.to_thread(
            _google_utils.create_tools_config,
            target_ctx,
            tool_behavior=behavior,
            use_parameters_json_schema=False,
        )
        with _PREBUILT_TOOLS_CACHE_LOCK:
            _PREBUILT_TOOLS_CONFIG_CACHE[cache_key] = tools_config
        # Only update the single-slot fast ref if this context is still active or explicitly passed from update_tools
        if tool_ctx is not None or target_ctx is self._tools:
            self._cached_tools_config = tools_config
            self._cached_tools_ref = target_ctx
            self._cached_tools_behavior = behavior

    async def update_tools(self, tools: list[llm.Tool]) -> None:
        tool_ctx = llm.ToolContext(tools)
        if self._tools == tool_ctx:
            return
        await self._prebuild_tools_config(tool_ctx)
        self._tools = tool_ctx
        self._mark_restart_needed()

    async def _main_task(self) -> None:
        await self._prebuild_tools_config()
        await super()._main_task()

    def _build_connect_config(self) -> genai_types.LiveConnectConfig:
        if self._num_retries > 0:
            logging.info(
                f"[RESILIENCE] Reconnecting attempt #{self._num_retries}: clearing stale session_resumption handle "
                "so Gemini server does not reject with 1008 session expired."
            )
            self._session_resumption_handle = None
            self._resumption_chat_ctx = None

        cached_tools = None
        behavior = self._opts.tool_behavior
        if (
            self._cached_tools_config is not None
            and self._cached_tools_ref is self._tools
            and self._cached_tools_behavior == behavior
        ):
            cached_tools = self._cached_tools_config
        elif self._tools is not None:
            cache_key = _tools_cache_key(self._tools, behavior)
            with _PREBUILT_TOOLS_CACHE_LOCK:
                cached_tools = _PREBUILT_TOOLS_CONFIG_CACHE.get(cache_key)
            if cached_tools is not None:
                self._cached_tools_config = cached_tools
                self._cached_tools_ref = self._tools
                self._cached_tools_behavior = behavior

        if cached_tools is not None:
            orig_tools = self._tools
            try:
                self._tools = llm.ToolContext.empty()
                conf = super()._build_connect_config()
            finally:
                self._tools = orig_tools
            conf.tools = cached_tools
            return conf

        return super()._build_connect_config()

    def _mark_restart_needed(self, on_error: bool = False) -> None:
        if on_error:
            self._session_resumption_handle = None
            self._resumption_chat_ctx = None
        super()._mark_restart_needed(on_error=on_error)

    def _report_connection_acquired(self, acquire_time: float) -> None:
        super()._report_connection_acquired(acquire_time)
        if hasattr(self._realtime_model, "set_connected"):
            self._realtime_model.set_connected()


class ResilientRealtimeModel(RealtimeModel):
    """
    Subclassed RealtimeModel that instantiates ResilientRealtimeSession
    and exposes connection readiness futures.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._connected_event = asyncio.Event()

    def session(self, *, turn_detection_disabled: bool = False) -> ResilientRealtimeSession:
        sess = ResilientRealtimeSession(self)
        self._sessions.add(sess)
        return sess

    def set_connected(self) -> None:
        self._connected_event.set()

    def reset_connected(self) -> None:
        self._connected_event.clear()

    async def wait_for_connection(self, timeout: float = 15.0) -> None:
        await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)


class Assistant(Agent):
    def __init__(self, instructions: str | None = None) -> None:
        super().__init__(
            instructions=instructions if instructions is not None else build_agent_instructions()
        )

server = AgentServer(log_level=os.getenv("LIVEKIT_LOG_LEVEL", "INFO"))

from jarvis_get_whether import get_weather
from google_search_tools import serp_search, get_current_datetime
from system_control_tools import (
    open_app, close_app, folder_file, control_window, arrange_window, swap_windows,
    take_screenshot, set_volume, get_battery_status, get_connected_devices,
    create_system_folder, create_system_file, run_shell_command, run_code_file
)
from whatsapp_tools import whatsapp_message, whatsapp_open_chat, whatsapp_draft_message, whatsapp_search_chat, whatsapp_call
from whatsapp_autonomous_tools import (
    whatsapp_get_status,
    whatsapp_get_notifications,
    whatsapp_get_message_details,
    whatsapp_auto_reply_enable,
    whatsapp_auto_reply_disable,
    whatsapp_emergency_stop,
    whatsapp_pause,
    whatsapp_resume,
    whatsapp_send_message,
    whatsapp_get_conversations,
    whatsapp_get_conversation_details,
    whatsapp_get_pending_approvals,
    whatsapp_get_activity_report,
    whatsapp_set_notification_policy,
    whatsapp_teach_reply_style,
)
from chrome_tools import (
    chrome_launch,
    chrome_close,
    chrome_open_url,
    chrome_open_new_tab,
    chrome_close_tab,
    chrome_switch_tab,
    chrome_refresh,
    chrome_navigate,
    chrome_get_page_content,
    chrome_click_element,
    chrome_fill_input,
    chrome_scroll,
    chrome_get_browser_state,
    chrome_search_google,
)
from amazon_tools import (
    amazon_open,
    amazon_search_products,
    amazon_apply_filters,
    amazon_sort_products,
    amazon_get_search_results,
    amazon_get_product_details,
    amazon_compare_products,
    amazon_get_price,
    amazon_open_cart,
    amazon_add_to_cart,
    amazon_get_cart,
    amazon_open_login,
    amazon_get_page_state,
)
from google_research_tools import google_open_search, google_search_and_report
from services.whatsapp_receptionist import whatsapp_agent
from tool_serializer import reset_tool_barrier
from content_writer_tools import write_text, write_code

from memory_store import memory
from intelligence_tools import remember_fact, forget_fact, update_emotional_state, update_life_phase, get_user_context, learn_habit, forget_habit, set_communication_style
from file_manager_tools import save_file_as, open_current_file
from translation_tools import translate_text, translate_document, set_language_mode
from project_tools import create_project, add_task_to_project, get_project_status, update_task_status
from environment_tools import set_system_volume, set_screen_brightness, activate_mode, get_environment_state, get_system_volume, adjust_system_volume, mute_system_volume, get_screen_brightness, adjust_screen_brightness
from learning_tools import manage_self_learning
from vision_tools import analyze_screen, detect_ui_element, detect_error_popups, summarize_screen_state, read_screen_text, look_at_boss
from camera_vision_tool import (
    autonomous_camera_vision,
    check_camera_availability,
    capture_camera_frame,
    analyze_current_view,
    start_visual_observation,
    stop_visual_observation,
    set_camera_permission,
    stop_camera_on_shutdown,
)
from reply_intelligence_tools import smart_auto_reply, auto_reply_decision
from workflow_tools import create_workflow, list_workflows, trigger_workflow
from human_computer_tools import human_click_element, human_type_text, human_press_shortcut, human_scroll
from desktop_automation_tools import (
    desktop_observe,
    desktop_interact,
    desktop_manage_window,
    desktop_run_task_plan,
    desktop_engine_status,
)
from services.computer_use import computer_use_router
from youtube_tools import (
    youtube_play_video,
    youtube_search_videos,
    youtube_search_channels,
    youtube_pause_playback,
    youtube_resume_playback,
    youtube_seek_playback,
    youtube_next_video,
    youtube_previous_video,
    youtube_get_playback_status,
)
from empathy_tools import adapt_conversational_tone
from code_assistant_tools import explain_code, analyze_error_and_suggest_fix, apply_code_fix, generate_unit_tests, read_clipboard_text, solve_coding_problem
from website_builder_tools import build_website_template, preview_website
from power_tools import power_shutdown, power_restart, power_sleep, power_hibernate, power_cancel_scheduled_shutdown, power_get_status
from support_ticket_tools import create_support_ticket, list_support_tickets, get_support_ticket, update_ticket_status
from email_tools import draft_email, get_email_draft, send_email
from spotify_tools import spotify_search, spotify_play, spotify_playback_control, spotify_get_status
from network_tools import get_wifi_status, list_wifi_networks, list_saved_wifi_profiles, connect_wifi_profile, disconnect_wifi
from defender_tools import get_defender_status, run_defender_quick_scan, scan_file_with_defender, get_defender_threats
from scheduler_tools import (
    scheduler,
    get_current_time,
    schedule_reminder,
    schedule_action,
    list_scheduled_tasks,
    cancel_scheduled_task,
    resolve_missed_task,
)

# -----------------------------------------------------------------------
# Tool footprint control (see note near session.tools below for why this
# matters for latency and tool-selection accuracy).
#
# TOOL_MODE=core (default): the everyday local-assistant tools.
# TOOL_MODE=full: also loads the rarer vision/workflow tools below.
#                 Set this in .env if you need them.
# -----------------------------------------------------------------------
TOOL_MODE = os.getenv("TOOL_MODE", "core").strip().lower()

CORE_TOOLS = [
    get_weather, get_current_datetime, serp_search, get_connected_devices,
    open_app, close_app, folder_file, control_window,
    take_screenshot, set_volume, get_battery_status,
    create_system_folder, create_system_file,
    whatsapp_message,
    write_text, write_code,
    remember_fact, forget_fact, forget_habit, get_user_context,
    save_file_as, open_current_file,
    translate_text,
    set_system_volume, set_screen_brightness,
    run_shell_command, run_code_file,
    youtube_play_video, youtube_search_videos, youtube_search_channels,
    youtube_pause_playback, youtube_resume_playback, youtube_seek_playback,
    youtube_next_video, youtube_previous_video, youtube_get_playback_status,
    whatsapp_open_chat, whatsapp_draft_message, whatsapp_search_chat, whatsapp_call,
    get_system_volume, adjust_system_volume, mute_system_volume, get_screen_brightness, adjust_screen_brightness,
    adapt_conversational_tone,
    explain_code, analyze_error_and_suggest_fix, apply_code_fix, read_clipboard_text, solve_coding_problem,
    build_website_template, preview_website,
    power_shutdown, power_restart, power_sleep, power_hibernate, power_cancel_scheduled_shutdown, power_get_status,
    create_support_ticket, list_support_tickets, get_support_ticket, update_ticket_status,
    draft_email, get_email_draft, send_email,
    spotify_search, spotify_play, spotify_playback_control, spotify_get_status,
    get_wifi_status, list_wifi_networks, list_saved_wifi_profiles, connect_wifi_profile, disconnect_wifi,
    get_current_time, schedule_reminder, schedule_action, list_scheduled_tasks, cancel_scheduled_task, resolve_missed_task, look_at_boss, study_mode_control,
    autonomous_camera_vision, check_camera_availability, start_visual_observation, stop_visual_observation, set_camera_permission,
    desktop_observe, desktop_interact, desktop_manage_window, desktop_run_task_plan, desktop_engine_status,
    whatsapp_get_status, whatsapp_get_notifications, whatsapp_get_message_details,
    whatsapp_auto_reply_enable, whatsapp_auto_reply_disable, whatsapp_emergency_stop, whatsapp_pause, whatsapp_resume,
    whatsapp_send_message, whatsapp_get_conversations, whatsapp_get_conversation_details,
    whatsapp_get_pending_approvals, whatsapp_get_activity_report, whatsapp_set_notification_policy, whatsapp_teach_reply_style,
    chrome_launch, chrome_close, chrome_open_url, chrome_open_new_tab, chrome_close_tab,
    chrome_switch_tab, chrome_refresh, chrome_navigate, chrome_get_page_content,
    chrome_click_element, chrome_fill_input, chrome_scroll, chrome_get_browser_state, chrome_search_google,
    amazon_open, amazon_search_products, amazon_apply_filters, amazon_sort_products,
    amazon_get_search_results, amazon_get_product_details, amazon_compare_products,
    amazon_get_price, amazon_open_cart, amazon_add_to_cart, amazon_get_cart,
    amazon_open_login, amazon_get_page_state,
    google_open_search, google_search_and_report,
]

EXTENDED_TOOLS = [
    arrange_window, swap_windows,
    update_emotional_state, update_life_phase, learn_habit,
    translate_document, set_language_mode, set_communication_style,
    create_project, add_task_to_project, get_project_status, update_task_status,
    activate_mode, get_environment_state, manage_self_learning,
    smart_auto_reply, auto_reply_decision,
    analyze_screen, detect_ui_element, detect_error_popups, summarize_screen_state,
    create_workflow, list_workflows, trigger_workflow,
    human_click_element, human_type_text, human_press_shortcut, human_scroll,
    generate_unit_tests, read_screen_text, capture_camera_frame, analyze_current_view,
    get_defender_status, run_defender_quick_scan, scan_file_with_defender, get_defender_threats,
]

ACTIVE_TOOLS = CORE_TOOLS + EXTENDED_TOOLS if TOOL_MODE == "full" else CORE_TOOLS

# Normalize process API key env after all tool modules have called load_dotenv
gemini_key_manager.normalize_process_env()

# Pre-compile Gemini tool declarations synchronously before LiveKit's event loop starts
# so session startup never incurs thread-spawn / Pydantic schema stalls inside asyncio.
_prewarm_tools_config_sync([])
_prewarm_tools_config_sync(ACTIVE_TOOLS)

# Optional legacy startup sound. Disabled by default so the female assistant
# does not start with an old male Jarvis audio clip.
_STARTUP_SOUND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sound effects", "Jarvis startup voice.mp3")
PLAY_STARTUP_SOUND = os.getenv("PLAY_STARTUP_SOUND", "false").lower() in {"1", "true", "yes", "on"}

async def play_startup_sound():
    """Play the JARVIS startup sound using Windows WinMM API (non-blocking)."""
    try:
        if not PLAY_STARTUP_SOUND:
            return

        if not os.path.exists(_STARTUP_SOUND):
            logging.warning(f"Startup sound not found at: {_STARTUP_SOUND}")
            return

        import ctypes
        winmm = ctypes.WinDLL("winmm")

        # Use MCI (Media Control Interface) — works with .mp3 without extra packages
        sound_path = _STARTUP_SOUND.replace("/", "\\")
        open_cmd  = f'open "{sound_path}" type mpegvideo alias jarvis_sound'
        play_cmd  = 'play jarvis_sound'   # No 'wait' — non-blocking
        close_cmd = 'close jarvis_sound'

        # Open & start playback (runs in background thread, returns immediately)
        def _start_sound():
            winmm.mciSendStringW(open_cmd, None, 0, None)
            winmm.mciSendStringW(play_cmd, None, 0, None)

        def _stop_sound():
            winmm.mciSendStringW(close_cmd, None, 0, None)

        await asyncio.to_thread(_start_sound)
        await asyncio.sleep(3)        # Give sound ~3 sec to play while event loop stays alive
        await asyncio.to_thread(_stop_sound)

    except Exception as e:
        logging.warning(f"Could not play startup sound: {e}")



_disconnect_event_count = 0

def custom_asyncio_exception_handler(loop, context):
    """
    IMPORTANT: this only SUPPRESSES the traceback for known noisy disconnect
    errors — it does NOT reconnect anything. LiveKit's own worker/job system
    is what recovers a dropped job. If you keep seeing these often, the real
    fix is removing whatever is blocking the event loop (see get_file_index /
    time.sleep-in-async fixes) rather than tuning this handler further.
    """
    global _disconnect_event_count
    exception = context.get('exception')
    msg = context.get('message', '')

    if exception is not None:
        exc_str = str(exception)
        is_known_disconnect = (
            (isinstance(exception, OSError) and getattr(exception, 'winerror', None) == 64)
            or "no close frame received or sent" in exc_str or "no close frame" in msg
            or ("1008" in exc_str and "policy violation" in exc_str)
            or ("1011" in exc_str and ("internal error" in exc_str or "deadline" in exc_str.lower()))
        )
        if is_known_disconnect:
            _disconnect_event_count += 1
            logging.warning(f"⚠️ Connection drop #{_disconnect_event_count} suppressed: {exc_str[:120]}")
            if _disconnect_event_count >= 3:
                logging.error(
                    "🚨 3+ connection drops this session — this usually means something is "
                    "blocking the event loop (a slow tool call). Check for time.sleep() or "
                    "unthreaded blocking work in your @function_tool functions."
                )
            return

    # Call default handler for everything else
    loop.default_exception_handler(context)


async def _guarded_startup_greeting(
    session: AgentSession,
    model: ResilientRealtimeModel,
    memory_context: str
) -> None:
    """
    Safely plays startup greeting:
    1. Waits up to 15s for the Realtime connection handshake to be established.
    2. Tries generate_reply with 1 retry on timeout/error.
    3. NEVER crashes the session if greeting fails; Cynthia stays alive and listening.
    """
    reply_instructions = f"Current Context: {memory_context}\n\n{REPLY_PROMPT}"
    
    # 1. Wait for connection readiness
    try:
        logging.info("Awaiting Gemini Realtime connection handshake before greeting...")
        await model.wait_for_connection(timeout=15.0)
        logging.info("Gemini Realtime connection handshake confirmed ready.")
    except (asyncio.TimeoutError, Exception) as e:
        logging.warning(f"⚠️ Did not confirm connection before greeting timeout ({e}). Skipping startup greeting.")
        return

    await asyncio.sleep(0.3)  # Brief settle window

    # 2. Rich proactive startup greeting (weather, battery/RAM, and pending tasks/exams)
    try:
        await proactive_manager.execute_startup_greeting(session, memory_context)
    except Exception as e:
        logging.warning(f"⚠️ Startup greeting failed: {e}. Continuing session in listening mode.")


def _extract_chat_item_text(item: Any) -> str:
    """Safely extracts readable text from LiveKit ChatMessage items."""
    if item is None:
        return ""
    txt_prop = getattr(item, "text_content", None)
    if callable(txt_prop):
        try:
            txt_prop = txt_prop()
        except Exception:
            txt_prop = None
    if isinstance(txt_prop, str) and txt_prop.strip():
        return txt_prop.strip()

    content = getattr(item, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif hasattr(part, "text") and isinstance(part.text, str):
                parts.append(part.text)
            elif hasattr(part, "transcript") and isinstance(part.transcript, str):
                parts.append(part.transcript)
        return " ".join(p.strip() for p in parts if p and p.strip()).strip()
    return ""


def _attach_session_transcript_listeners(session: Any) -> None:
    """
    Attaches terminal voice interaction, mood, and tool execution listeners onto an AgentSession.
    Restores clean [USER SPEECH], [TRANSCRIPTION], [INTENT], [TOOL EXECUTION],
    [TOOL RESULT], and [CYNTHIA RESPONSE] display without duplicating logs.
    """

    @session.on("user_input_transcribed")
    def _on_user_input(event: UserInputTranscribedEvent):
        try:
            if getattr(event, "is_final", False) and getattr(event, "transcript", ""):
                terminal_transcript.on_user_transcript(
                    event.transcript,
                    is_final=True,
                    item_id=getattr(event, "item_id", None),
                )
                proactive_manager.record_user_interaction()
                now_dt = datetime.now()
                if now_dt.hour in (1, 2, 3, 4):
                    mood_manager.set_mood(CynthiaMood.CARING, reason="Late night interaction past 1 AM")
                else:
                    new_mood = mood_manager.evaluate_text_for_triggers(event.transcript)
                    if new_mood:
                        logging.info(f"[EMOTION] User trigger detected: mood set to {new_mood.value}")
        except Exception as e:
            logging.debug(f"Error handling user input transcript: {e}")

    @session.on("conversation_item_added")
    def _on_conversation_item(event: ConversationItemAddedEvent):
        try:
            item = getattr(event, "item", None)
            role = str(getattr(item, "role", "") or "").lower()
            text = _extract_chat_item_text(item)
            if not text:
                return
            item_id = getattr(item, "id", None)
            if role == "user":
                res = terminal_transcript.on_user_transcript(text, is_final=True, item_id=item_id)
                if res.get("logged"):
                    proactive_manager.record_user_interaction()
                    mood_manager.evaluate_text_for_triggers(text)
            elif role == "assistant":
                terminal_transcript.on_assistant_response(text, item_id=item_id)
        except Exception as e:
            logging.debug(f"Error handling conversation item added: {e}")

    @session.on("function_tools_executed")
    def _on_tools_executed(event: FunctionToolsExecutedEvent):
        try:
            calls = getattr(event, "function_calls", None) or []
            outputs = getattr(event, "function_call_outputs", None) or []
            for idx, fc in enumerate(calls):
                out_obj = outputs[idx] if idx < len(outputs) else None
                out_text = getattr(out_obj, "output", None) if out_obj is not None else None
                is_err = bool(getattr(out_obj, "is_error", False)) if out_obj is not None else False
                if isinstance(out_text, str) and (out_text.startswith("[FAILED]") or out_text.startswith("❌")):
                    is_err = True
                terminal_transcript.on_tool_execution(
                    getattr(fc, "name", "unknown_tool"),
                    getattr(fc, "arguments", None),
                    call_id=getattr(fc, "call_id", None),
                    result=out_text,
                    is_error=is_err,
                )
        except Exception as e:
            logging.debug(f"Error handling function tools executed: {e}")

    @session.on("agent_state_changed")
    def _on_agent_state(event: AgentStateChangedEvent):
        try:
            if getattr(event, "old_state", "") == "speaking" and getattr(event, "new_state", "") != "speaking":
                mood_manager.on_turn_completed()
        except Exception as e:
            logging.debug(f"Error handling agent state change: {e}")


@server.rtc_session()
async def my_agent(ctx: agents.JobContext):
    # Ensure LiveKit CLI startup handlers are deduplicated after cli.setup_logging
    _deduplicate_root_logging_handlers()
    _deduplicate_root_logging_handlers()
    reset_tool_barrier()
    
    # Suppress annoying WinError 64 tracebacks from livekit background tasks
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(custom_asyncio_exception_handler)
    
    # Load Memory & Format Prompt cleanly off the event loop
    memory_context = await asyncio.to_thread(memory.get_formatted_context)
    formatted_instructions = await asyncio.to_thread(build_agent_instructions, memory_context)

    # Accelerate Voice Activity Detection (VAD)
    # Reduces the time JARVIS waits after you stop speaking from 800ms+ down to 400ms
    fast_vad_config = genai_types.RealtimeInputConfig(
        automatic_activity_detection=genai_types.AutomaticActivityDetection(
            silence_duration_ms=int(os.getenv("VAD_SILENCE_DURATION_MS", "500")) 
        )
    )

    # Play startup sound BEFORE connecting to Gemini so no API deadlines are running
    await play_startup_sound()

    max_attempts = 5
    attempt = 0
    backoff = 1.0

    # Simulation hook for Task B verification
    simulate_crash = os.getenv("SIMULATE_REALTIME_CRASH", "").strip().lower() in ("1", "true", "yes")

    shutdown_event = asyncio.Event()

    async def _on_shutdown(reason: str = ""):
        shutdown_event.set()
        scheduler.stop()
        proactive_manager.stop_monitoring()
        proactive_manager.detach_session()
        whatsapp_agent.detach_session()
        mood_manager.detach_session()
        await stop_camera_on_shutdown()
        await computer_use_router.shutdown()
        try:
            await whatsapp_agent.stop_listener()
        except Exception as exc:
            logging.debug(f"WhatsApp listener stop skipped: {exc}")

    ctx.add_shutdown_callback(_on_shutdown)
    scheduler.start()
    proactive_manager.start_monitoring()
    try:
        await whatsapp_agent.start_listener()
    except Exception as exc:
        logging.warning(f"WhatsApp background listener unavailable on startup (continuing safely): {exc}")

    while not shutdown_event.is_set():
        attempt += 1
        model = ResilientRealtimeModel(
            model=GEMINI_LIVE_MODEL,
            instructions=formatted_instructions,
            api_key=gemini_key_manager.get_current_key(),
            **_realtime_voice_options(),
            realtime_input_config=fast_vad_config
        )

        session = AgentSession(
            llm=model,
            tools=ACTIVE_TOOLS
        )

        session_closed_event = asyncio.Event()
        session_close_event_holder: list[CloseEvent | None] = [None]

        @session.on("close")
        def _on_session_close(event: CloseEvent):
            session_close_event_holder[0] = event
            session_closed_event.set()

        try:
            # Ensure primary session on JobContext points to this fresh session
            ctx._primary_agent_session = None

            await session.start(
                room=ctx.room,
                agent=Assistant(instructions=formatted_instructions),
                room_options=room_io.RoomOptions(
                    audio_input=room_io.AudioInputOptions(
                        noise_cancellation=lambda params: noise_cancellation.BVCTelephony()
                        if params.participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
                        else noise_cancellation.BVC(),
                    ),
                ),
            )

            # Update scheduler & proactive manager with live session
            scheduler.set_active_session(session)
            proactive_manager.attach_session(session)
            whatsapp_agent.attach_session(session)
            mood_manager.attach_session(session)

            _attach_session_transcript_listeners(session)

            if simulate_crash and attempt < 3:
                logging.warning(f"[SIMULATION] Simulating Realtime crash on attempt {attempt}")
                raise APIConnectionError("Simulated Gemini Realtime APIConnectionError")

            # Guarded startup greeting (attempt 1 only)
            if attempt == 1:
                await _guarded_startup_greeting(session, model, memory_context)
                # Check for missed tasks while Cynthia/laptop was offline and notify user once
                await scheduler.check_startup_missed_tasks(session)
            else:
                logging.info(f"✨ [SUPERVISOR] Reconnection attempt {attempt-1} succeeded! Assistant is back online.")

            # Wait until either the session closes or the job is requested to shut down
            done, pending = await asyncio.wait(
                [
                    asyncio.create_task(session_closed_event.wait(), name="session-closed-wait"),
                    asyncio.create_task(shutdown_event.wait(), name="shutdown-wait"),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()

            if shutdown_event.is_set():
                logging.info("Job shutdown requested (user exit or Ctrl+C). Exiting supervisor.")
                break

            close_ev = session_close_event_holder[0]
            if close_ev and close_ev.reason != CloseReason.ERROR:
                logging.info(f"AgentSession closed normally with reason: {close_ev.reason}. Exiting supervisor.")
                break

            error_details = close_ev.error if close_ev else "Unknown session closure"
            logging.error(f"AgentSession closed due to unrecoverable error: {error_details}")

        except asyncio.CancelledError:
            logging.info("Supervisor received CancelledError (user shutdown). Exiting cleanly.")
            break
        except Exception as e:
            logging.error(f"Session startup or execution error: {e}", exc_info=True)

        try:
            await session.aclose()
        except Exception:
            pass

        if shutdown_event.is_set():
            break

        if attempt >= max_attempts:
            msg = f"🚨 [SUPERVISOR] Maximum reconnection attempts ({max_attempts}) reached. Gemini Realtime connection could not be restored."
            logging.error(msg)
            print(f"\n{msg}\nPlease check your internet connection or Gemini API credentials.\n")
            try:
                await ctx.shutdown("max_reconnect_attempts_exceeded")
            except Exception:
                pass
            break

        delay = backoff * (2 ** (attempt - 1))  # 1s, 2s, 4s, 8s
        logging.warning(f"[RECONNECT] attempt {attempt}/{max_attempts} failed. Retrying in {delay:.1f}s...")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
            break  # Shutdown fired during backoff
        except asyncio.TimeoutError:
            pass  # Backoff finished, retry next attempt


if __name__ == "__main__":
    _deduplicate_root_logging_handlers()
    agents.cli.run_app(server)
