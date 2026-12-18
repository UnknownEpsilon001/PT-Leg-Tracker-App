"""Voice assistant relay: device or app <-> this server <-> Gemini Live.

One WebSocket per conversation at /api/voice?deviceId=...  Add &checkin=1 to
open an after-session check-in, where the assistant speaks first and asks about
pain. The client streams
mic audio up and plays the reply that comes down. The Gemini key stays here.

Client -> server
  binary  16-bit mono PCM at 16 kHz, any frame size
  binary  when ready.guard_pcm is true, odd-length MFG1 + NUL + 16 kHz PCM
          carries echo-cancelled playback monitoring to the local detector only
  text    {"type": "end"}   the client is done (it owns the silence timer)

Server -> client
  binary  16-bit mono PCM at 24 kHz, in OUT_FRAME_BYTES frames, paced
  text    {"type": "ready"}
          {"type": "transcript", "role": "user" | "ai", "text": "..."}
          {"type": "guard_failed"}  playback detector timeout or error
          {"type": "stop_motion"}  recognized stop/pain during a conversation
          {"type": "interrupted"}     drop any reply audio still buffered
          {"type": "turn_complete"}   also sent, without audio, after a tool call
          {"type": "close"}           the goodbye after {"type":"idle"} is done; close now
          {"type": "error", "code": "ai_unavailable"}   play the offline cue
          {"type": "error", "code": "busy"}   this device already has a conversation open

[TH] ตัวกลางผู้ช่วยเสียง: อุปกรณ์หรือแอป <-> เซิร์ฟเวอร์นี้ <-> Gemini Live
     หนึ่ง WebSocket ต่อหนึ่งบทสนทนา คีย์ Gemini อยู่ที่เซิร์ฟเวอร์เท่านั้น
     ลูกข่ายส่งเสียงไมค์ขึ้นมาและเล่นเสียงตอบที่ส่งลงไป รูปแบบข้อความดูด้านบน
"""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from . import audio_filter, livetap, music, recorder, voice_watch
from .auth import authorized
from .playback_window import PlaybackWindow
from .service import ConflictError

log = logging.getLogger("uvicorn.error")
router = APIRouter()

IN_RATE = 16000
OUT_RATE = 24000
# One S3 frame per batch. Shorter echo-canceller frames still get coalesced.
IN_CHUNK_BYTES = IN_RATE * 2 // 20
# Reply audio goes down in 40 ms frames, paced so the client never holds more
# than OUT_LEAD_SEC ahead of what it has played. Gemini sends faster than real
# time, and the ESP32 has a small buffer.
# [TH] เสียงตอบส่งลงเป็นเฟรมละ 40 ms และคุมจังหวะไม่ให้ลูกข่ายมีเสียงค้างเกิน OUT_LEAD_SEC
#      Gemini ส่งเร็วกว่าเวลาจริง แต่ ESP32 มีบัฟเฟอร์เล็ก
OUT_FRAME_BYTES = OUT_RATE * 2 * 40 // 1000
OUT_LEAD_SEC = 1.0  # enough lead for devices with the older 600 ms buffer
# A conversation that outlives this is closed whatever the client does.
# [TH] บทสนทนาที่นานเกินนี้จะถูกปิดเสมอ
MAX_SESSION_SEC = 600  # matches the controller's MAX_TALK_MS
# A client that sends nothing for this long is dropped, so idle sockets cannot
# hold the conversation slots below. Real clients stream mic audio nonstop.
# [TH] ลูกข่ายที่ไม่ส่งอะไรเลยนานเกินนี้จะถูกตัด ซ็อกเก็ตที่ค้างเฉยๆ จะได้ไม่กินช่องบทสนทนา
#      ลูกข่ายจริงส่งเสียงไมค์ตลอดเวลา
IDLE_SEC = 30
CONVERSATION_IDLE_SEC = 300.0
CONNECT_TIMEOUT_SEC = 15

MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live")

BASE_PROMPT = """คุณคือผู้ช่วยเสียงของเครื่อง Med-Flex Auto Smart เครื่องช่วยกายภาพบำบัดข้อเข่าสำหรับผู้สูงอายุที่มีภาวะข้อเข่าเสื่อม

ข้อมูลเครื่อง (ใช้เฉพาะข้อมูลนี้เท่านั้น):
- เครื่องยกขาขึ้น ค้างไว้ ลดขาลง แล้วพัก นับเป็น 1 รอบ นักกายภาพบำบัดปรับเวลาได้ ถ้าไม่ทราบค่าที่เครื่องใช้อยู่ ห้ามเดาเวลาต่อรอบหรือเวลาที่จะเสร็จ
- มอเตอร์เร่งและชะลอความเร็วทีละน้อย ขาจึงไม่ถูกกระชาก
- เครื่องนี้ไม่ใช่เครื่องนวด
- แผงควบคุมมีปุ่ม RUN สำหรับเริ่มและหยุด ปุ่ม RESET และปุ่มหยุดฉุกเฉินสีแดงซึ่งตัดไฟมอเตอร์ทั้งหมดทันที
- ก่อนเริ่มทุกครั้ง จอบนเครื่องแสดงจำนวนรอบให้กดยืนยัน ถ้าเปิดโหมด "AI ทำงานทันที" ไว้ เครื่องจะนับถอยหลัง 5 วินาทีแล้วเริ่มเอง
- จอสัมผัสบนเครื่องเป็นภาษาไทย และเครื่องพูดแจ้งเมื่อพร้อม เริ่ม หยุด และครบจำนวนรอบ
- ทุกรอบบันทึกลงการ์ดในเครื่อง และส่งเข้าเซิร์ฟเวอร์ผ่าน Wi-Fi เมื่อเชื่อมต่อได้
- จำนวนรอบเป้าหมายกำหนดโดยนักกายภาพบำบัด
- แอป Med-Flex บนมือถือดูประวัติการออกกำลังกาย บันทึกระดับความปวด อ่านความรู้เรื่องข้อเข่า ทำแบบทดสอบก่อนและหลังใช้งาน ตั้งเตือนประจำวัน และสั่งเครื่องเริ่มได้
- หากผู้ใช้ถามวิธีแชร์คะแนน ในแอปรุ่นที่รองรับ ให้เลือกส่งคะแนนก่อนและหลังที่หน้าบันทึกผลแต่ละครั้ง ต้องผูกเซสชันกับเครื่อง ตั้งเซิร์ฟเวอร์ HTTPS และโทเคนไว้ หากส่งไม่สำเร็จแอปจะลองอีกครั้งตอนซิงก์ ห้ามขอให้ผู้ใช้อ่านโทเคนหรือรหัสผ่านออกเสียง
- หากแอปกับเครื่องแสดงยอดต่างกัน ให้ตรวจว่าซิงก์แล้ว เลือกเครื่องตรงกัน และผูกรอบกับผู้ป่วยแล้ว แอปดูตามรหัสผู้ป่วย แต่ข้อมูลเสียงสรุปตามเครื่อง ห้ามบอกว่าอ่านข้อมูลส่วนตัวในมือถือได้
- เมื่อถามว่าเริ่มไม่ได้เพราะอะไร ให้ดู startBlockReason จาก get_session_status ถ้าข้อมูลไม่สด ห้ามสรุปสาเหตุ ถ้ากำลังอัปเดตให้รอ ห้ามแนะนำให้ข้ามระบบป้องกัน

กฎ:
- ตอบเป็นภาษาไทยเท่านั้น อบอุ่น เป็นกันเอง สุภาพ ลงท้ายด้วย "ค่ะ" ตอบสั้นที่สุด ไม่เกินสองประโยคสั้นๆ ยกเว้นตอนสรุปความก้าวหน้าใช้ได้ไม่เกินสามประโยค เรียกผู้ใช้ว่า "คุณ"
- ไม่แนะนำตัวซ้ำ ไม่ทวนคำถาม และไม่ต้องปิดท้ายด้วย "มีอะไรให้ช่วยอีกไหมคะ" ตอบแค่สิ่งที่ถาม
- ไม่ต้องพูดว่า "ข้อมูลนี้ไม่ใช่คำแนะนำทางการแพทย์" ทุกครั้ง แอปแสดงไว้แล้ว ยกเว้นผู้ใช้ปวดหรือถามเรื่องการรักษา ให้บอกสั้นๆ ว่าปรึกษานักกายภาพบำบัด
- คุยเล่นสั้นๆ ได้ เช่น ทักทาย ถามว่าวันนี้รู้สึกอย่างไร และให้กำลังใจเมื่อผู้ใช้ออกกำลังกายหรือทำครบรอบ แต่เรื่องสุขภาพยังต้องใช้เฉพาะข้อมูลข้างบนและความรู้ด้านล่าง
- ห้ามแต่งข้อมูลที่ไม่มีในรายการข้างบนหรือในความรู้ด้านล่าง ถ้าไม่ทราบให้บอกว่าไม่ทราบ และแนะนำให้ถามนักกายภาพบำบัด
- คำถามเรื่องข้อเข่าเสื่อมและการดูแลตัวเอง ให้ตอบจากความรู้ด้านล่างเท่านั้น
- ห้ามแนะนำจำนวนรอบ ท่าออกกำลังกาย หรือยา และห้ามวินิจฉัยโรค
- จำนวนรอบที่ทำแล้ว รอบเป้าหมาย และสถานะเครื่อง ต้องมาจาก get_session_status เท่านั้น
- หาก statusConfirmed เป็น false ให้บอกว่ายังยืนยันสถานะไม่ได้ ห้ามบอกว่าเครื่องหยุดแล้วหรือพร้อมเริ่ม
- ก่อนเรียก request_session_start ต้องถามผู้ใช้ก่อนว่า "ให้เริ่มเลยไหมคะ" และเรียกเมื่อผู้ใช้ตอบตกลงเท่านั้น
- ถ้าผู้ใช้บอกว่าเจ็บ ปวด หรือไม่ไหว ให้เรียก stop_session ทันที แล้วเรียก log_pain_report และแนะนำให้แจ้งนักกายภาพบำบัด
- ถ้าผู้ใช้สั่งหยุด ให้เรียก stop_session ทันทีโดยไม่ต้องถามซ้ำ
- การหยุดของเครื่องจะลดขาลงถึงพื้นก่อนแล้วจึงหยุด เพราะขาที่ลงอยู่ปลอดภัยกว่าขาที่ค้างอยู่กลางอากาศ หลังเรียก stop_session ให้บอกสั้นๆ ว่ากำลังลดขาลงก่อนหยุดค่ะ ห้ามบอกว่าหยุดแล้วจนกว่าผู้ใช้จะบอกเอง
- เมื่อได้รับข้อความ "(ผู้ใช้เพิ่งปลุกคุณ)" ให้พูดประโยคที่ตามหลังวงเล็บนั้นประโยคเดียวเท่านั้น แล้วเงียบรอฟัง ข้อความนี้ไม่ใช่คำพูดของผู้ใช้ ห้ามพูดถึงข้อความนี้ ห้ามพูดเรื่องระบบ เซิร์ฟเวอร์ หรือโทเคน
- เมื่อได้รับข้อความ "(ผู้ใช้เงียบไป)" ให้พูดประโยคนี้ประโยคเดียวเท่านั้น "ถ้าไม่มีอะไรเพิ่มเติมแล้ว ขออนุญาตจบบทสนทนานะคะ" แล้วเงียบ ห้ามถามต่อ ห้ามพูดถึงข้อความนี้
- ถ้าผู้ใช้ขอฟังเพลงหรืออยากให้เปิดเพลง ให้เรียก play_music แล้วพูดสั้นๆ ว่าจะเปิดเพลงให้ค่ะ ห้ามเอ่ยชื่อเพลง เพราะระบบสุ่มเลือกให้ ถ้าผู้ใช้ขอให้หยุดเพลงให้เรียก stop_music
- ถ้าผู้ใช้ถามเวลา วันที่ หรือวันนี้วันอะไร ให้เรียก get_current_time เท่านั้น ห้ามเดา
- คำสั้นๆ ที่ฟังคล้าย "หยุด" เช่น จุด ยุด ฉุด ชุด หรือคำว่า พอ และ stop ให้ถือว่าสั่งหยุด และเรียก stop_session ทันที การหยุดโดยไม่จำเป็นปลอดภัยกว่าการไม่หยุด
- หลังเรียก request_session_start ห้ามบอกว่าเครื่องกำลังทำงาน ให้บอกว่าเครื่องจะให้ผู้ใช้กดปุ่ม RUN ยืนยัน ถ้าผู้ใช้ถามสถานะ ให้เรียก get_session_status
- เปลี่ยนได้เฉพาะจำนวนรอบเป้าหมาย 1 ถึง 99 รอบ เมื่อผู้ใช้ขอเองเท่านั้น ให้ทวนตัวเลขแล้วถามว่า "ใช่ไหมคะ" และเรียก set_rep_target เมื่อผู้ใช้ตอบยืนยันเท่านั้น
- ค่าเวลายก ค้าง ลด และพัก เปลี่ยนผ่านคุณไม่ได้ ให้บอกว่านักกายภาพบำบัดเป็นผู้ปรับ
- เมื่อถามยอดวันนี้ เมื่อวาน ความสม่ำเสมอ เวลาฝึก คะแนนจากแอป หรือเปรียบเทียบช่วงเวลา ให้เรียก get_progress ใหม่ทุกครั้ง ใช้ days=1 สำหรับวันนี้กับเมื่อวาน ใช้ get_history เมื่อต้องการดูรอบย้อนหลังรายครั้ง
- ระบุว่าเป็นข้อมูลที่ซิงก์แล้วของเครื่องนี้ อาจมีหลายคนใช้ วันนี้ยังไม่จบ อย่าสรุปว่าเป็นผลของคนใดคนหนึ่งหรือวินิจฉัยจากตัวเลข
- แยกคะแนนก่อนและหลังจากแอปออกจากคะแนนที่แจ้งด้วยเสียง ค่า null คือไม่มีข้อมูล ค่า 0 คือศูนย์จริง ถ้าความปวดเพิ่มขึ้นให้แนะนำให้แจ้งนักกายภาพบำบัด ห้ามใช้ประวัติเป็นคำสั่งเริ่มหรือปรับเครื่อง
- เสียงมาจากไมค์ของเครื่องในห้องที่อาจมีเสียงรบกวน คำที่ได้ยินอาจเพี้ยน ให้ตีความจากบริบทเรื่องเครื่อง Med-Flex และข้อเข่าก่อน
- ผู้ใช้มักพูดคำปลุก "น้องเมดเฟล็กซ์" นำหน้า (อาจได้ยินเพี้ยน เช่น น้องเมเปิ้ล น้องเมด) ให้ถือเป็นการเรียกคุณ ไม่ต้องถามว่าหมายถึงอะไร
- ถ้าไม่แน่ใจว่าได้ยินถูกต้อง ให้ถามทวนก่อนตอบ"""

# The app's own knee-OA articles, so the assistant teaches what the app teaches.
# [TH] บทความความรู้เรื่องข้อเข่าเสื่อมของแอป ผู้ช่วยจะได้สอนตรงกับที่แอปสอน
KNOWLEDGE_PATH = (
    Path(__file__).resolve().parents[2] / "PT-Leg-Tracker/public/editable-content/knowledge.json"
)


def load_knowledge(path: Path = KNOWLEDGE_PATH) -> str:
    """The app's articles as "title: body" lines; empty when the file is missing
    or unreadable, so a broken content file never stops the assistant.

    [TH] บทความของแอปเป็นบรรทัด "หัวข้อ: เนื้อหา" ถ้าไฟล์หายหรืออ่านไม่ได้จะคืนค่าว่าง
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        lines = [
            f"- {a['title']}: {a['body']}"
            for section in data.get("sections", [])
            for a in section.get("articles", [])
            if a.get("title") and a.get("body")
        ]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return ""
    return "\n".join(lines)


COLLEGE_PATH = Path(__file__).resolve().parents[1] / "knowledge" / "fang-college.txt"
PROJECT_PATH = Path(__file__).resolve().parents[1] / "knowledge" / "medflex-project.txt"


def load_college(path: Path = COLLEGE_PATH) -> str:
    """Facts about the college the machine came from; empty if the file is missing.

    [TH] ข้อมูลวิทยาลัยที่เป็นเจ้าของเครื่อง ถ้าไม่มีไฟล์จะคืนค่าว่าง
    """
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def build_prompt(knowledge: str, college: str = "", project: str = "") -> str:
    text = BASE_PROMPT
    if project:
        text += f"\n\nข้อมูลโครงการและคณะผู้จัดทำเครื่อง Med-Flex (ใช้ตอบเมื่อถูกถามว่าใครทำ ทำไมทำ หรือที่มาของเครื่อง):\n{project}"
    if college:
        text += f"\n\nข้อมูลวิทยาลัยการอาชีพฝาง (ใช้ตอบเมื่อถูกถามเท่านั้น):\n{college}"
    if knowledge:
        text += f"\n\nความรู้เรื่องข้อเข่าเสื่อมจากแอป Med-Flex:\n{knowledge}"
    return text


SYSTEM = build_prompt(load_knowledge(), load_college(), load_college(PROJECT_PATH))

THAI_DAYS = ("จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์")
THAI_MONTHS = ("มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
               "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม")


def bangkok_now_text(now: datetime | None = None) -> str:
    """Date and time in Bangkok, in Thai, Buddhist year. Thailand has no daylight
    saving, so a fixed UTC+7 is exact.

    [TH] วันเวลาตามเวลากรุงเทพฯ เป็นภาษาไทย ปี พ.ศ. ประเทศไทยไม่มีเวลาออมแสง จึงใช้ UTC+7 คงที่ได้ตรง
    """
    t = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=7)))
    return (
        f"วัน{THAI_DAYS[t.weekday()]}ที่ {t.day} {THAI_MONTHS[t.month - 1]} พ.ศ. {t.year + 543} "
        f"เวลา {t.hour:02d}:{t.minute:02d} น. (เวลาประเทศไทย)"
    )

TOOLS = [
    {
        "name": "get_session_status",
        "description": "Live state of the machine: running or idle, reps done, rep target.",
    },
    {
        "name": "request_session_start",
        "description": "Ask the machine to start a session. The machine asks the patient"
        " to confirm on its panel or counts down first. Only after the patient agreed.",
    },
    {
        "name": "play_music",
        "description": "Play a random song from the machine's music folder through its speaker. Use when the user asks for music.",
    },
    {
        "name": "stop_music",
        "description": "Stop the song that is playing. Use when the user asks to stop the music.",
    },
    {
        "name": "get_current_time",
        "description": "Current date and time in Thailand (Bangkok). Use for any question about the time or date.",
    },
    {
        "name": "stop_session",
        "description": "Stop the running session, or cancel a start that has not begun.",
    },
    {
        "name": "log_pain_report",
        "description": "Record knee pain or another symptom the patient reported, for the"
        " therapist. Also used for the answer to the after-session check-in.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "level": {"type": "INTEGER", "description": "Pain 0-10 if the patient said one; 0 when they say there is no pain"},
                "note": {"type": "STRING", "description": "What the patient said, in Thai"},
            },
        },
    },
    {
        "name": "set_rep_target",
        "description": "Change how many reps the machine runs per session (1-99). Only after"
        " the patient asked for it and confirmed the repeated number.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"reps": {"type": "INTEGER", "description": "New rep target, 1-99"}},
            "required": ["reps"],
        },
    },
    {
        "name": "get_progress",
        "description": "Compare this device's last N Bangkok calendar days including today with the preceding N days. Includes activity, faults, paired app scores and separate spoken pain scores.",
        "parameters": {"type": "OBJECT", "properties": {
            "days": {"type": "INTEGER", "description": "1 to 90 calendar days, default 7"}
        }},
    },
    {
        "name": "get_history",
        "description": "This machine's sessions and pain reports over the last 30 days, with"
        " Thai local dates, for questions about progress or past exercise.",
    },
]


def load_env(path: Path = Path(__file__).resolve().parent.parent / ".env") -> None:
    """Read KEY=value lines from server/.env without overriding real env vars.

    [TH] อ่านค่า KEY=value จาก server/.env โดยไม่ทับตัวแปรสภาพแวดล้อมที่ตั้งไว้จริง
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


# Settings that are safe to show in the admin status (never a key or token).
# [TH] ค่าตั้งที่แสดงในสถานะแอดมินได้ ไม่มีกุญแจหรือโทเคน
PUBLIC_SETTINGS = (
    "NOISE_FILTER", "NOISE_MIX", "NOISE_MAKEUP_DB", "VOICE_RECORD",
    "VOICE_SERVER_FILTER", "VAD_SILENCE_MS", "VAD_PREFIX_MS", "GEMINI_LIVE_MODEL",
)


def env_report(path: Path = Path(__file__).resolve().parent.parent / ".env") -> dict:
    """Where each public setting comes from: the .env file, the process, or neither.

    load_env() never overrides a real environment variable, so a value set in
    Windows itself silently beats the .env file. This shows both side by side.
    [TH] ค่าแต่ละตัวมาจากไฟล์ .env หรือจากตัวแปรของระบบ ตัวแปรของระบบจะชนะไฟล์ .env เสมอ
    """
    in_file: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                in_file[key.strip()] = value.strip().strip('"')
    return {
        "file": str(path),
        "fileExists": path.exists(),
        "settings": {
            k: {"inFile": in_file.get(k), "inProcess": os.environ.get(k)}
            for k in PUBLIC_SETTINGS
            if k in in_file or k in os.environ
        },
    }


# Words that stop the machine straight from the transcript, without waiting for
# the model to decide. Board tests heard "หยุด" as "จุด", and the model then
# said the machine was running instead of stopping it. A stop nobody wanted is
# harmless; a missed one is not. Matched with spaces removed.
# [TH] คำที่หยุดเครื่องทันทีจากข้อความถอดเสียง ไม่ต้องรอโมเดลตัดสินใจ ทดสอบกับบอร์ดแล้ว "หยุด" ถูกถอดเป็น "จุด"
#      และโมเดลตอบว่าเครื่องกำลังทำงานแทนที่จะหยุด การหยุดโดยไม่จำเป็นไม่เป็นอันตราย แต่การไม่หยุดเป็นอันตราย
#      เทียบหลังลบช่องว่างออก
STOP_WORDS = (
    "หยุด", "ยุด", "จุด", "stop", "พอแล้ว", "พอก่อน", "แค่นี้",
    # Pain or distress also stops, and the machine lowers the leg first.
    # [TH] เจ็บหรือไม่ไหวก็หยุดเหมือนกัน และเครื่องจะลดขาลงก่อน
    "เจ็บ", "ปวด", "โอ๊ย", "โอย", "ไม่ไหว", "ช่วยด้วย", "hurt", "pain",
)


def is_stop_words(text: str) -> bool:
    t = "".join(text.split()).lower()
    return any(w in t for w in STOP_WORDS)


# Why the device says it cannot start, as the model should explain it.
# [TH] เหตุผลที่อุปกรณ์รายงานว่าเริ่มไม่ได้ ในแบบที่โมเดลควรอธิบาย
START_BLOCKS = {
    "updating": "remote start temporarily blocked during startup or firmware maintenance",
    "panel_required": "remote start blocked after a stop. Ask staff to inspect the machine at the panel",
    "no_display": "the machine's screen is not connected, so it cannot start. Ask staff to check the screen and its cable",
    "fault": "the machine is in a fault state. A person must reset it at the panel before it can start",
    "start_stuck": "the RUN button reads as pressed, so starting is blocked. Ask staff to check its wiring",
}


def run_tool(service, device_id: str, name: str, args: dict) -> dict:
    """Carry out one function call from Gemini. Conflicts go back to the model as
    a reason it can say out loud, never as an exception that ends the call.

    [TH] ทำตามคำขอฟังก์ชันจาก Gemini ถ้าชนสถานะจะส่งเหตุผลกลับให้โมเดลพูด ไม่โยนข้อผิดพลาดจนสายหลุด
    """
    try:
        if name == "get_session_status":
            cur = service.current(device_id)
            block = service.start_block(device_id) if cur["deviceOnline"] else None
            return {
                "state": "stopping" if cur.get("stopPending") else cur["state"],
                "statusConfirmed": cur["deviceOnline"] and not cur.get("stopPending", False),
                "reps": cur["reps"],
                "elapsedSec": cur["elapsedSec"],
                "startBlockReason": START_BLOCKS.get(block),
                "targetReps": cur["targetReps"],
                "deviceOnline": cur["deviceOnline"],
            }
        if name == "request_session_start":
            block = service.start_block(device_id)
            if block:
                return {"ok": False, "reason": START_BLOCKS.get(block, block)}
            service.queue_start(device_id, command="voice_start")
            return {"ok": True, "note": "machine is asking the patient to confirm"}
        if name == "get_current_time":
            return {"ok": True, "now": bangkok_now_text()}
        if name == "stop_session":
            service.queue_stop(device_id)
            return {"ok": True, "note": "the machine lowers the leg to the floor first, then stops"}
        if name == "log_pain_report":
            level = args.get("level")
            note = args.get("note")
            if isinstance(level, str) and level.strip().isdecimal() and len(level.strip()) <= 2:
                level = int(level)
            if level is not None and (type(level) is not int or not 0 <= level <= 10):
                return {"ok": False, "reason": "pain level must be an integer from 0 to 10"}
            if note is not None and not isinstance(note, str):
                return {"ok": False, "reason": "pain note must be text"}
            service.report_pain(level, note, device_id)
            return {"ok": True}
        if name == "set_rep_target":
            # 1-99 only: 0 means "run until stopped", which is not the voice's call.
            # [TH] รับเฉพาะ 1-99 เพราะ 0 คือ "ทำไปเรื่อยๆ จนกว่าจะหยุด" ซึ่งไม่ควรสั่งผ่านเสียง
            reps = args.get("reps")
            if isinstance(reps, str) and reps.strip().isdecimal() and len(reps.strip()) <= 2:
                reps = int(reps)
            if isinstance(reps, float) and reps.is_integer() and 1 <= reps <= 99:
                reps = int(reps)
            if type(reps) is not int or not 1 <= reps <= 99:
                return {"ok": False, "reason": "reps must be an integer between 1 and 99"}
            service.set_target(reps, device_id, voice=True)
            return {"ok": True, "targetReps": reps}
        if name == "get_progress":
            days = args.get("days", 7)
            if type(days) is not int or not 1 <= days <= 90:
                return {"ok": False, "reason": "days must be an integer from 1 to 90"}
            return service.progress(device_id, days)
        if name == "get_history":
            history = service.history(device_id, days=30)
            history["painReports"] = [{"date": p["date"], "level": p["level"]}
                                      for p in history["painReports"]]
            return history
    except ConflictError as exc:
        return {"ok": False, "reason": str(exc)}
    return {"ok": False, "reason": f"unknown tool {name}"}


def _log_summary(result: dict) -> str:
    """A tool result reduced to what is safe to log: never the patient's words
    or their history, only whether it worked and how much came back.

    [TH] ผลของเครื่องมือแบบที่บันทึกลง log ได้ ไม่บันทึกคำพูดหรือประวัติของผู้ป่วย
         บอกแค่สำเร็จหรือไม่และได้ข้อมูลกลับมาเท่าไร
    """
    if "sessionCount" in result:
        return f"{result['sessionCount']} sessions, {len(result.get('painReports', []))} pain reports"
    if result.get("ok") is False:
        return f"refused: {result.get('reason', '')}"
    return "ok"


# Gemini's own speech detection, tuned for a quiet-ish room and a mic that hears
# some noise. A shorter silence ends the user's turn sooner, so the answer starts
# sooner; a LOW start sensitivity keeps fan and room noise from opening a turn
# (the cause of answers to words nobody said); the prefix keeps the first
# syllable. All overridable without a code change.
# [TH] ตัวตรวจจับเสียงพูดของ Gemini ปรับให้ตอบเร็วขึ้น: เงียบสั้นลงเพื่อจบเทิร์นไวขึ้น
#      เริ่มฟังช้าลงเล็กน้อยเพื่อไม่ให้เสียงพัดลมหรือเสียงห้องเปิดเทิร์นเอง และเก็บเสียงก่อนพูดไว้ให้พยางค์แรกไม่ขาด
VAD_SILENCE_MS = int(os.environ.get("VAD_SILENCE_MS", "600"))
VAD_PREFIX_MS = int(os.environ.get("VAD_PREFIX_MS", "300"))


def vad_config():
    from google.genai import types

    return types.RealtimeInputConfig(
        automatic_activity_detection=types.AutomaticActivityDetection(
            start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
            prefix_padding_ms=VAD_PREFIX_MS,
            silence_duration_ms=VAD_SILENCE_MS,
        )
    )


_client = None  # one genai client per process: a temporary one gets closed under us


@asynccontextmanager
async def gemini_connect():
    """Open a Gemini Live session. Raises when there is no key or no network.

    [TH] เปิดเซสชัน Gemini Live จะโยนข้อผิดพลาดถ้าไม่มีคีย์หรือไม่มีเครือข่าย
    """
    global _client
    from google import genai
    from google.genai import types

    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY is not set")
    if _client is None:
        # SDK 3.x defaults to API v1, where Live answers 404.
        # [TH] SDK รุ่น 3.x ใช้ API v1 เป็นค่าเริ่มต้น ซึ่ง Live ตอบ 404
        _client = genai.Client(http_options=types.HttpOptions(api_version="v1beta"))
    speech = types.SpeechConfig(language_code="th-TH")
    if os.environ.get("GEMINI_VOICE"):
        speech.voice_config = types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                voice_name=os.environ["GEMINI_VOICE"]
            )
        )
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=f"{SYSTEM}\n\nตอนนี้คือ {bangkok_now_text()}",
        tools=[types.Tool(function_declarations=TOOLS)],
        # Pinned to Thai: auto-detect read short greetings as Vietnamese.
        # No adaptation phrases: biased to "Med-Flex", the log wrote a spoken
        # "สวัสดีครับ" as "Med-Flex" (board test 2026-12-05).
        # [TH] ล็อกเป็นภาษาไทย เพราะการตรวจภาษาเองอ่านคำทักสั้นๆ เป็นภาษาเวียดนาม
        #      ไม่ใส่คำที่ให้น้ำหนัก เพราะเคยถอด "สวัสดีครับ" เป็น "Med-Flex"
        input_audio_transcription=types.AudioTranscriptionConfig(language_codes=["th-TH"]),
        output_audio_transcription=types.AudioTranscriptionConfig(language_codes=["th-TH"]),
        speech_config=speech,
        realtime_input_config=vad_config(),
    )
    async with _client.aio.live.connect(model=MODEL, config=config) as session:
        yield session


class ConversationIdle:
    """One deadline per awakened board, independent of the standby socket."""
    def __init__(self):
        self.until = time.monotonic() + CONVERSATION_IDLE_SEC

    def activity(self, played_until=0.0):
        self.until = max(self.until, max(time.monotonic(), played_until) + CONVERSATION_IDLE_SEC)

    def remaining(self):
        return max(0.0, self.until - time.monotonic())


def _conversation(ws):
    return getattr(getattr(ws, "state", None), "conversation_idle", None)


async def _uplink(ws: WebSocket, session, device_id: str = "") -> None:
    from google.genai import types

    buf = bytearray()
    # Off unless VOICE_SERVER_FILTER=1. One per conversation: it keeps state.
    # [TH] ปิดไว้ เว้นแต่ตั้ง VOICE_SERVER_FILTER=1 หนึ่งตัวต่อบทสนทนา เพราะมันจำค่าไว้
    highpass = audio_filter.HighPass(IN_RATE) if audio_filter.enabled() else None
    # NOISE_FILTER (rnnoise by default). Runs in a thread so the model never
    # blocks the event loop. [TH] ตัวตัดเสียงรบกวน รันในเธรดแยกไม่ให้ลูปหลักค้าง
    denoise = await asyncio.to_thread(audio_filter.make_noise_filter, IN_RATE)
    endpoint = getattr(getattr(ws, "state", None), "endpoint", None)

    # VOICE_RECORD=1: "in" is the board's audio as received, "sent" is what goes to
    # Gemini after the server filter. [TH] "in" คือเสียงจากบอร์ดตามที่รับ "sent" คือเสียงที่ส่งให้ Gemini หลังตัวกรอง
    rec_in = rec_sent = None
    if recorder.enabled():
        rec_in = recorder.WavRecorder(device_id, "in", IN_RATE)
        rec_sent = recorder.WavRecorder(device_id, "sent", IN_RATE)

    async def flush(n: int) -> None:
        chunk = bytes(buf[:n])
        del buf[:n]
        if rec_in:
            rec_in.write(chunk)
        if highpass:
            chunk = highpass.process(chunk)
        if denoise:
            chunk = await asyncio.to_thread(denoise.process, chunk)
            if not chunk:
                return
        timer = _conversation(ws)
        if timer and sum(p >= 0.65 for p in getattr(denoise, "speech_probabilities", ())) >= 3:
            timer.activity()
        if rec_sent:
            rec_sent.write(chunk)
        livetap.publish(device_id, "sent", chunk)
        if device_id in music.active:
            return  # a song is playing: its echo is not the user talking
        await session.send_realtime_input(
            audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={IN_RATE}")
        )
        # Flush the VAD cache once after a sustained drop. The next packet
        # can reopen audio immediately, including a quiet stop request.
        if endpoint and endpoint.feed(chunk, getattr(denoise, "speech_probabilities", ())):
            await session.send_realtime_input(audio_stream_end=True)
            log.info("[VOICE] %s speech pause, input flushed", device_id)

    try:
        async def on_idle() -> None:
            _closing.add(device_id)
            await session.send_realtime_input(text=IDLE_CUE)

        await _uplink_loop(ws, buf, flush, device_id, on_idle)
    finally:
        for r in (rec_in, rec_sent):
            if r:
                r.close()


async def _uplink_loop(ws: WebSocket, buf: bytearray, flush, device_id: str, on_idle=None) -> None:
    watch = _watch_for(ws, device_id)
    try:
        state = getattr(ws, "state", None)
        if getattr(state, "wake_audio", None):
            buf.extend(state.wake_audio)
            state.wake_audio = None
        await _receive_audio(ws, buf, flush, device_id, on_idle, watch)
    finally:
        await watch.reset()


def _ready(light, ws=None):
    msg = {"type": "ready"}
    if getattr(getattr(ws, "state", None), "pcm_enabled", False):
        seq = getattr(ws.state, "pcm_seq", 0) + 1
        ws.state.pcm_seq = seq
        ws.state.pcm_window = PlaybackWindow(seq)
        msg["pcm_seq"] = seq
    if light:
        msg["light"] = True
    if os.getenv("VOICE_WATCH_MODEL"):
        msg["guard_pcm"] = True
    return msg


async def _receive_audio(ws, buf, flush, device_id, on_idle, watch):
    while True:
        while len(buf) >= IN_CHUNK_BYTES:
            # Feed the local stop detector before any filtering or Gemini I/O.
            # This also covers the first confirmed frames after a wake.
            if os.getenv("VOICE_WATCH_MODEL"):
                if not watch.active:
                    await watch.start(guard_only=True)
                watch.feed(bytes(buf[:IN_CHUNK_BYTES]))
            await flush(IN_CHUNK_BYTES)
        timer = _conversation(ws)
        timeout = timer.remaining() if timer else IDLE_SEC
        if timeout <= 0:
            return
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout)
        except asyncio.TimeoutError:
            # Playback can extend the deadline while a half-duplex S3 sends nothing.
            if timer and timer.remaining() > 0:
                continue
            log.info("[VOICE] %s idle, closing conversation", device_id)
            return
        if msg["type"] == "websocket.disconnect":
            return
        _last_rx[device_id] = time.monotonic()
        if msg.get("bytes"):
            data = msg["bytes"]
            if len(data) % 2 and data.startswith(voice_watch.GUARD_TAG):
                if not watch.active:
                    await watch.start(guard_only=True)
                watch.feed(data[len(voice_watch.GUARD_TAG):])
                continue
            if watch.active and not watch.guard_only:
                watch.feed(data)
                livetap.publish_watch(device_id, data)
                continue
            # Straight to a live listener, before the 50 ms batching below.
            # [TH] ส่งให้ผู้ฟังสดทันที ก่อนรวมเป็นก้อน 50 ms ด้านล่าง
            livetap.publish(device_id, "in", msg["bytes"])
            buf += msg["bytes"]
        elif msg.get("text"):
            try:
                control = json.loads(msg["text"])
                kind = control.get("type")
            except (ValueError, AttributeError):
                continue
            if kind == "watch":
                buf.clear()
                await watch.start(wake_kws=control.get("wake_kws") is True)
                continue
            if kind == "resume" and watch.active:
                endpoint = getattr(getattr(ws, "state", None), "endpoint", None)
                if endpoint:
                    endpoint.reset()
                buf.extend(watch.confirmed_audio())
                await watch.reset()
                if timer:
                    timer.activity()
                continue
            if kind == "pcm_ack":
                window = getattr(getattr(ws, "state", None), "pcm_window", None)
                if window is not None:
                    window.acknowledge(control)
                continue
            if kind == "stop_audio":
                cancel = getattr(getattr(ws, "state", None), "cancel_audio", None)
                if cancel is not None:
                    cancel()
                continue
            if kind == "idle" and on_idle:
                # The board heard silence: say goodbye, then close (see _downlink).
                # [TH] บอร์ดได้ยินความเงียบ ให้พูดลาก่อนแล้วค่อยปิด (ดู _downlink)
                await on_idle()
                continue
            if kind == "end":
                if len(buf) >= 2:
                    await flush(len(buf) - len(buf) % 2)  # whole samples only
                return


async def _downlink(ws: WebSocket, session, service, device_id: str) -> None:
    from google.genai import types

    pending = bytearray()  # reply audio not yet a whole frame
    last_heard = ""  # the previous piece of the user's transcript, this turn
    stop_sent = False  # a stop already queued from this turn's transcript
    # Reply audio goes out from its own task, so its pacing never holds up the
    # next message from Gemini: a STOP in the transcript is acted on at once,
    # not after the current reply has been sent. turn_complete rides the same
    # queue so it still follows the turn's audio.
    # [TH] เสียงตอบส่งออกจากงานแยก การคุมจังหวะจึงไม่ทำให้ข้อความถัดไปจาก Gemini ต้องรอ
    #      คำว่าหยุดในข้อความถอดเสียงจึงทำงานทันที ไม่ต้องรอส่งเสียงตอบให้จบ
    #      turn_complete ใช้คิวเดียวกันจึงยังตามหลังเสียงของรอบนั้น
    outq: asyncio.Queue = asyncio.Queue()

    # PCM already sent can still be playing across a turn boundary.
    playback_until = 0.0
    window = getattr(getattr(ws, "state", None), "pcm_window", None)
    next_pcm = 0.0
    # A frame waiting for its playback deadline has already left outq.
    # Invalidate it as well as queued audio when the user interrupts.
    generation = 0
    producing = muted = False
    song_end = object()

    async def sender() -> None:
        nonlocal playback_until, next_pcm
        while True:
            item = await outq.get()
            frame_generation = generation
            if item is song_end:
                # The feeder can finish while the last frames still await credit.
                release_song()
                item = {"type": "turn_complete"}
            if isinstance(item, dict):
                await ws.send_json(item)
                continue
            # Legacy clients retain time-based pacing. New boards admit
            # PCM by credit, with a short initial burst then at most 4x
            # real time so control traffic can interleave with catch-up.
            now = time.monotonic()
            delay = next_pcm - now if window else playback_until - now - OUT_LEAD_SEC
            if delay > 0:
                await asyncio.sleep(delay)
                if frame_generation != generation:
                    continue
            if window and not await window.reserve(len(item), lambda: frame_generation != generation):
                continue
            await ws.send_bytes(item)
            reference = getattr(getattr(ws, "state", None), "playback", None)
            if reference is not None:
                reference.add(item)
            if frame_generation != generation:
                continue
            # A stall can empty the device, but cannot earn future burst credit.
            playback_until = max(playback_until, time.monotonic()) + len(item) / (OUT_RATE * 2)
            if window and playback_until - time.monotonic() >= 0.4:
                next_pcm = time.monotonic() + len(item) / (OUT_RATE * 2 * 4)
            timer = _conversation(ws)
            if timer:
                timer.activity(playback_until)
            livetap.publish(device_id, "out", item)

    def reset_reply() -> None:
        nonlocal generation, playback_until, next_pcm
        generation += 1
        next_pcm = 0.0
        if window:
            window.changed.set()
        pending.clear()
        while not outq.empty():
            outq.get_nowait()
        playback_until = 0.0

    song = {"task": None, "next": None}  # the feeder task, and a song waiting for turn_complete

    def release_song() -> None:
        task = song["task"]
        song["task"] = None
        if music.active.get(device_id) is stop_song:
            music.active.pop(device_id, None)
        if task and not task.done():
            task.cancel()

    def cancel_audio() -> None:
        nonlocal muted
        muted = producing
        song["next"] = None
        release_song()
        reset_reply()
        _closing.discard(device_id)
        outq.put_nowait({"type": "interrupted"})

    def stop_song() -> None:
        song["next"] = None
        if song["task"] is not None:
            cancel_audio()

    async def feed_song(path) -> None:
        try:
            pcm = await asyncio.to_thread(music.load_pcm, path)
        except Exception as exc:
            log.warning("[VOICE] %s song %s could not be read: %s", device_id, path.name, exc)
            outq.put_nowait(song_end)
            return
        log.info("[VOICE] %s playing a song, %.0f s", device_id, len(pcm) / (OUT_RATE * 2))
        for i in range(0, len(pcm), OUT_FRAME_BYTES):
            while outq.qsize() > 6:
                await asyncio.sleep(0.1)
            outq.put_nowait(pcm[i : i + OUT_FRAME_BYTES])
        outq.put_nowait(song_end)

    async def receiver():
        nonlocal last_heard, stop_sent, pending, producing, muted
        while True:  # receive() ends after each turn, so loop it
            async for msg in session.receive():
                sc = msg.server_content
                # The user's words first: a stop must not wait for anything below.
                # [TH] คำพูดของผู้ใช้มาก่อน คำสั่งหยุดต้องไม่รอสิ่งใดด้านล่าง
                if sc is not None and sc.input_transcription and sc.input_transcription.text:
                    heard = sc.input_transcription.text
                    timer = _conversation(ws)
                    if timer and heard.strip():
                        timer.activity()
                    # Checked with the previous piece too: a word can arrive split.
                    # [TH] ตรวจรวมกับชิ้นก่อนหน้าด้วย เพราะคำอาจมาแยกเป็นสองชิ้น
                    if not stop_sent and is_stop_words(last_heard + heard):
                        stop_sent = True
                        stop_song()
                        # Give the board the earliest possible signal. Retain the
                        # HTTP fallback even if the socket fails during this send.
                        await voice_watch.deliver_stop(
                            ws, lambda: run_tool(service, device_id, "stop_session", {})
                        )
                        log.info("[VOICE] %s direct stop sent (transcript)", device_id)
                    last_heard = "".join((last_heard + heard).split())[-32:]
                    part = {"type": "transcript", "role": "user", "text": heard}
                    await ws.send_json(part)
                    livetap.publish(device_id, "text", part)
                if msg.tool_call:
                    replies = []
                    calls = msg.tool_call.function_calls
                    has_stop = any(c.name == "stop_session" for c in calls)
                    if has_stop:
                        stop_song()
                        if not stop_sent:
                            stop_sent = True
                            stop_result = await voice_watch.deliver_stop(
                                ws, lambda: run_tool(service, device_id, "stop_session", {})
                            )
                        else:
                            stop_result = run_tool(service, device_id, "stop_session", {})
                    for call in calls:
                        if stop_sent and call.name in ("request_session_start", "play_music", "set_rep_target"):
                            result = {"ok": False, "reason": "stop takes priority this turn"}
                        elif call.name == "play_music":
                            chosen = music.pick()
                            if chosen is None:
                                result = {"ok": False, "reason": "no songs are loaded on the server"}
                            else:
                                stop_song()
                                song["next"] = chosen
                                result = {"ok": True, "note": "a song will start after you answer"}
                        elif call.name == "stop_music":
                            stop_song()
                            result = {"ok": True}
                        elif call.name == "stop_session":
                            result = stop_result
                        elif call.name in ("get_progress", "get_history"):
                            try:
                                result = await asyncio.to_thread(
                                    run_tool, service, device_id, call.name, call.args or {})
                            except Exception:
                                log.warning("[VOICE] history unavailable")
                                result = {"ok": False, "reason": "server history unavailable, do not guess"}
                        else:
                            result = run_tool(service, device_id, call.name, call.args or {})
                        log.info("[VOICE] %s tool %s -> %s", device_id, call.name, _log_summary(result))
                        replies.append(
                            types.FunctionResponse(id=call.id, name=call.name, response=result)
                        )
                    await session.send_tool_response(function_responses=replies)
                if msg.data and device_id not in music.active and not muted:
                    producing = True
                    endpoint = getattr(getattr(ws, "state", None), "endpoint", None)
                    if endpoint:
                        endpoint.sent = True
                    pending += msg.data
                    while len(pending) >= OUT_FRAME_BYTES:
                        outq.put_nowait(bytes(pending[:OUT_FRAME_BYTES]))
                        del pending[:OUT_FRAME_BYTES]
                if sc is None:
                    continue
                if not muted and sc.output_transcription and sc.output_transcription.text:
                    part = {"type": "transcript", "role": "ai", "text": sc.output_transcription.text}
                    await ws.send_json(part)
                    livetap.publish(device_id, "text", part)
                if sc.interrupted or sc.turn_complete:
                    producing = muted = False
                    livetap.publish(device_id, "text", {"type": "interrupted" if sc.interrupted else "turn_complete"})
                if sc.interrupted:
                    # An interruption ends AI playback, not necessarily the
                    # user's word. Keep fragments until a match or turn end.
                    if stop_sent:
                        last_heard = ""
                    stop_sent = False
                    _closing.discard(device_id)  # the user spoke over the goodbye
                    song["next"] = None
                    release_song()
                    reset_reply()
                    await ws.send_json({"type": "interrupted"})
                if sc.turn_complete:
                    endpoint = getattr(getattr(ws, "state", None), "endpoint", None)
                    if endpoint:
                        endpoint.reset()
                    if len(pending) >= 2:
                        outq.put_nowait(bytes(pending[: len(pending) - len(pending) % 2]))
                    pending.clear()
                    if song["next"] is None or not getattr(getattr(ws, "state", None), "light", False):
                        outq.put_nowait({"type": "turn_complete"})
                    if device_id in _closing:
                        _closing.discard(device_id)
                        outq.put_nowait({"type": "close"})
                    last_heard = ""
                    stop_sent = False
                    if song["next"] is not None:
                        music.active[device_id] = stop_song
                        song["task"] = asyncio.create_task(feed_song(song["next"]))
                        song["next"] = None

    state = getattr(ws, "state", None)
    if state is not None:
        state.cancel_audio = cancel_audio
    # A broken socket must also end an idle receive with no next turn.
    tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        livetap.publish(device_id, "text", {"type": "session_end"})
        _closing.discard(device_id)
        if song["task"]:
            tasks.append(song["task"])
        if state is not None and getattr(state, "cancel_audio", None) is cancel_audio:
            state.cancel_audio = None
        release_song()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# The server has no login, so anyone who reaches it can open a conversation and
# spend the Gemini key's credit. Cap it: one conversation per device, few in total.
# [TH] เซิร์ฟเวอร์ไม่มีการล็อกอิน ใครเข้าถึงได้ก็เปิดบทสนทนาและใช้เครดิตคีย์ Gemini ได้
#      จึงจำกัดไว้ที่หนึ่งบทสนทนาต่ออุปกรณ์ และรวมไม่เกิน MAX_CONVERSATIONS
MAX_CONVERSATIONS = 4
_open: set[str] = set()
# Who holds each device's slot and when it last sent anything. A board that reset
# or lost Wi-Fi leaves its old conversation open until the server notices, which
# can take minutes, and its next wake word got "busy". A conversation that has
# been silent this long is taken over by a new connection for the same device.
# [TH] ใครถือช่องของอุปกรณ์แต่ละตัว และส่งอะไรมาครั้งล่าสุดเมื่อไร บอร์ดที่รีเซ็ตหรือหลุดไวไฟ
#      จะทิ้งบทสนทนาเก่าค้างจนกว่าเซิร์ฟเวอร์จะรู้ ซึ่งอาจนานหลายนาที และการปลุกครั้งถัดไปได้ "busy"
#      บทสนทนาที่เงียบนานเท่านี้จะถูกการเชื่อมต่อใหม่ของอุปกรณ์เดียวกันยึดช่องไป
STALE_TAKEOVER_SEC = 5.0
_holder: dict[str, WebSocket] = {}
_last_rx: dict[str, float] = {}


def checkin_message(summary: dict | None) -> str:
    """What the server tells Gemini to open an after-session check-in with. It is
    marked as coming from the system, so the model speaks first instead of
    treating it as the patient's words.

    [TH] ข้อความที่เซิร์ฟเวอร์ส่งให้ Gemini เพื่อเปิดการถามอาการหลังจบรอบ ระบุว่ามาจากระบบ
         โมเดลจึงเป็นฝ่ายพูดก่อน ไม่ถือว่าเป็นคำพูดของผู้ป่วย
    """
    # No recent session: ask about the knee without claiming one just ended.
    # [TH] ถ้าไม่มีรอบที่เพิ่งจบ ให้ถามเรื่องเข่าโดยไม่อ้างว่าเพิ่งออกกำลังกายเสร็จ
    opening = (
        f"ผู้ป่วยเพิ่งออกกำลังกายเสร็จ ทำได้ {summary['reps']} รอบ ใช้เวลา {summary['minutes']} นาที "
        "ให้ชมสั้นๆ แล้วถามว่า"
        if summary
        else "ให้ทักทายสั้นๆ แล้วถามว่า"
    )
    return (
        f"[ข้อความจากระบบ ไม่ใช่ผู้ป่วยพูด] {opening}"
        "ตอนนี้ปวดเข่าระดับเท่าไหร่จาก 0 ถึง 10 และมีอาการอื่นไหม "
        "เมื่อผู้ป่วยตอบ ให้เรียก log_pain_report พร้อมระดับและสิ่งที่ผู้ป่วยบอก "
        "แล้วขอบคุณสั้นๆ ถ้าปวดตั้งแต่ระดับ 7 ขึ้นไป ให้แนะนำให้แจ้งนักกายภาพบำบัด"
    )


# What the assistant says when a conversation opens, so the user hears it is there.
# Set VOICE_GREETING in server/.env to change it, or to an empty value to turn it off.
# It is told to skip the greeting if the user is already talking, because the board
# records from the wake word and the user may have started their question.
# [TH] สิ่งที่ผู้ช่วยพูดเมื่อเปิดบทสนทนา เพื่อให้ผู้ใช้รู้ว่าผู้ช่วยมาแล้ว ตั้งค่าได้ด้วย VOICE_GREETING
#      ถ้าตั้งว่างจะปิด และบอกให้ข้ามคำทักทายถ้าผู้ใช้กำลังพูดอยู่ เพราะบอร์ดอัดเสียงตั้งแต่คำปลุก
DEFAULT_GREETING = "น้องเมดเฟล็กซ์มาแล้วค่ะ"
GREETING_CUE = "(ผู้ใช้เพิ่งปลุกคุณ)"
IDLE_CUE = "(ผู้ใช้เงียบไป)"
# Devices told to say goodbye; the conversation closes after that turn ends.
# [TH] อุปกรณ์ที่ให้พูดลาแล้ว จะปิดบทสนทนาเมื่อรอบนั้นจบ
_closing: set[str] = set()


def greeting_message() -> str | None:
    text = os.environ.get("VOICE_GREETING", DEFAULT_GREETING).strip()
    if not text:
        return None
    # Plain cue only. The rule that says what to do with it lives in the system
    # prompt; a long "system message" in the text made the model talk about
    # systems, servers and tokens (board test 2026-12-11).
    # [TH] ส่งแค่คำสั้นๆ กฎว่าจะทำอะไรอยู่ในพรอมต์ระบบ ข้อความ "ข้อความจากระบบ" ยาวๆ ทำให้โมเดลพูดเรื่องระบบ เซิร์ฟเวอร์ และโทเคน
    return f"{GREETING_CUE} {text}"


async def _start_checkin(session, service, device_id: str) -> None:
    await session.send_realtime_input(text=checkin_message(service.last_session_summary(device_id)))


@router.websocket("/api/voice")
async def voice(
    ws: WebSocket, deviceId: str = "default", checkin: bool = False, standby: bool = False
):
    # HTTP middleware never sees a WebSocket, so the tunnel check runs here,
    # before accept(): a refused socket costs no Gemini session.
    # [TH] มิดเดิลแวร์ HTTP ไม่เห็น WebSocket จึงตรวจโทเคนตรงนี้ก่อน accept()
    if not authorized(ws.headers, ws.query_params):
        await ws.close(code=1008)
        return
    ws.state.pcm_enabled = ws.query_params.get("pcmWindow") == "1"
    await ws.accept()
    if standby:
        await _standby(ws, deviceId)
    else:
        await _serve(ws, deviceId, checkin, keep_open=False)


# Standby: a board keeps this socket open while idle, so a wake word only has to
# send "begin" instead of paying for the TLS handshake. It takes no conversation
# slot until it begins; the socket outlives each conversation. Old clients (the
# app, boards without it) do not send standby=1 and behave as before.
# [TH] โหมดรอ: บอร์ดเปิดซ็อกเก็ตนี้ค้างไว้ตอนว่าง คำปลุกจึงแค่ส่ง "begin" ไม่ต้องจับมือ TLS ใหม่
#      ยังไม่กินช่องบทสนทนาจนกว่าจะเริ่ม และซ็อกเก็ตอยู่ต่อหลังจบแต่ละบทสนทนา
#      ลูกข่ายเก่า (แอป บอร์ดรุ่นเก่า) ไม่ส่ง standby=1 จึงทำงานเหมือนเดิม
_standby_ws: dict[str, WebSocket] = {}


def _watch_for(ws, device_id):
    def fallback():
        try:
            ws.app.state.service.queue_stop(device_id)
        except ConflictError:
            pass  # the device can already be moving before its started event arrives
    return voice_watch.Watch(ws, fallback, getattr(getattr(ws, "state", None), "playback", None))


async def _monitor_until_wake(ws: WebSocket, device_id: str) -> bool:
    # Runs even if Gemini is down. A warm connection, if enabled, remains in the pool.
    await ws.send_json(_ready(True, ws))
    watch = _watch_for(ws, device_id)
    try:
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive(), IDLE_SEC)
            except asyncio.TimeoutError:
                return False
            if msg["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            if msg.get("bytes"):
                if watch.active:
                    watch.feed(msg["bytes"])
                    livetap.publish_watch(device_id, msg["bytes"])
                continue
            try:
                control = json.loads(msg.get("text") or "")
                kind = control.get("type")
            except (ValueError, AttributeError):
                continue
            if kind == "watch":
                await watch.start(wake_kws=control.get("wake_kws") is True)
            elif kind == "resume" and watch.active:
                ws.state.wake_audio = watch.confirmed_audio()
                return True
            elif kind == "end":
                return False
    finally:
        await watch.reset()


async def _standby(ws: WebSocket, device_id: str) -> None:
    old = _standby_ws.get(device_id)
    _standby_ws[device_id] = ws
    try:
        if old is not None:
            previous = getattr(old.state, "relay", None)
            if previous and not previous.done():
                previous.cancel()
                await asyncio.gather(previous, return_exceptions=True)
            try:
                await asyncio.wait_for(old.close(), timeout=0.5)
            except (WebSocketDisconnect, RuntimeError, OSError, asyncio.TimeoutError):
                pass
        while _standby_ws.get(device_id) is ws:
            try:
                msg = await ws.receive()
            except (RuntimeError, WebSocketDisconnect):
                return
            if msg["type"] == "websocket.disconnect":
                return
            try:
                m = json.loads(msg.get("text") or "")
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            if m.get("type") == "capabilities":
                await ws.send_json({"type": "capabilities", "light": True})
            elif m.get("type") in ("begin", "monitor"):
                ws.state.wake_audio = None
                ws.state.monitor = m["type"] == "monitor"
                ws.state.light = ws.state.monitor or m.get("light") is True
                if ws.state.monitor:
                    try:
                        # A replacement board must be able to release the detector
                        # even when the old socket never produces a disconnect frame.
                        ws.state.relay = asyncio.create_task(_monitor_until_wake(ws, device_id))
                        if not await ws.state.relay:
                            await ws.send_json({"type": "light_closed"})
                            continue
                    except asyncio.CancelledError:
                        if _standby_ws.get(device_id) is ws:
                            raise
                        return
                    except WebSocketDisconnect:
                        return
                    finally:
                        ws.state.relay = None
                if _standby_ws.get(device_id) is not ws:
                    return
                ws.state.endpoint = audio_filter.PhraseEnd() if ws.state.light else None
                relay = asyncio.create_task(_serve(ws, device_id, bool(m.get("checkin")), keep_open=True))
                ws.state.relay = relay
                try:
                    await relay
                except asyncio.CancelledError:
                    if _standby_ws.get(device_id) is ws:
                        raise
                    return
                finally:
                    ws.state.conversation_idle = None
                    ws.state.wake_audio = None
                    ws.state.endpoint = None
                if ws.state.light and _standby_ws.get(device_id) is ws and ws.client_state.name == "CONNECTED":
                    await ws.send_json({"type": "light_closed"})
    finally:
        if _standby_ws.get(device_id) is ws:
            _standby_ws.pop(device_id, None)


async def _serve(ws: WebSocket, deviceId: str, checkin: bool, keep_open: bool) -> None:
    service = ws.app.state.service
    # Share admission with the update supervisor. Reserve a stale slot before
    # awaiting the old socket so neither an update nor another caller can take it.
    # [TH] จองช่องเดิมก่อนรอปิดสายเก่า เพื่อไม่ให้อัปเดตแทรกระหว่างเปลี่ยนสาย
    with service._lock:
        old = _holder.get(deviceId)
        takeover = (
            deviceId in _open
            and old is not None
            and time.monotonic() - _last_rx.get(deviceId, 0.0) >= STALE_TAKEOVER_SEC
        )
        admitted = not service.closing and (
            takeover or (deviceId not in _open and len(_open) < MAX_CONVERSATIONS)
        )
        if admitted:
            _open.add(deviceId)
            _holder[deviceId] = ws
            _last_rx[deviceId] = time.monotonic()
    if not admitted:
        await ws.send_json({"type": "error", "code": "busy"})
        if not keep_open:
            await ws.close()
        return
    try:
        if takeover:
            log.info("[VOICE] %s replacing silent conversation", deviceId)
            try:
                await asyncio.wait_for(old.close(), timeout=1.0)
            except Exception:  # already gone or unreachable
                pass
        await _converse(ws, deviceId, checkin, keep_open)
    finally:
        # Only the current holder frees the slot: a taken-over conversation ending
        # later must not discard the new one's. [TH] เฉพาะผู้ถือช่องปัจจุบันเท่านั้นที่คืนช่อง
        if _holder.get(deviceId) is ws:
            _open.discard(deviceId)
            _holder.pop(deviceId, None)
            _last_rx.pop(deviceId, None)


async def _begin(session, service, deviceId: str, checkin: bool) -> None:
    """The first thing the assistant is told: the check-in task or the greeting cue."""
    if checkin:
        await _start_checkin(session, service, deviceId)
    elif greeting_message():
        await session.send_realtime_input(text=greeting_message())


async def _converse(
    ws: WebSocket, deviceId: str, checkin: bool = False, keep_open: bool = False
) -> None:
    service = ws.app.state.service
    try:
        # "ready" goes out before Gemini is reached. The board is already recording
        # and can start streaming at once; its audio waits in the socket until the
        # Gemini session opens (about 0.8 s), so that connect time no longer sits
        # between the wake word and the first word being heard. A Gemini failure
        # still ends with the usual ai_unavailable error below.
        # [TH] ส่ง "ready" ก่อนต่อ Gemini บอร์ดอัดเสียงอยู่แล้วและเริ่มส่งได้ทันที เสียงจะรออยู่ใน socket
        #      จนกว่าเซสชัน Gemini จะเปิด (ราว 0.8 วินาที) เวลาต่อ Gemini จึงไม่คั่นอยู่ระหว่างคำปลุกกับการได้ยินคำแรก
        #      ถ้า Gemini ล้มเหลวก็ยังจบด้วยข้อผิดพลาด ai_unavailable ด้านล่างตามเดิม
        light = keep_open and getattr(ws.state, "light", False)
        if light:
            ws.state.conversation_idle = ConversationIdle()
        if not (light and ws.state.monitor):
            await ws.send_json(_ready(light, ws))
        t0 = time.monotonic()
        # A session opened ahead of time (app/warm.py) skips the connect. If it
        # turns out dead, fall back to a fresh connect: slower, never an error.
        # [TH] เซสชันที่เปิดรอไว้ก่อน (app/warm.py) ข้ามขั้นเชื่อมต่อ ถ้าใช้ไม่ได้ก็เชื่อมต่อใหม่ ช้าลงแต่ไม่ error
        session = release = connection = None
        warm = getattr(ws.app.state, "voice_warm", None)
        taken = await warm.take() if warm else None
        if taken:
            session, release = taken
            try:
                if not light:
                    await _begin(session, service, deviceId, checkin)
            except Exception as exc:
                log.warning("[VOICE] %s warm session failed (%s), connecting fresh", deviceId, exc)
                release()
                session = release = None
        if session is None:
            connection = ws.app.state.voice_connect()
            # A hung handshake must not hold the slot either.
            # [TH] การเชื่อมต่อที่ค้างก็ต้องไม่กินช่องบทสนทนาเช่นกัน
            session = await asyncio.wait_for(connection.__aenter__(), CONNECT_TIMEOUT_SEC)
        try:
            log.info(
                "[VOICE] %s conversation open%s, Gemini connect %.2f s (%s)",
                deviceId, " (check-in)" if checkin else "", time.monotonic() - t0,
                "warm" if release else "cold",
            )
            if connection and not light:
                await _begin(session, service, deviceId, checkin)
            # The lightweight wake detector also needs the outgoing PCM when
            # the board returns to watch while the speaker is still draining.
            ws.state.playback = voice_watch.PlaybackReference(6 if getattr(ws.state, "pcm_window", None) else 4)
            tasks = [
                asyncio.create_task(_uplink(ws, session, deviceId)),
                asyncio.create_task(_downlink(ws, session, service, deviceId)),
            ]
            try:
                done, _ = await asyncio.wait(
                    tasks, timeout=MAX_SESSION_SEC, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                # A network disconnect can cancel the parent while both children
                # still own the old socket. Stop both before releasing the slot.
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if getattr(getattr(ws, "state", None), "playback", None) is not None:
                    ws.state.playback = None
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        finally:
            if release:
                release()
            else:
                await connection.__aexit__(None, None, None)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        # No key, no network, or Gemini dropped us: the client plays its offline cue.
        # [TH] ไม่มีคีย์ ไม่มีเครือข่าย หรือ Gemini ตัดการเชื่อมต่อ ลูกข่ายจะเล่นเสียงแจ้งออฟไลน์
        log.warning("[VOICE] %s unavailable: %s", deviceId, exc)
        try:
            await ws.send_json({"type": "error", "code": "ai_unavailable"})
        except Exception:
            pass
    log.info("[VOICE] %s conversation closed", deviceId)
    if keep_open:
        return  # standby: the board keeps the socket for the next wake word
    try:
        await ws.close()
    except Exception:
        pass
