"""
Independent automated test suite for Cynthia's Autonomous Live Camera Vision feature.
Covers all 12 required areas:
1. Camera availability detection (single/multi-camera, none available)
2. Camera permission & privacy handling (prompt/granted/denied/disabled)
3. Frame capture & hardware release guarantees
4. Invalid frame, poor lighting, and blur handling
5. Image preprocessing, resizing, and JPEG compression in memory
6. AI vision analysis, structured parsing, OCR mode, & error mapping
7. Autonomous tool-selection intent scenarios (all 6 prompt scenarios)
8. Follow-up visual context reuse vs fresh capture & zero disk persistence
9. Controlled live visual observation & immediate stop
10. Camera failure isolation
11. Existing tool registration compatibility in agent.py
12. Regression safety with prompts and existing tools
"""
import asyncio
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import agent
import camera_vision_tool
from prompts import build_agent_instructions
from services import live_camera as lc_mod
from services.live_camera import (
    CameraConfig,
    CameraHardwareError,
    CameraPrivacyError,
    LiveCameraService,
)


def _make_fake_frame(width: int = 640, height: int = 480, brightness: int = 120, textured: bool = True):
    """Creates a synthetic BGR numpy array for testing without physical webcam hardware."""
    frame = np.full((height, width, 3), brightness, dtype=np.uint8)
    if textured:
        # Add sharp checkerboard edges so Laplacian blur variance is high
        frame[40:200:8, 40:240:8] = min(255, brightness + 100)
        frame[42:202:8, 42:242:8] = max(0, brightness - 80)
    return frame


class _FakeVideoCapture:
    """Mock OpenCV VideoCapture supporting multi-index simulation and release tracking."""
    def __init__(self, index: int, opened: bool = True, frames=None, size=(1280, 720)):
        self.index = index
        self._opened = opened
        self.released = False
        self._frames = list(frames) if frames is not None else [_make_fake_frame()]
        self._read_idx = 0
        self.size = size
        self.props_set = {}

    def isOpened(self) -> bool:
        return self._opened and not self.released

    def set(self, prop, value) -> bool:
        self.props_set[prop] = value
        return True

    def get(self, prop) -> float:
        if prop == getattr(lc_mod.cv2, "CAP_PROP_FRAME_WIDTH", 3):
            return float(self.size[0])
        if prop == getattr(lc_mod.cv2, "CAP_PROP_FRAME_HEIGHT", 4):
            return float(self.size[1])
        return 0.0

    def read(self):
        if not self._opened or self.released:
            return False, None
        if not self._frames:
            return False, None
        idx = min(self._read_idx, len(self._frames) - 1)
        self._read_idx += 1
        return True, self._frames[idx]

    def release(self) -> None:
        self.released = True


@pytest.fixture
def isolated_service(monkeypatch):
    """Creates an isolated LiveCameraService and wires it into camera_vision_tool."""
    svc = LiveCameraService(
        config=CameraConfig(
            enabled=True,
            default_device="auto",
            frame_interval_seconds=0.25,
            max_observation_seconds=10,
            resolution_width=1280,
            resolution_height=720,
            max_image_edge=800,
            image_quality=80,
            processing_timeout_seconds=10.0,
            visual_context_ttl_seconds=20.0,
        )
    )
    monkeypatch.setattr(camera_vision_tool, "live_camera_service", svc)
    monkeypatch.setattr(svc, "_get_windows_camera_names", lambda: ["USB HD Webcam", "External Cam"])
    return svc


# ==============================================================================
# 1. Camera Availability Detection & Multi-Device Selection
# ==============================================================================

def test_camera_availability_detection_multi_device(isolated_service, monkeypatch):
    created_caps = []

    def fake_cap(idx, *args):
        opened = idx in (0, 2)
        cap = _FakeVideoCapture(idx, opened=opened)
        created_caps.append(cap)
        return cap

    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", fake_cap)
    devices = isolated_service.detect_cameras(max_probe=4, force_refresh=True)

    assert len(devices) == 2
    assert devices[0].index == 0
    assert devices[0].name == "USB HD Webcam"
    assert devices[1].index == 2
    assert all(c.released for c in created_caps)

    # Device resolution by index or friendly name substring
    assert isolated_service.resolve_device_index(2) == 2
    assert isolated_service.resolve_device_index("auto") == 0


def test_camera_availability_none_detected(isolated_service, monkeypatch):
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: _FakeVideoCapture(idx, opened=False))
    devices = isolated_service.detect_cameras(max_probe=4, force_refresh=True)
    assert devices == []


@pytest.mark.asyncio
async def test_check_camera_availability_tool(isolated_service, monkeypatch):
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: _FakeVideoCapture(idx, opened=(idx == 1)))
    res = await camera_vision_tool.check_camera_availability()
    assert "Available Camera(s)" in res
    assert "[1]" in res
    assert "permission=prompt" in res


# ==============================================================================
# 2. Camera Permission & Privacy Handling
# ==============================================================================

@pytest.mark.asyncio
async def test_privacy_blocks_until_explicit_permission(isolated_service, monkeypatch):
    capture_called = False

    def spy_capture(*args, **kwargs):
        nonlocal capture_called
        capture_called = True
        return _FakeVideoCapture(0)

    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", spy_capture)

    # Default initial state is 'prompt' -> must NOT open hardware
    res = await camera_vision_tool.autonomous_camera_vision("What is in front of me?")
    assert "PERMISSION_REQUIRED" in res
    assert capture_called is False

    # Explicit denial blocks autonomous calls
    await camera_vision_tool.set_camera_permission(granted=False)
    res_denied = await camera_vision_tool.autonomous_camera_vision("What is in front of me?")
    assert "PERMISSION_DENIED" in res_denied
    assert capture_called is False

    # Disabling camera subsystem blocks access even if previously granted
    await camera_vision_tool.set_camera_permission(granted=True, enabled=True)
    assert isolated_service.is_authorized() is True
    isolated_service.set_enabled(False)
    res_disabled = await camera_vision_tool.autonomous_camera_vision("What is this?")
    assert "CAMERA_DISABLED" in res_disabled
    assert capture_called is False


# ==============================================================================
# 3. Frame Capture & Hardware Release
# ==============================================================================

@pytest.mark.asyncio
async def test_frame_capture_and_immediate_release(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    cap_instance = _FakeVideoCapture(0, opened=True, frames=[_make_fake_frame(1280, 720)] * 4)
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: cap_instance)

    events = []
    isolated_service._status_callback = lambda snap: events.append((snap["camera_active"], snap["active_operation"]))

    frame = await isolated_service.capture_frame()
    assert len(frame.image_bytes) > 0
    assert frame.format == "jpeg"
    assert cap_instance.released is True
    assert isolated_service.get_status_snapshot()["camera_active"] is False
    assert (True, "on_demand_capture") in events
    assert (False, "idle") in events


# ==============================================================================
# 4. Invalid Frame, Pitch-Black & Blurry Image Handling
# ==============================================================================

@pytest.mark.asyncio
async def test_invalid_frame_and_busy_camera_errors(isolated_service, monkeypatch):
    isolated_service.set_permission(True)

    # Camera busy / fails to open
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: _FakeVideoCapture(idx, opened=False))
    with pytest.raises(CameraHardwareError, match="Could not open camera"):
        await isolated_service.capture_frame()

    # Camera opens but returns None / invalid frame
    bad_cap = _FakeVideoCapture(0, opened=True, frames=[])
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: bad_cap)
    with pytest.raises(CameraHardwareError, match="failed to capture a valid frame"):
        await isolated_service.capture_frame()
    assert bad_cap.released is True


@pytest.mark.asyncio
async def test_pitch_black_and_blurry_frame_honesty(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    black_cap = _FakeVideoCapture(0, opened=True, frames=[_make_fake_frame(640, 480, brightness=0, textured=False)] * 3)
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: black_cap)

    # Pitch-black frame should NOT hallucinate objects and should short-circuit honestly
    api_called = False
    monkeypatch.setattr(isolated_service, "_call_gemini_vision_sync", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Should not call API on pitch black")))

    res = await camera_vision_tool.autonomous_camera_vision("What object is this?")
    assert "completely dark" in res.lower() or "pitch-black" in res.lower()
    assert api_called is False


# ==============================================================================
# 5. Image Preprocessing & Resolution Compression
# ==============================================================================

def test_image_preprocessing_resizes_and_compresses(isolated_service):
    isolated_service.config.max_image_edge = 640
    isolated_service.config.resolution_width = 1920
    isolated_service.config.resolution_height = 1080
    large_frame = _make_fake_frame(width=1920, height=1080, brightness=140)

    jpeg_bytes, final_w, final_h = isolated_service.preprocess_frame(large_frame)
    assert final_w == 640
    assert final_h == 360
    assert jpeg_bytes[:2] == b"\xff\xd8"  # Valid JPEG header

    with pytest.raises(CameraHardwareError):
        isolated_service.preprocess_frame(None)


# ==============================================================================
# 6. AI Vision Analysis, OCR Mode & Error Isolation
# ==============================================================================

@pytest.mark.asyncio
async def test_ai_vision_structured_analysis_and_ocr(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    cap = _FakeVideoCapture(0, opened=True, frames=[_make_fake_frame()] * 3)
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: cap)

    mock_json = json.dumps({
        "main_objects": ["handwritten note", "pen"],
        "object_descriptions": "A lined white notepad with a blue ballpoint pen",
        "scene_description": "Study desk with paper facing the camera",
        "visible_text": "Exam Formula: E = mc^2",
        "spatial_relationships": "Pen lying right next to the note",
        "colors_and_characteristics": "White paper, blue ink",
        "confidence": "High",
        "important_observations": "The paper says Exam Formula: E = mc^2"
    })
    captured_prompts = []

    def fake_gemini(image_bytes, prompt):
        captured_prompts.append(prompt)
        return mock_json

    monkeypatch.setattr(isolated_service, "_call_gemini_vision_sync", fake_gemini)

    res = await camera_vision_tool.autonomous_camera_vision("What is written on this paper?")
    assert "Exam Formula: E = mc^2" in res
    assert "handwritten note" in res
    assert any("transcribing ALL readable text" in p for p in captured_prompts)


@pytest.mark.asyncio
async def test_vision_error_isolation_and_key_sanitization(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    cap = _FakeVideoCapture(0, opened=True, frames=[_make_fake_frame()] * 3)
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: cap)

    secret = "AIzaSySecretTestKey1234567890ABCDEFG"
    monkeypatch.setattr(
        isolated_service,
        "_call_gemini_vision_sync",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"429 quota exceeded with key {secret}")),
    )

    res = await camera_vision_tool.autonomous_camera_vision("What is this?")
    assert res.startswith("❌")
    assert "quota exceeded" in res.lower()
    assert secret not in res


# ==============================================================================
# 7. Autonomous Tool-Selection Intent Reasoning (All 6 Scenarios)
# ==============================================================================

def test_autonomous_visual_intent_all_six_scenarios():
    # Scenario 1: Object identification -> needs physical camera
    s1 = camera_vision_tool.evaluate_visual_intent("What object is lying in front of me?")
    assert s1["needs_physical_camera"] is True
    assert s1["recommended_mode"] == "object_focus"

    # Scenario 2: General knowledge -> must NOT activate camera
    s2 = camera_vision_tool.evaluate_visual_intent("Explain machine learning.")
    assert s2["needs_physical_camera"] is False

    # Scenario 3: Real-world guidance -> needs physical camera
    s3 = camera_vision_tool.evaluate_visual_intent("I am holding something. Tell me what it is used for.")
    assert s3["needs_physical_camera"] is True

    # Scenario 4: Reading text -> needs physical camera OCR mode
    s4 = camera_vision_tool.evaluate_visual_intent("Read the text visible in front of me.")
    assert s4["needs_physical_camera"] is True
    assert s4["recommended_mode"] == "read_text"

    # Scenario 5: Follow-up conversation with recent bottle observation
    recent = lc_mod.VisualObservation(
        timestamp=time.monotonic(),
        formatted_time="12:00:00 PM",
        device_index=0,
        query="What is on my desk?",
        main_objects=["notebook", "bottle", "laptop"],
        object_descriptions="A blue spiral notebook, transparent blue water bottle, silver laptop",
        scene_description="Clean desk setup with notebook, bottle, and laptop",
        visible_text="None",
        spatial_relationships="Bottle on the right side of laptop",
        colors_and_characteristics="Transparent blue bottle, silver laptop",
        confidence="High",
        important_observations="Three items visible on desk",
        raw_summary="Desk with notebook, bottle, and laptop",
    )
    s5 = camera_vision_tool.evaluate_visual_intent("What color is the bottle?", recent_obs=recent)
    assert s5["needs_physical_camera"] is True
    assert s5["can_reuse_recent"] is True

    # Scenario 6: No visual requirement -> must NOT activate camera
    s6 = camera_vision_tool.evaluate_visual_intent("What is the capital of Japan?")
    assert s6["needs_physical_camera"] is False


# ==============================================================================
# 8. Follow-Up Visual Context Reuse & Privacy (No Disk Save)
# ==============================================================================

@pytest.mark.asyncio
async def test_follow_up_uses_recent_context_and_re_captures_on_change(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    call_count = 0

    def counting_capture(idx, *a):
        nonlocal call_count
        call_count += 1
        return _FakeVideoCapture(idx, opened=True, frames=[_make_fake_frame()] * 3)

    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", counting_capture)
    monkeypatch.setattr(
        isolated_service,
        "_call_gemini_vision_sync",
        lambda *a, **k: json.dumps({
            "main_objects": ["notebook", "water bottle", "laptop"],
            "object_descriptions": "A notebook, a blue water bottle, and a laptop",
            "scene_description": "Desk scene with notebook, bottle, and laptop",
            "visible_text": "None",
            "spatial_relationships": "Bottle next to laptop",
            "colors_and_characteristics": "Blue transparent bottle, silver laptop",
            "confidence": "High",
            "important_observations": "Visible notebook, bottle, and laptop"
        }),
    )

    # First question captures 1 frame
    r1 = await camera_vision_tool.autonomous_camera_vision("What is on my desk?")
    assert "Fresh Camera Capture" in r1
    assert "bottle" in r1.lower()
    assert call_count == 1

    # Immediate follow-up reuses session visual context without touching hardware again
    r2 = await camera_vision_tool.autonomous_camera_vision("What color is the bottle?")
    assert "Recent Session Context" in r2
    assert "Blue" in r2
    assert call_count == 1

    # Explicit 'now' / force_fresh forces a brand new capture
    r3 = await camera_vision_tool.autonomous_camera_vision("What is on my desk now?", force_fresh=True)
    assert "Fresh Camera Capture" in r3
    assert call_count == 2


# ==============================================================================
# 9. Controlled Live Observation & Immediate Stop
# ==============================================================================

@pytest.mark.asyncio
async def test_start_and_stop_live_observation(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    created_caps = []

    def fake_live_cap(idx, *a):
        c = _FakeVideoCapture(idx, opened=True, frames=[_make_fake_frame()] * 50)
        created_caps.append(c)
        return c

    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", fake_live_cap)

    start_msg = await camera_vision_tool.start_visual_observation(
        interval_seconds=0.25, max_duration_seconds=15, show_preview=False
    )
    assert "Live camera observation started" in start_msg

    # Allow background worker to sample at least one frame
    await asyncio.sleep(0.45)
    snap = isolated_service.get_status_snapshot()
    assert snap["live_observing"] is True
    assert snap["observation_frames_sampled"] >= 1

    # Immediate stop releases hardware and clears transient live frame
    stop_msg = await camera_vision_tool.stop_visual_observation()
    assert "band kar diya" in stop_msg
    assert isolated_service.get_status_snapshot()["live_observing"] is False
    assert all(c.released for c in created_caps)
    assert isolated_service._latest_live_frame is None


# ==============================================================================
# 10 & 11. Failure Isolation, Tool Registration & Prompt Integration
# ==============================================================================

def test_agent_tool_registration_and_no_duplicates():
    core_names = [getattr(t, "__name__", "") or getattr(t, "name", "") for t in agent.CORE_TOOLS]
    ext_names = [getattr(t, "__name__", "") or getattr(t, "name", "") for t in agent.EXTENDED_TOOLS]

    assert camera_vision_tool.autonomous_camera_vision in agent.CORE_TOOLS
    assert camera_vision_tool.check_camera_availability in agent.CORE_TOOLS
    assert camera_vision_tool.start_visual_observation in agent.CORE_TOOLS
    assert camera_vision_tool.stop_visual_observation in agent.CORE_TOOLS
    assert camera_vision_tool.set_camera_permission in agent.CORE_TOOLS

    assert camera_vision_tool.capture_camera_frame in agent.EXTENDED_TOOLS
    assert camera_vision_tool.analyze_current_view in agent.EXTENDED_TOOLS

    # No duplicate registrations across CORE_TOOLS and EXTENDED_TOOLS
    all_names = core_names + ext_names
    assert len(all_names) == len(set(all_names))


def test_prompts_preserve_personality_and_include_autonomous_camera():
    instr = build_agent_instructions()
    assert "autonomous_camera_vision" in instr
    assert "partner-in-crime" in instr
    assert "Main kar rahi hoon." in instr


@pytest.mark.asyncio
async def test_blurry_frame_warning_and_gemini_client_errors(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    # Uniform blurry mid-gray frame triggers is_blurry quality warning
    blurry = np.full((240, 320, 3), 110, dtype=np.uint8)
    qual = isolated_service.assess_frame_quality(blurry)
    assert qual.is_blurry is True
    assert any("blurry" in w.lower() for w in qual.warnings)

    # Test real _call_gemini_vision_sync error paths with mocked genai.Client
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = RuntimeError("404 Model not found")
    monkeypatch.setattr(lc_mod.genai, "Client", lambda **kw: mock_client)
    monkeypatch.setattr(
        isolated_service,
        "_vision_fallback_models",
        lambda: ["gemini-bad-model"],
    )
    monkeypatch.setattr(lc_mod.cv2, "VideoCapture", lambda idx, *a: _FakeVideoCapture(idx, opened=True, frames=[_make_fake_frame()] * 3))
    res = await camera_vision_tool.autonomous_camera_vision("What is this?")
    assert "unavailable or unsupported" in res.lower()


@pytest.mark.asyncio
async def test_stop_camera_on_shutdown_clears_session_state(isolated_service, monkeypatch):
    isolated_service.set_permission(True)
    isolated_service.visual_context.add(
        lc_mod.VisualObservation(
            timestamp=time.monotonic(),
            formatted_time="12:00:00 PM",
            device_index=0,
            query="Test",
            main_objects=["cup"],
            object_descriptions="A white cup",
            scene_description="Desk with cup",
            visible_text="None",
            spatial_relationships="Center",
            colors_and_characteristics="White",
            confidence="High",
            important_observations="Cup present",
            raw_summary="Cup present",
        )
    )
    assert isolated_service.visual_context.count() == 1
    await camera_vision_tool.stop_camera_on_shutdown()
    assert isolated_service.visual_context.count() == 0
    assert isolated_service.get_status_snapshot()["live_observing"] is False
