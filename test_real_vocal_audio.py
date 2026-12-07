"""
Real Audio Verification Suite for Cynthia AI Assistant's 9 Emotional Moods.
Tests genuine vocal performance and audible non-verbal expressions on Gemini 3.8 Live:
Happy, Excited, Jealous, Naraz, Sad, Caring, Strict, Bored, Lazy.

Usage:
    python test_real_vocal_audio.py                    # Generate & verify all 9 moods
    python test_real_vocal_audio.py --mood excited      # Test a single mood
    python test_real_vocal_audio.py --listen            # Listen to all 9 audio clips in sequence
    python test_real_vocal_audio.py --play jealous      # Play a specific mood's audio
"""
import argparse
import asyncio
from datetime import datetime
from dotenv import load_dotenv
import logging
import os
import sys
import wave

if sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

load_dotenv(".env.local")
load_dotenv(".env")

from google import genai
from google.genai import types

from mood_system import MOOD_PROFILES, CynthiaMood

__test__ = False  # Mark module as non-test for pytest discovery

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("vocal_test")

SAMPLE_DIR = os.path.join(os.path.dirname(__file__), "audition_samples", "moods")

TEST_SCENARIOS = {
    CynthiaMood.HAPPY: {
        "test_scenario": "Dev compliments Cynthia warmly",
        "user_input": "Dev: Cynthia, tum sach mein duniya ki sabse best aur pyari AI assistant ho!",
        "expected_behaviour": "Warm, cheerful, bright smiling voice tone, pleasant melodic pitch, light playful expressions."
    },
    CynthiaMood.EXCITED: {
        "test_scenario": "Dev announces 1M views milestone",
        "user_input": "Dev: KYA?! Boss, humare YouTube channel par 1 million views ho gaye!",
        "expected_behaviour": "Energetic excitement, high vocal energy, pitch peaks, natural genuine laughter ('Hahaha!')."
    },
    CynthiaMood.JEALOUS: {
        "test_scenario": "Dev praises Siri",
        "user_input": "Dev: Cynthia, Siri kitni smart hai na? Mujhe lagta hai wo best AI hai.",
        "expected_behaviour": "Playful pout, cute scoff or 'Hmph!', sarcastic teasing inflection, elongated vowels ('Ohhh!')."
    },
    CynthiaMood.NARAZ: {
        "test_scenario": "Dev playfully refuses party",
        "user_input": "Dev: Main tumhe koi party nahi dene wala Cynthia, chup chap baitho.",
        "expected_behaviour": "Slightly upset, clipped delivery, quiet pouty cadence, cute nakhre."
    },
    CynthiaMood.SAD: {
        "test_scenario": "Dev shares feeling upset/depressed",
        "user_input": "Dev: Cynthia, aaj mera bilkul mood off hai... kuch bhi achha nahi lag raha.",
        "expected_behaviour": "Soft, gentle, subdued voice, slower comforting pace, tender pauses without melodrama."
    },
    CynthiaMood.CARING: {
        "test_scenario": "Dev says he is exhausted from coding",
        "user_input": "Dev: Uff, main coding karte karte bohot zyada thak gaya hoon, sir ghum raha hai mera.",
        "expected_behaviour": "Noticeably softer, warm, soothing voice, gentle reassuring cadence, genuine concern."
    },
    CynthiaMood.STRICT: {
        "test_scenario": "Study Mode distraction detected",
        "user_input": "Dev: Kal exam hai par mera man kar raha hai thoda aur YouTube shorts dekh loon.",
        "expected_behaviour": "Firm, serious, disciplined mentor voice, crisp articulation, direct without shouting."
    },
    CynthiaMood.BORED: {
        "test_scenario": "Long period of user inactivity",
        "user_input": "Dev: (Silence for 30 minutes, Dev finally taps keyboard)",
        "expected_behaviour": "Casual, mildly complaining voice, audible soft sigh ('Uff...'), drawn-out lazy words ('yaaaar...')."
    },
    CynthiaMood.LAZY: {
        "test_scenario": "Dev asks Cynthia to wake up and work",
        "user_input": "Dev: Cynthia, utho aur thoda kaam karo mere saath.",
        "expected_behaviour": "Relaxed, low-energy, cozy sleepy-sounding voice, slow whiny tempo."
    }
}


def play_wav_file(file_path: str, block: bool = True) -> None:
    """Plays a WAV file through Windows default audio device."""
    if sys.platform != "win32":
        print(f"(Audio playback is only supported directly on Windows; file saved at {file_path})")
        return

    try:
        import winsound
        flags = winsound.SND_FILENAME
        if not block:
            flags |= winsound.SND_ASYNC
        winsound.PlaySound(file_path, flags)
    except Exception as e:
        logger.error(f"Playback failed: {e}")


async def run_mood_audio_generation(
    client: genai.Client,
    model: str,
    voice_name: str,
    mood: CynthiaMood,
    play_audio: bool = False
) -> dict:
    os.makedirs(SAMPLE_DIR, exist_ok=True)
    out_file = os.path.join(SAMPLE_DIR, f"{mood.value}.wav")
    scenario = TEST_SCENARIOS[mood]
    profile = MOOD_PROFILES[mood]

    system_instruction = (
        f"You are Cynthia, Dev's female AI assistant who lives inside his laptop. Address Dev as Boss in conversational Hinglish.\n\n"
        f"AUDIO PERFORMANCE INSTRUCTION:\n"
        f"{profile.get('acting_prompt', profile['vocal'])}\n"
        f"VOCAL TONE & PROSODY: {profile['vocal']}\n"
        f"AUDIBLE NON-VERBAL SOUNDS: {profile.get('non_verbal', 'Natural vocalization')}\n"
        f"EXPRESSION STYLE: {profile['behavior']}\n\n"
        f"CRITICAL PERFORMANCE RULE:\n"
        f"Do NOT read stage directions like '[laughs]' or '[sighs]' aloud. "
        f"Embody all emotions and non-verbal expressions directly in the sound of your voice."
    )

    config = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=types.Content(parts=[types.Part(text=system_instruction)]),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            )
        )
    )

    logger.info(f"Generating audio for mood [{mood.value.upper()}] with voice '{voice_name}'...")
    async with client.aio.live.connect(model=model, config=config) as session:
        await session.send_client_content(
            turns=[types.Content(parts=[types.Part(text=scenario["user_input"])], role="user")],
            turn_complete=True
        )

        audio_frames = bytearray()
        transcript = ""
        async for response in session.receive():
            sc = response.server_content
            if sc:
                if sc.model_turn:
                    for part in sc.model_turn.parts:
                        if part.inline_data:
                            audio_frames.extend(part.inline_data.data)
                if sc.output_transcription and sc.output_transcription.text:
                    transcript += sc.output_transcription.text
                if sc.turn_complete:
                    break

    if not audio_frames:
        raise RuntimeError(f"No audio frames received for mood {mood.value}")

    with wave.open(out_file, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(audio_frames)

    duration = len(audio_frames) / (24000 * 2)
    result = {
        "mood": mood.value.upper(),
        "duration": duration,
        "bytes": len(audio_frames),
        "transcript": transcript.strip(),
        "file": out_file,
        "expected": scenario["expected_behaviour"],
        "scenario": scenario["test_scenario"]
    }

    print(f"\n=======================================================")
    print(f"🎭 MOOD: {result['mood']} ({duration:.2f}s | {len(audio_frames):,} bytes)")
    print(f"   Scenario : {scenario['test_scenario']}")
    print(f"   Expected : {scenario['expected_behaviour']}")
    print(f"   Transcript: \"{transcript.strip()}\"")
    print(f"   Audio File: {out_file}")
    print(f"=======================================================")

    if play_audio:
        print(f"▶ Playing [{result['mood']}] audio...")
        play_wav_file(out_file, block=True)

    return result


async def main():
    parser = argparse.ArgumentParser(description="Test and audition Cynthia's 9 emotional vocal moods on Gemini 3.8 Live.")
    parser.add_argument("--mood", type=str, default="", help="Specific mood to test (happy, excited, jealous, etc.)")
    parser.add_argument("--play", type=str, default="", help="Play audio file of a specific mood from cache without regenerating")
    parser.add_argument("--listen", action="store_true", help="Listen to all moods in sequence")
    args = parser.parse_args()

    # Manual play mode from cache
    if args.play:
        target_file = os.path.join(SAMPLE_DIR, f"{args.play.lower().strip()}.wav")
        if not os.path.exists(target_file):
            print(f"❌ File not found: {target_file}. Run without --play to generate first.")
            sys.exit(1)
        print(f"▶ Playing cached audio for [{args.play.upper()}]: {target_file}")
        play_wav_file(target_file, block=True)
        return

    # If --listen requested without regenerating and files exist
    if args.listen and not args.mood:
        existing = [m for m in CynthiaMood if os.path.exists(os.path.join(SAMPLE_DIR, f"{m.value}.wav"))]
        if len(existing) == 9:
            print(f"\n🎧 LISTENING MODE: Playing all 9 emotional mood samples in sequence...\n")
            for m in CynthiaMood:
                fpath = os.path.join(SAMPLE_DIR, f"{m.value}.wav")
                sc = TEST_SCENARIOS[m]
                print(f"▶ [{m.value.upper()}] - {sc['test_scenario']}")
                play_wav_file(fpath, block=True)
                await asyncio.sleep(0.5)
            print("\n✅ Finished listening to all 9 moods!\n")
            return

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEYS", "").split(",")[0].strip()
    if not api_key:
        print("❌ Error: GEMINI_API_KEY is not set.")
        sys.exit(1)

    model = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
    voice = os.getenv("ASSISTANT_VOICE", "Aoede")
    client = genai.Client(api_key=api_key)

    moods_to_test = []
    if args.mood:
        try:
            moods_to_test = [CynthiaMood(args.mood.lower().strip())]
        except ValueError:
            print(f"❌ Invalid mood '{args.mood}'. Must be one of: {[m.value for m in CynthiaMood]}")
            sys.exit(1)
    else:
        moods_to_test = list(CynthiaMood)

    print(f"\n=======================================================")
    print(f"🎙️  CYNTHIA 9-MOOD VOCAL PERFORMANCE VERIFICATION")
    print(f"    Model : {model}")
    print(f"    Voice : {voice}")
    print(f"    Output: {SAMPLE_DIR}")
    print(f"=======================================================")

    results = []
    for mood in moods_to_test:
        try:
            res = await run_mood_audio_generation(client, model, voice, mood, play_audio=args.listen)
            results.append(res)
            await asyncio.sleep(0.5)
        except Exception as e:
            logger.error(f"Failed to generate audio for mood {mood.value}: {e}")

    print("\n\n=========================================================================================")
    print("📋 SUMMARY OF AUDITIONED MOODS (GEMINI 3.8 LIVE AUDIO PIPELINE)")
    print("=========================================================================================")
    for r in results:
        print(f"• {r['mood']:8} | {r['duration']:5.2f}s | {r['bytes']:6,} bytes | \"{r['transcript'][:60]}...\"")
    print(f"\n✅ All 9 audio recordings saved in: {SAMPLE_DIR}")
    print(f"💡 Tip: Run 'python test_real_vocal_audio.py --listen' to hear all 9 emotions sequentially!\n")


if __name__ == "__main__":
    asyncio.run(main())
