"""
LiveKit Function Tools for Hybrid Desktop Computer-Use Automation.

Routes desktop observation, semantic UI interaction (buttons, menus, forms,
checkboxes, dropdowns, scrolling), and window management through
`services.computer_use.computer_use_router`, preferring Vercel Labs Agent
Desktop (Windows UIA) with automatic fallback to Cynthia's legacy visual and
PyAutoGUI/Win32 automation.
"""
import json
import logging
from livekit.agents import function_tool
from tool_serializer import serialized_tool
from services.computer_use import computer_use_router

logger = logging.getLogger("desktop_automation_tools")
logger.setLevel(logging.INFO)


@function_tool
@serialized_tool("desktop_observe")
async def desktop_observe(
    app_name: str = "",
    window_title: str = "",
    surface: str = "window",
    interactive_only: bool = True,
    skeleton: bool = False,
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Captures a fresh accessibility snapshot of a desktop window (or active surface)
    using Agent Desktop Windows UIA, listing interactive controls and window identity.
    Falls back to visual screen state summarization when UIA is unavailable.

    Arguments:
    - app_name: Optional target app process or name (e.g. "Notepad", "Calculator", "Explorer").
    - window_title: Optional partial window title to narrow selection.
    - surface: UI surface to inspect ('window', 'focused', 'menu', 'popover', 'alert', 'taskbar').
    - interactive_only: True to focus on interactive controls, False to include static labels.
    - skeleton: True for shallow overview of very large windows.
    """
    return await computer_use_router.observe(
        app_name=app_name,
        window_title=window_title,
        surface=surface,
        interactive_only=interactive_only,
        skeleton=skeleton,
    )


@function_tool
@serialized_tool("desktop_interact")
async def desktop_interact(
    action: str,
    target: str,
    value: str = "",
    app_name: str = "",
    window_title: str = "",
    expected_text: str = "",
    expected_state: str = "",
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Performs a context-aware desktop UI interaction (resilient to window movement
    and resizing) using Agent Desktop observe-validate-act-verify, automatically
    falling back to fresh visual Set-of-Mark targeting if needed.

    Arguments:
    - action: One of 'click', 'double_click', 'right_click', 'set_value', 'type',
              'clear', 'check', 'uncheck', 'toggle', 'select', 'expand', 'collapse',
              'scroll', 'scroll_to', 'focus'.
    - target: Accessible label/description of the button, field, menu, checkbox, or dropdown.
    - value: Text to enter ('set_value'/'type'), option to select ('select'), or scroll direction ('up'/'down').
    - app_name: Optional target app name (recommended when known, e.g. 'Notepad', 'Settings').
    - window_title: Optional window title to disambiguate multiple windows.
    - expected_text: Optional UI text that must appear in the post-action state to mark SUCCEEDED.
    - expected_state: Optional expected state ('checked' / 'unchecked') for verification.
    """
    return await computer_use_router.interact(
        action=action,
        target=target,
        value=value,
        app_name=app_name,
        window_title=window_title,
        expected_text=expected_text,
        expected_state=expected_state,
    )


@function_tool
@serialized_tool("desktop_manage_window")
async def desktop_manage_window(
    action: str,
    app_name: str = "",
    window_title: str = "",
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Discovers and manages desktop windows semantically without hardcoded coordinates,
    independently verifying post-action window state.

    Arguments:
    - action: One of 'list', 'launch', 'focus', 'move', 'resize', 'minimize', 'maximize', 'restore', 'close'.
    - app_name: Optional application filter (e.g. 'Chrome', 'Notepad').
    - window_title: Optional window title match.
    - x, y: Target top-left coordinates when action is 'move'.
    - width, height: Target dimensions when action is 'resize'.
    """
    return await computer_use_router.manage_window(
        action=action,
        app_name=app_name,
        window_title=window_title,
        x=x,
        y=y,
        width=width,
        height=height,
    )


@function_tool
@serialized_tool("desktop_run_task_plan")
async def desktop_run_task_plan(
    steps_json: str,
    objective: str = "",
    step: int = 1,
    total_steps: int = 1,
) -> str:
    """
    Executes and independently verifies a multi-step desktop workflow sequentially,
    returning strict terminal status ([SUCCEEDED], [PARTIALLY_SUCCEEDED], [BLOCKED],
    [UNVERIFIED], or [FAILED]) with verification evidence per step.

    Arguments:
    - steps_json: JSON array of step dicts, each with 'kind' ('interact'|'window'|'verify_file'|'verify_dir'|'verify_copy'|'verify_ui')
                  and action/target/app_name/window_title/value/path/expected_content/expected_text fields.
    - objective: Concise summary of the end goal to verify.
    """
    try:
        steps = json.loads(steps_json)
    except json.JSONDecodeError as exc:
        return f"[FAILED] Invalid steps_json: {exc}"
    if not isinstance(steps, list) or not steps:
        return "[FAILED] steps_json must be a non-empty JSON array of step objects."
    report = await computer_use_router.execute_task_plan(steps, objective=objective)
    return report.format_summary()


@function_tool
async def desktop_engine_status() -> str:
    """
    Checks Agent Desktop CLI/MCP health, Windows UI Automation permissions,
    configured computer-use routing mode, and legacy fallback availability.
    """
    report = await computer_use_router.status_report()
    return (
        f"Desktop Automation Status:\n"
        f"- Configured Provider: {report['configured_provider']} (agent_desktop_enabled={report['agent_desktop_enabled']}, verify={report['verify_actions']})\n"
        f"- Agent Desktop Binary: {'found' if report['binary_found'] else 'missing'} ({report['binary_path'] or 'N/A'})\n"
        f"- Windows UIA Ready: {report['uia_ready']} ({report['uia_status_detail']})\n"
        f"- Window Enumeration Active: {report['window_enumeration_ok']} (visible={report['visible_windows_count']}"
        f"{', err=' + report['window_enumeration_error'] if report['window_enumeration_error'] else ''})\n"
        f"- MCP Server Running: {report['mcp_server_running']} | Legacy Fallback Ready: {report['legacy_fallback_ready']}"
    )
