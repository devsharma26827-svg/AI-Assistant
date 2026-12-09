"""
Comprehensive 42-Case Computer-Use Evaluation Suite (Phases 3, 4, 5, 6, 10).

Uses a stateful multi-app Windows UIA world + real temporary workspace files (`tmp_path`)
and tests Cynthia's REAL production `AgentDesktopProvider`, `LegacyComputerUseProvider`,
`ComputerUseRouter`, `IndependentVerifier`, and `desktop_automation_tools` end-to-end
without weakening assertions or disabling verification.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import shutil
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.computer_use import (
    AgentDesktopMcpClient,
    AgentDesktopProvider,
    AgentDesktopResponse,
    ComputerUseConfig,
    ComputerUseRouter,
    LegacyComputerUseProvider,
)
from services.task_verifier import (
    IndependentVerifier,
    TaskStatus,
    contains_forbidden_success_phrase,
)


def _env_ok(cmd: str, data: Any = None) -> dict[str, Any]:
    return {"version": "2.7", "ok": True, "command": cmd, "data": data if data is not None else {}}


def _env_err(cmd: str, code: str, message: str, *, delivery: str = "not_delivered", retry: str = "safe") -> dict[str, Any]:
    return {
        "version": "2.7",
        "ok": False,
        "command": cmd,
        "error": {
            "code": code,
            "message": message,
            "disposition": {"delivery": delivery, "retry": retry},
        },
    }


@dataclass
class VirtualWindow:
    win_id: str
    app: str
    title: str
    bounds: dict[str, int]
    focused: bool = False
    minimized: bool = False
    maximized: bool = False
    elements: list[dict[str, Any]] = field(default_factory=list)
    surfaces: list[str] = field(default_factory=list)
    truncated: bool = False
    unsaved_dirty: bool = False
    file_path: Path | None = None
    editor_text: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class StatefulDesktopWorld:
    """
    Stateful desktop UIA environment modeling multiple Windows applications
    (Calculator, Notepad, Settings, Explorer, FormApp) backed by real files in `workspace`.
    """

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.windows: dict[str, VirtualWindow] = {}
        self.snap_seq = 0
        self.ref_lookup: dict[str, tuple[str, dict[str, Any]]] = {}
        self.stale_once_refs: set[str] = set()
        self.force_click_noop: bool = False
        self.force_enum_fail: bool = False
        self.force_alert_on_click: bool = False
        self.drop_next_get_value: bool = False
        self.launch_delay_polls: int = 0
        self.call_log: list[tuple[str, dict[str, Any]]] = []

    def add_window(self, win: VirtualWindow) -> None:
        if win.focused:
            for w in self.windows.values():
                w.focused = False
        self.windows[win.win_id] = win

    def spawn_calculator(self, win_id: str = "w-calc", focused: bool = True) -> VirtualWindow:
        w = VirtualWindow(
            win_id=win_id,
            app="Calculator",
            title="Calculator",
            bounds={"x": 50, "y": 50, "width": 340, "height": 520},
            focused=focused,
            extra={"expr": "", "display": "0"},
            elements=[
                {"role": "statictext", "name": "Display", "value": "0"},
                {"role": "button", "name": "Two", "digit": "2"},
                {"role": "button", "name": "Plus", "digit": "+"},
                {"role": "button", "name": "Three", "digit": "3"},
                {"role": "button", "name": "Equals", "digit": "="},
                {"role": "button", "name": "Clear", "digit": "C"},
            ],
        )
        self.add_window(w)
        return w

    def spawn_notepad(
        self,
        win_id: str = "w-np",
        title: str = "Untitled - Notepad",
        file_path: Path | None = None,
        initial_text: str = "",
        focused: bool = True,
    ) -> VirtualWindow:
        w = VirtualWindow(
            win_id=win_id,
            app="Notepad",
            title=title,
            bounds={"x": 120, "y": 80, "width": 760, "height": 540},
            focused=focused,
            file_path=file_path,
            editor_text=initial_text,
            elements=[
                {"role": "menuitem", "name": "File"},
                {"role": "menuitem", "name": "Edit"},
                {"role": "textfield", "name": "Text Editor", "value": initial_text},
                {"role": "button", "name": "Save", "states": []},
                {"role": "button", "name": "Save As", "states": []},
            ],
        )
        self.add_window(w)
        return w

    def spawn_settings(self, win_id: str = "w-set", focused: bool = True) -> VirtualWindow:
        w = VirtualWindow(
            win_id=win_id,
            app="SystemSettings",
            title="Settings",
            bounds={"x": 160, "y": 90, "width": 980, "height": 680},
            focused=focused,
            extra={"page": "Home", "dark_mode": False, "power_mode": "Balanced", "telemetry": True},
            elements=[
                {"role": "menuitem", "name": "Personalization"},
                {"role": "menuitem", "name": "Preferences"},
                {"role": "checkbox", "name": "Dark Mode", "states": []},
                {"role": "checkbox", "name": "Diagnostics Toggle", "states": ["checked"]},
                {"role": "combobox", "name": "Power Mode", "value": "Balanced"},
                {"role": "scrollarea", "name": "Settings List", "value": "top"},
                {"role": "button", "name": "Home Button"},
            ],
        )
        self.add_window(w)
        return w

    def spawn_form_app(self, win_id: str = "w-form", focused: bool = True) -> VirtualWindow:
        w = VirtualWindow(
            win_id=win_id,
            app="FormApp",
            title="Profile Form",
            bounds={"x": 200, "y": 100, "width": 640, "height": 500},
            focused=focused,
            extra={"submitted": False},
            elements=[
                {"role": "textfield", "name": "Full Name", "value": ""},
                {"role": "textfield", "name": "Email Address", "value": ""},
                {"role": "combobox", "name": "Role", "value": "Viewer"},
                {"role": "checkbox", "name": "Accept Terms", "states": []},
                {"role": "button", "name": "Submit Form"},
            ],
        )
        self.add_window(w)
        return w

    async def execute(
        self,
        cli_args: list[str],
        *,
        mcp_tool: str | None = None,
        mcp_args: dict[str, Any] | None = None,
        stdin_text: str | None = None,
        timeout_ms: int | None = None,
    ) -> AgentDesktopResponse:
        cmd = mcp_tool or (cli_args[0] if cli_args else "")
        args = dict(mcp_args or {})
        self.call_log.append((cmd, args))

        if cmd == "desktop_status":
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {
                "permissions": {"accessibility": {"state": "granted"}},
                "state_root_privacy": {"ok": True},
                "platform": "windows",
                "version": "1.4.0",
            }))

        if cmd == "desktop_session_start":
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"session_id": "sess-eval"}))

        if cmd == "desktop_launch":
            app = str(args.get("app") or "")
            if app.lower() == "calculator":
                self.spawn_calculator()
            elif app.lower() == "notepad":
                self.spawn_notepad()
            elif app.lower() in {"settings", "systemsettings"}:
                self.spawn_settings()
            elif app.lower() == "formapp":
                self.spawn_form_app()
            else:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "NOT_FOUND", f"Unknown app '{app}'"))
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"app": app}))

        if cmd == "desktop_list_windows":
            if self.force_enum_fail:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "INTERNAL", "EnumWindows failed"))
            if self.launch_delay_polls > 0:
                self.launch_delay_polls -= 1
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, []))
            app_f = str(args.get("app") or "").lower()
            out = []
            for w in self.windows.values():
                if app_f and app_f not in w.app.lower():
                    continue
                out.append({
                    "id": w.win_id,
                    "app": w.app,
                    "title": w.title,
                    "bounds": dict(w.bounds),
                    "focused": w.focused,
                    "minimized": w.minimized,
                    "maximized": w.maximized,
                })
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, out))

        if cmd == "desktop_snapshot":
            win_id = str(args.get("window_id") or "")
            win = self.windows.get(win_id)
            if not win:
                app_f = str(args.get("app") or "").lower()
                win = next((w for w in self.windows.values() if app_f and app_f in w.app.lower()), None)
            if not win:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "WINDOW_NOT_FOUND", "No window"))

            self.snap_seq += 1
            sid = f"s{self.snap_seq}"
            tree = []
            for idx, el in enumerate(win.elements, start=1):
                ref = f"@{sid}:e{idx}"
                item = dict(el)
                item["ref"] = ref
                tree.append(item)
                self.ref_lookup[ref] = (win.win_id, el)

            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {
                "snapshot_id": sid,
                "window_id": win.win_id,
                "app": win.app,
                "title": win.title,
                "bounds": dict(win.bounds),
                "truncated": win.truncated,
                "surfaces": list(win.surfaces),
                "tree": tree,
            }))

        if cmd in {"desktop_click", "desktop_set_value", "desktop_clear", "desktop_check", "desktop_uncheck", "desktop_toggle", "desktop_select", "desktop_expand", "desktop_collapse", "desktop_scroll", "desktop_focus"}:
            ref = str(args.get("ref_id") or "")
            if ref in self.stale_once_refs:
                self.stale_once_refs.remove(ref)
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "STALE_REF", "Stored ref stale", delivery="not_delivered", retry="safe"))
            entry = self.ref_lookup.get(ref)
            if not entry:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "STALE_REF", "Unknown ref", delivery="not_delivered", retry="safe"))
            wid, el = entry
            win = self.windows.get(wid)
            if not win:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "WINDOW_NOT_FOUND", "Window gone"))

            if self.force_click_noop and cmd == "desktop_click":
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if self.force_alert_on_click and cmd == "desktop_click":
                win.surfaces = ["alert"]
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"surfaces": ["alert"], "disposition": {"delivery": "delivered"}}))

            # State transitions
            if cmd == "desktop_set_value":
                val = str(args.get("value") or "")
                el["value"] = val
                if win.app == "Notepad" and el["name"] == "Text Editor":
                    win.editor_text = val
                    win.unsaved_dirty = True
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_clear":
                el["value"] = ""
                if win.app == "Notepad" and el["name"] == "Text Editor":
                    win.editor_text = ""
                    win.unsaved_dirty = True
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_check":
                if "checked" not in el.setdefault("states", []):
                    el["states"].append("checked")
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_uncheck":
                el["states"] = [s for s in el.get("states", []) if s != "checked"]
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_toggle":
                states = el.setdefault("states", [])
                if "checked" in states:
                    states.remove("checked")
                else:
                    states.append("checked")
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_select":
                el["value"] = str(args.get("value") or "")
                if win.app == "SystemSettings" and el["name"] == "Power Mode":
                    win.extra["power_mode"] = el["value"]
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_expand":
                if "expanded" not in el.setdefault("states", []):
                    el["states"].append("expanded")
                win.elements.append({"role": "menuitem", "name": f"{el['name']} Export"})
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"surfaces": ["menu"], "disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_collapse":
                el["states"] = [s for s in el.get("states", []) if s != "expanded"]
                win.elements = [e for e in win.elements if e.get("name") != f"{el['name']} Export"]
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_scroll":
                el["value"] = f"scrolled_{args.get('direction', 'down')}"
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_focus":
                if "focused" not in el.setdefault("states", []):
                    el["states"].append("focused")
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

            if cmd == "desktop_click":
                self._apply_click_effect(win, el)
                return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"disposition": {"delivery": "delivered"}}))

        if cmd == "desktop_get":
            if self.drop_next_get_value:
                self.drop_next_get_value = False
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "ACTION_FAILED", "value_exceeds_read_limit"))
            ref = str(args.get("ref_id") or "")
            entry = self.ref_lookup.get(ref)
            if not entry:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "STALE_REF", "missing"))
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {"value": entry[1].get("value", "")}))

        if cmd == "desktop_is":
            ref = str(args.get("ref_id") or "")
            entry = self.ref_lookup.get(ref)
            if not entry:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "STALE_REF", "missing"))
            st = str(args.get("state") or "")
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {st: st in entry[1].get("states", [])}))

        if cmd == "desktop_focus_window":
            wid = str(args.get("window_id") or "")
            if wid not in self.windows:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "WINDOW_NOT_FOUND", "missing"))
            for w in self.windows.values():
                w.focused = w.win_id == wid
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        if cmd == "desktop_move_window":
            wid = str(args.get("window_id") or "")
            w = self.windows.get(wid)
            if not w:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "WINDOW_NOT_FOUND", "missing"))
            w.bounds["x"] = int(args["x"])
            w.bounds["y"] = int(args["y"])
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        if cmd == "desktop_resize_window":
            wid = str(args.get("window_id") or "")
            w = self.windows.get(wid)
            if not w:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "WINDOW_NOT_FOUND", "missing"))
            w.bounds["width"] = int(args["width"])
            w.bounds["height"] = int(args["height"])
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        if cmd == "desktop_minimize":
            w = self.windows.get(str(args.get("window_id") or ""))
            if w:
                w.minimized = True
                w.maximized = False
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        if cmd == "desktop_maximize":
            w = self.windows.get(str(args.get("window_id") or ""))
            if w:
                w.maximized = True
                w.minimized = False
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        if cmd == "desktop_restore":
            w = self.windows.get(str(args.get("window_id") or ""))
            if w and w.minimized:
                return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "POLICY_DENIED", "Restoring minimized window requires headed mode"))
            if w:
                w.maximized = False
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        if cmd == "desktop_close_app":
            app = str(args.get("app") or "").lower()
            to_del = [wid for wid, w in self.windows.items() if w.app.lower() == app and not w.unsaved_dirty]
            for wid in to_del:
                del self.windows[wid]
            return AgentDesktopResponse.from_envelope(cmd, _env_ok(cmd, {}))

        return AgentDesktopResponse.from_envelope(cmd, _env_err(cmd, "UNSUPPORTED", f"Unknown cmd {cmd}"))

    def _apply_click_effect(self, win: VirtualWindow, el: dict[str, Any]) -> None:
        if win.app == "Calculator":
            digit = el.get("digit", "")
            disp = next(e for e in win.elements if e["name"] == "Display")
            if digit == "C":
                win.extra["expr"] = ""
                win.extra["display"] = "0"
            elif digit == "=":
                expr = win.extra["expr"]
                if expr == "2+3":
                    win.extra["display"] = "5"
                else:
                    win.extra["display"] = str(eval(expr, {"__builtins__": {}}, {})) if expr else "0"
            elif digit:
                win.extra["expr"] = f"{win.extra['expr']}{digit}"
                win.extra["display"] = win.extra["expr"]
            disp["value"] = win.extra["display"]
        elif win.app == "Notepad":
            if el["name"] == "Save" and win.file_path:
                win.file_path.parent.mkdir(parents=True, exist_ok=True)
                win.file_path.write_text(win.editor_text, encoding="utf-8")
                win.unsaved_dirty = False
                win.title = f"{win.file_path.name} - Notepad"
                el["value"] = "Saved"
            elif el["name"] == "File Export":
                win.elements.append({"role": "statictext", "name": "Export Ready", "value": "Export Ready"})
        elif win.app == "SystemSettings":
            if el["name"] == "Preferences":
                win.extra["page"] = "Preferences"
                win.title = "Settings - Preferences"
            elif el["name"] == "Home Button":
                win.extra["page"] = "Home"
                win.title = "Settings"
        elif win.app == "FormApp" and el["name"] == "Submit Form":
            win.extra["submitted"] = True
            win.elements.append({"role": "statictext", "name": "Submission Confirmed", "value": "Submitted OK"})


def _make_router(world: StatefulDesktopWorld, legacy: LegacyComputerUseProvider | None = None) -> ComputerUseRouter:
    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = world.execute  # type: ignore[method-assign]
    provider.get_binary_path = lambda: "agent-desktop-eval.exe"  # type: ignore[method-assign]
    if legacy is None:
        legacy = MagicMock(spec=LegacyComputerUseProvider)
        legacy.click_element = AsyncMock(return_value="[FAILED] Target not handled by mock legacy fallback.")
        legacy.type_text = AsyncMock(return_value="[FAILED] Mock legacy type unavailable.")
        legacy.scroll = AsyncMock(return_value="[FAILED] Mock legacy scroll unavailable.")
        legacy.manage_window = AsyncMock(return_value="[FAILED] Mock legacy window action unavailable.")
        legacy.observe_screen = AsyncMock(return_value="[UNVERIFIED] Mock legacy screen observation.")
    return ComputerUseRouter(agent_desktop=provider, legacy=legacy)


# ===========================================================================
# LEVEL 1: BASIC TASKS (10 Cases)
# ===========================================================================

@pytest.mark.asyncio
async def test_l1_01_open_calculator(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    router = _make_router(world)
    res = await router.manage_window(action="launch", app_name="Calculator")
    assert res.startswith("[SUCCEEDED]")
    assert "w-calc" in world.windows


@pytest.mark.asyncio
async def test_l1_02_calculator_known_calculation(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    router = _make_router(world)
    report = await router.execute_task_plan(
        [
            {"kind": "interact", "action": "click", "target": "Two", "app_name": "Calculator"},
            {"kind": "interact", "action": "click", "target": "Plus", "app_name": "Calculator"},
            {"kind": "interact", "action": "click", "target": "Three", "app_name": "Calculator"},
            {"kind": "interact", "action": "click", "target": "Equals", "app_name": "Calculator", "expected_text": "5"},
        ],
        objective="Calculate 2 + 3 = 5",
    )
    assert report.status == TaskStatus.SUCCEEDED
    assert world.windows["w-calc"].extra["display"] == "5"


@pytest.mark.asyncio
async def test_l1_03_open_notepad(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    router = _make_router(world)
    res = await router.manage_window(action="launch", app_name="Notepad")
    assert res.startswith("[SUCCEEDED]")
    assert "w-np" in world.windows


@pytest.mark.asyncio
async def test_l1_04_notepad_type_exact_text(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad()
    router = _make_router(world)
    res = await router.interact(action="type", target="Text Editor", value="Hello Boss 2026!", app_name="Notepad")
    assert res.startswith("[SUCCEEDED]")
    assert world.windows["w-np"].editor_text == "Hello Boss 2026!"


@pytest.mark.asyncio
async def test_l1_05_notepad_select_and_replace_text(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad(initial_text="Old stale draft")
    router = _make_router(world)
    res = await router.interact(action="set_value", target="Text Editor", value="Fresh updated text", app_name="Notepad")
    assert res.startswith("[SUCCEEDED]")
    assert world.windows["w-np"].editor_text == "Fresh updated text"


@pytest.mark.asyncio
async def test_l1_06_open_and_close_menu(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad()
    router = _make_router(world)
    res_open = await router.interact(action="expand", target="File", app_name="Notepad")
    assert res_open.startswith("[SUCCEEDED]")
    assert any(e["name"] == "File Export" for e in world.windows["w-np"].elements)

    res_close = await router.interact(action="collapse", target="File", app_name="Notepad")
    assert res_close.startswith("[SUCCEEDED]")
    assert not any(e["name"] == "File Export" for e in world.windows["w-np"].elements)


@pytest.mark.asyncio
async def test_l1_07_click_specific_settings_option(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_settings()
    router = _make_router(world)
    res = await router.interact(action="click", target="Preferences", app_name="SystemSettings", expected_text="Settings - Preferences")
    assert res.startswith("[SUCCEEDED]")
    assert world.windows["w-set"].extra["page"] == "Preferences"


@pytest.mark.asyncio
async def test_l1_08_scroll_window(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_settings()
    router = _make_router(world)
    res = await router.interact(action="scroll", target="Settings List", value="down", app_name="SystemSettings")
    assert res.startswith("[SUCCEEDED]")


@pytest.mark.asyncio
async def test_l1_09_switch_between_applications(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad(focused=True)
    world.spawn_calculator(focused=False)
    router = _make_router(world)
    res = await router.manage_window(action="focus", app_name="Calculator")
    assert res.startswith("[SUCCEEDED]")
    assert world.windows["w-calc"].focused is True
    assert world.windows["w-np"].focused is False


@pytest.mark.asyncio
async def test_l1_10_close_test_application_safely(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator(focused=True)
    router = _make_router(world)
    res = await router.manage_window(action="close", app_name="Calculator")
    assert res.startswith("[SUCCEEDED]")
    assert "w-calc" not in world.windows


# ===========================================================================
# LEVEL 2: INTERMEDIATE TASKS (15 Cases)
# ===========================================================================

@pytest.mark.asyncio
async def test_l2_01_navigate_multiple_menus(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad()
    router = _make_router(world)
    report = await router.execute_task_plan([
        {"kind": "interact", "action": "expand", "target": "File", "app_name": "Notepad"},
        {"kind": "interact", "action": "click", "target": "File Export", "app_name": "Notepad", "expected_text": "Export Ready"},
    ])
    assert report.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_02_change_setting_and_verify_new_value(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_settings()
    router = _make_router(world)
    res = await router.interact(action="check", target="Dark Mode", app_name="SystemSettings", expected_state="checked")
    assert res.startswith("[SUCCEEDED]")
    dark = next(e for e in world.windows["w-set"].elements if e["name"] == "Dark Mode")
    assert "checked" in dark["states"]


@pytest.mark.asyncio
async def test_l2_03_create_folder_temp_workspace(tmp_path):
    target_dir = tmp_path / "cynthia_work" / "sub"
    target_dir.mkdir(parents=True)
    ev = IndependentVerifier.verify_directory_exists(target_dir)
    assert ev.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_04_create_text_file_exact_content(tmp_path):
    f = tmp_path / "note.txt"
    payload = "Exact Hinglish Content: Boss, sab verified hai!"
    f.write_text(payload, encoding="utf-8")
    ev = IndependentVerifier.verify_file_exists(f, expected_content=payload, exact=True)
    assert ev.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_05_save_file_specified_path(tmp_path):
    out_file = tmp_path / "saved_doc.txt"
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad(file_path=out_file)
    router = _make_router(world)
    report = await router.execute_task_plan([
        {"kind": "interact", "action": "set_value", "target": "Text Editor", "value": "Saved line 1", "app_name": "Notepad"},
        {"kind": "interact", "action": "click", "target": "Save", "app_name": "Notepad", "expected_text": "Saved"},
        {"kind": "verify_file", "path": str(out_file), "expected_content": "Saved line 1"},
    ])
    assert report.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_06_reopen_file_verify_contents(tmp_path):
    out_file = tmp_path / "reopen.txt"
    out_file.write_text("Persistent content v2", encoding="utf-8")
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad(win_id="w-reopen", title="reopen.txt - Notepad", file_path=out_file, initial_text=out_file.read_text(encoding="utf-8"))
    router = _make_router(world)
    report = await router.execute_task_plan([
        {"kind": "verify_ui", "app_name": "Notepad", "window_title": "reopen.txt - Notepad", "expected_text": "Persistent content v2"},
    ])
    assert report.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_07_copy_file_verify_contents(tmp_path):
    src = tmp_path / "source.txt"
    dst = tmp_path / "copied.txt"
    src.write_text("Important backup", encoding="utf-8")
    shutil.copy2(src, dst)
    ev = IndependentVerifier.verify_copy_and_source(src, dst, expected_content="Important backup")
    assert ev.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_08_rename_file_verify_new_name(tmp_path):
    old_p = tmp_path / "draft.txt"
    new_p = tmp_path / "final_report.txt"
    old_p.write_text("Final payload", encoding="utf-8")
    old_p.rename(new_p)
    assert not old_p.exists()
    ev = IndependentVerifier.verify_file_exists(new_p, expected_content="Final payload")
    assert ev.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_09_fill_multi_field_form(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_form_app()
    router = _make_router(world)
    report = await router.execute_task_plan([
        {"kind": "interact", "action": "set_value", "target": "Full Name", "value": "Dev Sharma", "app_name": "FormApp"},
        {"kind": "interact", "action": "set_value", "target": "Email Address", "value": "dev@example.com", "app_name": "FormApp"},
        {"kind": "interact", "action": "select", "target": "Role", "value": "Admin", "app_name": "FormApp"},
        {"kind": "interact", "action": "check", "target": "Accept Terms", "app_name": "FormApp"},
        {"kind": "interact", "action": "click", "target": "Submit Form", "app_name": "FormApp", "expected_text": "Submitted OK"},
    ])
    assert report.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l2_10_select_dropdown_option(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_settings()
    router = _make_router(world)
    res = await router.interact(action="select", target="Power Mode", value="Best performance", app_name="SystemSettings")
    assert res.startswith("[SUCCEEDED]")
    assert world.windows["w-set"].extra["power_mode"] == "Best performance"


@pytest.mark.asyncio
async def test_l2_11_checkbox_and_toggle_controls(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_settings()
    router = _make_router(world)
    assert (await router.interact(action="uncheck", target="Diagnostics Toggle", app_name="SystemSettings")).startswith("[SUCCEEDED]")
    assert (await router.interact(action="toggle", target="Dark Mode", app_name="SystemSettings")).startswith("[SUCCEEDED]")
    assert "checked" in next(e for e in world.windows["w-set"].elements if e["name"] == "Dark Mode")["states"]


@pytest.mark.asyncio
async def test_l2_12_application_loading_delay(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.launch_delay_polls = 2  # Empty on first 2 list_windows polls, then Notepad appears
    orig_exec = world.execute

    async def _delayed_exec(cli_args, **kwargs):
        if kwargs.get("mcp_tool") == "desktop_launch":
            world.spawn_notepad()
            return AgentDesktopResponse.from_envelope("desktop_launch", _env_ok("desktop_launch"))
        return await orig_exec(cli_args, **kwargs)

    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = _delayed_exec  # type: ignore[method-assign]
    provider.get_binary_path = lambda: "agent-desktop-eval.exe"  # type: ignore[method-assign]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.manage_window = AsyncMock(return_value="[FAILED] Legacy fallback should not run")
    router = ComputerUseRouter(agent_desktop=provider, legacy=legacy)

    res = await router.manage_window(action="launch", app_name="Notepad")
    assert res.startswith("[SUCCEEDED]")
    assert "w-np" in world.windows


@pytest.mark.asyncio
async def test_l2_13_confirmation_dialog_prevents_false_close_success(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w = world.spawn_notepad()
    w.unsaved_dirty = True
    router = _make_router(world)
    res = await router.manage_window(action="close", app_name="Notepad")
    assert res.startswith("[BLOCKED]")
    assert "w-np" in world.windows


@pytest.mark.asyncio
async def test_l2_14_multiple_windows_same_app_disambiguation(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w1 = world.spawn_notepad(win_id="w-np-1", title="notes.txt - Notepad", initial_text="Alpha", focused=True)
    w2 = world.spawn_notepad(win_id="w-np-2", title="todo.txt - Notepad", initial_text="Beta", focused=False)
    router = _make_router(world)

    # Without window_title, multiple Notepad windows must BLOCK instead of guessing silently!
    res_ambig = await router.interact(action="set_value", target="Text Editor", value="Mutated", app_name="Notepad")
    assert res_ambig.startswith("[BLOCKED]")
    assert w1.editor_text == "Alpha" and w2.editor_text == "Beta"

    # With exact window_title, ONLY w2 is edited cleanly
    res_exact = await router.interact(action="set_value", target="Text Editor", value="Beta Updated", app_name="Notepad", window_title="todo.txt - Notepad")
    assert res_exact.startswith("[SUCCEEDED]")
    assert w1.editor_text == "Alpha"
    assert w2.editor_text == "Beta Updated"


@pytest.mark.asyncio
async def test_l2_15_recover_from_interrupted_stale_interaction(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    router = _make_router(world)
    world.stale_once_refs.add("@s1:e2")  # "Two" will fail first with STALE_REF + retry=safe
    res = await router.interact(action="click", target="Two", app_name="Calculator")
    assert res.startswith("[SUCCEEDED]")
    assert world.windows["w-calc"].extra["display"] == "2"


# ===========================================================================
# LEVEL 3: COMPLEX MULTI-STEP & FAILURE-CONDITION TASKS (17 Cases)
# ===========================================================================

@pytest.mark.asyncio
async def test_l3_01_test_a_document_creation_end_to_end(tmp_path):
    doc_path = tmp_path / "meeting_notes.txt"
    expected_text = "Agenda: Release readiness & desktop verification"
    world = StatefulDesktopWorld(tmp_path)
    router = _make_router(world)

    # Attach save target after launch via custom world setup for Notepad
    world.spawn_notepad(win_id="w-np", title="Untitled - Notepad", file_path=doc_path)
    report = await router.execute_task_plan([
        {"kind": "interact", "action": "set_value", "target": "Text Editor", "value": expected_text, "app_name": "Notepad", "window_title": "Untitled - Notepad"},
        {"kind": "interact", "action": "click", "target": "Save", "app_name": "Notepad", "window_title": "Untitled - Notepad", "expected_text": "Saved"},
        {"kind": "window", "action": "close", "app_name": "Notepad", "window_title": "meeting_notes.txt - Notepad"},
        {"kind": "verify_file", "path": str(doc_path), "expected_content": expected_text},
    ], objective="Test A: Document creation & save verification")
    assert report.status == TaskStatus.SUCCEEDED

    # Step 6-7: Reopen document and verify exact expected content inside reopened window
    world.spawn_notepad(win_id="w-np2", title="meeting_notes.txt - Notepad", file_path=doc_path, initial_text=doc_path.read_text(encoding="utf-8"))
    report_reopen = await router.execute_task_plan([
        {"kind": "verify_ui", "app_name": "Notepad", "window_title": "meeting_notes.txt - Notepad", "expected_text": expected_text},
    ], objective="Verify reopened doc contents")
    assert report_reopen.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l3_02_test_b_file_management_e2e(tmp_path):
    work_dir = tmp_path / "archive_folder"
    src_file = tmp_path / "raw_data.txt"
    copied_file = work_dir / "raw_data_copy.txt"
    renamed_file = work_dir / "final_data.txt"
    src_file.write_text("Original Data 123", encoding="utf-8")

    work_dir.mkdir()
    shutil.copy2(src_file, copied_file)
    copied_file.rename(renamed_file)

    router = _make_router(StatefulDesktopWorld(tmp_path))
    report = await router.execute_task_plan([
        {"kind": "verify_dir", "path": str(work_dir)},
        {"kind": "verify_copy", "src_path": str(src_file), "dst_path": str(renamed_file), "expected_content": "Original Data 123"},
        {"kind": "verify_file", "path": str(src_file), "expected_content": "Original Data 123"},
    ], objective="Test B: Folder/copy/rename + intact source verification")
    assert report.status == TaskStatus.SUCCEEDED
    assert not copied_file.exists()


@pytest.mark.asyncio
async def test_l3_03_test_c_application_settings_persistence(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    router = _make_router(world)
    report = await router.execute_task_plan([
        {"kind": "window", "action": "launch", "app_name": "SystemSettings"},
        {"kind": "interact", "action": "click", "target": "Preferences", "app_name": "SystemSettings", "expected_text": "Settings - Preferences"},
        {"kind": "interact", "action": "select", "target": "Power Mode", "value": "Power efficiency", "app_name": "SystemSettings"},
        {"kind": "interact", "action": "click", "target": "Home Button", "app_name": "SystemSettings", "expected_text": "Settings"},
        {"kind": "interact", "action": "click", "target": "Preferences", "app_name": "SystemSettings", "expected_text": "Power efficiency"},
    ], objective="Test C: Settings navigation and persistence")
    assert report.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_l3_04_test_d_multi_window_overlapping_titles(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    d1 = world.spawn_notepad(win_id="w-d1", title="Report - Draft 1", initial_text="Keep untouched", focused=True)
    d2 = world.spawn_notepad(win_id="w-d2", title="Report - Draft 2", initial_text="Initial", focused=False)
    router = _make_router(world)

    res = await router.interact(
        action="set_value",
        target="Text Editor",
        value="Revised Draft 2",
        app_name="Notepad",
        window_title="Report - Draft 2",
    )
    assert res.startswith("[SUCCEEDED]")
    assert d2.editor_text == "Revised Draft 2"
    assert d1.editor_text == "Keep untouched"


@pytest.mark.asyncio
async def test_l3_05_test_e_eight_step_dependent_workflow(tmp_path):
    out_file = tmp_path / "eight_step.txt"
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_form_app()
    world.spawn_notepad(win_id="w-np", title="eight_step.txt - Notepad", file_path=out_file, focused=False)
    router = _make_router(world)

    report = await router.execute_task_plan([
        {"kind": "window", "action": "focus", "app_name": "FormApp"},
        {"kind": "interact", "action": "set_value", "target": "Full Name", "value": "Cynthia QA", "app_name": "FormApp"},
        {"kind": "interact", "action": "select", "target": "Role", "value": "Engineer", "app_name": "FormApp"},
        {"kind": "interact", "action": "check", "target": "Accept Terms", "app_name": "FormApp"},
        {"kind": "interact", "action": "click", "target": "Submit Form", "app_name": "FormApp", "expected_text": "Submitted OK"},
        {"kind": "window", "action": "focus", "app_name": "Notepad", "window_title": "eight_step.txt - Notepad"},
        {"kind": "interact", "action": "set_value", "target": "Text Editor", "value": "Cynthia QA registered", "app_name": "Notepad", "window_title": "eight_step.txt - Notepad"},
        {"kind": "interact", "action": "click", "target": "Save", "app_name": "Notepad", "window_title": "eight_step.txt - Notepad", "expected_text": "Saved"},
        {"kind": "verify_file", "path": str(out_file), "expected_content": "Cynthia QA registered"},
    ], objective="Test E: 9-step cross-app workflow")
    assert report.status == TaskStatus.SUCCEEDED
    assert len(report.steps) == 9


@pytest.mark.asyncio
async def test_l3_06_window_movement_and_resize_verification(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    router = _make_router(world)
    assert (await router.manage_window(action="move", app_name="Calculator", x=420, y=240)).startswith("[SUCCEEDED]")
    assert (await router.manage_window(action="resize", app_name="Calculator", width=480, height=620)).startswith("[SUCCEEDED]")
    assert world.windows["w-calc"].bounds == {"x": 420, "y": 240, "width": 480, "height": 620}


@pytest.mark.asyncio
async def test_l3_07_unexpected_popup_blocks_continuation(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    world.force_alert_on_click = True
    router = _make_router(world)
    res = await router.interact(action="click", target="Equals", app_name="Calculator")
    assert res.startswith("[BLOCKED]")


@pytest.mark.asyncio
async def test_l3_08_similar_button_names_do_not_guess_wrong_target(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w = world.spawn_notepad()
    # Remove "Save As" so only "Save" exists! Requesting "Save As" MUST NOT click "Save"!
    w.elements = [e for e in w.elements if e["name"] != "Save As"]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.click_element = AsyncMock(return_value="[FAILED] Could not locate 'Save As'")
    router = _make_router(world, legacy=legacy)

    res = await router.click_element("Save As", app_name="Notepad")
    assert res.startswith("[FAILED]")
    assert not any(c[0] == "desktop_click" for c in world.call_log)


@pytest.mark.asyncio
async def test_l3_09_duplicate_elements_refuse_safely(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w = world.spawn_form_app()
    w.elements.append({"role": "button", "name": "Submit Form"})
    router = _make_router(world)
    res = await router.click_element("Submit Form", app_name="FormApp")
    assert res.startswith("[BLOCKED]")
    assert world.windows["w-form"].extra["submitted"] is False


@pytest.mark.asyncio
async def test_l3_10_hidden_or_disabled_controls_skipped_safely(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w = world.spawn_form_app()
    for e in w.elements:
        if e["name"] == "Submit Form":
            e["states"] = ["disabled"]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.click_element = AsyncMock(return_value="[BLOCKED] Disabled control not clickable.")
    router = _make_router(world, legacy=legacy)

    res = await router.click_element("Submit Form", app_name="FormApp")
    assert res.startswith("[BLOCKED]")
    assert not any(c[0] == "desktop_click" for c in world.call_log)


@pytest.mark.asyncio
async def test_l3_11_incomplete_truncated_snapshot_handled_safely(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w = world.spawn_settings()
    w.truncated = True
    w.elements = [{"role": "button", "name": "Home Button"}]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.click_element = AsyncMock(return_value="[UNVERIFIED] Truncated tree handed off to legacy.")
    router = _make_router(world, legacy=legacy)

    res = await router.click_element("Deep Nested Option", app_name="SystemSettings")
    assert "[UNVERIFIED]" in res
    assert legacy.click_element.called


@pytest.mark.asyncio
async def test_l3_12_noop_click_must_report_unverified_not_succeeded(tmp_path):
    """Critical anti-false-success check: ok=True click with identical UI snapshots is UNVERIFIED."""
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    world.force_click_noop = True
    router = _make_router(world)
    res = await router.interact(action="click", target="Equals", app_name="Calculator")
    assert res.startswith("[UNVERIFIED]"), f"Expected [UNVERIFIED], got: {res}"


@pytest.mark.asyncio
async def test_l3_13_partial_five_step_workflow_reports_partially_succeeded(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    router = _make_router(world)
    report = await router.execute_task_plan([
        {"kind": "interact", "action": "click", "target": "Two", "app_name": "Calculator"},
        {"kind": "interact", "action": "click", "target": "Plus", "app_name": "Calculator"},
        {"kind": "interact", "action": "click", "target": "Nonexistent Key", "app_name": "Calculator"},
        {"kind": "interact", "action": "click", "target": "Equals", "app_name": "Calculator"},
        {"kind": "window", "action": "close", "app_name": "Calculator"},
    ], objective="5-step calculation where step 3 fails")
    assert report.status == TaskStatus.PARTIALLY_SUCCEEDED
    summary = report.format_summary()
    assert summary.startswith("[PARTIALLY_SUCCEEDED]")
    assert "2/5 steps" in summary


@pytest.mark.asyncio
async def test_l3_14_uncertain_delivery_never_replayed_via_legacy(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_calculator()
    orig_exec = world.execute

    async def _uncertain_click(cli_args, **kwargs):
        if kwargs.get("mcp_tool") == "desktop_click":
            return AgentDesktopResponse.from_envelope(
                "desktop_click",
                _env_err("desktop_click", "TIMEOUT", "Post-click confirmation timed out", delivery="unknown", retry="unsafe"),
            )
        return await orig_exec(cli_args, **kwargs)

    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = _uncertain_click  # type: ignore[method-assign]
    provider.get_binary_path = lambda: "agent-desktop-eval.exe"  # type: ignore[method-assign]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.click_element = AsyncMock(return_value="[SUCCEEDED] Should NOT replay!")
    router = ComputerUseRouter(agent_desktop=provider, legacy=legacy)

    res = await router.click_element("Two", app_name="Calculator")
    assert res.startswith("[UNVERIFIED]")
    assert not legacy.click_element.called


@pytest.mark.asyncio
async def test_l3_15_independent_fallback_and_reverse_resilience(tmp_path, monkeypatch):
    # Part A: Agent Desktop fails -> Legacy captures fresh screen before/after and verifies change
    world_err = StatefulDesktopWorld(tmp_path)
    world_err.force_enum_fail = True
    hashes = iter(["hash_before", "hash_after"])

    legacy_real = LegacyComputerUseProvider()
    monkeypatch.setattr(legacy_real, "_capture_screen_hash", AsyncMock(side_effect=lambda: next(hashes)))
    monkeypatch.setattr("human_computer_tools._legacy_click_element", AsyncMock(return_value="✅ Clicked on 'OK' at (50, 50)."))

    router_a = _make_router(world_err, legacy=legacy_real)
    res_a = await router_a.click_element("OK")
    assert res_a.startswith("[SUCCEEDED]")

    # Part A2: Identical before/after screen hash in legacy MUST report UNVERIFIED!
    monkeypatch.setattr(legacy_real, "_capture_screen_hash", AsyncMock(return_value="same_hash"))
    res_a2 = await router_a.click_element("OK")
    assert res_a2.startswith("[UNVERIFIED]")

    # Part B: Visual provider broken (`vision_tools` missing/broken) -> Agent Desktop still works!
    world_ok = StatefulDesktopWorld(tmp_path)
    world_ok.spawn_calculator()
    broken_legacy = MagicMock(spec=LegacyComputerUseProvider)
    broken_legacy.click_element = AsyncMock(side_effect=RuntimeError("Pillow / Gemini Vision unavailable"))
    router_b = _make_router(world_ok, legacy=broken_legacy)
    res_b = await router_b.click_element("Two", app_name="Calculator", expected_text="2")
    assert res_b.startswith("[SUCCEEDED]")


@pytest.mark.asyncio
async def test_l3_16_mcp_timeout_closes_process_without_blocking(tmp_path):
    """Verify AgentDesktopMcpClient cleans up its subprocess on RPC timeout and falls back cleanly."""
    client = AgentDesktopMcpClient(lambda: "fake.exe")
    fake_proc = MagicMock()
    fake_proc.returncode = None
    fake_proc.stdin = MagicMock()
    fake_proc.stdin.is_closing.return_value = False
    fake_proc.stdin.drain = AsyncMock()
    fake_proc.stdout = MagicMock()

    async def _slow_read():
        await asyncio.sleep(5)
        return b""

    fake_proc.stdout.readline = _slow_read
    fake_proc.wait = AsyncMock(return_value=0)
    fake_proc.kill = MagicMock()
    client._proc = fake_proc
    client._initialized = True

    with pytest.raises(asyncio.TimeoutError):
        await client.call_tool("desktop_status", {}, timeout_ms=50)

    assert client.is_running is False


def test_l3_17_forbidden_success_phrase_checker():
    assert contains_forbidden_success_phrase("Done! I clicked it.", TaskStatus.UNVERIFIED) is True
    assert contains_forbidden_success_phrase("Successfully completed the upload", TaskStatus.PARTIALLY_SUCCEEDED) is True
    assert contains_forbidden_success_phrase("File created at desktop", TaskStatus.FAILED) is True
    assert contains_forbidden_success_phrase("[UNVERIFIED] Action ran, could not confirm.", TaskStatus.UNVERIFIED) is False
    assert contains_forbidden_success_phrase("Done! Verified.", TaskStatus.SUCCEEDED) is False

    from services.task_verifier import StepOutcome, TaskExecutionReport
    rep = TaskExecutionReport(
        task_id="t-rep",
        objective="Check report serialization",
        steps=[StepOutcome(step_index=1, action="click", target="OK", provider_used="agent_desktop", status=TaskStatus.SUCCEEDED, actions_attempted=["click(OK)"], verification_evidence=["ui_state_changed:s1->s2"])],
    )
    d = rep.to_report_dict()
    assert d["passed"] is True
    assert d["actual_outcome"] == "SUCCEEDED"
    assert d["actions_attempted"] == ["click(OK)"]
    assert d["verification_evidence"] == ["ui_state_changed:s1->s2"]
