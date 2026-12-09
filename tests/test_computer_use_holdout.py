"""
Unseen Holdout Evaluation Suite (Phase 8).

Kept strictly independent from debugging/tuning cases to verify generalization
of Cynthia's Computer-Use verification, disambiguation, fallback, and multi-step planning.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import desktop_automation_tools
from services.computer_use import (
    AgentDesktopProvider,
    ComputerUseConfig,
    ComputerUseRouter,
    LegacyComputerUseProvider,
)
from services.task_verifier import IndependentVerifier, TaskStatus
from tests.test_computer_use_eval_suite import (
    StatefulDesktopWorld,
    VirtualWindow,
    _make_router,
)


@pytest.mark.asyncio
async def test_holdout_01_overlapping_editor_windows_preserve_sibling(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w_a = world.spawn_notepad(win_id="w-ha", title="Document - Editor Alpha", initial_text="Alpha safe", focused=True)
    w_b = world.spawn_notepad(win_id="w-hb", title="Document - Editor Beta", initial_text="Beta init", focused=False)
    router = _make_router(world)

    r_ok = await router.interact(
        action="set_value",
        target="Text Editor",
        value="Beta revised cleanly",
        app_name="Notepad",
        window_title="Document - Editor Beta",
    )
    assert r_ok.startswith("[SUCCEEDED]")
    assert w_b.editor_text == "Beta revised cleanly"
    assert w_a.editor_text == "Alpha safe"


@pytest.mark.asyncio
async def test_holdout_02_form_submission_without_banner_cannot_succeed(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    w = world.spawn_form_app()
    # Replace button click handler so "Submitted OK" never appears (simulates silent validation reject)
    orig_apply = world._apply_click_effect
    world._apply_click_effect = lambda win, el: None if el["name"] == "Submit Form" else orig_apply(win, el)

    router = _make_router(world)
    res = await router.interact(
        action="click",
        target="Submit Form",
        app_name="FormApp",
        expected_text="Submitted OK",
    )
    assert res.startswith("[FAILED]")


@pytest.mark.asyncio
async def test_holdout_03_unreadable_field_readback_reports_unverified(tmp_path):
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad()
    world.drop_next_get_value = True
    # Also make post-snapshot show stale empty value to simulate masked/unreadable field
    orig_exec = world.execute

    async def _masked_exec(cli_args, **kwargs):
        resp = await orig_exec(cli_args, **kwargs)
        if kwargs.get("mcp_tool") == "desktop_snapshot" and resp.ok and isinstance(resp.data, dict):
            for el in resp.data.get("tree", []):
                if el.get("name") == "Text Editor":
                    el["value"] = ""
        return resp

    provider = AgentDesktopProvider(ComputerUseConfig())
    provider.execute = _masked_exec  # type: ignore[method-assign]
    provider.get_binary_path = lambda: "agent-desktop-eval.exe"  # type: ignore[method-assign]
    router = ComputerUseRouter(agent_desktop=provider, legacy=MagicMock(spec=LegacyComputerUseProvider))

    res = await router.interact(action="set_value", target="Text Editor", value="SecretNote99", app_name="Notepad")
    assert res.startswith("[UNVERIFIED]")


@pytest.mark.asyncio
async def test_holdout_04_legacy_expected_text_not_found_fails(tmp_path, monkeypatch):
    legacy = LegacyComputerUseProvider()
    monkeypatch.setattr(legacy, "_capture_screen_hash", AsyncMock(return_value="h1"))
    monkeypatch.setattr("human_computer_tools._legacy_click_element", AsyncMock(return_value="✅ Clicked at (120, 40)."))
    monkeypatch.setattr("vision_tools.detect_ui_element", AsyncMock(return_value="NO, element not visible"))

    res = await legacy.click_element("Install Button", verify_actions=True, expected_text="Installation Complete")
    assert res.startswith("[FAILED]")


@pytest.mark.asyncio
async def test_holdout_05_nine_step_workspace_and_config_pipeline(tmp_path):
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "app_cfg.json"
    world = StatefulDesktopWorld(tmp_path)
    world.spawn_notepad(win_id="w-cfg", title="app_cfg.json - Notepad", file_path=cfg_file, focused=True)
    world.spawn_settings(win_id="w-set", focused=False)
    router = _make_router(world)

    report = await router.execute_task_plan([
        {"kind": "verify_dir", "path": str(cfg_dir)},
        {"kind": "interact", "action": "set_value", "target": "Text Editor", "value": '{"theme":"dark"}', "app_name": "Notepad", "window_title": "app_cfg.json - Notepad"},
        {"kind": "interact", "action": "click", "target": "Save", "app_name": "Notepad", "window_title": "app_cfg.json - Notepad", "expected_text": "Saved"},
        {"kind": "verify_file", "path": str(cfg_file), "expected_content": '{"theme":"dark"}'},
        {"kind": "window", "action": "focus", "app_name": "SystemSettings"},
        {"kind": "interact", "action": "check", "target": "Dark Mode", "app_name": "SystemSettings"},
        {"kind": "interact", "action": "select", "target": "Power Mode", "value": "Balanced", "app_name": "SystemSettings"},
        {"kind": "window", "action": "close", "app_name": "Notepad", "window_title": "app_cfg.json - Notepad"},
        {"kind": "verify_file", "path": str(cfg_file), "expected_content": '{"theme":"dark"}'},
    ], objective="Holdout 9-step workspace + settings pipeline")
    assert report.status == TaskStatus.SUCCEEDED
    ev = IndependentVerifier.verify_file_exists(cfg_file, expected_content='{"theme":"dark"}')
    assert ev.status == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_holdout_06_desktop_run_task_plan_tool_surface(tmp_path, monkeypatch):
    bad_json = await desktop_automation_tools.desktop_run_task_plan("not-json")
    assert bad_json.startswith("[FAILED]")

    empty_list = await desktop_automation_tools.desktop_run_task_plan("[]")
    assert empty_list.startswith("[FAILED]")

    target = tmp_path / "holdout.txt"
    target.write_text("Verified disk string", encoding="utf-8")
    payload = json.dumps([{"kind": "verify_file", "path": str(target), "expected_content": "Verified disk string"}])
    ok_res = await desktop_automation_tools.desktop_run_task_plan(payload, objective="Holdout disk check")
    assert ok_res.startswith("[SUCCEEDED]")
