"""
Proactive Speech & Event Manager for Cynthia AI Assistant.
Orchestrates Cynthia's independent conversational initiatives:
1. PC Startup greeting with weather, system (battery/RAM), and pending tasks/exams.
2. Inactivity detection (30-40 min idle) triggering playful attention-seeking check-ins.
3. Late-night caring reminders (after 1:00 AM local time).
4. Study Mode distraction monitoring.
5. Pending deadline alerts and milestone celebrations.
"""
import asyncio
from datetime import datetime
import logging
import os
import time
from typing import Any, Optional

import psutil
from mood_system import mood_manager, CynthiaMood
from study_guardian import study_guardian

logger = logging.getLogger("proactive_manager")
logger.setLevel(logging.INFO)

# Configurable inactivity timeout in minutes (default 35 minutes)
try:
    INACTIVITY_TIMEOUT_MINUTES = float(os.getenv("INACTIVITY_TIMEOUT_MINUTES", "35"))
except ValueError:
    INACTIVITY_TIMEOUT_MINUTES = 35.0


class ProactiveManager:
    def __init__(self):
        self._active_session: Any = None
        self._last_interaction_time: float = time.monotonic()
        self._inactivity_triggered: bool = False
        self._late_night_notified_today: bool = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._running: bool = False

    def attach_session(self, session: Any) -> None:
        """Binds the currently active LiveKit AgentSession."""
        self._active_session = session
        self.record_user_interaction()
        logger.info("[PROACTIVE] Attached active AgentSession")

    def detach_session(self) -> None:
        self._active_session = None

    def record_user_interaction(self) -> None:
        """Resets the inactivity timer whenever the user speaks or interacts."""
        self._last_interaction_time = time.monotonic()
        self._inactivity_triggered = False

    def start_monitoring(self) -> None:
        """Starts background monitoring loop for inactivity, late-night, and study distractions."""
        if self._running and self._monitor_task and not self._monitor_task.done():
            return
        self._running = True
        self._monitor_task = asyncio.create_task(self._monitoring_loop(), name="cynthia-proactive-monitor")
        logger.info("[PROACTIVE] Monitoring loop started")

    def stop_monitoring(self) -> None:
        self._running = False
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
        logger.info("[PROACTIVE] Monitoring loop stopped")

    async def _wait_for_session_idle(self, max_wait: float = 6.0) -> bool:
        """Waits until neither the user nor Cynthia is currently speaking."""
        start_t = time.monotonic()
        while time.monotonic() - start_t < max_wait:
            if not self._active_session:
                return False
            agent_state = getattr(self._active_session, "agent_state", "idle")
            user_state = getattr(self._active_session, "user_state", "listening")
            if str(agent_state).lower() != "speaking" and str(user_state).lower() != "speaking":
                return True
            await asyncio.sleep(0.3)
        return True

    async def _monitoring_loop(self) -> None:
        """Periodic background checks for inactivity and study distractions."""
        while self._running:
            try:
                await asyncio.sleep(20.0)

                if not self._active_session:
                    continue

                now = time.monotonic()
                elapsed_minutes = (now - self._last_interaction_time) / 60.0

                # 1. Study Mode Distraction Check
                if study_guardian.is_active:
                    is_distracted, app_name = await asyncio.to_thread(study_guardian.check_for_distractions)
                    if is_distracted:
                        mood_manager.set_mood(CynthiaMood.STRICT, reason=f"Study distraction: {app_name}")
                        idle = await self._wait_for_session_idle(max_wait=4.0)
                        if idle and self._active_session:
                            prompt = (
                                f"{mood_manager.get_mood_prompt_snippet(CynthiaMood.STRICT)}\n\n"
                                f"Dev is supposed to be studying '{study_guardian.subject}', but you noticed he is on '{app_name}'.\n"
                                f"Firmly and directly tell him in 1 short Hinglish sentence to stop procrastinating and get back to studying.\n"
                                f"Example: 'Boss, kal exam hai na? Aur aap {app_name} dekh rahe ho? Wapas padhai par chalo!'"
                            )
                            try:
                                handle = self._active_session.generate_reply(instructions=prompt)
                                await asyncio.wait_for(handle, timeout=6.0)
                            except Exception as e:
                                logger.debug(f"[PROACTIVE] Study warning speech omitted: {e}")
                            await asyncio.sleep(60.0)  # Cooldown between distraction warnings
                            continue

                # 2. Inactivity Detection (30-40 mins idle) -> Attention-seeking check-in
                if elapsed_minutes >= INACTIVITY_TIMEOUT_MINUTES and not self._inactivity_triggered:
                    self._inactivity_triggered = True
                    mood_manager.set_mood(CynthiaMood.BORED, reason=f"Inactivity for {int(elapsed_minutes)} minutes")
                    idle = await self._wait_for_session_idle(max_wait=6.0)
                    if idle and self._active_session:
                        prompt = (
                            f"{mood_manager.get_mood_prompt_snippet(CynthiaMood.BORED)}\n\n"
                            "You are feeling bored inside Dev's laptop because he has not interacted for over 30 minutes.\n"
                            "Initiate a short, casual, playful, attention-seeking check-in in 1-2 natural Hinglish sentences.\n"
                            "Ask what he is doing or playfully complain about being ignored.\n"
                            "Example: 'Boss, main bahut bore ho rahi hoon. Aap itni der se kahan busy ho?'"
                        )
                        try:
                            logger.info("[PROACTIVE] Firing inactivity check-in speech...")
                            handle = self._active_session.generate_reply(instructions=prompt)
                            await asyncio.wait_for(handle, timeout=8.0)
                        except Exception as e:
                            logger.debug(f"[PROACTIVE] Inactivity speech omitted: {e}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[PROACTIVE] Monitor loop exception: {e}")
                await asyncio.sleep(10.0)

    async def execute_startup_greeting(
        self,
        session: Any,
        memory_context: str = ""
    ) -> None:
        """
        Executes a rich, personalized startup greeting:
        - Welcomes Dev back.
        - Mentions local weather.
        - Mentions system status (battery / RAM).
        - Mentions pending tasks or assignments if any.
        """
        weather_summary = "Mausam ki jankari abhi retrieve nahi ho payi"
        try:
            from jarvis_get_whether import get_weather
            w_res = await asyncio.wait_for(get_weather(), timeout=3.5)
            if w_res and not str(w_res).startswith("❌"):
                weather_summary = str(w_res).strip()
        except Exception as e:
            logger.debug(f"[PROACTIVE] Startup weather lookup omitted: {e}")

        # System status: Battery & RAM (offloaded to avoid blocking the event loop)
        def _read_system_metrics() -> str:
            battery = psutil.sensors_battery()
            battery_str = f"{battery.percent}%" if battery else "Plugged in"
            ram = psutil.virtual_memory()
            ram_str = f"RAM {ram.percent}% used"
            return f"Battery {battery_str}, {ram_str}"

        system_summary = ""
        try:
            system_summary = await asyncio.to_thread(_read_system_metrics)
        except Exception:
            system_summary = "System stable"

        # Check pending tasks from scheduler / memory
        pending_summary = ""
        try:
            from scheduler_tools import scheduler
            tasks = await scheduler.store.list_all_tasks()
            pending_tasks = [t for t in tasks if t.status == "pending"]
            if pending_tasks:
                first = pending_tasks[0]
                pending_summary = f"Aapka ek scheduled task pending hai: '{first.description}'"
        except Exception:
            pass

        # Check late night
        now_dt = datetime.now()
        is_late_night = now_dt.hour in (1, 2, 3, 4)
        if is_late_night:
            mood_manager.set_mood(CynthiaMood.CARING, reason="Late night startup past 1 AM")

        greeting_instructions = (
            f"{mood_manager.get_mood_prompt_snippet()}\n\n"
            f"You are Cynthia, starting up inside Dev's laptop as his closest female AI friend and partner-in-crime.\n"
            f"Retrieved real status:\n"
            f"- Weather: {weather_summary}\n"
            f"- System: {system_summary}\n"
            f"- Pending Task: {pending_summary or 'No pending urgent tasks'}\n\n"
            f"Instruction: Deliver a warm, natural, lively Hinglish welcome back to Boss in 1-2 short sentences.\n"
            f"Welcome him back, naturally weave in the weather or battery, and mention if a task/assignment is pending.\n"
            f"{'Note: Raat ke 1 baj chuke hain, thoda caring tone mein aaram karne ya so jaane ko bhi bol sakti ho.' if is_late_night else ''}\n"
            f"Never output bullet points or robotic lists. Speak like a real human friend."
        )

        for attempt in range(1, 3):
            try:
                logger.info(f"[PROACTIVE] Generating startup greeting (attempt {attempt}/2)...")
                handle = session.generate_reply(instructions=greeting_instructions)
                await asyncio.wait_for(handle, timeout=12.0)
                if handle.exception():
                    raise handle.exception()
                logger.info("[PROACTIVE] Startup greeting delivered successfully.")
                return
            except Exception as e:
                logger.warning(f"[PROACTIVE] Startup greeting attempt {attempt}/2: {e}")
                if attempt == 1:
                    await asyncio.sleep(1.0)
                else:
                    logger.warning("[PROACTIVE] Continuing session in listening mode.")


# Global singleton instance
proactive_manager = ProactiveManager()
