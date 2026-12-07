"""
Study Mode & Distraction Guardian for Cynthia AI Assistant.
Enforces strict guardian personality during study sessions, monitors active windows
and screen for entertaining distractions (YouTube, games, streaming), and triggers
firm guidance to return to studies.
"""
import asyncio
import logging
import sys
from typing import Tuple, Dict, Any

from livekit.agents import function_tool
from mood_system import mood_manager, CynthiaMood

logger = logging.getLogger("study_guardian")
logger.setLevel(logging.INFO)

# Common entertainment/distraction keywords in Windows titles
DISTRACTION_SIGNATURES = [
    "youtube", "netflix", "prime video", "hotstar", "twitch",
    "steam", "valorant", "counter-strike", "minecraft", "gta", "grand theft auto",
    "fortnite", "roblox", "discord", "epic games", "spotify", "instagram", "tiktok"
]

# Educational / coding / productivity keywords that are safe
PRODUCTIVITY_SIGNATURES = [
    "visual studio", "vs code", "pycharm", "cursor", "sublime", "notepad++",
    "github", "stackoverflow", "docs.google", "wikipedia", "coursera", "udemy",
    "w3schools", "geeksforgeeks", "leetcode", "terminal", "powershell", "cmd.exe"
]


class StudyGuardian:
    def __init__(self):
        self.is_active = False
        self.subject = "Studies"
        self._last_warning_time = 0.0

    def activate(self, subject: str = "Studies") -> str:
        self.is_active = True
        self.subject = subject.strip() or "Studies"
        mood_manager.set_mood(
            CynthiaMood.STRICT,
            reason=f"Study Mode activated for '{self.subject}'",
            persistent=True
        )
        logger.info(f"[STUDY] Activated for: {self.subject}")
        return f"✅ Study Mode activated for '{self.subject}'! Cynthia is now in strict study guardian mode. No distractions allowed."

    def deactivate(self) -> str:
        self.is_active = False
        prev_sub = self.subject
        self.subject = "Studies"
        mood_manager.reset_to_baseline(reason="Study Mode ended successfully")
        logger.info("[STUDY] Deactivated")
        return f"✅ Study Mode for '{prev_sub}' ended. Shabash Boss, acchi padhai ki!"

    def get_status(self) -> Dict[str, Any]:
        return {
            "active": self.is_active,
            "subject": self.subject
        }

    def check_for_distractions(self) -> Tuple[bool, str]:
        """
        Inspects active foreground window title for entertainment / gaming apps.
        Returns (is_distracted, app_or_title).
        """
        if not self.is_active or sys.platform != "win32":
            return False, ""

        try:
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return False, ""

            title = win32gui.GetWindowText(hwnd).strip()
            if not title:
                return False, ""

            title_lower = title.lower()

            # Check if clearly productive first
            if any(prod in title_lower for prod in PRODUCTIVITY_SIGNATURES):
                return False, ""

            # Check for entertainment / game
            for dis in DISTRACTION_SIGNATURES:
                if dis in title_lower:
                    logger.warning(f"[STUDY] Distraction detected: '{title}' matched keyword '{dis}'")
                    mood_manager.set_mood(
                        CynthiaMood.STRICT,
                        reason=f"Dev distracted with '{title}' during Study Mode ({self.subject})",
                        persistent=True
                    )
                    return True, title

            return False, ""
        except Exception as e:
            logger.debug(f"[STUDY] Window inspection error: {e}")
            return False, ""


study_guardian = StudyGuardian()


@function_tool
async def study_mode_control(action: str = "status", subject: str = "") -> str:
    """
    Controls Cynthia's Study Mode and strict study guardian behavior.
    
    Parameters:
    - action: 'start' / 'activate' (begins study mode), 'stop' / 'deactivate' (ends study mode), or 'status' (checks state).
    - subject: The topic or exam being studied (e.g. 'Python exam', 'Data Structures', 'Maths').
    
    When active:
    - Cynthia becomes a strict, disciplined guardian.
    - Discourages distractions (YouTube, gaming, streaming).
    - Focuses strictly on productivity, practice, and assignments.
    """
    act = (action or "status").strip().lower()
    if act in ("start", "activate", "on", "enable"):
        return study_guardian.activate(subject=subject)
    elif act in ("stop", "deactivate", "off", "disable", "end"):
        return study_guardian.deactivate()
    else:
        st = study_guardian.get_status()
        if st["active"]:
            return f"📚 Study Mode is currently ACTIVE for '{st['subject']}'. Cynthia is watching your screen for distractions."
        return "📚 Study Mode is currently INACTIVE. You are in normal assistant mode."
