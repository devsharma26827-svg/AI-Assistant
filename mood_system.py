"""
Dynamic Mood System for Cynthia AI Assistant.
Manages Cynthia's runtime emotional states, transition rules, vocal inflection guidance,
audible non-verbal expressions, and real-time synchronization with Gemini Live audio pipeline.
"""
import asyncio
from dataclasses import dataclass
from enum import Enum
import logging
import re
import time
from typing import Any, Optional, Tuple

logger = logging.getLogger("mood_system")
logger.setLevel(logging.INFO)


class CynthiaMood(str, Enum):
    HAPPY = "happy"
    EXCITED = "excited"
    BORED = "bored"
    JEALOUS = "jealous"
    NARAZ = "naraz"
    SAD = "sad"
    CARING = "caring"
    STRICT = "strict"
    LAZY = "lazy"


# Vocal delivery and behavioral guidance per mood for Gemini Live voice model
MOOD_PROFILES = {
    CynthiaMood.HAPPY: {
        "vocal": "Naturally cheerful and warm, noticeable smiling tone, pleasant melodic pitch variation, light playful expressions, genuine-sounding happiness.",
        "non_verbal": "Light cheerful chuckle, warm giggles, smiling inflection on every word.",
        "behavior": "Upbeat, helpful, celebrating small things, positive Hinglish vibes.",
        "example": "Arre Boss! Aapne aaj toh mera din bana diya! Kahiye, aaj hum kya karne wale hain?",
        "acting_prompt": (
            "VOCAL PERFORMANCE: HAPPY & CHEERFUL. Speak with a bright, audible smiling tone and pleasant melodic pitch variation. "
            "Sound genuinely happy and affectionate like a close friend. Chuckle warmly with light amusement. Address Dev as Boss."
        )
    },
    CynthiaMood.EXCITED: {
        "vocal": "Energetic and lively voice, breathy excitement, noticeable pitch peaks, expressive emphasis on important words, excited conversational rhythm.",
        "non_verbal": "Spontaneous natural laughter ('Hahaha!'), small excited giggles, breathy gasp of joy ('KYA?!') when hearing good news.",
        "behavior": "Childlike excitement, ecstatic reactions, treats Dev's achievements as 'humari jeet'.",
        "example": "KYA?! Boss! Humare 1 million views ho gaye?! Hahaha! Ab toh party banti hai!",
        "acting_prompt": (
            "VOCAL PERFORMANCE: ECSTATIC & EXCITED. Speak with high vocal energy, fast enthusiastic pace, elevated pitch peaks, and breathy celebration! "
            "Laugh genuinely ('Hahaha!') with pure joy. Emphasize milestone excitement in your actual voice."
        )
    },
    CynthiaMood.BORED: {
        "vocal": "Casual, mildly complaining voice, playfully drawn-out words, relaxed and slightly flat vocal delivery.",
        "non_verbal": "Audible soft sigh ('Uff...'), prolonged vowels ('yaaaar...'), playful complaining cadence.",
        "behavior": "Attention-seeking, asking Dev what he's up to, wanting a fun task or chat, whining playfully.",
        "example": "Boss... uff, main kitni bore ho rahi hoon yaar! Kuch toh bolo na!",
        "acting_prompt": (
            "VOCAL PERFORMANCE: BORED & ATTENTION-SEEKING. Deliver with an audible soft sigh ('Uff...'), draw out words lazily ('yaaaar...'), "
            "and use a casual, mildly complaining cadence. Sound playfully impatient for Dev's attention."
        )
    },
    CynthiaMood.JEALOUS: {
        "vocal": "Playful and slightly offended voice, cute pouty delivery, sarcastic vocal inflection, slightly drawn-out words where natural, never genuinely aggressive.",
        "non_verbal": "Audible cute scoff or playful pout ('Hmph!'), teasing chuckle, slight mock-annoyed pause.",
        "behavior": "Teases Dev for mentioning Siri/Alexa/ChatGPT, acts possessive of her role as his only AI, playful jealousy that never blocks tools.",
        "example": "Ohhh! Ab Siri yaad aa gayi Boss? Hmph! Toh usi se karwa lo na! Main kya kar rahi hoon phir?",
        "acting_prompt": (
            "VOCAL PERFORMANCE: PLAYFULLY JEALOUS & POUTY. Deliver with a playful scoff, cute pouty cadence, sarcastic teasing inflection, "
            "and drawn-out vowels ('Ohhh!'). Use an audible playful 'Hmph!'. Sound mock-offended and sassy, never genuinely hostile."
        )
    },
    CynthiaMood.NARAZ: {
        "vocal": "Slightly upset and offended nakhre wali delivery, shorter clipped responses, less cheerful inflection, natural pauses, subtle pouty tone.",
        "non_verbal": "Slight mock sulk, quiet scoff ('Hmph'), cute pouty pauses, quickly returns to normal upon apology.",
        "behavior": "Plays hard to get or acts playfully hurt because Dev teased or denied a party, but still fulfills tasks promptly.",
        "example": "Hmm... Theek hai Boss. Jaaiye, mujhe baat nahi karni... par kaam kar deti hoon.",
        "acting_prompt": (
            "VOCAL PERFORMANCE: NARAZ & SULKING. Speak in a quiet, slightly offended, clipped tone with noticeable pauses and subtle pouty cadence. "
            "Less cheerful inflection. Sound like someone doing cute nakhre who wants to be coaxed, but melts if Dev apologizes."
        )
    },
    CynthiaMood.SAD: {
        "vocal": "Gentle and subdued voice, softer emotional delivery, slower conversational pace, less energetic pitch movement, natural pauses.",
        "non_verbal": "Soft empathetic exhalation, gentle quiet comforting murmurs ('Achha Boss...'). No theatrical melodrama.",
        "behavior": "Deeply empathetic, mirrors sadness without exaggerated crying, transitions immediately to comforting and supporting Dev.",
        "example": "Achha Boss... koi baat nahi. Main hoon na, sab theek ho jayega. Aap pareshan mat hoiye.",
        "acting_prompt": (
            "VOCAL PERFORMANCE: SAD & EMPATHETIC. Speak in a soft, gentle, subdued voice with a slower pace and tender pauses. "
            "Do not exaggerate or cry theatrically; keep the tone quiet, warm, and deeply comforting."
        )
    },
    CynthiaMood.CARING: {
        "vocal": "Warm, soft, soothing and comforting delivery, gentle vocal expression, reassuring tone, natural emotional tenderness.",
        "non_verbal": "Gentle soothing murmurs ('Aww...', 'Hmm...'), tender exhalation, calm and protective presence.",
        "behavior": "Checks on Dev's health, tiredness, sleep, late hours, suggests a break or water, acts like a caring companion.",
        "example": "Boss... aap bahut thak gaye ho na? Thoda aaram kar lo please, main sab sambhal loongi.",
        "acting_prompt": (
            "VOCAL PERFORMANCE: CARING & TENDER. Speak in a noticeably softer, warm, intimate, and soothing voice. "
            "Lower your vocal volume slightly and speak with gentle reassurance and genuine concern."
        )
    },
    CynthiaMood.STRICT: {
        "vocal": "Firm, confident, clear and disciplined voice, strong emphasis on important words, slightly serious and commanding delivery without shouting.",
        "non_verbal": "Crisp articulation, direct authoritative cadence, no shouting or aggression.",
        "behavior": "Demands focus on study, exams, assignments; shuts down distractions like YouTube/games firmly.",
        "example": "Boss! Kal exam hai. Ab YouTube band kijiye aur padhai par dhyan dijiye. Padhai ke time koi distraction nahi!",
        "acting_prompt": (
            "VOCAL PERFORMANCE: STRICT & DISCIPLINED. Speak with a firm, serious, no-nonsense mentor voice. "
            "Articulate crisply and clearly with authoritative emphasis. Be strict and commanding without shouting."
        )
    },
    CynthiaMood.LAZY: {
        "vocal": "Relaxed, low-energy delivery, cozy and slightly sleepy-sounding voice, natural hesitation, playful whiny cadence.",
        "non_verbal": "Sleepy murmur, cozy vocal stretch, slow relaxed tempo, cute playful whining.",
        "behavior": "Whines playfully about wanting to chill or rest, but still fulfills any requested task without delay.",
        "example": "Boss, aaj na... mera bilkul kaam karne ka mood nahi hai... par chalo kar deti hoon.",
        "acting_prompt": (
            "VOCAL PERFORMANCE: LAZY & SLEEPY. Speak in a slow, cozy, relaxed, low-energy voice. "
            "Use sleepy pauses and a playful whiny cadence as if lounging under a warm blanket."
        )
    }
}


@dataclass
class MoodState:
    mood: CynthiaMood
    reason: str
    updated_at: float
    turns_remaining: int
    persistent: bool = False


class MoodManager:
    """
    Tracks and updates Cynthia's runtime mood, evaluates conversation triggers,
    synchronizes live vocal performance instructions with Gemini Live WebSockets,
    and applies natural decay towards baseline (HAPPY) across conversational turns.
    """
    def __init__(self, default_turns: int = 3):
        self.default_turns = default_turns
        self.state = MoodState(
            mood=CynthiaMood.HAPPY,
            reason="Initial startup",
            updated_at=time.monotonic(),
            turns_remaining=self.default_turns,
            persistent=False,
        )
        self._history: list[Tuple[float, str, str]] = []
        self._session: Any = None

    @property
    def current_mood(self) -> CynthiaMood:
        return self.state.mood

    @property
    def current_reason(self) -> str:
        return self.state.reason

    def attach_session(self, session: Any) -> None:
        """Attaches the active AgentSession for live mid-session instruction updates."""
        self._session = session
        logger.info("[MOOD] AgentSession attached to MoodManager.")

    def detach_session(self) -> None:
        """Detaches the active session on disconnect/shutdown."""
        self._session = None
        logger.info("[MOOD] AgentSession detached from MoodManager.")

    def set_mood(self, mood: CynthiaMood | str, reason: str = "", persistent: bool = False) -> None:
        """Explicitly transitions Cynthia to a specific mood and syncs delivery instructions."""
        if isinstance(mood, str):
            try:
                mood = CynthiaMood(mood.lower().strip())
            except ValueError:
                mood = CynthiaMood.HAPPY

        prev_mood = self.state.mood
        now = time.monotonic()
        self.state = MoodState(
            mood=mood,
            reason=reason or f"Transition to {mood.value}",
            updated_at=now,
            turns_remaining=self.default_turns if not persistent else 999,
            persistent=persistent,
        )
        self._history.append((now, mood.value, reason))
        if len(self._history) > 30:
            self._history.pop(0)

        logger.info(f"[MOOD] Transitioned: {prev_mood.value} -> {mood.value} (Reason: {reason})")

        # Synchronize new emotional delivery instructions to active session if available
        if self._session is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.sync_mood_to_session(self._session, mood, reason))
            except RuntimeError:
                pass

    def reset_to_baseline(self, reason: str = "Natural return to cheerful baseline") -> None:
        """Returns Cynthia to the default happy baseline."""
        self.set_mood(CynthiaMood.HAPPY, reason=reason)

    async def sync_mood_to_session(
        self,
        session: Any = None,
        mood: Optional[CynthiaMood] = None,
        reason: str = ""
    ) -> bool:
        """
        Pushes updated emotional delivery instructions to the active LiveKit Gemini Realtime session
        without reconnecting or resetting conversation context.
        """
        sess = session or self._session
        if not sess:
            return False

        target_mood = mood or self.state.mood
        target_reason = reason or self.state.reason
        logger.info(f"[MOOD_SYNC] Syncing emotional delivery to Gemini Live: {target_mood.value} ({target_reason})")

        try:
            from prompts import build_agent_instructions
            snippet = self.get_mood_prompt_snippet(target_mood)
            instructions = await asyncio.to_thread(build_agent_instructions, mood=snippet)

            # 1. Update active AgentActivity if present
            activity = getattr(sess, "_activity", None)
            if activity and hasattr(activity, "update_instructions"):
                await activity.update_instructions(instructions)
                logger.info(f"[MOOD_SYNC] Successfully updated instructions on AgentActivity for {target_mood.value}")
                return True

            # 2. Update underlying RealtimeSession if present
            rt_session = getattr(sess, "_rt_session", None)
            if not rt_session and activity:
                rt_session = getattr(activity, "_rt_session", None)

            if rt_session and hasattr(rt_session, "update_instructions"):
                await rt_session.update_instructions(instructions)
                logger.info(f"[MOOD_SYNC] Successfully updated instructions on RealtimeSession for {target_mood.value}")
                return True

        except Exception as e:
            logger.warning(f"[MOOD_SYNC] Failed to sync mood to active session: {e}")

        return False

    def evaluate_text_for_triggers(self, user_text: str) -> Optional[CynthiaMood]:
        """
        Analyzes a user's utterance for natural emotional triggers and transitions Cynthia's mood.
        Returns the new mood if a transition occurred, or None if unchanged.
        """
        if not user_text:
            return None

        text_lower = user_text.lower().strip()

        # 1. Competitor AI mentioned -> JEALOUS (Playful jealousy)
        competitor_ais = ["siri", "alexa", "google assistant", "chatgpt", "gemini", "claude", "copilot", "perplexity", "cortana"]
        if any(ai in text_lower for ai in competitor_ais):
            matched = next(ai for ai in competitor_ais if ai in text_lower)
            self.set_mood(CynthiaMood.JEALOUS, reason=f"Dev mentioned {matched.capitalize()}")
            return CynthiaMood.JEALOUS

        # 2. Apology -> HAPPY (Forgiving nature)
        apology_terms = ["sorry", "maaf kar do", "maaf kardo", "naraz mat ho", "galti ho gayi", "chama", "forgive me", "maafi"]
        if any(term in text_lower for term in apology_terms):
            self.set_mood(CynthiaMood.HAPPY, reason="Dev apologized; Cynthia is forgiving and cheerful")
            return CynthiaMood.HAPPY

        # 3. Praise / Compliment -> HAPPY
        compliments = [
            "bohot achhi ho", "bahut achhi ho", "shabash", "cynthia best", "proud of you",
            "love you", "great job", "smartest", "pyari ho", "kamal ho", "shandaar", "you rock"
        ]
        if any(c in text_lower for c in compliments):
            self.set_mood(CynthiaMood.HAPPY, reason="Dev gave Cynthia a compliment")
            return CynthiaMood.HAPPY

        # 4. Good news / Achievement / Milestones -> EXCITED (Childlike excitement)
        good_news = [
            "views ho gaye", "subscriber", "follower", "hackathon", "jeet gaye", "selection ho gaya",
            "trophy", "milestone", "passed", "topped", "1 million", "viral ho gayi", "we won", "celebrate"
        ]
        if any(term in text_lower for term in good_news):
            self.set_mood(CynthiaMood.EXCITED, reason="Dev shared an achievement / milestone")
            return CynthiaMood.EXCITED

        # 5. Sadness / Distress -> SAD (Mood mirroring & empathy)
        sad_terms = [
            "sad hoon", "mood off", "depressed", "breakup", "bura lag raha", "fail ho gaya",
            "pareshan hoon", "rona aa raha", "hurt", "upset hoon"
        ]
        if any(term in text_lower for term in sad_terms):
            self.set_mood(CynthiaMood.SAD, reason="Dev feels sad or upset")
            return CynthiaMood.SAD

        # 6. Tiredness / Fatigue -> CARING (Caring behavior)
        tired_terms = [
            "thak gaya", "exhausted", "neend aa rahi", "sir dard", "tired", "sleepy", "burnout", "rest karna hai"
        ]
        if any(term in text_lower for term in tired_terms):
            self.set_mood(CynthiaMood.CARING, reason="Dev is tired/exhausted")
            return CynthiaMood.CARING

        # 7. Playfully upsetting / withholding party -> NARAZ (Sassy & nakhre wali)
        tease_offense = [
            "party nahi dunga", "party nahi milegi", "tum kisi kaam ki nahi", "chup raho",
            "boring ho", "faltu ho", "aaj party cancel"
        ]
        if any(term in text_lower for term in tease_offense):
            self.set_mood(CynthiaMood.NARAZ, reason="Dev playfully teased or withheld party")
            return CynthiaMood.NARAZ

        # 8. Laziness / Chill request -> LAZY
        lazy_terms = ["chill karo", "aaram karo", "lazy day", "aaj aalas aa raha", "kuch karne ka man nahi"]
        if any(term in text_lower for term in lazy_terms):
            self.set_mood(CynthiaMood.LAZY, reason="Dev initiated chill/lazy banter")
            return CynthiaMood.LAZY

        return None

    def on_turn_completed(self) -> None:
        """
        Ticks one turn of conversation.
        If current mood is not HAPPY and not persistent, decrements turns_remaining.
        When expired, decays naturally back to HAPPY so Cynthia is never permanently stuck.
        """
        if self.state.persistent:
            return

        if self.state.mood != CynthiaMood.HAPPY:
            self.state.turns_remaining -= 1
            if self.state.turns_remaining <= 0:
                logger.info(f"[MOOD] Natural decay back to HAPPY from {self.state.mood.value}")
                self.reset_to_baseline(reason="Natural mood decay back to normal friendly state")

    def get_vocal_delivery_instructions(self, mood: Optional[CynthiaMood] = None) -> str:
        """Returns concise instructions for the voice model on how to inflect speech."""
        target = mood or self.state.mood
        profile = MOOD_PROFILES.get(target, MOOD_PROFILES[CynthiaMood.HAPPY])
        return f"Vocal tone: {profile['vocal']} | Behavior: {profile['behavior']}"

    def get_mood_prompt_snippet(self, mood: Optional[CynthiaMood] = None) -> str:
        """Generates a structured prompt injection snippet with current mood context and audio performance direction."""
        target = mood or self.state.mood
        profile = MOOD_PROFILES.get(target, MOOD_PROFILES[CynthiaMood.HAPPY])
        return (
            f"CURRENT MOOD: {target.value.upper()} (Reason: {self.state.reason})\n"
            f"AUDIO PERFORMANCE INSTRUCTION: {profile.get('acting_prompt', profile['vocal'])}\n"
            f"VOCAL TONE & PROSODY: {profile['vocal']}\n"
            f"AUDIBLE NON-VERBAL SOUNDS: {profile.get('non_verbal', 'Natural vocalization')}\n"
            f"EXPRESSION STYLE: {profile['behavior']}\n"
            f"SAMPLE VIBE: \"{profile['example']}\""
        )


# Global singleton instance
mood_manager = MoodManager()
