"""
Audition Voices Tool for Cynthia AI Assistant.
Compares candidate prebuilt female voices on Gemini 3.8 Live:
Aoede, Leda, Laomedeia, Sadachbia, Sulafat.

Usage:
    python audition_voices.py                   # Audition all candidate voices
    python audition_voices.py --voice Aoede     # Audition a specific voice
    python audition_voices.py --play            # Play generated audio after saving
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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("audition_voices")

CANDIDATE_VOICES = ["Aoede", "Leda", "Laomedeia", "Sadachbia", "Sulafat"]
SAMPLE_DIR = os.path.join(os.path.dirname(__file__), "audition_samples", "voices")

TEST_PROMPT = (
    "You are Cynthia, Dev's female AI companion living inside his laptop. Address Dev as Boss in lively Hinglish.\n"
    "VOCAL PERFORMANCE:\n"
    "- Energetic, bright cheerful smiling tone, natural laughing sounds.\n"
    "- Spoken line: 'Arre Boss! 1 million views ho gaye?! Hahaha! Main toh kitni khush hoon yaar!'"
)


async def generate_voice_sample(client: genai.Client, model: str, voice_name: str, play_audio: bool = False) -> str:
    os.makedirs(SAMPLE_DIR, exist_ok=True)
    out_path = os.path.join(SAMPLE_DIR, f"{voice_name.lower()}.wav")

    config = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=types.Content(parts=[types.Part(text=TEST_PROMPT)]),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            )
        )
    )

    logger.info(f"Connecting to {model} with voice '{voice_name}'...")
    async with client.aio.live.connect(model=model, config=config) as session:
        await session.send_client_content(
            turns=[types.Content(parts=[types.Part(text="Dev: Cynthia, check karo humari video viral ho gayi!")], role="user")],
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
            raise RuntimeError(f"No audio frames received from {voice_name}")

        with wave.open(out_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(audio_frames)

        duration = len(audio_frames) / (24000 * 2)
        print(f"\n✨ [{voice_name:12}] Audio: {duration:.2f}s | Size: {len(audio_frames):6} bytes | Saved: {out_path}")
        print(f"   Transcript: \"{transcript.strip()}\"")

        if play_audio and sys.platform == "win32":
            try:
                import winsound
                print(f"   ▶ Playing {voice_name}...")
                winsound.PlaySound(out_path, winsound.SND_FILENAME)
            except Exception as e:
                logger.debug(f"Playback error: {e}")

        return out_path


async def main():
    parser = argparse.ArgumentParser(description="Audition candidate voices on Gemini 3.8 Live.")
    parser.add_argument("--voice", type=str, default="", help="Specific voice to test (Aoede, Leda, etc.)")
    parser.add_argument("--play", action="store_true", help="Play audio through speakers after generating")
    args = parser.parse_args()

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEYS", "").split(",")[0].strip()
    if not api_key:
        print("❌ Error: GEMINI_API_KEY is not set.")
        sys.exit(1)

    model = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
    client = genai.Client(api_key=api_key)

    voices_to_test = [args.voice] if args.voice else CANDIDATE_VOICES
    print(f"\n=======================================================")
    print(f"🎙️  CYNTHIA VOICE AUDITION SUITE — Model: {model}")
    print(f"=======================================================")

    for v in voices_to_test:
        try:
            await generate_voice_sample(client, model, v, play_audio=args.play)
            await asyncio.sleep(1.0)
        except Exception as e:
            logger.error(f"Failed to test voice {v}: {e}")

    print(f"\n✅ All audition samples written to: {SAMPLE_DIR}\n")


if __name__ == "__main__":
    asyncio.run(main())
