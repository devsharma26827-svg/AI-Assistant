"""
Modular Live Camera Service for Cynthia AI Assistant.
Handles camera discovery, explicit permission & privacy controls, safe hardware capture,
frame quality validation (lighting/blur), image preprocessing/compression in memory,
bounded live visual observation sessions, AI multimodal analysis via Gemini,
and lightweight session-only visual context for follow-up questions.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from dotenv import load_dotenv
from gemini_key_manager import gemini_key_manager

logger = logging.getLogger("live_camera")
logger.setLevel(logging.INFO)

load_dotenv(".env")
load_dotenv(".env.local", override=True)
gemini_key_manager.normalize_process_env()

# Lazy / safe optional dependency detection
_CV2_INSTALLED = False
_PIL_INSTALLED = False
_GENAI_INSTALLED = False

try:
    import cv2
    _CV2_INSTALLED = True
except ImportError:
    cv2 = None  # type: ignore
    logger.warning("opencv-python (cv2) not installed. Live camera vision disabled.")

try:
    from PIL import Image
    _PIL_INSTALLED = True
except ImportError:
    Image = None  # type: ignore
    logger.warning("Pillow (PIL) not installed. Image preprocessing disabled.")

try:
    from google import genai
    from google.genai import types as genai_types
    _GENAI_INSTALLED = True
except ImportError:
    genai = None  # type: ignore
    genai_types = None  # type: ignore
    logger.warning("google-genai not installed. Multimodal vision analysis disabled.")


PermissionState = Literal["prompt", "granted", "denied"]


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _parse_float_env(name: str, default: float, min_val: float, max_val: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return max(min_val, min(max_val, val))
    except ValueError:
        return default


def _parse_int_env(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return max(min_val, min(max_val, val))
    except ValueError:
        return default


def _mask_sensitive_text(text: str) -> str:
    """Sanitizes accidental API key leaks from logs or tool errors."""
    if not text:
        return text
    text = re.sub(r"AIza[0-9A-Za-z-_]{20,}", "[REDACTED_KEY]", str(text))
    text = re.sub(r"AQ\.[0-9A-Za-z-_\.]{40,}", "[REDACTED_KEY]", text)
    return text


@dataclass
class CameraConfig:
    """Runtime configuration for camera vision loaded from environment."""
    enabled: bool = True
    default_device: str = "auto"
    frame_interval_seconds: float = 1.0
    max_observation_seconds: int = 30
    resolution_width: int = 1280
    resolution_height: int = 720
    max_image_edge: int = 1280
    image_quality: int = 85
    processing_timeout_seconds: float = 15.0
    visual_context_ttl_seconds: float = 20.0
    max_probe_devices: int = 4

    @classmethod
    def from_env(cls) -> "CameraConfig":
        vision_model_timeout = _parse_float_env("GEMINI_VISION_TIMEOUT", 15.0, 5.0, 60.0)
        return cls(
            enabled=_parse_bool_env("CAMERA_VISION_ENABLED", True),
            default_device=os.getenv("CAMERA_DEFAULT_DEVICE", "auto").strip() or "auto",
            frame_interval_seconds=_parse_float_env("CAMERA_FRAME_INTERVAL", 1.0, 0.25, 30.0),
            max_observation_seconds=_parse_int_env("CAMERA_MAX_OBSERVATION_SECONDS", 30, 5, 300),
            resolution_width=_parse_int_env("CAMERA_RESOLUTION_WIDTH", 1280, 320, 3840),
            resolution_height=_parse_int_env("CAMERA_RESOLUTION_HEIGHT", 720, 240, 2160),
            max_image_edge=_parse_int_env("CAMERA_MAX_IMAGE_EDGE", 1280, 320, 2048),
            image_quality=_parse_int_env("CAMERA_IMAGE_QUALITY", 85, 30, 95),
            processing_timeout_seconds=_parse_float_env(
                "CAMERA_PROCESSING_TIMEOUT", vision_model_timeout, 5.0, 60.0
            ),
            visual_context_ttl_seconds=_parse_float_env("CAMERA_CONTEXT_TTL_SECONDS", 20.0, 5.0, 120.0),
        )


@dataclass
class CameraDeviceInfo:
    index: int
    name: str
    backend: str
    available: bool = True
    resolution: Optional[Tuple[int, int]] = None


@dataclass
class FrameQuality:
    mean_brightness: float
    blur_score: float
    is_dark: bool
    is_pitch_black: bool
    is_blurry: bool
    warnings: List[str] = field(default_factory=list)


@dataclass
class CameraFrame:
    image_bytes: bytes
    width: int
    height: int
    device_index: int
    captured_at: float
    quality: FrameQuality
    format: str = "jpeg"


@dataclass
class VisualObservation:
    """Structured scene analysis stored transiently in session context (NO raw image bytes)."""
    timestamp: float
    formatted_time: str
    device_index: int
    query: str
    main_objects: List[str]
    object_descriptions: str
    scene_description: str
    visible_text: str
    spatial_relationships: str
    colors_and_characteristics: str
    confidence: str
    important_observations: str
    raw_summary: str
    quality_warnings: List[str] = field(default_factory=list)

    def age_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.timestamp)

    def to_compact_summary(self) -> str:
        parts = []
        if self.scene_description:
            parts.append(f"Scene: {self.scene_description}")
        if self.main_objects:
            parts.append(f"Objects: {', '.join(self.main_objects)}")
        if self.object_descriptions:
            parts.append(f"Details: {self.object_descriptions}")
        if self.colors_and_characteristics:
            parts.append(f"Colors/Traits: {self.colors_and_characteristics}")
        if self.spatial_relationships:
            parts.append(f"Layout: {self.spatial_relationships}")
        if self.visible_text and self.visible_text.lower() not in ("none", "n/a", "no readable text"):
            parts.append(f"Visible Text: {self.visible_text}")
        if self.important_observations:
            parts.append(f"Notes: {self.important_observations}")
        if self.confidence:
            parts.append(f"Confidence: {self.confidence}")
        if self.quality_warnings:
            parts.append(f"Image Quality Warnings: {'; '.join(self.quality_warnings)}")
        return "\n".join(parts) if parts else self.raw_summary


class VisualContextMemory:
    """
    Lightweight, strictly session-scoped visual context memory.
    Never stores raw image bytes and never writes camera imagery or private scenes to disk.
    """
    def __init__(self, max_entries: int = 5):
        self._observations: deque[VisualObservation] = deque(maxlen=max_entries)
        self._lock = threading.Lock()

    def add(self, obs: VisualObservation) -> None:
        with self._lock:
            self._observations.append(obs)

    def latest(self) -> Optional[VisualObservation]:
        with self._lock:
            if not self._observations:
                return None
            return self._observations[-1]

    def recent_within(self, max_age_seconds: float) -> Optional[VisualObservation]:
        with self._lock:
            if not self._observations:
                return None
            obs = self._observations[-1]
            if obs.age_seconds() <= max_age_seconds:
                return obs
            return None

    def clear(self) -> None:
        with self._lock:
            self._observations.clear()

    def count(self) -> int:
        with self._lock:
            return len(self._observations)


class CameraPrivacyError(PermissionError):
    """Raised when camera access is blocked due to permission or disable settings."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class CameraHardwareError(RuntimeError):
    """Raised when camera hardware is missing, busy, or yields invalid frames."""


class LiveCameraService:
    """
    Central coordinator for authorized live camera vision:
    - Enforces explicit initial permission (`prompt` -> `granted` / `denied`)
    - Emits clear console/log indicators when camera is active vs released
    - Manages single & multi-camera device selection
    - Captures, validates, resizes, and compresses frames strictly in RAM
    - Runs controlled short-lived live observation sessions with immediate stop
    - Queries configured multimodal Gemini vision models via gemini_key_manager
    - Retains lightweight session-only visual summaries for follow-up Q&A
    """

    def __init__(
        self,
        config: Optional[CameraConfig] = None,
        status_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.config = config or CameraConfig.from_env()
        self.enabled: bool = self.config.enabled
        # Privacy default: explicit initial permission required before first use!
        self.permission_status: PermissionState = "prompt"
        self._status_callback = status_callback

        self._hw_lock = threading.Lock()
        self._async_lock: Optional[asyncio.Lock] = None
        self._async_lock_loop: Optional[asyncio.AbstractEventLoop] = None

        self._camera_active: bool = False
        self._active_device_index: Optional[int] = None
        self._active_operation: str = "idle"
        self._last_error: Optional[str] = None
        self._last_capture_at: Optional[float] = None
        self._cached_devices: List[CameraDeviceInfo] = []
        self._devices_cached_at: float = 0.0

        # Live observation state
        self._observing: bool = False
        self._observation_task: Optional[asyncio.Task[Any]] = None
        self._stop_event = threading.Event()
        self._latest_live_frame: Optional[CameraFrame] = None
        self._live_frame_lock = threading.Lock()
        self._observation_started_at: Optional[float] = None
        self._observation_frames_sampled: int = 0

        # Session-only visual context (no raw image persistence)
        self.visual_context = VisualContextMemory(max_entries=5)

    def _get_async_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._async_lock is None or (
            loop is not None and self._async_lock_loop is not None and self._async_lock_loop is not loop
        ):
            self._async_lock = asyncio.Lock()
            self._async_lock_loop = loop
        return self._async_lock

    def _emit_indicator(self, active: bool, operation: str, device_index: Optional[int] = None) -> None:
        """Logs clear visible camera activity state and notifies optional UI callback."""
        self._camera_active = active
        self._active_operation = operation if active else "idle"
        self._active_device_index = device_index if active else None

        if active:
            msg = f"🔴 [CAMERA ACTIVE] Cynthia camera indicator ON | device={device_index} | op={operation}"
            logger.info(msg)
        else:
            msg = f"⚪ [CAMERA INACTIVE] Cynthia camera released | op={operation}"
            logger.info(msg)

        if self._status_callback:
            try:
                self._status_callback(self.get_status_snapshot())
            except Exception as e:
                logger.debug(f"Camera status callback error: {e}")

    def get_status_snapshot(self) -> Dict[str, Any]:
        """Returns current camera, permission, and observation status for console/UI display."""
        latest_obs = self.visual_context.latest()
        return {
            "enabled": self.enabled,
            "permission_status": self.permission_status,
            "authorized": self.is_authorized(),
            "camera_active": self._camera_active,
            "live_observing": self._observing,
            "active_device_index": self._active_device_index,
            "active_operation": self._active_operation,
            "observation_frames_sampled": self._observation_frames_sampled,
            "last_error": self._last_error,
            "last_capture_age_seconds": (
                round(time.monotonic() - self._last_capture_at, 2)
                if self._last_capture_at is not None
                else None
            ),
            "recent_visual_context_age_seconds": (
                round(latest_obs.age_seconds(), 2) if latest_obs is not None else None
            ),
            "cv2_installed": _CV2_INSTALLED,
            "pil_installed": _PIL_INSTALLED,
            "genai_installed": _GENAI_INSTALLED,
        }

    # ------------------------------------------------------------------
    # Privacy & Permission Management (Section 8)
    # ------------------------------------------------------------------

    def is_authorized(self) -> bool:
        """True ONLY when camera vision is enabled AND user explicitly granted permission."""
        return bool(self.enabled and self.permission_status == "granted")

    def ensure_authorized(self) -> None:
        """Fail-closed authorization gate before any camera access or frame transmission."""
        if not self.enabled:
            raise CameraPrivacyError(
                "CAMERA_DISABLED",
                "Camera vision is currently disabled by user privacy settings. Enable it first to use camera vision."
            )
        if self.permission_status == "denied":
            raise CameraPrivacyError(
                "PERMISSION_DENIED",
                "Camera permission was explicitly denied. Autonomous camera activation is blocked until you grant permission."
            )
        if self.permission_status != "granted":
            raise CameraPrivacyError(
                "PERMISSION_REQUIRED",
                "Explicit camera permission has not been granted yet. Please ask Dev to grant camera access before opening the camera."
            )

    def set_permission(self, granted: bool, enabled: Optional[bool] = None) -> Dict[str, Any]:
        """
        Explicitly updates user camera permission and optional enabled toggle.
        Revoking permission or disabling immediately halts any live observation and wipes transient frames.
        """
        if enabled is not None:
            self.enabled = bool(enabled)

        self.permission_status = "granted" if (granted and self.enabled) else ("denied" if not granted else self.permission_status)

        if not self.enabled or not granted:
            self._stop_live_sync()
            self._clear_transient_buffers()
            logger.info(
                f"🔒 [CAMERA PRIVACY] Access restricted (enabled={self.enabled}, permission={self.permission_status})"
            )
        else:
            logger.info("🔓 [CAMERA PRIVACY] Explicit camera permission GRANTED for authorized session.")

        if self._status_callback:
            try:
                self._status_callback(self.get_status_snapshot())
            except Exception:
                pass
        return self.get_status_snapshot()

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enables or disables the camera subsystem immediately."""
        self.enabled = bool(enabled)
        if not self.enabled:
            self._stop_live_sync()
            self._clear_transient_buffers()
            logger.info("🔒 [CAMERA PRIVACY] Camera vision DISABLED.")
        else:
            logger.info("⚙️ [CAMERA PRIVACY] Camera vision ENABLED (permission remains %s).", self.permission_status)
        return self.get_status_snapshot()

    def reset_permission(self) -> Dict[str, Any]:
        """Resets camera permission back to initial 'prompt' state and stops any active stream."""
        self._stop_live_sync()
        self._clear_transient_buffers()
        self.permission_status = "prompt"
        logger.info("🔒 [CAMERA PRIVACY] Camera permission reset to initial prompt state.")
        return self.get_status_snapshot()

    def _clear_transient_buffers(self) -> None:
        with self._live_frame_lock:
            self._latest_live_frame = None

    # ------------------------------------------------------------------
    # Hardware Detection & Device Selection (Section 5)
    # ------------------------------------------------------------------

    @staticmethod
    def _preferred_backend() -> int:
        if not _CV2_INSTALLED:
            return 0
        if sys.platform == "win32" and hasattr(cv2, "CAP_DSHOW"):
            return cv2.CAP_DSHOW
        return getattr(cv2, "CAP_ANY", 0)

    def _get_windows_camera_names(self) -> List[str]:
        """Best-effort retrieval of friendly Windows camera names without raising."""
        if sys.platform != "win32":
            return []
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-PnpDevice -Class Camera -Status OK -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FriendlyName",
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        except Exception:
            pass
        return []

    def detect_cameras(self, max_probe: Optional[int] = None, force_refresh: bool = False) -> List[CameraDeviceInfo]:
        """
        Discovers connected camera devices without hardcoding index 0.
        Note: Does not transmit any image data; checks device openability only.
        """
        if not _CV2_INSTALLED:
            return []

        now = time.monotonic()
        if not force_refresh and self._cached_devices and (now - self._devices_cached_at) < 10.0:
            return list(self._cached_devices)

        probe_limit = max_probe if max_probe is not None else self.config.max_probe_devices
        friendly_names = self._get_windows_camera_names()
        discovered: List[CameraDeviceInfo] = []
        backend = self._preferred_backend()

        with self._hw_lock:
            consecutive_misses = 0
            for idx in range(probe_limit):
                if self._observing and self._active_device_index == idx:
                    name = (
                        friendly_names[idx]
                        if idx < len(friendly_names)
                        else f"Camera Device #{idx}"
                    )
                    discovered.append(
                        CameraDeviceInfo(
                            index=idx,
                            name=f"{name} (Active in Live Observation)",
                            backend="ACTIVE",
                            available=True,
                            resolution=(self.config.resolution_width, self.config.resolution_height),
                        )
                    )
                    consecutive_misses = 0
                    continue

                cap = None
                opened = False
                backend_label = "CAP_DSHOW" if sys.platform == "win32" else "CAP_ANY"
                res: Optional[Tuple[int, int]] = None
                try:
                    cap = cv2.VideoCapture(idx, backend)
                    if not cap or not cap.isOpened():
                        if cap is not None:
                            cap.release()
                        cap = cv2.VideoCapture(idx)
                        backend_label = "CAP_ANY"

                    if cap and cap.isOpened():
                        opened = True
                        w = int(cap.get(getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3)) or 0)
                        h = int(cap.get(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4)) or 0)
                        if w > 0 and h > 0:
                            res = (w, h)
                except Exception as e:
                    logger.debug(f"Camera probe index {idx} failed: {e}")
                finally:
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass

                if opened:
                    name = (
                        friendly_names[idx]
                        if idx < len(friendly_names)
                        else f"Camera Device #{idx}"
                    )
                    discovered.append(
                        CameraDeviceInfo(
                            index=idx,
                            name=name,
                            backend=backend_label,
                            available=True,
                            resolution=res,
                        )
                    )
                    consecutive_misses = 0
                else:
                    consecutive_misses += 1
                    # Stop early after missing index 0 and 1, unless higher devices exist
                    if idx >= 1 and consecutive_misses >= 2:
                        break

        self._cached_devices = discovered
        self._devices_cached_at = time.monotonic()
        return list(discovered)

    def _probe_devices_unlocked(self, max_probe: int = 4, skip_index: Optional[int] = None) -> List[CameraDeviceInfo]:
        """Internal probe helper callable while `_hw_lock` is already held."""
        if not _CV2_INSTALLED:
            return []
        backend = self._preferred_backend()
        discovered: List[CameraDeviceInfo] = []
        for idx in range(max_probe):
            if skip_index is not None and idx == skip_index:
                continue
            cap = None
            try:
                cap = cv2.VideoCapture(idx, backend)
                if not cap or not cap.isOpened():
                    if cap is not None:
                        cap.release()
                    cap = cv2.VideoCapture(idx)
                if cap and cap.isOpened():
                    discovered.append(
                        CameraDeviceInfo(
                            index=idx,
                            name=f"Camera Device #{idx}",
                            backend="CAP_DSHOW" if sys.platform == "win32" else "CAP_ANY",
                            available=True,
                        )
                    )
                    self._cached_devices = list(discovered)
                    self._devices_cached_at = time.monotonic()
                    break
            except Exception:
                pass
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
        return discovered

    def resolve_device_index(self, requested_device: Optional[int | str] = None) -> int:
        """Resolves explicit index or config default ('auto', int, or friendly device name)."""
        target = requested_device if requested_device is not None else self.config.default_device
        if isinstance(target, int):
            return target
        if isinstance(target, str):
            cleaned = target.strip()
            if cleaned.isdigit():
                return int(cleaned)
            if cleaned.lower() == "auto":
                if self._cached_devices:
                    return self._cached_devices[0].index
                return 0
            devices = self.detect_cameras()
            for dev in devices:
                if cleaned.lower() in dev.name.lower():
                    return dev.index
            if devices:
                return devices[0].index
        return 0

    # ------------------------------------------------------------------
    # Frame Quality, Preprocessing & Compression (Section 5 & 9)
    # ------------------------------------------------------------------

    @staticmethod
    def assess_frame_quality(frame: Any) -> FrameQuality:
        """Evaluates brightness and sharpness without external dependencies beyond OpenCV."""
        warnings: List[str] = []
        mean_brightness = 128.0
        blur_score = 100.0

        try:
            if len(frame.shape) == 3 and frame.shape[2] >= 3 and _CV2_INSTALLED:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            else:
                gray = frame

            mean_brightness = float(gray.mean())
            if _CV2_INSTALLED and hasattr(cv2, "Laplacian"):
                cv_64f = getattr(cv2, "CV_64F", 6)
                blur_score = float(cv2.Laplacian(gray, cv_64f).var())
        except Exception as e:
            logger.debug(f"Frame quality assessment skipped: {e}")

        is_pitch_black = mean_brightness < 4.0
        is_dark = mean_brightness < 25.0
        is_blurry = (not is_pitch_black) and blur_score < 15.0

        if is_pitch_black:
            warnings.append("Pitch-black frame (lens may be covered, blocked, or camera obstructed).")
        elif is_dark:
            warnings.append("Poor/low lighting detected; object details may be uncertain.")

        if is_blurry:
            warnings.append("Image appears blurry or out of focus; confidence may be reduced.")

        return FrameQuality(
            mean_brightness=round(mean_brightness, 2),
            blur_score=round(blur_score, 2),
            is_dark=is_dark,
            is_pitch_black=is_pitch_black,
            is_blurry=is_blurry,
            warnings=warnings,
        )

    def preprocess_frame(self, frame: Any) -> Tuple[bytes, int, int]:
        """Validates, converts BGR->RGB, resizes within configured bounds, and JPEG-compresses in memory."""
        if frame is None or not hasattr(frame, "shape") or len(frame.shape) < 2:
            raise CameraHardwareError("Captured invalid or empty camera frame.")

        h_raw, w_raw = frame.shape[:2]
        if h_raw <= 0 or w_raw <= 0 or getattr(frame, "size", 0) == 0:
            raise CameraHardwareError("Captured camera frame has zero dimensions.")

        if _CV2_INSTALLED:
            rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        else:
            rgb_frame = frame

        if not _PIL_INSTALLED:
            raise RuntimeError("Pillow (PIL) library is required for image compression.")

        img = Image.fromarray(rgb_frame)
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGB")

        # Respect configured max resolution / longest edge
        max_edge = min(
            self.config.max_image_edge,
            max(self.config.resolution_width, self.config.resolution_height),
        )
        w, h = img.size
        longest = max(w, h)
        if longest > max_edge and max_edge > 0:
            ratio = max_edge / float(longest)
            new_w = max(1, int(w * ratio))
            new_h = max(1, int(h * ratio))
            resampling = getattr(Image, "LANCZOS", Image.BICUBIC)
            img = img.resize((new_w, new_h), resampling)

        final_w, final_h = img.size
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.config.image_quality, optimize=True)
        jpeg_bytes = buf.getvalue()
        if not jpeg_bytes:
            raise CameraHardwareError("Image compression produced empty JPEG output.")

        return jpeg_bytes, final_w, final_h

    def capture_frame_sync(self, device_index: Optional[int | str] = None) -> CameraFrame:
        """
        Synchronously captures a single frame from an authorized camera and releases the hardware immediately.
        """
        self.ensure_authorized()

        if not _CV2_INSTALLED:
            raise RuntimeError("opencv-python is not installed. Cannot access camera.")
        if not _PIL_INSTALLED:
            raise RuntimeError("Pillow is not installed. Cannot process camera images.")

        # If live observation is active on the target device, reuse or wait briefly for the latest sampled frame
        if self._observing:
            target_idx = self._active_device_index if device_index is None else self.resolve_device_index(device_index)
            if self._active_device_index is None or target_idx == self._active_device_index:
                wait_deadline = time.monotonic() + 1.5
                while self._observing and time.monotonic() < wait_deadline:
                    with self._live_frame_lock:
                        if self._latest_live_frame is not None and (
                            time.monotonic() - self._latest_live_frame.captured_at
                        ) <= max(2.5, self.config.frame_interval_seconds * 2.5):
                            return self._latest_live_frame
                    time.sleep(0.05)

        resolved_idx = self.resolve_device_index(device_index)
        backend = self._preferred_backend()

        with self._hw_lock:
            self.ensure_authorized()
            cap = None
            try:
                self._emit_indicator(True, "on_demand_capture", resolved_idx)
                cap = cv2.VideoCapture(resolved_idx, backend)
                if not cap or not cap.isOpened():
                    if cap is not None:
                        cap.release()
                    cap = cv2.VideoCapture(resolved_idx)

                if not cap or not cap.isOpened():
                    # If auto mode failed on default index 0, probe other camera indices once
                    if device_index is None and str(self.config.default_device).strip().lower() == "auto":
                        alt_devices = [
                            d for d in self._probe_devices_unlocked(max_probe=self.config.max_probe_devices, skip_index=resolved_idx)
                        ]
                        if alt_devices:
                            resolved_idx = alt_devices[0].index
                            cap = cv2.VideoCapture(resolved_idx, backend)
                            if not cap or not cap.isOpened():
                                if cap is not None:
                                    cap.release()
                                cap = cv2.VideoCapture(resolved_idx)

                if not cap or not cap.isOpened():
                    self._last_error = f"Camera #{resolved_idx} not detected or already in use."
                    raise CameraHardwareError(
                        f"Could not open camera #{resolved_idx}. Ensure a camera is connected and not locked by another application."
                    )

                # Request configured capture resolution cleanly (best-effort)
                try:
                    cap.set(getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3), self.config.resolution_width)
                    cap.set(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4), self.config.resolution_height)
                except Exception:
                    pass

                # Warm up camera sensor up to 3 frames for auto-exposure stabilization
                ret, frame = False, None
                for _ in range(3):
                    if not self.is_authorized():
                        raise CameraPrivacyError("DISABLED_DURING_CAPTURE", "Camera was disabled during capture.")
                    ret, frame = cap.read()
                    if not ret or frame is None:
                        break

                if not ret or frame is None:
                    self._last_error = f"Camera #{resolved_idx} returned an invalid or empty frame."
                    raise CameraHardwareError(
                        f"Camera #{resolved_idx} opened, but failed to capture a valid frame (it may be busy or covered)."
                    )

                quality = self.assess_frame_quality(frame)
                jpeg_bytes, final_w, final_h = self.preprocess_frame(frame)
                now = time.monotonic()
                self._last_capture_at = now
                self._last_error = None

                return CameraFrame(
                    image_bytes=jpeg_bytes,
                    width=final_w,
                    height=final_h,
                    device_index=resolved_idx,
                    captured_at=now,
                    quality=quality,
                )
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                self._emit_indicator(False, "on_demand_capture", resolved_idx)

    async def capture_frame(self, device_index: Optional[int | str] = None) -> CameraFrame:
        """Async wrapper around capture_frame_sync."""
        self.ensure_authorized()
        async with self._get_async_lock():
            loop = asyncio.get_running_loop()
            return await asyncio.wait_for(
                loop.run_in_executor(None, self.capture_frame_sync, device_index),
                timeout=self.config.processing_timeout_seconds,
            )

    # ------------------------------------------------------------------
    # Controlled Live Visual Observation Session (Section 5)
    # ------------------------------------------------------------------

    async def start_observation(
        self,
        interval_seconds: Optional[float] = None,
        max_duration_seconds: Optional[int] = None,
        device_index: Optional[int | str] = None,
        show_preview: bool = False,
    ) -> Dict[str, Any]:
        """
        Starts a bounded, resource-controlled background frame sampler.
        Controlled frame sampling prevents sending every frame continuously to the AI model.
        """
        self.ensure_authorized()

        if self._observing and self._observation_task and not self._observation_task.done():
            return {
                "already_running": True,
                "device_index": self._active_device_index,
                "max_duration_seconds": self.config.max_observation_seconds,
                "status": self.get_status_snapshot(),
            }

        if not _CV2_INSTALLED:
            raise RuntimeError("opencv-python is not installed. Cannot start camera observation.")

        interval = max(0.25, min(30.0, float(interval_seconds or self.config.frame_interval_seconds)))
        max_dur = max(5, min(300, int(max_duration_seconds or self.config.max_observation_seconds)))
        resolved_idx = self.resolve_device_index(device_index)

        # Quick pre-check before starting async loop
        devices = await asyncio.get_running_loop().run_in_executor(None, self.detect_cameras)
        if not devices and device_index is None:
            raise CameraHardwareError("No camera device detected on this system.")

        self._stop_event.clear()
        self._observing = True
        self._observation_started_at = time.monotonic()
        self._observation_frames_sampled = 0

        self._observation_task = asyncio.create_task(
            self._observation_loop(resolved_idx, interval, max_dur, show_preview),
            name=f"live-camera-observation-{resolved_idx}",
        )
        return {
            "already_running": False,
            "started": True,
            "device_index": resolved_idx,
            "interval_seconds": interval,
            "max_duration_seconds": max_dur,
            "show_preview": show_preview,
            "status": self.get_status_snapshot(),
        }

    async def _observation_loop(
        self,
        device_index: int,
        interval: float,
        max_duration: int,
        show_preview: bool,
    ) -> None:
        loop = asyncio.get_running_loop()
        logger.info(
            f"🔴 [CAMERA LIVE SESSION] Started on device #{device_index} "
            f"(interval={interval:.2f}s, max_duration={max_duration}s, preview={show_preview})"
        )
        try:
            await loop.run_in_executor(
                None, self._blocking_observation_worker, device_index, interval, max_duration, show_preview
            )
        except asyncio.CancelledError:
            self._stop_event.set()
            logger.info("⚪ [CAMERA LIVE SESSION] Cancelled.")
        except Exception as e:
            self._last_error = str(e)
            logger.error(f"Live observation worker error: {e}")
        finally:
            self._observing = False
            self._emit_indicator(False, "live_observation_ended", device_index)
            if not self.is_authorized():
                self._clear_transient_buffers()

    def _blocking_observation_worker(
        self,
        device_index: int,
        interval: float,
        max_duration: int,
        show_preview: bool,
    ) -> None:
        backend = self._preferred_backend()
        cap = None
        preview_open = False
        window_name = "Cynthia Live Camera Vision (Press Q or ESC to stop)"
        start_time = time.monotonic()

        try:
            with self._hw_lock:
                self._emit_indicator(True, "live_observation", device_index)
                cap = cv2.VideoCapture(device_index, backend)
                if not cap or not cap.isOpened():
                    if cap is not None:
                        cap.release()
                    cap = cv2.VideoCapture(device_index)

                if not cap or not cap.isOpened():
                    raise CameraHardwareError(f"Unable to open camera #{device_index} for live observation.")

                try:
                    cap.set(getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3), self.config.resolution_width)
                    cap.set(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4), self.config.resolution_height)
                except Exception:
                    pass

            while not self._stop_event.is_set() and self.is_authorized():
                elapsed = time.monotonic() - start_time
                if elapsed >= max_duration:
                    logger.info(f"[CAMERA LIVE SESSION] Reached max duration ({max_duration}s); stopping.")
                    break

                ret, frame = cap.read()
                if ret and frame is not None:
                    quality = self.assess_frame_quality(frame)
                    jpeg_bytes, w, h = self.preprocess_frame(frame)
                    now = time.monotonic()
                    cam_frame = CameraFrame(
                        image_bytes=jpeg_bytes,
                        width=w,
                        height=h,
                        device_index=device_index,
                        captured_at=now,
                        quality=quality,
                    )
                    with self._live_frame_lock:
                        self._latest_live_frame = cam_frame
                    self._observation_frames_sampled += 1
                    self._last_capture_at = now
                    self._last_error = None

                    if show_preview:
                        try:
                            overlay = frame.copy()
                            cv2.putText(
                                overlay,
                                "CYNTHIA VISION ACTIVE | Q/ESC to Stop",
                                (16, 32),
                                getattr(cv2, "FONT_HERSHEY_SIMPLEX", 0),
                                0.7,
                                (0, 0, 255),
                                2,
                            )
                            cv2.imshow(window_name, overlay)
                            preview_open = True
                            key = cv2.waitKey(1) & 0xFF
                            if key in (ord("q"), ord("Q"), 27):
                                logger.info("[CAMERA LIVE SESSION] User stopped preview window.")
                                self._stop_event.set()
                                break
                        except Exception as preview_err:
                            logger.debug(f"Preview window unavailable: {preview_err}")
                            show_preview = False

                # Wait cleanly in small increments so stop_event interrupts promptly
                self._stop_event.wait(timeout=interval)
        finally:
            if preview_open:
                try:
                    cv2.destroyWindow(window_name)
                except Exception:
                    pass
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass

    def _stop_live_sync(self, cancel_task: bool = False) -> bool:
        was_running = self._observing or (self._observation_task is not None and not self._observation_task.done())
        self._stop_event.set()
        self._observing = False
        if cancel_task and self._observation_task and not self._observation_task.done():
            try:
                self._observation_task.cancel()
            except Exception:
                pass
        return was_running

    async def stop_observation(self, clear_visual_context: bool = False) -> Dict[str, Any]:
        """Immediately stops any active live observation session and releases camera hardware."""
        was_running = self._stop_live_sync(cancel_task=False)
        task = self._observation_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.5)
            except asyncio.TimeoutError:
                try:
                    task.cancel()
                except Exception:
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        self._observation_task = None
        self._clear_transient_buffers()
        if clear_visual_context:
            self.visual_context.clear()
        self._emit_indicator(False, "stopped_by_user", None)
        return {
            "stopped": True,
            "was_running": was_running,
            "status": self.get_status_snapshot(),
        }

    # ------------------------------------------------------------------
    # Multimodal AI Analysis (Section 6)
    # ------------------------------------------------------------------

    @staticmethod
    def _vision_fallback_models() -> List[str]:
        primary = os.getenv("GEMINI_VISION_MODEL", "gemini-3.5-flash-lite").strip()
        fallback = os.getenv("GEMINI_VISION_FALLBACK_MODEL", "gemini-flash-lite-latest").strip()
        models = [primary] if primary else ["gemini-3.5-flash-lite"]
        if fallback and fallback not in models:
            models.append(fallback)
        for m in ("gemini-3.8-flash", "gemini-flash-latest"):
            if m not in models:
                models.append(m)
        return models

    def _build_vision_prompt(
        self,
        query: str,
        mode: str,
        quality: FrameQuality,
        recent_context: Optional[VisualObservation] = None,
    ) -> str:
        quality_note = (
            f"\nFRAME QUALITY WARNINGS: {'; '.join(quality.warnings)}"
            if quality.warnings
            else ""
        )
        prior_note = (
            f"\nRECENT PRIOR SCENE CONTEXT ({recent_context.age_seconds():.1f}s ago): {recent_context.scene_description}"
            if recent_context
            else ""
        )
        mode_guidance = ""
        if mode == "read_text":
            mode_guidance = (
                "Focus especially on accurately transcribing ALL readable text, handwriting, labels, "
                "printed documents, books, or screens visible in front of the camera. If parts are illegible, say so explicitly."
            )
        elif mode == "object_focus":
            mode_guidance = "Focus on identifying the main object(s), their colors, brand/type if clear, and intended purpose."

        return (
            "You are the multimodal real-world visual perception module for Cynthia AI Assistant.\n"
            f"USER QUESTION / GOAL: {query}\n"
            f"{mode_guidance}{quality_note}{prior_note}\n\n"
            "STRICT HONESTY RULES:\n"
            "- Describe ONLY what is clearly observable in the camera image.\n"
            "- If the frame is dark, blurry, occluded, or unclear, state low confidence or uncertainty honestly — NEVER invent objects or fake text.\n"
            "- Do NOT perform facial recognition or guess specific people's identities.\n\n"
            "Return ONLY a valid JSON object (no markdown fences) with these exact keys:\n"
            "{\n"
            '  "main_objects": ["object1", "object2"],\n'
            '  "object_descriptions": "concise description of key objects",\n'
            '  "scene_description": "concise overall description of the scene/surroundings",\n'
            '  "visible_text": "exact visible text or \'None\'",\n'
            '  "spatial_relationships": "where main items are relative to each other (left/right/held/on desk)",\n'
            '  "colors_and_characteristics": "notable colors, materials, shapes",\n'
            '  "confidence": "High | Medium | Low (with brief reason if Medium/Low)",\n'
            '  "important_observations": "direct answer / practical takeaway for user question"\n'
            "}"
        )

    @staticmethod
    def _parse_structured_response(raw_text: str, query: str, frame: CameraFrame) -> VisualObservation:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)

        data: Dict[str, Any] = {}
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            # Fallback when model responds in plain prose
            data = {
                "main_objects": [],
                "object_descriptions": "",
                "scene_description": cleaned,
                "visible_text": "None",
                "spatial_relationships": "",
                "colors_and_characteristics": "",
                "confidence": "Medium",
                "important_observations": cleaned,
            }

        objs = data.get("main_objects") or []
        if isinstance(objs, str):
            objs = [o.strip() for o in objs.split(",") if o.strip()]
        elif not isinstance(objs, list):
            objs = [str(objs)]

        return VisualObservation(
            timestamp=frame.captured_at,
            formatted_time=datetime.now().strftime("%I:%M:%S %p"),
            device_index=frame.device_index,
            query=query,
            main_objects=[str(x) for x in objs],
            object_descriptions=str(data.get("object_descriptions", "")),
            scene_description=str(data.get("scene_description", "")),
            visible_text=str(data.get("visible_text", "None")),
            spatial_relationships=str(data.get("spatial_relationships", "")),
            colors_and_characteristics=str(data.get("colors_and_characteristics", "")),
            confidence=str(data.get("confidence", "Medium")),
            important_observations=str(data.get("important_observations", "")),
            raw_summary=cleaned,
            quality_warnings=list(frame.quality.warnings),
        )

    def _call_gemini_vision_sync(self, image_bytes: bytes, prompt: str) -> str:
        if not _GENAI_INSTALLED:
            raise RuntimeError("google-genai library is not installed.")
        if not gemini_key_manager.has_valid_key():
            raise RuntimeError("GEMINI_API_KEY not found in environment variables.")

        timeout_ms = int(self.config.processing_timeout_seconds * 1000)
        models = self._vision_fallback_models()

        def _api_call(active_key: str, model_name: str) -> str:
            client = genai.Client(
                api_key=active_key,
                http_options=genai_types.HttpOptions(timeout=timeout_ms),
            )
            image_part = genai_types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")
            response = client.models.generate_content(
                model=model_name,
                contents=[image_part, prompt],
            )
            try:
                if response.text:
                    return response.text.strip()
            except (ValueError, AttributeError):
                pass

            if hasattr(response, "candidates") and response.candidates:
                finish_reason = getattr(response.candidates[0], "finish_reason", None)
                if finish_reason and str(finish_reason).upper() not in ("STOP", "FINISH_REASON_UNSPECIFIED"):
                    raise RuntimeError(f"Vision analysis blocked by safety filter ({finish_reason}).")
            raise RuntimeError("Vision model returned an empty response.")

        return gemini_key_manager.execute_with_retry(
            _api_call,
            max_retries_per_key=1,
            fallback_models=models,
        )

    async def analyze_frame(
        self,
        frame: CameraFrame,
        query: str,
        mode: str = "auto",
    ) -> VisualObservation:
        """
        Sends an authorized in-memory frame to the configured multimodal AI model
        and records a lightweight summary (without raw image bytes) in VisualContextMemory.
        """
        self.ensure_authorized()

        if frame.quality.is_pitch_black:
            # Handle pitch-black / covered lens cleanly without wasting unnecessary API tokens unless forced
            obs = VisualObservation(
                timestamp=frame.captured_at,
                formatted_time=datetime.now().strftime("%I:%M:%S %p"),
                device_index=frame.device_index,
                query=query,
                main_objects=[],
                object_descriptions="",
                scene_description="The camera image is completely dark/black.",
                visible_text="None",
                spatial_relationships="",
                colors_and_characteristics="Dark / obstructed frame",
                confidence="Low (pitch-black image — lens covered, blocked, or no lighting)",
                important_observations=(
                    "Cannot identify anything because the camera frame is completely dark. "
                    "Please check if the camera shutter is closed or turn on lighting."
                ),
                raw_summary="Camera frame is pitch dark / obstructed.",
                quality_warnings=list(frame.quality.warnings),
            )
            self.visual_context.add(obs)
            return obs

        prior = self.visual_context.recent_within(self.config.visual_context_ttl_seconds * 2.0)
        prompt = self._build_vision_prompt(query, mode, frame.quality, prior)
        loop = asyncio.get_running_loop()

        raw_text = await asyncio.wait_for(
            loop.run_in_executor(None, self._call_gemini_vision_sync, frame.image_bytes, prompt),
            timeout=max(20.0, self.config.processing_timeout_seconds * 2.0),
        )
        obs = self._parse_structured_response(raw_text, query, frame)
        self.visual_context.add(obs)
        return obs

    async def capture_and_analyze(
        self,
        query: str,
        mode: str = "auto",
        device_index: Optional[int | str] = None,
        allow_recent_context: bool = False,
    ) -> Tuple[VisualObservation, bool]:
        """
        Primary visual perception entry point.
        If `allow_recent_context` is True and a fresh observation exists within TTL,
        returns `(recent_obs, True)` without re-capturing hardware unnecessarily.
        Otherwise captures a fresh authorized frame and runs AI vision analysis -> `(new_obs, False)`.
        """
        self.ensure_authorized()

        if allow_recent_context:
            recent = self.visual_context.recent_within(self.config.visual_context_ttl_seconds)
            if recent is not None and not recent.quality_warnings:
                return recent, True

        frame = await self.capture_frame(device_index=device_index)
        obs = await self.analyze_frame(frame, query=query, mode=mode)
        return obs, False

    @staticmethod
    def format_error_message(err: Exception) -> str:
        """Maps technical failures into clear, non-crashing, key-sanitized responses."""
        if isinstance(err, CameraPrivacyError):
            return f"[{err.code}] {err}"

        msg = _mask_sensitive_text(str(err))
        low = msg.lower()
        if isinstance(err, asyncio.TimeoutError) or "timeout" in low or "timed out" in low:
            return "Camera vision analysis timed out. Please try again in better lighting or a moment."
        if any(term in low for term in ("429", "quota", "rate-limit", "resource_exhausted")):
            return "Gemini Vision API quota exceeded or rate-limited right now. Please try again shortly."
        if any(term in low for term in ("api_key_invalid", "401", "403", "unauthorized", "invalid api key")):
            return "Gemini Vision authentication failed. Please verify your API key in .env.local."
        if any(term in low for term in ("404", "not found", "not supported", "no longer available")):
            return "The configured multimodal vision model is currently unavailable or unsupported for images."
        if any(term in low for term in ("connection", "network", "dns", "socket", "unreachable")):
            return "Network failure while contacting the multimodal vision service. Please check internet access."
        return f"Camera vision could not complete: {msg}"


# Global singleton service shared across tools and lifecycle hooks
live_camera_service = LiveCameraService()
