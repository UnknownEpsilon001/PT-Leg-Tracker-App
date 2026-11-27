<!-- LEO WAS HERE ;3 -->
# Voice Assistant (Gemini Live) — Design

Date: 2026-11-26
Status: draft from brainstorming session 2026-11-26. Step 0 (the Thai test) gates everything after it.
Boards: new controller (ESP32-S3 N16R8), server, app. The CYD display loses its speaker.

## Motivation

The team placed 3rd at the contest. The next version lets the patient talk to the machine: ask how many reps remain, report knee pain, hear encouragement during rest. The patient's hands and eyes stay on the exercise, so voice suits them better than the screen.

## What Gemini Live is

Gemini Live is a full conversational model. It hears raw audio, reasons over it, calls functions we define, and answers with spoken audio. It does more than transcribe. It can also return text transcripts of both sides, which the server will log.

## Decisions

| Topic | Decision |
|---|---|
| Hardware | The controller moves to an ESP32-S3 N16R8 (the old board has defective IRAM). One S3 runs both the motor and the voice. |
| Mic / speaker | INMP441 on I2S0, MAX98357 on I2S1. |
| Wake word | "MedFlex" or "Hey MedFlex", trained by the team with microWakeWord. A one-syllable word ("MED", "FLEX") fires on ordinary speech, so the wake word gets at least three syllables. |
| AI and the motor | A setting decides how the AI starts a session (see "AI start mode"). The AI can stop a session directly, since stopping is the safe direction. The AI never drives the motor any other way. The panel E-stop still cuts the 12 V feed. |
| Audio output | All sound moves to the S3 speaker: the existing Thai cues and the AI voice. The CYD stops playing audio on GPIO 26. |
| Cue storage | The cue `.wav` files (boot, start, stop, target reached, AI offline) live in the S3's 16 MB flash on LittleFS. Changing a cue means a USB upload. |
| CYD screen | Status only: a pulsing mic with "กำลังฟัง..." while listening, a spinner with "กำลังคิด..." while waiting, a speaking icon, "กด RUN เพื่อเริ่ม" with a countdown after a start request, and an offline badge. The CYD shows no AI subtitles, because LVGL cannot stack Thai vowels and tone marks and the AI's wording is unpredictable. |
| Subtitles | The app shows the AI's words from the Gemini transcript, since the phone renders Thai correctly. |
| Firmware stack | Arduino, same as the current sketches. |
| Gemini API | Free tier for development. The team adds credit before demos. |
| App | Push-to-talk button. The phone mic streams through the same server relay. No wake word in the app. |
| End of turn | 5 s of silence ends listening and closes the Gemini session. The value stays tunable. |
| Offline fallback | If the server or Gemini is unreachable, the device plays a stored cue ("ระบบ AI ไม่พร้อมใช้งาน") and the machine keeps working. |
| Echo | Half-duplex for now: the mic mutes while the speaker plays. Barge-in and echo cancellation come later. |
| PDPA | Deferred. Patient voice goes to Google, so this needs a consent decision before any real patient use. |

## Data flow

```
S3: INMP441 -> microWakeWord -> wake
S3 --WebSocket, 16 kHz 16-bit mono PCM--> server (FastAPI)
server --Gemini Live WebSocket, system prompt + patient context + tools--> Gemini
Gemini --24 kHz PCM + optional function calls--> server
server --PCM--> S3 -> MAX98357
App push-to-talk --same server endpoint--> same path
```

The Gemini API key lives on the server only. The server loads the patient's context from SQLite (today's reps, last session, recent pain reports) and puts it in the system prompt at the start of each Gemini session.

## Function calls exposed to Gemini

- `get_session_status`: live state, reps done, reps left, phase.
- `log_pain_report(level, note)`: stores a pain event that the app flags for the therapist.
- `request_session_start`: behaves according to the AI start mode below.
- `stop_session`: stops the running session, the same as a RUN-toggle stop, or cancels a start that has not begun.
- `set_rep_target(reps)`: changes the rep target, 1-99 only. The AI repeats the number and calls the tool only after the patient confirms. Movement timings are not exposed: they stay the therapist's prescription.
- `get_history`: this machine's finished sessions (date, reps, minutes) and pain reports over the last 30 days, in Thai dates. The AI summarises trends from the data only and refers rising pain to the therapist.

**After-session check-in.** When a session with reps ends, the S3 notices it by polling `/api/sessions/current` every 3 s while idle. It beeps and opens `/api/voice?deviceId=X&checkin=1`. For a check-in, the server sends Gemini a message marked as coming from the system: the session's reps and minutes, plus an instruction to praise briefly, ask the pain level 0-10 and any other symptoms, and save the answer with `log_pain_report`. A report made within 15 minutes of a session ending is linked to that session. Tool results are logged as a name and an ok/count only, never the patient's words.

The system prompt also carries the device facts and the app's own knee-OA articles (`PT-Leg-Tracker/public/editable-content/knowledge.json`), loaded at server start, so the assistant answers health questions from the same text the app shows.

Tool calling was checked against `gemini-3.8-live` before Step 1: the model called `get_session_status` and spoke the numbers it got back.

## Server relay (built in Step 1)

`server/app/voice.py`. One WebSocket per conversation at `/api/voice?deviceId=X`.

| Direction | Frame | Meaning |
|---|---|---|
| Client to server | binary | 16-bit mono PCM, 16 kHz, any frame size. The server regroups it into 100 ms chunks. |
| Client to server | `{"type":"end"}` | The client is done. The client owns the 5 s silence timer, because only it knows when playback finished and the mic reopened. |
| Server to client | binary | 16-bit mono PCM, 24 kHz, in 40 ms frames (1920 bytes). The server paces them so the client never holds more than 0.5 s of unplayed audio. |
| Server to client | `{"type":"ready"}` | Gemini is connected. Start streaming. |
| Server to client | `{"type":"transcript","role":"user"\|"ai","text":...}` | Subtitles for the app. |
| Server to client | `{"type":"interrupted"}` | Gemini dropped its reply. Empty the playback buffer. |
| Server to client | `{"type":"turn_complete"}` | Gemini finished a turn. A turn with a tool call sends one with no audio before the spoken answer, so a client must not treat `turn_complete` as the end of the reply. |
| Server to client | `{"type":"error","code":"ai_unavailable"}` | No key, no network or Gemini failed. Play the offline cue. |

| Server to client | `{"type":"error","code":"busy"}` | This device already has a conversation open, or four are open in total. The server has no login, so the cap limits how much Gemini credit a stranger on the network can spend. |

The server closes any conversation after 300 s.

## App client (built in Step 2)

A floating mic button on every screen except setup (`PT-Leg-Tracker/src/components/VoiceAssistant.vue`, `src/lib/voice.ts`). One tap opens a hands-free conversation, and a second tap ends it. A bottom panel shows the conversation as chat bubbles, with a listening or speaking dot. The app runs half-duplex: it stops sending mic audio while the reply plays and for 0.3 s after, and it closes the conversation after 5 s with neither speech nor playback. Android needs `RECORD_AUDIO`, and the WebView asks for it at the first tap.

### The `voice_start` command

`request_session_start` queues a new device command, `voice_start`, through the same one-slot queue as `start`. The server counts it as a start in every guard: a second start gets a conflict, `/current` shows `starting`, a stop before the device fetches it cancels it, and a stop after the fetch queues `stop`, because the device may be counting down. Current firmware logs unknown commands and ignores them, so the AI can't move today's machine until the firmware learns `voice_start`. The firmware then runs it through the AI start mode below. It never treats it like an app `start`, which skips the confirmation screen.

`log_pain_report` writes to a new `pain_reports` table with the running session's id when there is one. The app doesn't show these yet.

## S3 audio pins (set in Step 3)

| Part | Signal | S3 GPIO |
|---|---|---|
| INMP441 | SCK / WS / SD | 4 / 5 / 6 (L/R to GND) |
| MAX98357 | BCLK / LRC / DIN | 15 / 16 / 17 |

These pins avoid the strapping pins (0, 3, 45, 46), USB (19, 20), flash and octal PSRAM (26-37), UART0 (43, 44) and the RGB LED (48). When the controller moves to the S3, the motor, buttons, lamp relay, RTC and CYD UART pick from what is left. The board uses the core's `esp_sr_16` partition scheme: a 3 MB app, 6 MB of LittleFS for the cues at 0x610000, and the wake word model. `firmware/tools/load-s3-cues.ps1` writes the cues. Bench test: `firmware/s3-audio-bringup/`.

## Wake word (Step 5, compiled, not yet on hardware)

The board uses ESP-SR's built-in WakeNet 9 "Hi ESP" model, which ships with the esp32 Arduino core. "MedFlex" needs a model trained with microWakeWord, plus a port of its TensorFlow Lite inference to Arduino, because no Arduino library runs microWakeWord models today. That stays a later step. A wake plays a short rising beep and then opens a conversation, the same as the talk button. WakeNet reads the I2S mic itself, so the sketch pauses it whenever something else reads the mic. The mic driver keeps the top 16 bits of the INMP441's 32-bit slots, the format WakeNet takes. The sketch and the AI get that signal ×4 (`micGain`), while WakeNet gets it unamplified. Whether "Hi ESP" triggers reliably at bedside distance is the first thing to check on the bench.

## S3 voice client (Step 4, compiled, not yet on hardware)

`firmware/s3-audio-bringup/voice.cpp`. A talk button on GPIO 7, or `v` on serial, opens one conversation. Wi-Fi and the server's LAN address come from a gitignored `voice_config.h`. The mic goes up in 50 ms messages. Reply audio lands in a 2 s PSRAM stream buffer that its own task drains into the amp at 24 kHz, so playback never waits on the socket. The client runs half-duplex like the app, with the same 0.3 s echo tail and 5 s silence close. With no Wi-Fi, a 10 s connect timeout, or any server error, it plays the offline cue. Still to come: the controller and CYD handling of `voice_start` and the AI start mode, and the `ai_offline.wav` cue.

## AI start mode

A toggle on the CYD settings screen picks one of two modes. You can change it only by touching the screen: the app has no toggle, and the AI cannot change it by voice. The firmware keeps the mode in RAM only, so every boot starts in "confirm with button" and a machine left in direct mode never greets the next patient that way.

| Mode | What happens on `request_session_start` |
|---|---|
| **Confirm with button** (default) | The device opens the existing start-confirmation screen (`2026-08-17-start-confirmation-design.md`) with the sets, exactly as one START press does. The patient presses RUN or ตกลง to begin. Expiry cancels, as today. |
| **AI starts directly** | The AI first asks out loud ("ให้เริ่มเลยไหมคะ") and calls the tool only after the patient says yes. The same confirm screen opens, and its timer line becomes "AI จะทำงานใน 5 วิ", counting down. When it reaches zero the controller confirms by itself. ยกเลิก, STOP, saying "หยุด" (a server stop) or the E-stop cancels it. START during the count starts at once, as a second START press always does on that screen. |

The direct mode removes the physical gate the start-confirmation design argued for, so it stays opt-in and the default stays "confirm with button". A misheard word can at most open a countdown that the patient can cancel.

### As built

- `voice_start` reaches the controller through the server's command poll and is de-duplicated by command id, like `start`. The controller refuses it in the first 10 s after boot (a command from before a reset), with the START line reading stuck, or with the display link down (no screen to confirm or cancel on). It also refuses it in FAULT, because leaving a fault takes a person at the panel. It ignores it while a session or a confirm screen is already up. If the display link drops, the mode falls back to confirm-with-button, and a running countdown is cancelled rather than finished.
- The toggle reaches the controller as `"ai":true` on the CYD's 1 Hz ping, and the countdown comes back as `"cd"` on the state message. Both are in `firmware/link-protocol.md`.
- The CYD has no tone generator, so the per-second beep waits for the S3, which will own all audio. The countdown is visual until then.

## Firmware constraints (single S3)

- The motor task stays pinned to one core at the higher priority. Voice, wake word and wifi audio run on the other core.
- A watchdog stops the motor if the motor task stalls.
- A voice crash or hang must never block a motor stop.

## Build order

0. **Thai test on the PC.** A Python script talks to Gemini Live in Thai through the laptop mic. Check that it understands Thai speech and answers in natural Thai. If it fails, revisit the model choice before buying parts.
1. Server relay: a `/voice` WebSocket on FastAPI, Gemini session per turn, the three tools.
2. App push-to-talk against that endpoint.
3. S3 bring-up: mic and speaker on I2S, existing cues moved over.
4. S3 voice with a temporary push button.
5. Train and add the microWakeWord "MedFlex" model.
6. Later: echo cancellation and barge-in, PDPA consent.

## Open questions

1. Which Gemini Live model and voice? Step 0 points to `gemini-3.8-live`; the voice is still open.
