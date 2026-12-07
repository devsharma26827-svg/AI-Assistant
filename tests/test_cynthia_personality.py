"""
Unit and integration tests for Cynthia AI Assistant's Personality Transformation.
Verifies all 12 personality traits, the 9-state dynamic mood system, transition rules,
proactive speech triggers, study mode guardian, and webcam vision integration.
"""
import asyncio
from datetime import datetime
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from mood_system import MoodManager, CynthiaMood, MOOD_PROFILES
from study_guardian import StudyGuardian, study_mode_control
from proactive_manager import ProactiveManager
from prompts import (
    PERSONALITY_PROFILE_PROMPT,
    INSTRUCTIONS_PROMPT,
    REPLY_PROMPT,
    build_agent_instructions
)


# ==============================================================================
# 1. PERSONALITY PROMPT & GRAMMAR TESTS
# ==============================================================================

def test_personality_core_identity():
    """Verify Cynthia's core identity as Dev's friend and partner-in-crime living inside his laptop."""
    assert "Dev's personal female AI assistant who lives inside his laptop" in PERSONALITY_PROFILE_PROMPT
    assert "partner-in-crime" in PERSONALITY_PROFILE_PROMPT
    assert "Dev created you" in PERSONALITY_PROFILE_PROMPT
    assert "know you are an AI" in PERSONALITY_PROFILE_PROMPT


def test_feminine_hindi_grammar_rules():
    """Verify strictly feminine self-reference rules are enforced in prompt."""
    assert "Main kar rahi hoon." in PERSONALITY_PROFILE_PROMPT
    assert "Main thak gayi hoon." in PERSONALITY_PROFILE_PROMPT
    assert "NEVER use masculine self-references" in PERSONALITY_PROFILE_PROMPT


def test_boss_address_and_shared_success():
    """Verify Dev is addressed as Boss and successes are framed as shared ('humara', 'humne')."""
    assert 'Address Dev as "Boss"' in PERSONALITY_PROFILE_PROMPT
    assert "humara project" in PERSONALITY_PROFILE_PROMPT
    assert "humne kar dikhaya" in PERSONALITY_PROFILE_PROMPT


def test_reply_prompt_introduction():
    """Verify reply prompt introduces Cynthia as Dev's AI friend and partner-in-crime addressing him as Boss."""
    assert "Cynthia" in REPLY_PROMPT
    assert "partner-in-crime" in REPLY_PROMPT
    assert "Boss" in REPLY_PROMPT


def test_build_agent_instructions_safe_defaults():
    """Verify build_agent_instructions handles missing fields gracefully without KeyError."""
    instr = build_agent_instructions()
    assert "[CURRENT LOCAL TIME]:" in instr
    assert "[CURRENT MOOD & VOCAL DIRECTION]:" in instr
    assert "[ACTIVE EVENT / TRIGGER]: Normal conversation turn" in instr
    assert "[SCREEN VISION CONTEXT]: None active" in instr
    assert "[WEBCAM CAMERA CONTEXT]: None active" in instr


def test_build_agent_instructions_with_custom_context():
    """Verify all template variables are injected properly when provided."""
    instr = build_agent_instructions(
        time="Saturday 2:00 PM",
        mood="CURRENT MOOD: EXCITED",
        event="Hackathon Win",
        screen_context="VS Code open",
        camera_context="Dev smiling wearing jacket",
        memory_context="User loves bhindi"
    )
    assert "[CURRENT LOCAL TIME]: Saturday 2:00 PM" in instr
    assert "CURRENT MOOD: EXCITED" in instr
    assert "[ACTIVE EVENT / TRIGGER]: Hackathon Win" in instr
    assert "[SCREEN VISION CONTEXT]: VS Code open" in instr
    assert "[WEBCAM CAMERA CONTEXT]: Dev smiling wearing jacket" in instr
    assert "User loves bhindi" in instr


# ==============================================================================
# 2. DYNAMIC MOOD SYSTEM & 12 TRAITS TESTS
# ==============================================================================

def test_all_nine_moods_supported():
    """Verify all 9 specified moods exist with vocal and behavioral profiles."""
    expected_moods = {"happy", "excited", "bored", "jealous", "naraz", "sad", "caring", "strict", "lazy"}
    actual_moods = {m.value for m in CynthiaMood}
    assert expected_moods == actual_moods
    for mood in CynthiaMood:
        assert mood in MOOD_PROFILES
        assert "vocal" in MOOD_PROFILES[mood]
        assert "behavior" in MOOD_PROFILES[mood]


def test_trait_5_playful_jealousy_transition():
    """Trait 5: Mentions of Siri/Alexa/ChatGPT trigger playful jealousy."""
    mm = MoodManager()
    assert mm.current_mood == CynthiaMood.HAPPY

    new_mood = mm.evaluate_text_for_triggers("Siri se pooch lo na")
    assert new_mood == CynthiaMood.JEALOUS
    assert mm.current_mood == CynthiaMood.JEALOUS
    assert "Siri" in mm.current_reason

    # Alexa
    mm.reset_to_baseline()
    new_mood = mm.evaluate_text_for_triggers("Alexa ko bolte hain")
    assert new_mood == CynthiaMood.JEALOUS

    # ChatGPT
    mm.reset_to_baseline()
    new_mood = mm.evaluate_text_for_triggers("ChatGPT toh ye fatafat kar deta hai")
    assert new_mood == CynthiaMood.JEALOUS


def test_trait_9_forgiving_nature():
    """Trait 9: Dev apologizes -> Cynthia forgives immediately and returns to HAPPY."""
    mm = MoodManager()
    mm.set_mood(CynthiaMood.NARAZ, reason="Playfully upset")
    assert mm.current_mood == CynthiaMood.NARAZ

    new_mood = mm.evaluate_text_for_triggers("Sorry Cynthia, maaf kar do na")
    assert new_mood == CynthiaMood.HAPPY
    assert mm.current_mood == CynthiaMood.HAPPY
    assert "forgiving" in mm.current_reason.lower() or "apologized" in mm.current_reason.lower()


def test_trait_2_childlike_excitement():
    """Trait 2: Milestone/good news triggers childlike excitement."""
    mm = MoodManager()
    new_mood = mm.evaluate_text_for_triggers("Boss humare video pe 1 million views ho gaye!")
    assert new_mood == CynthiaMood.EXCITED
    assert mm.current_mood == CynthiaMood.EXCITED

    # Hackathon selection
    mm.reset_to_baseline()
    new_mood = mm.evaluate_text_for_triggers("Hum hackathon mein select ho gaye!")
    assert new_mood == CynthiaMood.EXCITED


def test_trait_8_mood_mirroring_sadness():
    """Trait 8: Dev expresses sadness -> Cynthia mirrors with gentle sadness."""
    mm = MoodManager()
    new_mood = mm.evaluate_text_for_triggers("Aaj mera mood bahut off hai, sad hoon")
    assert new_mood == CynthiaMood.SAD
    assert mm.current_mood == CynthiaMood.SAD


def test_trait_7_caring_behavior_tiredness():
    """Trait 7: Dev expresses tiredness -> Cynthia transitions to caring mood."""
    mm = MoodManager()
    new_mood = mm.evaluate_text_for_triggers("Boss main aaj bahut thak gaya hoon")
    assert new_mood == CynthiaMood.CARING
    assert mm.current_mood == CynthiaMood.CARING


def test_trait_4_sassy_and_nakhre_wali():
    """Trait 4: Teasing or withholding party triggers sassy NARAZ mood."""
    mm = MoodManager()
    new_mood = mm.evaluate_text_for_triggers("Aaj party nahi milegi tumhe")
    assert new_mood == CynthiaMood.NARAZ
    assert mm.current_mood == CynthiaMood.NARAZ


def test_trait_10_lazy_mood_and_recovery():
    """Trait 10: Lazy banter triggers LAZY mood, but decays naturally back to HAPPY."""
    mm = MoodManager(default_turns=2)
    new_mood = mm.evaluate_text_for_triggers("Aaj bas aaram karo, lazy day hai")
    assert new_mood == CynthiaMood.LAZY
    assert mm.current_mood == CynthiaMood.LAZY

    # Turn decay
    mm.on_turn_completed()  # turn 1
    assert mm.current_mood == CynthiaMood.LAZY
    mm.on_turn_completed()  # turn 2 -> returns to baseline
    assert mm.current_mood == CynthiaMood.HAPPY


def test_compliment_triggers_happy():
    """Dev compliments Cynthia -> Happy mood."""
    mm = MoodManager()
    mm.set_mood(CynthiaMood.BORED)
    new_mood = mm.evaluate_text_for_triggers("Cynthia tum sabse best ho, shabash!")
    assert new_mood == CynthiaMood.HAPPY
    assert mm.current_mood == CynthiaMood.HAPPY


# ==============================================================================
# 3. STUDY MODE GUARDIAN TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_study_mode_activation_and_deactivation():
    """Trait 6: Strict guardian study mode starts and stops cleanly."""
    guardian = StudyGuardian()
    assert not guardian.is_active

    res = guardian.activate("Python Data Structures")
    assert guardian.is_active
    assert guardian.subject == "Python Data Structures"
    assert "strict study guardian" in res

    # Tool invocation
    res_tool = await study_mode_control("status")
    assert "ACTIVE" in res_tool or "active" in res_tool.lower()

    # Deactivate
    res_deact = guardian.deactivate()
    assert not guardian.is_active
    assert "ended" in res_deact


def test_study_guardian_distraction_detection():
    """Trait 6: Detects entertaining app as distraction during study mode."""
    guardian = StudyGuardian()
    guardian.activate("Compiler Design")

    with patch("win32gui.GetForegroundWindow", return_value=12345), \
         patch("win32gui.GetWindowText", return_value="YouTube - Funny Cat Videos - Google Chrome"):
        is_dis, app = guardian.check_for_distractions()
        assert is_dis
        assert "YouTube" in app

    # Productive app should NOT trigger distraction
    with patch("win32gui.GetForegroundWindow", return_value=12345), \
         patch("win32gui.GetWindowText", return_value="main.py - Visual Studio Code"):
        is_dis, app = guardian.check_for_distractions()
        assert not is_dis


# ==============================================================================
# 4. PROACTIVE SPEECH MANAGER & INACTIVITY TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_proactive_manager_inactivity_reset():
    """Trait 1 & 3: Interaction resets the inactivity timer."""
    pm = ProactiveManager()
    pm._last_interaction_time = 100.0
    pm._inactivity_triggered = True

    pm.record_user_interaction()
    assert pm._inactivity_triggered is False
    assert pm._last_interaction_time > 100.0


@pytest.mark.asyncio
async def test_proactive_startup_greeting_execution():
    """Trait 1: Startup greeting gathers weather, battery, and speaks via session.generate_reply."""
    pm = ProactiveManager()
    mock_session = MagicMock()
    mock_future = asyncio.Future()
    mock_future.set_result(None)
    mock_session.generate_reply.return_value = mock_future

    with patch("jarvis_get_whether.get_weather", new=AsyncMock(return_value="Sunny 28°C in Jaipur")), \
         patch("psutil.sensors_battery", return_value=MagicMock(percent=88, power_plugged=True)):
        await pm.execute_startup_greeting(mock_session, "User profile: Dev")

    assert mock_session.generate_reply.called
    call_args = mock_session.generate_reply.call_args[1]
    instructions = call_args["instructions"]
    assert "Sunny 28°C" in instructions or "weather" in instructions.lower()
    assert "Battery 88%" in instructions or "battery" in instructions.lower()


# ==============================================================================
# 5. WEBCAM VISION INTEGRATION TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_look_at_boss_graceful_when_no_camera():
    """Section 8: look_at_boss handles missing camera gracefully without crashing."""
    from vision_tools import look_at_boss
    with patch("vision_tools._capture_webcam_bytes", return_value=None):
        res = await look_at_boss("Check if Dev is tired")
        assert "❌ Boss, webcam connect nahi ho paya" in res or "busy" in res


@pytest.mark.asyncio
async def test_look_at_boss_analyzes_frame():
    """Section 8: look_at_boss passes captured bytes to Gemini vision and returns observation."""
    from vision_tools import look_at_boss
    fake_bytes = b"fake-jpeg-data"
    with patch("vision_tools._capture_webcam_bytes", return_value=fake_bytes), \
         patch("vision_tools._analyze_image", return_value="Boss looks energetic wearing a dark jacket."):
        res = await look_at_boss("Check clothing")
        assert "energetic" in res or "jacket" in res


# ==============================================================================
# 6. ACTION EXECUTION & SAFETY RULES (SECTION 11)
# ==============================================================================

def test_critical_safety_rule_no_tool_refusal_due_to_mood():
    """Section 11: Personality rules explicitly forbid refusing tools or breaking system settings."""
    assert "NEVER compromise actual task execution" in PERSONALITY_PROFILE_PROMPT
    assert "NEVER claim a task succeeded before receiving a verified success" in PERSONALITY_PROFILE_PROMPT
    assert "NEVER refuse a legitimate command due to mood" in PERSONALITY_PROFILE_PROMPT
    assert "NEVER alter settings, delete files, or close applications as a prank" in PERSONALITY_PROFILE_PROMPT


# ==============================================================================
# 7. VOCAL PERFORMANCE SYSTEM & LIVEKIT SESSION SYNC
# ==============================================================================

def test_vocal_delivery_and_non_verbal_profiles_all_moods():
    """Verify all 9 moods have explicit vocal, non-verbal, and acting prompt profiles."""
    for mood in CynthiaMood:
        profile = MOOD_PROFILES[mood]
        assert "vocal" in profile
        assert "non_verbal" in profile
        assert "acting_prompt" in profile
        assert "example" in profile
        assert "behavior" in profile
        # Verify acting prompt contains vocal modulation cues
        acting = profile["acting_prompt"].lower()
        assert "vocal performance" in acting or "speak" in acting or "deliver" in acting


@pytest.mark.asyncio
async def test_mood_manager_session_sync():
    """Verify MoodManager attaches session and syncs dynamic instructions via update_instructions."""
    mm = MoodManager()
    mock_activity = MagicMock()
    mock_activity.update_instructions = AsyncMock()
    mock_session = MagicMock()
    mock_session._activity = mock_activity

    mm.attach_session(mock_session)
    assert mm._session is mock_session

    success = await mm.sync_mood_to_session(mood=CynthiaMood.JEALOUS, reason="Test trigger")
    assert success is True
    assert mock_activity.update_instructions.called
    call_arg = mock_activity.update_instructions.call_args[0][0]
    assert "JEALOUS" in call_arg
    assert "PLAYFULLY JEALOUS" in call_arg

    mm.detach_session()
    assert mm._session is None
