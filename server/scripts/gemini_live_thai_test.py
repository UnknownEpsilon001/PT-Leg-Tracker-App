"""Step 0 of the voice assistant spec: talk to Gemini Live in Thai from the PC.

Speak into the laptop mic, hear the answer, and read both transcripts in the
console. Use headphones: with speakers the model hears its own voice.

Setup (from server/):
    .venv\\Scripts\\pip install -r scripts\\requirements-voice-test.txt
    Put GEMINI_API_KEY=<key from aistudio.google.com> in server/.env
    (copy .env.example; .env is gitignored). A real environment variable wins.

Run:
    .venv\\Scripts\\python scripts\\gemini_live_thai_test.py --list    # Live-capable models
    .venv\\Scripts\\python scripts\\gemini_live_thai_test.py
    .venv\\Scripts\\python scripts\\gemini_live_thai_test.py --model <name> --voice <name>

What to check:
    1. "you:" lines show the Thai you actually said.
    2. The spoken answer is natural Thai, not English or a robotic accent.
    3. The "first audio" delay stays around 1-2 s.
"""

import argparse
import asyncio
from array import array
import os
import sys
import time
from pathlib import Path

import sounddevice as sd
from google import genai
from google.genai import types

IN_RATE = 16000  # Live API input: 16-bit mono PCM, 16 kHz
OUT_RATE = 24000  # Live API output: 16-bit mono PCM, 24 kHz
CHUNK = IN_RATE // 10  # 100 ms of mic audio per send
VOICE_LEVEL = 1500  # int16 peak counted as speech for the latency print; raise it if the room is noisy

# Without the fact list the model invented a "minus button" and called the machine a massager.
SYSTEM = """คุณคือผู้ช่วยเสียงของเครื่อง Med-Flex Auto Smart เครื่องช่วยกายภาพบำบัดข้อเข่าสำหรับผู้สูงอายุที่มีภาวะข้อเข่าเสื่อม

ข้อมูลเครื่อง (ใช้เฉพาะข้อมูลนี้เท่านั้น):
- เครื่องยกขาขึ้นช้าๆ 7 วินาที ค้างไว้ 10 วินาที ลดขาลง 7 วินาที แล้วพัก 10 วินาที นับเป็น 1 รอบ
- เครื่องนี้ไม่ใช่เครื่องนวด
- แผงควบคุมมีปุ่ม RUN สำหรับเริ่มและหยุด ปุ่ม RESET และปุ่มหยุดฉุกเฉิน
- จำนวนรอบเป้าหมายกำหนดโดยนักกายภาพบำบัด

กฎ:
- ตอบเป็นภาษาไทยเท่านั้น สั้น สุภาพ ไม่เกินสองประโยค เรียกผู้ใช้ว่า "คุณ"
- ห้ามแต่งข้อมูลที่ไม่มีในรายการข้างบน ถ้าไม่ทราบให้บอกว่าไม่ทราบ และแนะนำให้ถามนักกายภาพบำบัด
- ห้ามแนะนำจำนวนรอบ ท่าออกกำลังกาย หรือยา
- ถ้าผู้ใช้บอกว่าเจ็บ ให้แนะนำให้หยุดเครื่องด้วยปุ่ม RUN หรือปุ่มหยุดฉุกเฉิน แล้วแจ้งนักกายภาพบำบัด
- ถ้าไม่แน่ใจว่าได้ยินถูกต้อง ให้ถามทวนก่อนตอบ"""


def load_env(path=Path(__file__).resolve().parent.parent / ".env"):
    """Read KEY=value lines from server/.env without overriding real env vars."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


def list_live_models(client):
    for m in client.models.list():
        if "bidiGenerateContent" in (m.supported_actions or []):
            print(m.name)


async def talk(client, model, voice):
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM,
        # Pin Thai: auto-detect misread short greetings as Vietnamese.
        input_audio_transcription=types.AudioTranscriptionConfig(
            language_codes=["th-TH"], adaptation_phrases=["Med-Flex", "MedFlex"]
        ),
        output_audio_transcription=types.AudioTranscriptionConfig(language_codes=["th-TH"]),
        speech_config=types.SpeechConfig(language_code="th-TH"),
    )
    if voice:
        config.speech_config.voice_config = types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
        )

    loop = asyncio.get_running_loop()
    mic_q: asyncio.Queue[bytes] = asyncio.Queue()
    last_voice = [None]  # monotonic time of the last mic chunk loud enough to be speech

    def on_mic(indata, frames, t, status):
        data = bytes(indata)
        if max(map(abs, array("h", data)), default=0) > VOICE_LEVEL:
            last_voice[0] = time.monotonic()
        loop.call_soon_threadsafe(mic_q.put_nowait, data)

    mic = sd.RawInputStream(
        samplerate=IN_RATE, channels=1, dtype="int16", blocksize=CHUNK, callback=on_mic
    )
    speaker = sd.RawOutputStream(samplerate=OUT_RATE, channels=1, dtype="int16")

    async with client.aio.live.connect(model=model, config=config) as session:
        print(f"connected to {model}. Speak Thai; Ctrl+C to quit.\n")

        async def send():
            while True:
                data = await mic_q.get()
                await session.send_realtime_input(
                    audio=types.Blob(data=data, mime_type=f"audio/pcm;rate={IN_RATE}")
                )

        async def receive():
            first_audio = True
            while True:  # receive() ends after each turn, so loop it
                async for msg in session.receive():
                    sc = msg.server_content
                    if sc and sc.input_transcription and sc.input_transcription.text:
                        print(f"you: {sc.input_transcription.text}", flush=True)
                    if msg.data:
                        if first_audio and last_voice[0]:
                            gap = time.monotonic() - last_voice[0]
                            print(f"   (first audio {gap:.1f} s after you stopped talking)")
                        first_audio = False
                        await asyncio.to_thread(speaker.write, msg.data)
                    if sc and sc.output_transcription and sc.output_transcription.text:
                        print(f"ai:  {sc.output_transcription.text}", flush=True)
                    if sc and sc.turn_complete:
                        print("--- turn complete ---\n")
                        first_audio = True

        with mic, speaker:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(send())
                tg.create_task(receive())


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", default="gemini-3.8-live")
    p.add_argument("--voice", help="prebuilt voice name, e.g. Kore or Puck")
    p.add_argument("--list", action="store_true", help="list Live-capable models and exit")
    args = p.parse_args()

    load_env()
    if not os.environ.get("GEMINI_API_KEY"):
        sys.exit("Set GEMINI_API_KEY in server/.env first.")
    sys.stdout.reconfigure(encoding="utf-8")  # Thai in the Windows console
    # SDK 3.x defaults to API v1, where Live 404s and the model list hides Live models.
    client = genai.Client(http_options=types.HttpOptions(api_version="v1beta"))

    if args.list:
        list_live_models(client)
        return
    try:
        asyncio.run(talk(client, args.model, args.voice))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
