"""
Regression and verification tests for Cynthia's bug fixes & runtime optimizations:
1. No duplicate root logging handlers on module imports / deduplication logic.
2. Process environment API key normalization (suppresses GOOGLE_API_KEY vs GEMINI_API_KEY conflict).
3. Migrated google.genai SDK calls in reply_intelligence_tools and translation_tools.
4. Offloaded Pydantic tool-schema caching in ResilientRealtimeSession._build_connect_config.
5. ProactiveManager startup pending-task lookup via list_all_tasks().
"""
import asyncio
import json
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import agent
from gemini_key_manager import GeminiKeyManager
from proactive_manager import ProactiveManager
import reply_intelligence_tools
import translation_tools


def test_no_preinstalled_root_handlers_from_tool_imports():
    """Importing agent and tools must not pollute the root logger with basicConfig handlers."""
    import Jarvis_google_search  # noqa: F401
    import jarvis_get_whether  # noqa: F401
    import system_control_tools  # noqa: F401

    root = logging.getLogger()
    # Clean deduplication should preserve non-basicConfig handlers and collapse duplicate stderr handlers
    fake_basic = logging.StreamHandler(__import__("sys").stderr)
    fake_basic.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    fake_rich = logging.StreamHandler(__import__("sys").stdout)
    fake_rich.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    orig_handlers = list(root.handlers)
    try:
        root.handlers[:] = [fake_basic, fake_rich]
        agent._deduplicate_root_logging_handlers(async_queue=False)
        assert fake_basic not in root.handlers
        assert fake_rich in root.handlers
    finally:
        agent._stop_active_log_listener()
        root.handlers[:] = orig_handlers


def test_async_safe_queue_handler_offloads_and_preserves_records():
    """Verify _deduplicate_root_logging_handlers wraps I/O handlers idempotently in a QueueListener."""
    import io

    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    buf = io.StringIO()
    mem_handler = logging.StreamHandler(buf)
    mem_handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))

    class DummyCaptureHandler(logging.Handler):
        def emit(self, record):
            pass

    capture_handler = DummyCaptureHandler()

    try:
        root.setLevel(logging.INFO)
        root.handlers[:] = [capture_handler, mem_handler]
        agent._deduplicate_root_logging_handlers(async_queue=True)
        # Re-calling must stay idempotent without duplicating the QueueHandler
        agent._deduplicate_root_logging_handlers(async_queue=True)

        q_handlers = [h for h in root.handlers if isinstance(h, agent._AsyncSafeQueueHandler)]
        assert len(q_handlers) == 1
        assert capture_handler in root.handlers
        assert agent._ACTIVE_LOG_LISTENER is not None
        assert mem_handler in agent._ACTIVE_LOG_LISTENER.handlers

        logging.getLogger("test_async_queue").info("non-blocking hello")
        agent._stop_active_log_listener()
        assert "INFO:non-blocking hello" in buf.getvalue()
    finally:
        agent._stop_active_log_listener()
        root.setLevel(orig_level)
        root.handlers[:] = orig_handlers


def test_assistant_reuses_precomputed_instructions(monkeypatch):
    """Passing precomputed instructions to Assistant must not re-run build_agent_instructions()."""
    called = False

    def _boom(*args, **kwargs):
        nonlocal called
        called = True
        return "should not be called"

    monkeypatch.setattr(agent, "build_agent_instructions", _boom)
    assistant = agent.Assistant(instructions="Precomputed instructions")
    assert assistant.instructions == "Precomputed instructions"
    assert not called


def test_key_manager_normalizes_conflicting_google_api_key(monkeypatch):
    """When both GOOGLE_API_KEY and GEMINI_API_KEY are set, process env normalizes to GEMINI_API_KEY."""
    monkeypatch.setattr("gemini_key_manager.load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("GEMINI_API_KEYS", "key_primary, key_backup")
    monkeypatch.setenv("GEMINI_API_KEY", "key_primary")
    monkeypatch.setenv("GOOGLE_API_KEY", "stale_windows_key")

    km = GeminiKeyManager()
    assert km.api_keys == ["key_primary", "key_backup"]
    assert os.environ.get("GEMINI_API_KEY") == "key_primary"
    assert "GOOGLE_API_KEY" not in os.environ


@pytest.mark.asyncio
async def test_reply_intelligence_uses_google_genai_sdk(monkeypatch):
    """Verify smart_auto_reply works via google.genai.Client (not deprecated google.generativeai)."""
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = '```json\n{"intent": "casual", "reply_options": ["Haan Boss", "Aa raha hoon", "Theek hai"]}\n```'
    mock_client.models.generate_content.return_value = mock_resp

    monkeypatch.setattr(reply_intelligence_tools.genai, "Client", lambda api_key: mock_client)
    res = await reply_intelligence_tools.smart_auto_reply(
        sender_name="Rahul",
        message_text="Kahan ho bhai?",
        context={"relationship": "friend", "location": "home", "activity": "coding", "status": "free", "time_of_day": "evening"},
    )
    parsed = json.loads(res)
    assert parsed["intent"] == "casual"
    assert len(parsed["reply_options"]) == 3
    assert mock_client.models.generate_content.called


@pytest.mark.asyncio
async def test_translation_gemini_fallback_uses_google_genai_sdk(monkeypatch):
    """Verify _gemini_translate uses google.genai.Client cleanly."""
    import google.genai as real_genai

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = "Namaste"
    mock_client.models.generate_content.return_value = mock_resp

    monkeypatch.setattr(real_genai, "Client", lambda api_key: mock_client)
    res = await translation_tools._gemini_translate("Hello", "hi")
    assert res == "Namaste"
    assert mock_client.models.generate_content.called


@pytest.mark.asyncio
async def test_resilient_session_caches_tool_schemas_off_loop():
    """Verify ResilientRealtimeSession caches Pydantic tools_config across _build_connect_config calls."""
    from livekit.agents.llm import ToolContext

    model = agent.ResilientRealtimeModel(api_key="test_key")
    rs = model.session()
    try:
        tools_flat = ToolContext(agent.CORE_TOOLS[:3]).flatten()
        await rs.update_tools(tools_flat)
        assert rs._cached_tools_config is not None

        with patch.object(agent._google_utils, "create_tools_config", side_effect=AssertionError("Should use cache")) as _:
            cfg = rs._build_connect_config()
            assert cfg.tools is rs._cached_tools_config
    finally:
        await rs.aclose()


@pytest.mark.asyncio
async def test_proactive_startup_greeting_fetches_pending_tasks_via_list_all_tasks():
    """Verify execute_startup_greeting calls list_all_tasks() (not missing get_all_tasks)."""
    pm = ProactiveManager()
    mock_session = MagicMock()
    mock_handle = MagicMock()
    mock_handle.exception.return_value = None

    async def _fake_await():
        return None

    # Make MagicMock awaitable via asyncio Future
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(None)
    mock_session.generate_reply.return_value = fut

    fake_task = MagicMock(status="pending", description="Python Exam Revision")
    with patch("jarvis_get_whether.get_weather", new=AsyncMock(return_value="Clear 24°C")), \
         patch("scheduler_tools.scheduler.store.list_all_tasks", new=AsyncMock(return_value=[fake_task])), \
         patch("psutil.sensors_battery", return_value=MagicMock(percent=92, power_plugged=True)):
        await pm.execute_startup_greeting(mock_session, "User: Dev")

    assert mock_session.generate_reply.called
    instr = mock_session.generate_reply.call_args[1]["instructions"]
    assert "Python Exam Revision" in instr
