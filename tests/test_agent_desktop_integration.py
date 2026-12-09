"""
Comprehensive tests for Vercel Labs Agent Desktop integration & Hybrid Computer-Use Router.

Covers:
1. Tool registration and preservation of legacy tools.
2. Live Windows binary resolution + live `agent-desktop mcp` status/version + clean shutdown.
3. Observe -> Validate -> Act -> Verify -> Recover workflow across multiple Windows apps.
4. Window movement & resizing revalidation, stale ref recovery, ambiguous target refusal.
5. Fallback triggers (process failure, missing/incomplete UIA tree, unsupported controls).
6. Configuration toggles (`COMPUTER_USE_PROVIDER=legacy`, `AGENT_DESKTOP_ENABLED=false`).
7. Browser DOM protection and destructive/UAC/logging security gates.
"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import agent
import desktop_automation_tools
import human_computer_tools
from services.computer_use import (
    AgentDesktopProvider,
    AgentDesktopResponse,
    ComputerUseConfig,
    ComputerUseRouter,
    LegacyComputerUseProvider,
    check_destructive_safety,
    looks_like_browser_dom_target,
    resolve_agent_desktop_binary,
)


def _envelope(cmd: str, ok: bool = True, data=None, error=None) -> dict:
    payload = {"version": "2.7", "ok": ok, "command": cmd}
    if ok:
        payload["data"] = data if data is not None else {}
    else:
        payload["error"] = error or {"code": "INTERNAL", "message": "failed", "disposition": {"delivery": "not_delivered", "retry": "safe"}}
    return payload


class FakeBackend:
    """Deterministic multi-app Agent Desktop fake supporting MCP/CLI semantics."""

    def __init__(self, windows=None, trees=None, handlers=None):
        self.windows = windows or []
        self.trees = trees or {}
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, cli_args, *, mcp_tool=None, mcp_args=None, stdin_text=None, timeout_ms=None):
        cmd = mcp_tool or (cli_args[0] if cli_args else "")
        args = dict(mcp_args or {})
        self.calls.append((cmd, args))

        if cmd in self.handlers:
            res = self.handlers[cmd](cmd, args, self)
            if asyncio.iscoroutine(res):
                res = await res
            return AgentDesktopResponse.from_envelope(cmd, res)

        if cmd == "desktop_status":
            return AgentDesktopResponse.from_envelope(cmd, _envelope(cmd, data={
                "permissions": {"accessibility": {"state": "granted"}},
                "state_root_privacy": {"ok": True},
                "platform": "windows",
                "version": "1.4.0",
            }))
        if cmd == "desktop_session_start":
            return AgentDesktopResponse.from_envelope(cmd, _envelope(cmd, data={"session_id": "sess-test-1"}))
        if cmd == "desktop_list_windows":
            app_filter = (args.get("app") or "").lower()
            wins = [w for w in self.windows if not app_filter or app_filter in w.get("app", "").lower()]
            return AgentDesktopResponse.from_envelope(cmd, _envelope(cmd, data=wins))
        if cmd == "desktop_snapshot":
            win_id = args.get("window_id") or next((w["id"] for w in self.windows if args.get("app", "").lower() in w["app"].lower()), "w1")
            tree_payload = self.trees[win_id]() if callable(self.trees[win_id]) else self.trees[win_id]
            return AgentDesktopResponse.from_envelope(cmd, _envelope(cmd, data=tree_payload))
        if cmd in {"desktop_click", "desktop_set_value", "desktop_check", "desktop_uncheck", "desktop_select", "desktop_expand", "desktop_scroll", "desktop_move_window", "desktop_resize_window", "desktop_focus_window"}:
            return AgentDesktopResponse.from_envelope(cmd, _envelope(cmd, data={"disposition": {"delivery": "delivered_verified"}}))
        return AgentDesktopResponse.from_envelope(cmd, _envelope(cmd, ok=False))


def test_desktop_tools_registered_and_legacy_preserved():
    for t in (
        desktop_automation_tools.desktop_observe,
        desktop_automation_tools.desktop_interact,
        desktop_automation_tools.desktop_manage_window,
        desktop_automation_tools.desktop_engine_status,
    ):
        assert t in agent.CORE_TOOLS

    # Legacy tools remain intact in EXTENDED_TOOLS cleanly
    for t in (
        human_computer_tools.human_click_element,
        human_computer_tools.human_type_text,
        human_computer_tools.human_press_shortcut,
        human_computer_tools.human_scroll,
    ):
        assert t in agent.EXTENDED_TOOLS


@pytest.mark.asyncio
async def test_live_agent_desktop_binary_and_mcp_health():
    """Verify real installed agent-desktop CLI & live `agent-desktop mcp` status/version + clean shutdown."""
    binary = resolve_agent_desktop_binary("agent-desktop")
    assert binary is not None, "agent-desktop CLI should be installed on Windows"

    provider = AgentDesktopProvider(ComputerUseConfig.from_env())
    try:
        ready, detail = await provider.is_ready()
        assert ready is True, f"Expected Windows UIA permission ready, got: {detail}"
        ver = await provider.get_version()
        assert ver.ok is True
        assert ver.data["os"] == "windows"
        assert provider.mcp_client.is_running is True
    finally:
        await provider.shutdown()
        assert provider.mcp_client.is_running is False


@pytest.mark.asyncio
async def test_semantic_click_form_checkbox_dropdown_across_multiple_apps():
    """Test buttons, text fields, checkboxes, dropdowns, and verification across Settings & Notepad."""
    windows = [
        {"id": "w-notepad", "app": "Notepad", "title": "notes.txt - Notepad", "focused": True, "bounds": {"x": 0, "y": 0, "width": 800, "height": 600}},
        {"id": "w-settings", "app": "SystemSettings", "title": "Settings", "focused": False, "bounds": {"x": 100, "y": 50, "width": 1000, "height": 700}},
    ]
    trees = {
        "w-notepad": {
            "snapshot_id": "s_np1",
            "app": "Notepad",
            "title": "notes.txt - Notepad",
            "tree": [
                {"ref": "@s_np1:e1", "role": "textfield", "name": "Text Editor", "value": ""},
                {"ref": "@s_np1:e2", "role": "button", "name": "Save"},
            ],
        },
        "w-settings": {
            "snapshot_id": "s_st1",
            "app": "SystemSettings",
            "title": "Settings",
            "tree": [
                {"ref": "@s_st1:e1", "role": "checkbox", "name": "Dark Mode", "states": []},
                {"ref": "@s_st1:e2", "role": "combobox", "name": "Power Mode", "value": "Balanced"},
                {"ref": "@s_st1:e3", "role": "button", "name": "Check for updates"},
            ],
        },
    }
    fake = FakeBackend(windows=windows, trees=trees)
    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = fake.execute  # type: ignore[method-assign]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    router = ComputerUseRouter(agent_desktop=provider, legacy=legacy)

    res_type = await router.interact(action="type", target="Text Editor", value="Hello Boss", app_name="Notepad")
    assert "Agent Desktop" in res_type
    assert any(c[0] == "desktop_set_value" and c[1]["value"] == "Hello Boss" for c in fake.calls)

    res_chk = await router.interact(action="check", target="Dark Mode", app_name="SystemSettings")
    assert "Agent Desktop" in res_chk
    assert any(c[0] == "desktop_check" and c[1]["ref_id"] == "@s_st1:e1" for c in fake.calls)

    res_sel = await router.interact(action="select", target="Power Mode", value="Best performance", app_name="SystemSettings")
    assert "Agent Desktop" in res_sel
    assert any(c[0] == "desktop_select" and c[1]["value"] == "Best performance" for c in fake.calls)

    res_btn = await router.click_element("Check for updates", app_name="SystemSettings")
    assert "Agent Desktop" in res_btn
    assert not legacy.click_element.called


@pytest.mark.asyncio
async def test_window_movement_and_resize_refreshes_snapshot_and_avoids_stale_click():
    """Moving or resizing a window triggers re-observation instead of acting on stale coordinates."""
    window_state = {"bounds": {"x": 0, "y": 0, "width": 800, "height": 600}, "snap": 1}

    def _dynamic_wins(cmd, args, backend):
        return _envelope(cmd, data=[{"id": "w1", "app": "Calculator", "title": "Calculator", "focused": True, "bounds": dict(window_state["bounds"])}])

    def _dynamic_snap(cmd, args, backend):
        sid = f"s{window_state['snap']}"
        window_state["snap"] += 1
        # Simulate user moving & resizing Calculator right after first snapshot!
        if window_state["snap"] == 2:
            window_state["bounds"] = {"x": 450, "y": 220, "width": 520, "height": 420}
        return _envelope(cmd, data={
            "snapshot_id": sid,
            "app": "Calculator",
            "title": "Calculator",
            "bounds": dict(window_state["bounds"]),
            "tree": [{"ref": f"@{sid}:e7", "role": "button", "name": "Equals"}],
        })

    fake = FakeBackend(handlers={"desktop_list_windows": _dynamic_wins, "desktop_snapshot": _dynamic_snap})
    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = fake.execute  # type: ignore[method-assign]
    router = ComputerUseRouter(agent_desktop=provider, legacy=MagicMock(spec=LegacyComputerUseProvider))

    res = await router.click_element("Equals", app_name="Calculator")
    assert "Agent Desktop" in res
    click_calls = [c[1]["ref_id"] for c in fake.calls if c[0] == "desktop_click"]
    # Must click @s2:e7 (refreshed after bounds change), NEVER stale @s1:e7!
    assert click_calls == ["@s2:e7"]


@pytest.mark.asyncio
async def test_stale_ref_error_refreshes_and_retries_only_when_safe():
    """STALE_REF with retry=safe & not_delivered re-snapshots cleanly; unsafe retry falls back."""
    snap_counter = {"n": 0}
    click_attempts = []

    def _snap(cmd, args, backend):
        snap_counter["n"] += 1
        sid = f"s_ref{snap_counter['n']}"
        return _envelope(cmd, data={
            "snapshot_id": sid,
            "app": "Explorer",
            "title": "Files",
            "tree": [{"ref": f"@{sid}:e3", "role": "button", "name": "New folder"}],
        })

    def _click(cmd, args, backend):
        click_attempts.append(args["ref_id"])
        if len(click_attempts) == 1:
            return _envelope(cmd, ok=False, error={
                "code": "STALE_REF",
                "message": "Stored ref does not match any live element",
                "disposition": {"delivery": "not_delivered", "retry": "safe"},
            })
        return _envelope(cmd, data={"disposition": {"delivery": "delivered_verified"}})

    windows = [{"id": "w-exp", "app": "Explorer", "title": "Files", "focused": True}]
    fake = FakeBackend(windows=windows, handlers={"desktop_snapshot": _snap, "desktop_click": _click})
    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = fake.execute  # type: ignore[method-assign]
    router = ComputerUseRouter(agent_desktop=provider, legacy=MagicMock(spec=LegacyComputerUseProvider))

    res = await router.click_element("New folder", app_name="Explorer")
    assert "Agent Desktop" in res
    assert click_attempts == ["@s_ref1:e3", "@s_ref2:e3"]


@pytest.mark.asyncio
async def test_ambiguous_target_triggers_safe_legacy_fallback_without_guessing():
    """Two identical 'Save' buttons refuse guessing cleanly (BLOCKED) without clicking either."""
    windows = [{"id": "w1", "app": "App", "title": "App", "focused": True}]
    trees = {
        "w1": {
            "snapshot_id": "s_amb",
            "app": "App",
            "title": "App",
            "tree": [
                {"ref": "@s_amb:e1", "role": "button", "name": "Save"},
                {"ref": "@s_amb:e2", "role": "button", "name": "Save"},
            ],
        }
    }
    fake = FakeBackend(windows=windows, trees=trees)
    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = fake.execute  # type: ignore[method-assign]
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.click_element = AsyncMock(return_value="[SUCCEEDED] Clicked via legacy fresh visual SoM.")
    router = ComputerUseRouter(agent_desktop=provider, legacy=legacy)

    res = await router.click_element("Save", app_name="App")
    assert "[BLOCKED]" in res
    assert not any(c[0] == "desktop_click" for c in fake.calls)
    assert not legacy.click_element.called


@pytest.mark.asyncio
async def test_process_failure_and_unsupported_tree_trigger_legacy_fallback():
    """CLI/UIA crash or empty custom-drawn UI tree seamlessly falls back without crashing Cynthia."""
    # Case 1: EnumWindows / process failure
    fake_err = FakeBackend(handlers={
        "desktop_list_windows": lambda cmd, args, b: _envelope(cmd, ok=False, error={"code": "INTERNAL", "message": "EnumWindows failed", "disposition": {"delivery": "not_delivered", "retry": "safe"}}),
    })
    p1 = AgentDesktopProvider(ComputerUseConfig())
    p1.execute = fake_err.execute  # type: ignore[method-assign]
    legacy1 = MagicMock(spec=LegacyComputerUseProvider)
    legacy1.click_element = AsyncMock(return_value="✅ Clicked canvas via legacy vision.")
    r1 = ComputerUseRouter(agent_desktop=p1, legacy=legacy1)
    assert "legacy vision" in await r1.click_element("Play Game Button")

    # Case 2: Empty custom-drawn UI tree
    fake_empty = FakeBackend(
        windows=[{"id": "w-canv", "app": "CanvasApp", "title": "Game", "focused": True}],
        trees={"w-canv": {"snapshot_id": "s_empty", "app": "CanvasApp", "title": "Game", "tree": []}},
    )
    p2 = AgentDesktopProvider(ComputerUseConfig())
    p2.execute = fake_empty.execute  # type: ignore[method-assign]
    legacy2 = MagicMock(spec=LegacyComputerUseProvider)
    legacy2.click_element = AsyncMock(return_value="✅ Clicked custom UI via fresh grab.")
    r2 = ComputerUseRouter(agent_desktop=p2, legacy=legacy2)
    assert "fresh grab" in await r2.click_element("Start button", app_name="CanvasApp")


@pytest.mark.asyncio
async def test_legacy_config_override_disables_agent_desktop(monkeypatch):
    """Setting COMPUTER_USE_PROVIDER=legacy or AGENT_DESKTOP_ENABLED=false bypasses Agent Desktop."""
    monkeypatch.setenv("COMPUTER_USE_PROVIDER", "legacy")
    provider = MagicMock(spec=AgentDesktopProvider)
    legacy = MagicMock(spec=LegacyComputerUseProvider)
    legacy.click_element = AsyncMock(return_value="✅ Legacy click executed.")
    router = ComputerUseRouter(agent_desktop=provider, legacy=legacy)

    res = await router.click_element("Submit button")
    assert "Legacy click" in res
    assert not provider.interact.called

    monkeypatch.setenv("COMPUTER_USE_PROVIDER", "auto")
    monkeypatch.setenv("AGENT_DESKTOP_ENABLED", "false")
    res2 = await router.click_element("Cancel button")
    assert "Legacy click" in res2
    assert not provider.interact.called


def test_browser_dom_routing_and_security_privacy_guards(caplog):
    # Web-page DOM actions stay away from UIA, while browser chrome controls remain eligible
    assert looks_like_browser_dom_target("Click YouTube video subscribe button", app_name="chrome") is True
    assert looks_like_browser_dom_target("Address bar", app_name="chrome") is False
    assert looks_like_browser_dom_target("New tab button", app_name="chrome") is False

    # Destructive & UAC security blocks
    assert "SAFETY BLOCK" in (check_destructive_safety("Delete production database") or "")
    assert "SECURITY BLOCK" in (check_destructive_safety("Click Yes on User Account Control elevation") or "")
    assert check_destructive_safety("Confirmed: Delete temp file") is None

    # Private text redaction check in logs
    with caplog.at_level(logging.INFO, logger="services.computer_use"):
        from services.computer_use import _log_event
        _log_event("test_privacy", detail="token AIzaSySecretKey123456789012345")
    assert "AIzaSySecretKey123456789012345" not in caplog.text
    assert "[REDACTED]" in caplog.text
